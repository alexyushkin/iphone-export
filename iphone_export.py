#!/usr/bin/env python3
"""
iPhone Export - pull call history, text messages (SMS / iMessage / RCS) and
voicemail recordings out of a local iPhone backup made on this computer.

Works with encrypted and unencrypted backups made by the Apple Devices app,
iTunes or Finder. Nothing is sent anywhere: everything happens on this PC.

Usage:
    python iphone_export.py                    # pick a backup, export everything
    python iphone_export.py --attachments      # also copy photos/videos sent in texts
    python iphone_export.py --backup "C:\\...\\Backup\\00008150-..." --out "D:\\Export"
    python iphone_export.py --list             # just list the backups found
"""

import argparse
import base64
import contextlib
import csv
import getpass
import hashlib
import html
import io
import json
import mimetypes
import os
import plistlib
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from collections import defaultdict
from datetime import datetime, timezone

APPLE_EPOCH = 978307200  # 2001-01-01 00:00:00 UTC, in Unix seconds
AUDIO_EXTS = {".amr", ".m4a", ".caf", ".wav", ".mp3", ".aac", ".awb"}
BROWSER_PLAYABLE = {".m4a", ".mp3", ".wav", ".aac"}


# ----------------------------------------------------------------------------
# Finding backups
# ----------------------------------------------------------------------------

def default_backup_roots():
    roots = []
    if os.name == "nt":
        appdata = os.environ.get("APPDATA", "")
        home = os.environ.get("USERPROFILE", "")
        roots += [os.path.join(appdata, "Apple Computer", "MobileSync", "Backup"),
                  os.path.join(home, "Apple", "MobileSync", "Backup")]
    else:
        roots.append(os.path.expanduser("~/Library/Application Support/MobileSync/Backup"))
    return [r for r in roots if os.path.isdir(r)]


def read_plist(path):
    try:
        with open(path, "rb") as f:
            return plistlib.load(f)
    except Exception:
        return {}


def describe_backup(path):
    info = read_plist(os.path.join(path, "Info.plist"))
    manifest = read_plist(os.path.join(path, "Manifest.plist"))
    date = info.get("Last Backup Date")
    if isinstance(date, datetime) and date.tzinfo is None:
        date = date.replace(tzinfo=timezone.utc)   # plist dates are UTC; show them in local time later
    return {
        "path": path,
        "name": info.get("Device Name") or info.get("Display Name") or os.path.basename(path),
        "product": info.get("Product Type", "?"),
        "ios": info.get("Product Version", "?"),
        "date": date,
        "encrypted": bool(manifest.get("IsEncrypted", False)),
    }


def find_backups(extra_roots=()):
    found = []
    for root in list(extra_roots) + default_backup_roots():
        if os.path.isfile(os.path.join(root, "Manifest.db")):
            found.append(describe_backup(root))
            continue
        for entry in sorted(os.listdir(root)):
            p = os.path.join(root, entry)
            if os.path.isfile(os.path.join(p, "Manifest.db")):
                found.append(describe_backup(p))
    found.sort(key=lambda b: b["date"] or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    return found


# ----------------------------------------------------------------------------
# Reading files out of a backup (plain or encrypted)
# ----------------------------------------------------------------------------

class PlainBackup:
    def __init__(self, path):
        self.path = path
        self.conn = sqlite3.connect(f"file:{os.path.join(path, 'Manifest.db')}?mode=ro", uri=True)

    def find(self, domain_like, path_like):
        cur = self.conn.execute(
            "SELECT fileID, domain, relativePath FROM Files "
            "WHERE domain LIKE ? AND relativePath LIKE ? AND flags = 1 ORDER BY relativePath",
            (domain_like, path_like))
        return cur.fetchall()

    def extract(self, file_id, domain, relative_path, out_path):
        src = os.path.join(self.path, file_id[:2], file_id)
        if not os.path.isfile(src):
            src = os.path.join(self.path, file_id)  # very old backup layout
        os.makedirs(os.path.dirname(out_path), exist_ok=True)
        shutil.copyfile(src, out_path)


class DecryptedBackup:
    def __init__(self, path, password):
        try:
            from iphone_backup_decrypt import EncryptedBackup
        except ImportError:
            sys.exit("This backup is encrypted. Install the decryption helper first:\n"
                     "    python -m pip install iphone_backup_decrypt")
        self.backup = EncryptedBackup(backup_directory=path, passphrase=password)
        self.backup.test_decryption()  # raises if the password is wrong

    def find(self, domain_like, path_like):
        with self.backup.manifest_db_cursor() as cur:
            cur.execute(
                "SELECT fileID, domain, relativePath FROM Files "
                "WHERE domain LIKE ? AND relativePath LIKE ? AND flags = 1 ORDER BY relativePath",
                (domain_like, path_like))
            return cur.fetchall()

    def extract(self, file_id, domain, relative_path, out_path):
        os.makedirs(os.path.dirname(out_path), exist_ok=True)
        # The library prints an INFO line per file; keep the console readable.
        with contextlib.redirect_stdout(io.StringIO()):
            self.backup.extract_file(relative_path=relative_path, domain_like=domain,
                                     output_filename=out_path)


def extract_db(backup, domain, relative_path, work_dir):
    """Copy a SQLite database (plus its -wal/-shm journal files) out of the backup."""
    rows = backup.find(domain, relative_path)
    if not rows:
        return None
    out = os.path.join(work_dir, os.path.basename(relative_path))
    backup.extract(rows[0][0], rows[0][1], rows[0][2], out)
    for suffix in ("-wal", "-shm"):
        for fid, dom, rel in backup.find(domain, relative_path + suffix):
            backup.extract(fid, dom, rel, out + suffix)
    return out


# ----------------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------------

def apple_time(value):
    """Apple timestamps: seconds or nanoseconds since 2001-01-01. Returns local datetime."""
    if value in (None, 0, ""):
        return None
    value = float(value)
    if value > 1e12:  # nanoseconds (iOS 11+ Messages)
        value /= 1e9
    return datetime.fromtimestamp(value + APPLE_EPOCH)


def unix_time(value):
    if value in (None, 0, ""):
        return None
    return datetime.fromtimestamp(float(value))


def fmt_dt(dt):
    return dt.strftime("%Y-%m-%d %H:%M:%S") if dt else ""


def fmt_duration(seconds):
    seconds = int(round(float(seconds or 0)))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def as_text(value):
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return "" if value is None else str(value)


def phone_key(value):
    value = as_text(value).strip()
    if "@" in value:
        return value.lower()
    digits = re.sub(r"\D", "", value)
    return digits[-10:] if len(digits) >= 7 else value.lower()


def safe_name(text, limit=60):
    text = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", text).strip(" .")
    return (text or "unknown")[:limit]


def columns(conn, table):
    try:
        return {r[1].upper(): r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
    except sqlite3.Error:
        return {}


def decode_attributed_body(blob):
    """iOS 16+ often stores the message text only inside this archived NSAttributedString."""
    if not blob:
        return None
    try:
        data = blob.split(b"NSString", 1)[1][5:]
        if data[0] == 0x81:
            length, start = int.from_bytes(data[1:3], "little"), 3
        elif data[0] == 0x82:
            length, start = int.from_bytes(data[1:4], "little"), 4
        else:
            length, start = data[0], 1
        return data[start:start + length].decode("utf-8", errors="replace")
    except (IndexError, ValueError):
        return None


def write_csv(path, header, rows):
    with open(path, "w", newline="", encoding="utf-8-sig") as f:  # -sig so Excel shows Unicode
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)


# ----------------------------------------------------------------------------
# Contacts (to show names instead of bare numbers)
# ----------------------------------------------------------------------------

def load_contacts(db_path):
    names = {}
    if not db_path:
        return names
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT p.First, p.Last, p.Organization, v.value FROM ABMultiValue v "
            "JOIN ABPerson p ON p.ROWID = v.record_id WHERE v.value IS NOT NULL")
        for first, last, org, value in rows:
            name = " ".join(x for x in (first, last) if x) or (org or "")
            if name:
                names.setdefault(phone_key(value), name)
    except sqlite3.Error as e:
        print(f"  ! Could not read contacts: {e}")
    finally:
        conn.close()
    return names


class Names:
    def __init__(self, contacts):
        self.contacts = contacts

    def __call__(self, address):
        address = as_text(address)
        if not address:
            return "Unknown"
        return self.contacts.get(phone_key(address), address)

    def known(self, address):
        """Is this number or email address in the phone's Contacts?"""
        address = as_text(address)
        return bool(address) and phone_key(address) in self.contacts


SPAM_LABELS = {"scam likely", "potential spam", "spam risk", "suspected spam", "telemarketer",
               "fraud risk", "nuisance likely", "spam"}


def name_source(caller_id_name, in_contacts):
    """Where a caller's name came from: the carrier's spam label, caller ID, or the phone's Contacts."""
    if caller_id_name:
        return "spam label" if caller_id_name.strip().lower() in SPAM_LABELS else "caller ID"
    return "contacts" if in_contacts else ""


# ----------------------------------------------------------------------------
# Call history
# ----------------------------------------------------------------------------

def export_calls(db_path, name_of):
    if not db_path:
        return []
    conn = sqlite3.connect(db_path)
    cols = columns(conn, "ZCALLRECORD")
    if not cols:
        print("  ! Call history database has no ZCALLRECORD table; skipping.")
        return []

    def col(name, default="NULL"):
        return cols.get(name, default)

    query = f"""SELECT {col('ZDATE')}, {col('ZADDRESS')}, {col('ZNAME')}, {col('ZDURATION', '0')},
                       {col('ZORIGINATED', '0')}, {col('ZANSWERED', '0')}, {col('ZCALLTYPE', '1')},
                       {col('ZSERVICE_PROVIDER')}, {col('ZISO_COUNTRY_CODE')}, {col('ZLOCATION')}
                FROM ZCALLRECORD ORDER BY {col('ZDATE')} DESC"""
    calls = []
    for date, address, cname, duration, originated, answered, calltype, provider, country, location \
            in conn.execute(query):
        address = as_text(address)
        provider = as_text(provider)
        if calltype == 8:
            kind = "FaceTime Video"
        elif calltype == 16:
            kind = "FaceTime Audio"
        elif provider and provider not in ("com.apple.Telephony", "com.apple.FaceTime"):
            kind = provider.split(".")[-1]  # e.g. WhatsApp, Telegram
        else:
            kind = "Phone"
        if originated:
            direction = "Outgoing" if answered or (duration or 0) > 0 else "Outgoing (not answered)"
        else:
            direction = "Incoming" if answered or (duration or 0) > 0 else "Missed"
        calls.append({
            "date": apple_time(date),
            "number": address,
            "name": as_text(cname) or name_of(address),
            "name_source": name_source(as_text(cname), name_of.known(address)),
            "in_contacts": name_of.known(address),
            "direction": direction,
            "type": kind,
            "duration": float(duration or 0),
            "country": as_text(country).upper(),
            "location": as_text(location),
        })
    conn.close()
    return calls


# ----------------------------------------------------------------------------
# Messages
# ----------------------------------------------------------------------------

def export_messages(db_path, name_of):
    if not db_path:
        return {}, []
    conn = sqlite3.connect(db_path)
    mcols = columns(conn, "message")

    handles = {rid: as_text(hid) for rid, hid in conn.execute("SELECT ROWID, id FROM handle")}

    chats = {}
    for rid, ident, display in conn.execute("SELECT ROWID, chat_identifier, display_name FROM chat"):
        chats[rid] = {"id": as_text(ident), "display": as_text(display), "members": []}
    for chat_id, handle_id in conn.execute("SELECT chat_id, handle_id FROM chat_handle_join"):
        if chat_id in chats and handle_id in handles:
            chats[chat_id]["members"].append(handles[handle_id])

    msg_chat = dict(conn.execute("SELECT message_id, chat_id FROM chat_message_join"))

    attachments = defaultdict(list)
    try:
        for mid, fname, mime, tname in conn.execute(
                "SELECT j.message_id, a.filename, a.mime_type, a.transfer_name "
                "FROM message_attachment_join j JOIN attachment a ON a.ROWID = j.attachment_id"):
            attachments[mid].append({"path": as_text(fname), "mime": as_text(mime),
                                     "name": as_text(tname) or os.path.basename(as_text(fname))})
    except sqlite3.Error:
        pass

    def mc(name, default="NULL"):
        return mcols.get(name.upper(), default)

    query = f"""SELECT ROWID, {mc('text')}, {mc('attributedBody')}, {mc('handle_id', '0')},
                       {mc('date', '0')}, {mc('is_from_me', '0')}, {mc('service')},
                       {mc('associated_message_type', '0')}, {mc('item_type', '0')},
                       {mc('date_read', '0')}, {mc('subject')}
                FROM message ORDER BY {mc('date', 'ROWID')}"""

    conversations = defaultdict(list)
    flat = []
    for (rowid, text, abody, handle_id, date, from_me, service, assoc_type,
         item_type, date_read, subject) in conn.execute(query):
        body = as_text(text) or decode_attributed_body(abody) or ""
        body = body.replace("\ufffc", "").strip()  # object-replacement char marks attachments
        files = attachments.get(rowid, [])
        if item_type and not body:
            continue  # group-chat housekeeping (renames, members joining...)
        if subject:
            body = f"[{as_text(subject)}] {body}".strip()

        chat_id = msg_chat.get(rowid)
        chat = chats.get(chat_id)
        if chat:
            conv_key = f"chat{chat_id}"
            members = chat["members"] or [chat["id"]]
            conv_name = chat["display"] or ", ".join(name_of(m) for m in members)
        else:
            addr = handles.get(handle_id, "Unknown")
            conv_key, conv_name, members = f"handle:{addr}", name_of(addr), [addr]

        sender_addr = handles.get(handle_id, "")
        if from_me:
            sender = "Me"
        else:
            sender = name_of(sender_addr) if sender_addr else (name_of(members[0]) if len(members) == 1 else "Unknown")

        kind = "reaction" if assoc_type and 2000 <= assoc_type < 4000 else "message"
        msg = {
            "id": rowid,
            "date": apple_time(date),
            "read": apple_time(date_read),
            "conversation": conv_name,
            "conv_key": conv_key,
            "participants": ", ".join(members),
            "sender": sender,
            "sender_address": "" if from_me else sender_addr,
            "sender_in_contacts": (not from_me) and name_of.known(sender_addr),
            "from_me": bool(from_me),
            "service": as_text(service) or "SMS",
            "kind": kind,
            "text": body,
            "attachments": files,
        }
        conversations[conv_key].append(msg)
        flat.append(msg)
    conn.close()
    return conversations, flat


def copy_attachments(backup, messages, out_dir):
    copied = missing = 0
    for msg in messages:
        for att in msg["attachments"]:
            rel = att["path"]
            if rel.startswith("~/"):
                rel = rel[2:]
            elif "/Library/SMS/" in rel:
                rel = rel[rel.index("Library/SMS/"):]
            rows = backup.find("MediaDomain", rel)
            if not rows:
                missing += 1
                continue
            conv_dir = safe_name(msg["conversation"])
            stamp = msg["date"].strftime("%Y-%m-%d_%H%M%S") if msg["date"] else "nodate"
            dest = os.path.join(out_dir, conv_dir, f"{stamp}_{safe_name(att['name'], 80)}")
            try:
                backup.extract(rows[0][0], rows[0][1], rows[0][2], dest)
                att["local"] = dest
                copied += 1
            except Exception as e:
                print(f"  ! Could not copy attachment {att['name']}: {e}")
                missing += 1
    return copied, missing


# ----------------------------------------------------------------------------
# Voicemail
# ----------------------------------------------------------------------------

def unarchive(path):
    """Decode an NSKeyedArchiver plist (how iOS saves voicemail transcripts) into plain Python data."""
    with open(path, "rb") as f:
        pl = plistlib.load(f)
    if not isinstance(pl, dict) or "$objects" not in pl:
        return pl
    objs = pl["$objects"]

    def res(x, depth=0):
        if depth > 60:
            return None
        if isinstance(x, plistlib.UID):
            x = objs[x.data]
        if isinstance(x, dict):
            cls = None
            if isinstance(x.get("$class"), plistlib.UID):
                cls = objs[x["$class"].data].get("$classname")
            if "NS.keys" in x and "NS.objects" in x:
                return {str(res(k, depth + 1)): res(v, depth + 1) for k, v in zip(x["NS.keys"], x["NS.objects"])}
            if "NS.objects" in x:
                return [res(v, depth + 1) for v in x["NS.objects"]]
            if "NS.string" in x:
                return res(x["NS.string"], depth + 1)
            if "NS.bytes" in x:
                return x["NS.bytes"]
            out = {k: res(v, depth + 1) for k, v in x.items() if k != "$class"}
            if cls:
                out["$class"] = cls
            return out
        if isinstance(x, list):
            return [res(v, depth + 1) for v in x]
        return None if x == "$null" else x

    return {k: res(v) for k, v in pl.get("$top", {}).items()}


def read_transcript(path):
    """Text and confidence (0-1) of a voicemail transcript that iOS made on the phone."""
    root = unarchive(path).get("root") or {}
    text = root.get("transcriptionString") or ""
    if not isinstance(text, str):
        text = ""
    conf = root.get("confidence")
    return text.strip(), (round(float(conf), 2) if isinstance(conf, (int, float)) else None)


def export_voicemail(backup, db_path, name_of, out_dir):
    if not db_path:
        return []
    conn = sqlite3.connect(db_path)
    cols = columns(conn, "voicemail")
    if not cols:
        print("  ! Voicemail database has no voicemail table; skipping.")
        return []

    def col(name, default="NULL"):
        return cols.get(name.upper(), default)

    rows = conn.execute(f"""SELECT ROWID, {col('date', '0')}, {col('sender')}, {col('callback_num')},
                                   {col('duration', '0')}, {col('trashed_date', '0')}, {col('flags', '0')}
                            FROM voicemail ORDER BY {col('date', 'ROWID')} DESC""").fetchall()
    # Voicemails deleted for good: the phone keeps their date, caller and length in a
    # "deleted" table (to sync deletions with the carrier). The recordings themselves are gone.
    gone = []
    dcols = columns(conn, "deleted")
    if dcols:
        def dcol(name, default="NULL"):
            return dcols.get(name.upper(), default)
        gone = conn.execute(f"""SELECT {dcol('date', '0')}, {dcol('sender')}, {dcol('callback_num')},
                                       {dcol('duration', '0')} FROM deleted""").fetchall()
    conn.close()

    # All audio files in the backup's voicemail folder, keyed by the number in their name.
    audio = defaultdict(list)
    sidecars = defaultdict(list)   # <id>.transcript / <id>.summary, written by iOS on the phone
    for fid, dom, rel in backup.find("%", "Library/Voicemail/%"):
        stem, ext = os.path.splitext(os.path.basename(rel))
        if ext.lower() in AUDIO_EXTS and stem.isdigit():
            audio[int(stem)].append((fid, dom, rel, ext.lower()))
        elif ext.lower() == ".transcript" and stem.isdigit() and rel.count("/") == 2:
            sidecars[int(stem)].append((fid, dom, rel, ext.lower()))

    os.makedirs(out_dir, exist_ok=True)
    result = []
    for rowid, date, sender, callback, duration, trashed, flags in rows:
        when = unix_time(date)
        number = as_text(sender) or as_text(callback)
        who = name_of(number)
        base = f"{when.strftime('%Y-%m-%d_%H%M') if when else 'nodate'}_{safe_name(who, 40)}_{rowid}"
        files = []
        for fid, dom, rel, ext in audio.get(rowid, []):
            dest = os.path.join(out_dir, base + ext)
            backup.extract(fid, dom, rel, dest)
            files.append(dest)
        transcript, confidence = "", None
        for fid, dom, rel, ext in sidecars.get(rowid, []):
            dest = os.path.join(out_dir, base + ext)
            try:
                backup.extract(fid, dom, rel, dest)
                transcript, confidence = read_transcript(dest)
            except Exception as ex:
                print(f"  ! Could not read {os.path.basename(rel)}: {ex}")
        result.append({
            "id": rowid,
            "date": when,
            "number": number,
            "name": who,
            "duration": float(duration or 0),
            "deleted": bool(trashed),
            "files": files,
            "transcript": transcript,
            "confidence": confidence,
            "in_contacts": name_of.known(number),
        })
    # Recordings that are in the backup but no longer listed in the database.
    # iOS 27 also keeps a second copy of each listed recording under another number,
    # so skip any file whose content matches one already exported.
    def digest(path):
        with open(path, "rb") as f:
            return hashlib.sha1(f.read()).hexdigest()

    seen = {digest(p) for r in result for p in r["files"] if os.path.exists(p)}
    known = {r[0] for r in rows}
    for rowid in sorted(set(audio) - known):
        files = []
        for fid, dom, rel, ext in audio[rowid]:
            dest = os.path.join(out_dir, f"unlisted_{rowid}{ext}")
            backup.extract(fid, dom, rel, dest)
            h = digest(dest)
            if h in seen:
                os.remove(dest)
                continue
            seen.add(h)
            files.append(dest)
        if files:
            result.append({"id": rowid, "date": None, "number": "", "name": "(not in voicemail list)",
                           "duration": 0, "deleted": False, "files": files})
    for date, sender, callback, duration in gone:
        number = as_text(sender) or as_text(callback)
        result.append({"id": None, "date": unix_time(date), "number": number, "name": name_of(number),
                       "duration": float(duration or 0), "deleted": True, "files": [],
                       "in_contacts": name_of.known(number)})
    result.sort(key=lambda r: r["date"] or datetime.min, reverse=True)
    return result


# ----------------------------------------------------------------------------
# Voicemail audio: make MP3 copies that every browser and phone can play
# ----------------------------------------------------------------------------

def export_blocked(backup, work):
    """The numbers and emails blocked on the phone (Settings > Apps > Phone > Blocked Contacts), in the
    order they were blocked, and when the list last changed. The phone keeps no date per number, but the
    order, together with the dates the blocked numbers called, shows roughly when each was blocked.
    Returns ([], None) if the backup has no block list."""
    rows = backup.find("HomeDomain", "Library/Preferences/com.apple.cmfsyncagent.plist")
    if not rows:
        return [], None
    out = os.path.join(work, "cmfsyncagent.plist")
    backup.extract(rows[0][0], rows[0][1], rows[0][2], out)
    store = read_plist(out).get("__kCMFBlockListStoreTopLevelKey", {})
    changed = store.get("__kCMFBlockListStoreRevisionTimestampKey")
    if isinstance(changed, datetime):
        changed = fmt_dt((changed if changed.tzinfo else changed.replace(tzinfo=timezone.utc)).astimezone())
    blocked = []
    for item in store.get("__kCMFBlockListStoreArrayKey", []):
        if not isinstance(item, dict):
            continue
        number = item.get("__kCMFItemPhoneNumberUnformattedKey")
        email = item.get("__kCMFItemEmailUnformattedKey")
        if number:
            blocked.append({"address": number, "kind": "phone", "country": item.get("__kCMFItemPhoneNumberCountryCodeKey", "")})
        elif email:
            blocked.append({"address": email, "kind": "email", "country": ""})
    return blocked, changed if isinstance(changed, str) else None


def find_ffmpeg():
    """ffmpeg on PATH, else the copy bundled with the imageio-ffmpeg package."""
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


def add_mp3_copies(voicemails, ffmpeg):
    """Convert every recording to a small mono MP3, which all browsers and phones play.
    (.m4a voicemails can hold AMR audio too, so those are converted as well.) Returns failures."""
    failed = 0
    for v in voicemails:
        if any(f.lower().endswith(".mp3") for f in v["files"]):
            continue
        for src in list(v["files"]):
            mp3 = os.path.splitext(src)[0] + ".mp3"
            if not os.path.exists(mp3):
                r = subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", src,
                                    "-ac", "1", "-ar", "16000", "-b:a", "24k", mp3], capture_output=True)
                if r.returncode != 0 or not os.path.exists(mp3):
                    failed += 1
                    continue
            v["files"].insert(0, mp3)
            break
    return failed


# ----------------------------------------------------------------------------
# HTML report: one self-contained file (text, call log and voicemail audio inside)
# ----------------------------------------------------------------------------

EMBED_IMAGE_TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
                     ".gif": "image/gif", ".webp": "image/webp"}
EMBED_IMAGE_MAX = 3 * 1024 * 1024
AUDIO_MIME = {".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".aac": "audio/aac", ".wav": "audio/wav"}


def data_uri(path, mime):
    with open(path, "rb") as f:
        return f"data:{mime};base64," + base64.b64encode(f.read()).decode("ascii")


def flag(value):
    """True/False/None as 1/0/null for the page (None: the export didn't record it)."""
    return None if value is None else (1 if value else 0)


def report_data(device, calls, voicemails, conversations, out_dir):
    backup_date = device.get("date")
    if isinstance(backup_date, datetime):
        backup_date = fmt_dt(backup_date.astimezone() if backup_date.tzinfo else backup_date)
    data = {
        "title": f"{device.get('name', 'iPhone')} — iOS {device.get('ios', '?')}",
        "subtitle": f"Backup from {(backup_date or '?')[:16]} · exported {datetime.now():%Y-%m-%d %H:%M}",
        "calls": [[fmt_dt(c["date"]), c["name"], c["number"], c["direction"], c["type"], int(c["duration"]),
                   flag(c.get("in_contacts")), c.get("name_source", "")] for c in calls],
        "vms": [],
        "convs": [],
    }
    for v in voicemails:
        audio = name = ""
        for f in v["files"]:
            ext = os.path.splitext(f)[1].lower()
            if ext in AUDIO_MIME and os.path.exists(f):
                audio, name = data_uri(f, AUDIO_MIME[ext]), os.path.basename(f)
                break
        data["vms"].append([fmt_dt(v["date"]), v["name"], v["number"], int(v["duration"]),
                            1 if v["deleted"] else 0, audio, name,
                            v.get("transcript", ""), v.get("confidence"), flag(v.get("in_contacts"))])
    for msgs in sorted(conversations.values(), key=lambda m: m[-1]["date"] or datetime.min, reverse=True):
        rows = []
        for m in msgs:
            atts = []
            for a in m["attachments"]:
                local = a.get("local")
                ext = os.path.splitext(local or "")[1].lower()
                if local and ext in EMBED_IMAGE_TYPES and os.path.getsize(local) <= EMBED_IMAGE_MAX:
                    atts.append({"n": a["name"], "img": data_uri(local, EMBED_IMAGE_TYPES[ext])})
                elif local:
                    atts.append({"n": a["name"], "href": os.path.relpath(local, out_dir).replace("\\", "/")})
                else:
                    atts.append({"n": a["name"]})
            rows.append([fmt_dt(m["date"]), 1 if m["from_me"] else 0, m["sender"], m["service"],
                         m["kind"], m["text"], atts])
        known = [m.get("sender_in_contacts") for m in msgs if not m["from_me"] and m.get("sender_in_contacts") is not None]
        data["convs"].append({"n": msgs[0]["conversation"], "p": msgs[0]["participants"], "m": rows,
                              "c": (1 if any(known) else 0) if known else None})
    return data


def write_report(out_dir, device, calls, voicemails, conversations):
    data = report_data(device, calls, voicemails, conversations, out_dir)
    # "<" escaped so nothing in a message can end the <script> block early.
    blob = json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
    page = (REPORT_TEMPLATE
            .replace("%%TITLE%%", html.escape(f"iPhone export: {device.get('name', 'iPhone')}"))
            .replace("%%ICON%%", REPORT_ICON)
            .replace("%%CSS%%", REPORT_CSS)
            .replace("%%JS%%", REPORT_JS)
            .replace("%%DATA%%", blob))
    path = os.path.join(out_dir, "report.html")
    with open(path, "w", encoding="utf-8") as f:
        f.write(page)
    # Older versions wrote one page per conversation; the report now holds them all.
    shutil.rmtree(os.path.join(out_dir, "conversations"), ignore_errors=True)
    return path


# App icon: a speech bubble holding a voice waveform (texts + calls + voicemail) on a
# green-to-blue tile. Inlined into every report so the file stays self-contained;
# the same drawing is saved as icon.svg.
ICON_SVG = ("<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'>"
            "<defs><linearGradient id='g' x1='0' y1='0' x2='1' y2='1'>"
            "<stop offset='0' stop-color='#30d158'/><stop offset='1' stop-color='#0a84ff'/></linearGradient></defs>"
            "<rect width='64' height='64' rx='14' fill='url(#g)'/>"
            "<path d='M14 13h36a7 7 0 0 1 7 7v19a7 7 0 0 1-7 7H31l-11 9v-9h-6a7 7 0 0 1-7-7V20a7 7 0 0 1 7-7z' fill='white'/>"
            "<g fill='url(#g)'><rect x='17' y='25.5' width='4.4' height='8' rx='2.2'/>"
            "<rect x='24' y='21.5' width='4.4' height='16' rx='2.2'/><rect x='31' y='18.5' width='4.4' height='22' rx='2.2'/>"
            "<rect x='38' y='22.5' width='4.4' height='14' rx='2.2'/><rect x='45' y='25.5' width='4.4' height='8' rx='2.2'/></g>"
            "</svg>")
REPORT_ICON = "data:image/svg+xml," + ICON_SVG.replace("#", "%23")

REPORT_TEMPLATE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>%%TITLE%%</title>
<link rel="icon" href="%%ICON%%">
<style id="app-css">%%CSS%%</style></head>
<body><script type="application/json" id="data">%%DATA%%</script>
<script id="app-js">%%JS%%</script></body></html>
"""

REPORT_CSS = r"""
*{box-sizing:border-box}
body{font:15px/1.45 -apple-system,"Segoe UI",Roboto,sans-serif;margin:0;background:#f5f5f7;color:#1d1d1f;padding-bottom:80px}
header{background:#fff;border-bottom:1px solid #ddd;padding:18px 24px}
header h1{margin:0 0 4px;font-size:22px} header p{margin:0;color:#666}
nav{display:flex;gap:8px;padding:10px 24px;background:#fff;border-bottom:1px solid #ddd;position:sticky;top:0;z-index:5;flex-wrap:wrap}
nav button{padding:6px 14px;border-radius:16px;border:0;background:#eee;color:#1d1d1f;font:inherit;cursor:pointer}
nav button.on{background:#1d1d1f;color:#fff}
.chips{display:inline-flex;gap:2px;background:#eee;border-radius:10px;padding:3px;flex-wrap:wrap}
.chips button{border:0;background:transparent;padding:5px 12px;border-radius:8px;font:inherit;cursor:pointer;color:#1d1d1f}
.chips button.on{background:#fff;box-shadow:0 1px 2px rgba(0,0,0,.15);font-weight:600}
.chips button span{color:#888;font-weight:400;font-size:12px;margin-left:3px}
main{padding:18px 24px;max-width:1200px;margin:auto}
section{background:#fff;border-radius:12px;padding:16px 20px;box-shadow:0 1px 3px rgba(0,0,0,.06)}
.tools{display:flex;gap:12px;align-items:center;flex-wrap:wrap;margin-bottom:10px}
input.f{padding:7px 10px;width:300px;max-width:100%;border:1px solid #ccc;border-radius:8px;font:inherit}
table{border-collapse:collapse;width:100%} th,td{text-align:left;padding:6px 8px;border-bottom:1px solid #eee;vertical-align:middle}
th{background:#fafafa;font-weight:600}
td.c,th.c{width:28px} input[type=checkbox]{width:16px;height:16px;cursor:pointer}
tr.sel td{background:#eaf3ff}
.Missed{color:#d70015;font-weight:600} .muted{color:#888} audio{height:34px;max-width:260px;display:block}
.msgs{display:grid;grid-template-columns:320px 1fr;gap:16px;min-height:70vh}
.clist{border-right:1px solid #eee;overflow:auto;max-height:78vh;padding-right:8px}
.ci{display:flex;gap:8px;padding:8px;border-radius:8px;cursor:pointer;align-items:flex-start}
.ci:hover{background:#f2f2f2} .ci.open{background:#e8e8ed}
.ci .t{flex:1;min-width:0} .ci .t b{display:block;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.ci .t span{font-size:12px;color:#888}
.thread{overflow:auto;max-height:78vh;padding:0 6px}
.thead{display:flex;gap:10px;align-items:center;position:sticky;top:0;background:#fff;padding:6px 0 10px;border-bottom:1px solid #eee;z-index:2}
.thead h2{margin:0;font-size:18px;flex:1}
.day{text-align:center;font-size:12px;color:#888;margin:14px 0 4px}
.row{display:flex;align-items:flex-end;gap:6px;margin:3px 0}
.row.me{flex-direction:row-reverse}
.bw{display:flex;flex-direction:column;max-width:72%} .me .bw{align-items:flex-end}
.b{padding:8px 12px;border-radius:16px;white-space:pre-wrap;word-wrap:break-word;background:#e9e9eb}
.me .b{background:#0a84ff;color:#fff} .me.sms .b{background:#34c759}
.row.sel .b{outline:3px solid #ff9f0a}
.meta{font-size:11px;color:#888;margin:0 6px 1px}
.reaction .b{font-style:italic;opacity:.7;font-size:13px}
.src{font-size:11px;font-weight:600;border-radius:5px;padding:0 5px;margin-left:5px;background:#eee;color:#555;white-space:nowrap}
.src.ok{background:#d1f5dc;color:#0a6b2b} .src.spam{background:#ffe0e0;color:#a1001a}
.tr{font-size:13px;line-height:1.4;margin-top:6px;max-width:640px;color:#333}
.att{display:block;font-size:13px;margin-top:4px} .att img{max-width:240px;border-radius:10px;display:block}
.me .att a{color:#fff}
mark{background:#ffd60a;color:#000;border-radius:3px}
.bar{position:fixed;left:0;right:0;bottom:0;background:#1d1d1f;color:#fff;padding:12px 24px;display:none;gap:14px;align-items:center;flex-wrap:wrap;z-index:10}
.bar.on{display:flex} .bar span{flex:1}
.bar button{font:inherit;border:0;border-radius:8px;padding:8px 14px;cursor:pointer}
.bar .go{background:#0a84ff;color:#fff} .bar .x{background:#444;color:#fff}
.empty{color:#888;padding:30px;text-align:center}
@media (max-width:760px){.msgs{grid-template-columns:1fr}.clist{max-height:40vh;border-right:0;border-bottom:1px solid #eee}
 main,header{padding:12px} section{padding:12px} th:nth-child(4),td:nth-child(4){display:none}}
"""

REPORT_JS = r"""
(function () {
"use strict";
var D = JSON.parse(document.getElementById("data").textContent);
var sel = { calls: new Set(), vms: new Set(), msgs: new Set() };   // msgs: "conv:index"
var state = { tab: null, conv: 0, q: "", callDir: "all", msgDir: "all", who: "all" };
function whoOk(f) { return state.who === "all" || (state.who === "yes" ? f === 1 : f === 0); }
function whoChips(flags) {   // only when the export recorded Contacts
  var y = 0, n = 0; flags.forEach(function (f) { if (f === 1) y++; else if (f === 0) n++; });
  return y + n ? chips("who", state.who, [["all", "Anyone", flags.length], ["yes", "In Contacts", y], ["no", "Not in Contacts", n]]) : "";
}
function srcTag(inContacts, source) {
  if (inContacts === 1) return "<span class='src ok' title='Saved in the phone\'s Contacts'>Contact</span>";
  if (source === "spam label") return "<span class='src spam' title='Label from the carrier'>carrier label</span>";
  if (source === "caller ID") return "<span class='src' title='Name sent by the carrier, not from Contacts'>caller ID</span>";
  return "";
}
function callDir(c) { return c[3] === "Missed" ? "missed" : /^Outgoing/.test(c[3]) ? "out" : "in"; }
function msgOk(m) { return state.msgDir === "all" || (state.msgDir === "out") === !!m[1]; }
function chips(name, cur, opts) {   // a row of filter buttons: [value, label, count]
  return "<span class='chips'>" + opts.map(function (o) { return "<button data-" + name + "='" + o[0] + "'" + (o[0] === cur ? " class='on'" : "") + ">" +
    esc(o[1]) + "<span>" + o[2] + "</span></button>"; }).join("") + "</span>";
}

function esc(s) { return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
  return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]; }); }
function hl(s, q) {   // escape text and highlight the search words
  s = String(s == null ? "" : s);
  if (!q) return esc(s);
  var out = "", low = s.toLowerCase(), i = 0, j;
  while ((j = low.indexOf(q, i)) >= 0) { out += esc(s.slice(i, j)) + "<mark>" + esc(s.slice(j, j + q.length)) + "</mark>"; i = j + q.length; }
  return out + esc(s.slice(i));
}
var MON = ["Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"];
function fdate(s) { if (!s) return ""; return +s.slice(8, 10) + " " + MON[+s.slice(5, 7) - 1] + " " + s.slice(0, 4) + ", " + s.slice(11, 16); }
function fday(s) { if (!s) return "Unknown date"; var d = new Date(+s.slice(0, 4), +s.slice(5, 7) - 1, +s.slice(8, 10));
  return d.toLocaleDateString(undefined, { weekday: "long", day: "numeric", month: "long", year: "numeric" }); }
function fdur(n) { n = +n || 0; var h = Math.floor(n / 3600), m = Math.floor(n % 3600 / 60), s = n % 60;
  return (h ? h + ":" + String(m).padStart(2, "0") : m) + ":" + String(s).padStart(2, "0"); }
function plural(n, w) { return n + " " + w + (n === 1 ? "" : "s"); }
function msgCount() { var n = 0; D.convs.forEach(function (c) { n += c.m.length; }); return n; }

var tabs = [];
if (D.calls.length) tabs.push(["calls", "Calls (" + D.calls.length + ")"]);
var goneCount = D.vms.filter(function (v) { return v[4] && !v[5]; }).length;
if (D.vms.length) tabs.push(["vms", "Voicemail (" + (D.vms.length - goneCount) + (goneCount ? " + " + goneCount + " deleted" : "") + ")"]);
if (D.convs.length) tabs.push(["msgs", "Messages (" + msgCount() + ")"]);
state.tab = tabs.length ? tabs[0][0] : null;

document.body.insertAdjacentHTML("beforeend",
  "<header><h1>" + esc(D.title) + "</h1><p>" + esc(D.subtitle) + "</p></header>" +
  "<nav id='nav'></nav><main><section id='view'></section></main>" +
  "<div class='bar' id='bar'><span id='bartext'></span>" +
  "<button class='go' id='save'>Save selected as one file</button><button class='x' id='clear'>Clear selection</button></div>");
var nav = document.getElementById("nav"), view = document.getElementById("view");

function renderNav() {
  nav.innerHTML = tabs.map(function (t) { return "<button data-tab='" + t[0] + "'" + (t[0] === state.tab ? " class='on'" : "") + ">" + esc(t[1]) + "</button>"; }).join("") +
    "<span class='muted' style='align-self:center;margin-left:auto;font-size:13px'>Tick items, then save them as a file to send.</span>";
}
nav.addEventListener("click", function (ev) { var b = ev.target.closest("button"); if (!b) return; state.tab = b.dataset.tab; state.q = ""; render(); });

function tableView(kind, head, rows, rowHtml, placeholder, keep, extra) {
  var q = state.q, shown = [];
  rows.forEach(function (r, i) { if ((!keep || keep(r)) && (!q || r.filter(function (x) { return typeof x === "string" && x.slice(0, 5) !== "data:"; }).join(" ").toLowerCase().indexOf(q) >= 0)) shown.push(i); });
  var allOn = shown.length && shown.every(function (i) { return sel[kind].has(i); });
  var h = "<div class='tools'><input class='f' id='q' placeholder='" + placeholder + "' value='" + esc(state.q) + "'>" +
    "<span class='muted'>" + shown.length + " shown</span>" + (extra || "") + "</div>" +
    "<table><thead><tr><th class='c'><input type='checkbox' data-all='" + kind + "' title='Select all shown'" + (allOn ? " checked" : "") + "></th>" + head + "</tr></thead><tbody>";
  shown.forEach(function (i) { var on = sel[kind].has(i);
    h += "<tr" + (on ? " class='sel'" : "") + "><td class='c'><input type='checkbox' data-k='" + kind + "' data-i='" + i + "'" + (on ? " checked" : "") + "></td>" + rowHtml(rows[i], q) + "</tr>"; });
  if (!shown.length) h += "<tr><td colspan='9' class='empty'>Nothing matches.</td></tr>";
  view.innerHTML = h + "</tbody></table>";
  view.dataset.shown = JSON.stringify(shown);
}

function renderCalls() {
  var n = { in: 0, out: 0, missed: 0 };
  D.calls.forEach(function (c) { n[callDir(c)]++; });
  tableView("calls", "<th>Date</th><th>Name</th><th>Number</th><th>Direction</th><th>Type</th><th>Duration</th>", D.calls,
    function (c, q) { return "<td>" + fdate(c[0]) + "</td><td>" + hl(c[1], q) + srcTag(c[6], c[7]) + "</td><td>" + hl(c[2], q) + "</td><td class='" + esc(c[3]) + "'>" +
      esc(c[3]) + "</td><td>" + esc(c[4]) + "</td><td>" + fdur(c[5]) + "</td>"; }, "Filter by name or number…",
    function (c) { return (state.callDir === "all" || callDir(c) === state.callDir) && whoOk(c[6]); },
    chips("calldir", state.callDir, [["all", "All", D.calls.length], ["in", "Incoming", n.in], ["out", "Outgoing", n.out], ["missed", "Missed", n.missed]]) +
    whoChips(D.calls.map(function (c) { return c[6]; })));
}
function renderVms() {
  tableView("vms", "<th>Date</th><th>From</th><th>Number</th><th>Length</th><th>Recording and transcript</th>", D.vms,
    function (v, q) { return "<td>" + (fdate(v[0]) || "<span class='muted'>unknown</span>") + "</td><td>" + hl(v[1], q) + srcTag(v[9]) + (v[4] ? " <span class='muted'>(deleted)</span>" : "") +
      "</td><td>" + hl(v[2], q) + "</td><td>" + (v[3] ? fdur(v[3]) : "") + "</td><td>" +
      (v[5] ? "<audio controls preload='none' src='" + v[5] + "'></audio>" : "<span class='muted'>" + (v[4] ? "deleted — recording no longer exists" : "no audio") + "</span>") +
      (v[7] ? "<div class='tr'>" + hl(v[7], q) + "<span class='muted'> — transcribed by the iPhone" +
        (v[8] != null ? ", " + Math.round(v[8] * 100) + "% confidence" : "") + "</span></div>" : "") + "</td>"; },
    "Search names, numbers and what was said…",
    function (v) { return !(state.hideDel && v[4] && !v[5]) && whoOk(v[9]); },
    whoChips(D.vms.map(function (v) { return v[9]; })) +
    (goneCount ? "<label class='muted'><input type='checkbox' id='hidedel'" + (state.hideDel ? " checked" : "") + "> Hide deleted (" + goneCount + ")</label>" : ""));
}

function convMatches(c, q) {
  if (!whoOk(c.c)) return false;
  var nameHit = !q || (c.n + " " + c.p).toLowerCase().indexOf(q) >= 0;
  for (var i = 0; i < c.m.length; i++) {
    if (msgOk(c.m[i]) && (nameHit || String(c.m[i][5]).toLowerCase().indexOf(q) >= 0)) return true;
  }
  return false;
}
function shownIdx(ci) { var c = D.convs[ci], r = []; for (var i = 0; i < c.m.length; i++) if (msgOk(c.m[i])) r.push(i); return r; }
function allShownSel(ci) { var s = shownIdx(ci); return s.length > 0 && s.every(function (i) { return sel.msgs.has(ci + ":" + i); }); }
function convSelCount(ci) { var n = 0, c = D.convs[ci]; for (var i = 0; i < c.m.length; i++) if (sel.msgs.has(ci + ":" + i)) n++; return n; }

function renderMsgs() {
  var q = state.q, list = [], sent = 0, got = 0;
  D.convs.forEach(function (c) { c.m.forEach(function (m) { if (m[1]) sent++; else got++; }); });
  D.convs.forEach(function (c, i) { if (convMatches(c, q)) list.push(i); });
  if (list.indexOf(state.conv) < 0 && list.length) state.conv = list[0];
  var h = "<div class='tools'><input class='f' id='q' placeholder='Search names and message text…' value='" + esc(state.q) + "'>" +
    "<span class='muted'>" + plural(list.length, "conversation") + "</span>" +
    chips("msgdir", state.msgDir, [["all", "All", sent + got], ["in", "Received", got], ["out", "Sent", sent]]) +
    whoChips(D.convs.map(function (c) { return c.c; })) + "</div><div class='msgs'><div class='clist'>";
  list.forEach(function (ci) { var c = D.convs[ci], n = convSelCount(ci), idx = shownIdx(ci), last = c.m[idx[idx.length - 1]];
    h += "<div class='ci" + (ci === state.conv ? " open" : "") + "' data-conv='" + ci + "'>" +
      "<input type='checkbox' data-convall='" + ci + "' title='Select the whole conversation'" + (allShownSel(ci) ? " checked" : "") + ">" +
      "<div class='t'><b>" + hl(c.n, q) + (c.c === 1 ? srcTag(1) : "") + "</b><span>" + plural(idx.length, "message") + " · " + fdate(last && last[0]).slice(0, -7) +
      (n ? " · <b style='display:inline;color:#ff9f0a'>" + n + " selected</b>" : "") + "</span></div></div>"; });
  if (!list.length) h += "<div class='empty'>Nothing matches.</div>";
  h += "</div><div class='thread' id='thread'>" + (list.length ? threadHtml(state.conv, q) : "") + "</div></div>";
  view.innerHTML = h;
  var first = view.querySelector("#thread mark");
  if (first) first.scrollIntoView({ block: "center" });
  else { var t = view.querySelector("#thread"); if (t) t.scrollTop = t.scrollHeight; }
}
function threadHtml(ci, q) {
  var c = D.convs[ci], n = convSelCount(ci), lastDay = null;
  var h = "<div class='thead'><input type='checkbox' data-convall='" + ci + "' title='Select the whole conversation'" + (allShownSel(ci) ? " checked" : "") + ">" +
    "<h2>" + esc(c.n) + "</h2><span class='muted'>" + esc(c.p) + "</span></div>";
  shownIdx(ci).forEach(function (i) {
    var m = c.m[i], day = m[0] ? m[0].slice(0, 10) : "";
    if (day !== lastDay) { h += "<div class='day'>" + esc(fday(m[0])) + "</div>"; lastDay = day; }
    var key = ci + ":" + i, on = sel.msgs.has(key), svc = /^(sms|rcs)$/i.test(m[3]) ? " sms" : "";
    var atts = (m[6] || []).map(function (a) {
      if (a.img) return "<span class='att'><img src='" + a.img + "' alt='" + esc(a.n) + "'></span>";
      if (a.href) return "<span class='att'><a href='" + esc(a.href) + "'>📎 " + esc(a.n) + "</a></span>";
      return "<span class='att'>📎 " + esc(a.n) + "</span>"; }).join("");
    h += "<div class='row " + (m[1] ? "me" : "them") + svc + " " + esc(m[4]) + (on ? " sel" : "") + "'>" +
      "<input type='checkbox' data-k='msgs' data-i='" + key + "'" + (on ? " checked" : "") + " title='Select this message'>" +
      "<div class='bw'><div class='meta'>" + (m[1] ? "" : esc(m[2]) + " · ") + esc(m[0].slice(11, 16)) + " · " + esc(m[3]) + "</div>" +
      "<div class='b'>" + hl(m[5], q) + atts + "</div></div></div>";
  });
  return h;
}

function render() {
  renderNav();
  if (!state.tab) view.innerHTML = "<div class='empty'>Nothing in this file.</div>";
  else ({ calls: renderCalls, vms: renderVms, msgs: renderMsgs })[state.tab]();
  updateBar();
  var q = document.getElementById("q");
  if (q && state.q) { q.focus(); q.setSelectionRange(q.value.length, q.value.length); }
}

function updateBar() {
  var parts = [];
  if (sel.calls.size) parts.push(plural(sel.calls.size, "call"));
  if (sel.vms.size) parts.push(plural(sel.vms.size, "voicemail"));
  if (sel.msgs.size) parts.push(plural(sel.msgs.size, "message"));
  document.getElementById("bar").className = "bar" + (parts.length ? " on" : "");
  document.getElementById("bartext").textContent = "Selected: " + parts.join(" · ");
}

var timer;
view.addEventListener("input", function (ev) {
  if (ev.target.id !== "q") return;
  clearTimeout(timer);
  timer = setTimeout(function () { state.q = ev.target.value.trim().toLowerCase(); render(); }, 200);
});
view.addEventListener("click", function (ev) {
  var t = ev.target;
  if (t.id === "hidedel") { state.hideDel = t.checked; render(); return; }
  var chip = t.closest("button[data-calldir], button[data-msgdir], button[data-who]");
  if (chip) {
    if (chip.dataset.calldir) state.callDir = chip.dataset.calldir;
    else if (chip.dataset.msgdir) state.msgDir = chip.dataset.msgdir;
    else state.who = chip.dataset.who;
    render(); return;
  }
  if (t.matches("input[data-k]")) {
    var set = sel[t.dataset.k], id = t.dataset.k === "msgs" ? t.dataset.i : +t.dataset.i;
    if (t.checked) set.add(id); else set.delete(id);
    if (t.dataset.k === "msgs") render(); else { t.closest("tr").className = t.checked ? "sel" : ""; updateBar(); }
    return;
  }
  if (t.matches("input[data-all]")) {
    var k = t.dataset.all; JSON.parse(view.dataset.shown || "[]").forEach(function (i) { if (t.checked) sel[k].add(i); else sel[k].delete(i); });
    render(); return;
  }
  if (t.matches("input[data-convall]")) {
    var ci = +t.dataset.convall;
    shownIdx(ci).forEach(function (i) { if (t.checked) sel.msgs.add(ci + ":" + i); else sel.msgs.delete(ci + ":" + i); });
    state.conv = ci; render(); return;
  }
  var item = t.closest(".ci");
  if (item) { state.conv = +item.dataset.conv; render(); }
});

document.getElementById("clear").onclick = function () { sel.calls.clear(); sel.vms.clear(); sel.msgs.clear(); render(); };
document.getElementById("save").onclick = function () {
  var keep = function (arr, set) { return arr.filter(function (x, i) { return set.has(i); }); };
  var convs = [];
  D.convs.forEach(function (c, ci) {
    var m = c.m.filter(function (x, i) { return sel.msgs.has(ci + ":" + i); });
    if (m.length) convs.push({ n: c.n, p: c.p, m: m });
  });
  var now = new Date(), stamp = now.getFullYear() + "-" + String(now.getMonth() + 1).padStart(2, "0") + "-" + String(now.getDate()).padStart(2, "0");
  var sub = { title: "Selected items — " + D.title.split(" — ")[0],
              subtitle: "Saved " + stamp + " from " + D.title + " · " + D.subtitle.split(" · ")[0],
              calls: keep(D.calls, sel.calls), vms: keep(D.vms, sel.vms), convs: convs };
  var S = "script", json = JSON.stringify(sub).replace(/</g, "\\u003c");
  var page = "<!DOCTYPE html>\n<html lang=\"en\"><head><meta charset=\"utf-8\">\n<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">\n" +
    "<title>" + esc(sub.title) + "</title>\n" + (document.querySelector("link[rel=icon]") || { outerHTML: "" }).outerHTML + "\n<style id=\"app-css\">" +document.getElementById("app-css").textContent + "</style></head>\n" +
    "<body><" + S + " type=\"application/json\" id=\"data\">" + json + "</" + S + ">\n" +
    "<" + S + " id=\"app-js\">" + document.getElementById("app-js").textContent + "</" + S + "></body></html>\n";
  var a = document.createElement("a");
  a.href = URL.createObjectURL(new Blob([page], { type: "text/html" }));
  a.download = "iPhone selection " + stamp + ".html";
  document.body.appendChild(a); a.click(); a.remove();
  setTimeout(function () { URL.revokeObjectURL(a.href); }, 5000);
};

render();
})();
"""


# ----------------------------------------------------------------------------
# Main
# ----------------------------------------------------------------------------

def choose_backup(backups):
    print("\nBackups found on this computer:\n")
    for i, b in enumerate(backups, 1):
        when = b["date"].astimezone().strftime("%Y-%m-%d %H:%M") if b["date"] else "?"
        lock = "encrypted" if b["encrypted"] else "not encrypted"
        print(f"  {i}. {b['name']}  ({b['product']}, iOS {b['ios']})  backed up {when}  [{lock}]")
    if len(backups) == 1:
        return backups[0]
    while True:
        choice = input(f"\nWhich backup? [1-{len(backups)}]: ").strip()
        if choice.isdigit() and 1 <= int(choice) <= len(backups):
            return backups[int(choice) - 1]


def finish_voicemail(voicemails, out_dir, convert):
    """MP3 copies, voicemails.csv and a console summary."""
    if voicemails and convert:
        ffmpeg = find_ffmpeg()
        if ffmpeg:
            failed = add_mp3_copies(voicemails, ffmpeg)
            if failed:
                print(f"  ! {failed} recordings could not be converted to MP3")
        else:
            print("  ! No ffmpeg found, so recordings stay in AMR format, which browsers can't play.\n"
                  "    Run 'python -m pip install imageio-ffmpeg' and export again.")
    write_csv(os.path.join(out_dir, "voicemails.csv"),
              ["Date", "Name", "Number", "Duration (s)", "Deleted", "Audio files", "Transcript", "Transcript confidence",
               "In contacts"],
              [[fmt_dt(v["date"]), v["name"], v["number"], int(v["duration"]), "yes" if v["deleted"] else "",
                "; ".join(os.path.basename(f) for f in v["files"]), v.get("transcript", ""),
                "" if v.get("confidence") is None else f"{v['confidence']:.0%}",
                {True: "yes", False: "no"}.get(v.get("in_contacts"), "")]
               for v in voicemails])
    playable = sum(1 for v in voicemails
                   if any(os.path.splitext(f)[1].lower() in BROWSER_PLAYABLE for f in v["files"]))
    gone = sum(1 for v in voicemails if v["deleted"] and not v["files"])
    print(f"  {len(voicemails) - gone} voicemails, {playable} playable in the report")
    if gone:
        print(f"  + {gone} deleted voicemails (date, caller and length only - the recordings are gone)")


def load_export(folder):
    """Read an earlier export back from its CSV files, to rebuild the report without the backup."""
    def when(s):
        return datetime.strptime(s, "%Y-%m-%d %H:%M:%S") if s else None

    def rows(name):
        path = os.path.join(folder, name)
        if not os.path.exists(path):
            return []
        with open(path, encoding="utf-8-sig", newline="") as f:
            return list(csv.DictReader(f))

    info = {}
    info_path = os.path.join(folder, "export_info.json")
    if os.path.exists(info_path):
        with open(info_path, encoding="utf-8") as f:
            info = json.load(f)
    else:  # exports made before export_info.json existed: match the backup by device name
        m = re.match(r"iPhone Export - (.+) - \d{4}-\d{2}-\d{2}_\d{4}$", os.path.basename(os.path.normpath(folder)))
        for b in find_backups():
            if m and safe_name(b["name"]) == m.group(1):
                info = {"name": b["name"], "ios": b["ios"], "product": b["product"],
                        "date": fmt_dt(b["date"].astimezone()) if b["date"] else ""}
                break
        info.setdefault("name", m.group(1) if m else "iPhone")

    calls = [{"date": when(r["Date"]), "name": r["Name"], "number": r["Number"], "direction": r["Direction"],
              "type": r["Type"], "duration": float(r["Duration (s)"] or 0),
              "in_contacts": {"yes": True, "no": False}.get(r.get("In contacts", "")),
              "name_source": r.get("Name source", "")} for r in rows("calls.csv")]

    conversations = defaultdict(list)
    for r in rows("messages.csv"):
        atts = []
        for a in filter(None, (x.strip() for x in r["Attachments"].split("; "))):
            local = a if os.path.isabs(a) and os.path.exists(a) else None
            atts.append({"name": os.path.basename(a), "local": local,
                         "mime": mimetypes.guess_type(a)[0] or ""})
        conversations[(r["Conversation"], r["Participants"])].append({
            "date": when(r["Date"]), "conversation": r["Conversation"], "participants": r["Participants"],
            "sender": r["Sender"], "from_me": r["Direction"] == "Sent", "service": r["Service"],
            "kind": r["Kind"], "text": r["Text"], "attachments": atts,
            "sender_in_contacts": {"yes": True, "no": False}.get(r.get("Sender in contacts", ""))})

    vm_dir = os.path.join(folder, "voicemail")
    voicemails = []
    for r in rows("voicemails.csv"):
        files = [os.path.join(vm_dir, n) for n in filter(None, (x.strip() for x in r["Audio files"].split(";")))]
        voicemails.append({"date": when(r["Date"]), "name": r["Name"], "number": r["Number"],
                           "duration": float(r["Duration (s)"] or 0), "deleted": r["Deleted"] == "yes",
                           "files": [f for f in files if os.path.exists(f)],
                           "transcript": r.get("Transcript", ""),
                           "in_contacts": {"yes": True, "no": False}.get(r.get("In contacts", "")),
                           "confidence": float(r["Transcript confidence"].rstrip("%")) / 100
                           if r.get("Transcript confidence") else None})
        v = voicemails[-1]
        side = os.path.splitext(v["files"][0])[0] + ".transcript" if v["files"] else ""
        if side and os.path.exists(side):  # the saved transcript file is the source of truth
            try:
                v["transcript"], v["confidence"] = read_transcript(side)
            except Exception:
                pass
    return info, calls, voicemails, conversations


def rebuild(folder, convert):
    if not os.path.exists(os.path.join(folder, "messages.csv")) and not os.path.exists(os.path.join(folder, "calls.csv")):
        sys.exit(f"{folder} doesn't look like an export folder (no calls.csv or messages.csv).")
    info, calls, voicemails, conversations = load_export(folder)
    print(f"Rebuilding the report for {info.get('name')}: {len(calls)} calls, "
          f"{sum(len(m) for m in conversations.values())} messages")
    finish_voicemail(voicemails, folder, convert)
    path = write_report(folder, info, calls, voicemails, conversations)
    print(f"\nDone. Open this file to browse everything:\n  {path}")


def main():
    ap = argparse.ArgumentParser(description="Export calls, messages and voicemail from an iPhone backup.")
    ap.add_argument("--backup", help="Path to one backup folder (the one containing Manifest.db)")
    ap.add_argument("--out", help="Where to write the export (default: a new folder next to this script)")
    ap.add_argument("--password", help="Backup password (you will be asked if omitted)")
    ap.add_argument("--attachments", action="store_true", help="Also copy photos/videos/files sent in messages")
    ap.add_argument("--no-mp3", action="store_true", help="Do not convert voicemail audio to MP3")
    ap.add_argument("--list", action="store_true", help="Only list the backups that were found")
    ap.add_argument("--rebuild", metavar="EXPORT_FOLDER",
                    help="Rebuild report.html of an earlier export from its CSV files (no backup or password needed)")
    args = ap.parse_args()

    if args.rebuild:
        return rebuild(args.rebuild, convert=not args.no_mp3)

    if args.backup:
        if not os.path.isfile(os.path.join(args.backup, "Manifest.db")):
            sys.exit(f"No Manifest.db in {args.backup} - that is not an iPhone backup folder.")
        device = describe_backup(args.backup)
    else:
        backups = find_backups()
        if not backups:
            sys.exit("No iPhone backups found. Make one first with the Apple Devices app "
                     "(see README.md), or point to one with --backup.")
        if args.list:
            for b in backups:
                lock = "encrypted" if b["encrypted"] else "not encrypted"
                print(f"{b['name']}  iOS {b['ios']}  [{lock}]  {b['path']}")
            return
        device = choose_backup(backups)

    print(f"\nUsing backup of {device['name']} (iOS {device['ios']})")
    if device["encrypted"]:
        password = args.password or getpass.getpass("Backup password (the one set in Apple Devices / iTunes): ")
        print("Unlocking backup (this takes a little while)...")
        try:
            backup = DecryptedBackup(device["path"], password)
        except Exception as ex:
            sys.exit(f"Could not unlock the backup: {ex}\nCheck the password and try again.")
    else:
        backup = PlainBackup(device["path"])

    stamp = datetime.now().strftime("%Y-%m-%d_%H%M")
    out_dir = args.out or os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                       f"iPhone Export - {safe_name(device['name'])} - {stamp}")
    os.makedirs(out_dir, exist_ok=True)
    info = {"name": device["name"], "ios": device["ios"], "product": device["product"],
            "date": fmt_dt(device["date"].astimezone()) if device["date"] else ""}
    with open(os.path.join(out_dir, "export_info.json"), "w", encoding="utf-8") as f:
        json.dump(info, f, ensure_ascii=False, indent=1)

    with tempfile.TemporaryDirectory(prefix="iphone_export_") as work:
        print("Reading contacts...")
        contacts = load_contacts(extract_db(backup, "HomeDomain", "Library/AddressBook/AddressBook.sqlitedb", work))
        name_of = Names(contacts)
        print(f"  {len(contacts)} phone numbers / emails matched to names")

        print("Reading call history...")
        calls_db = extract_db(backup, "HomeDomain", "Library/CallHistoryDB/CallHistory.storedata", work)
        if not calls_db:
            print("  ! No call history in this backup. If the backup is NOT encrypted, turn on "
                  "'Encrypt local backup' in Apple Devices and back up again.")
        calls = export_calls(calls_db, name_of)
        write_csv(os.path.join(out_dir, "calls.csv"),
                  ["Date", "Name", "Number", "Direction", "Type", "Duration (s)", "Duration", "Country", "Location",
                   "Name source", "In contacts"],
                  [[fmt_dt(c["date"]), c["name"], c["number"], c["direction"], c["type"], int(c["duration"]),
                    fmt_duration(c["duration"]), c["country"], c["location"], c["name_source"],
                    "yes" if c["in_contacts"] else "no"] for c in calls])
        print(f"  {len(calls)} calls")

        print("Reading messages...")
        conversations, messages = export_messages(
            extract_db(backup, "HomeDomain", "Library/SMS/sms.db", work), name_of)
        if args.attachments and messages:
            print("Copying message attachments (can take a while)...")
            copied, missing = copy_attachments(backup, messages, os.path.join(out_dir, "attachments"))
            print(f"  {copied} attachments copied, {missing} not present in backup")
        write_csv(os.path.join(out_dir, "messages.csv"),
                  ["Date", "Conversation", "Participants", "Sender", "Sender address", "Direction",
                   "Service", "Kind", "Text", "Attachments", "Read at", "Sender in contacts"],
                  [[fmt_dt(m["date"]), m["conversation"], m["participants"], m["sender"], m["sender_address"],
                    "Sent" if m["from_me"] else "Received", m["service"], m["kind"], m["text"],
                    "; ".join(a.get("local") or a["name"] for a in m["attachments"]), fmt_dt(m["read"]),
                    "" if m["from_me"] else ("yes" if m["sender_in_contacts"] else "no")]
                   for m in messages])
        print(f"  {len(messages)} messages in {len(conversations)} conversations")

        print("Reading voicemail...")
        vm_db = extract_db(backup, "HomeDomain", "Library/Voicemail/voicemail.db", work)
        voicemails = export_voicemail(backup, vm_db, name_of, os.path.join(out_dir, "voicemail"))
        finish_voicemail(voicemails, out_dir, convert=not args.no_mp3)

        print("Reading blocked numbers...")
        blocked, changed = export_blocked(backup, work)
        write_csv(os.path.join(out_dir, "blocked.csv"), ["Order", "Number or email", "Kind", "Country"],
                  [[i + 1, b["address"], b["kind"], b["country"]] for i, b in enumerate(blocked)])
        print(f"  {len(blocked)} blocked numbers / emails" + (f" (list last changed {changed})" if changed else ""))
        if changed:
            info["blocked_list_changed"] = changed
            with open(os.path.join(out_dir, "export_info.json"), "w", encoding="utf-8") as f:
                json.dump(info, f, ensure_ascii=False, indent=1)

    path = write_report(out_dir, info, calls, voicemails, conversations)
    print(f"\nDone. Open this file to browse everything:\n  {path}")


if __name__ == "__main__":
    main()
