"""Build a small, made-up, unencrypted iPhone backup for testing iphone_export.py.

All names and numbers are fictional (555 numbers, example.com).
Usage: python tests/make_fake_backup.py <folder>
"""
import hashlib
import os
import plistlib
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone

APPLE_EPOCH = 978307200
TRANSCRIPT = "Hi, it's Anna. Call me back about Friday dinner when you can."


def at(y, mo, d, h, mi):
    """Seconds since 2001-01-01 (Apple time)."""
    return datetime(y, mo, d, h, mi, tzinfo=timezone.utc).timestamp() - APPLE_EPOCH


def unix(y, mo, d, h, mi):
    return int(datetime(y, mo, d, h, mi, tzinfo=timezone.utc).timestamp())


def attributed_body(text):
    """Minimal NSAttributedString archive, the way iOS 16+ stores some message texts."""
    t = text.encode()
    length = bytes([len(t)]) if len(t) < 128 else b"\x81" + len(t).to_bytes(2, "little")
    return (b"\x04\x0bstreamtyped\x81\xe8\x03\x84\x01@\x84\x84\x84\x12NSAttributedString\x00\x84\x84"
            b"\x08NSObject\x00\x85\x92\x84\x84\x84\x08NSString\x01\x94\x84\x01+" + length + t + b"\x86\x84")


def tone(path, freq):
    """A 3-second AMR recording if ffmpeg is available, else placeholder bytes."""
    try:
        import imageio_ffmpeg
        ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
        subprocess.run([ffmpeg, "-loglevel", "error", "-y", "-f", "lavfi", "-i", f"sine=frequency={freq}:duration=3",
                        "-ar", "8000", "-ac", "1", "-c:a", "libopencore_amrnb", "-b:a", "12.2k", "-f", "amr", path],
                       check=True)
    except Exception:
        with open(path, "wb") as f:
            f.write(b"#!AMR\n" + bytes(64))


def build(root):
    shutil.rmtree(root, ignore_errors=True)
    bk = os.path.join(root, "00008150-TEST")
    tmp = os.path.join(root, "_build")
    os.makedirs(bk)
    os.makedirs(tmp)

    with open(os.path.join(bk, "Info.plist"), "wb") as f:
        plistlib.dump({"Device Name": "Test iPhone", "Product Type": "iPhone19,2", "Product Version": "27.1",
                       "Last Backup Date": datetime(2026, 12, 5, 10, 0, tzinfo=timezone.utc)}, f)
    with open(os.path.join(bk, "Manifest.plist"), "wb") as f:
        plistlib.dump({"IsEncrypted": False}, f)

    manifest = sqlite3.connect(os.path.join(bk, "Manifest.db"))
    manifest.execute("CREATE TABLE Files (fileID TEXT PRIMARY KEY, domain TEXT, relativePath TEXT, flags INTEGER, file BLOB)")

    def add(domain, rel, src):
        fid = hashlib.sha1(f"{domain}-{rel}".encode()).hexdigest()
        os.makedirs(os.path.join(bk, fid[:2]), exist_ok=True)
        shutil.copyfile(src, os.path.join(bk, fid[:2], fid))
        manifest.execute("INSERT INTO Files VALUES (?,?,?,1,NULL)", (fid, domain, rel))

    # Contacts
    p = os.path.join(tmp, "ab.db")
    c = sqlite3.connect(p)
    c.executescript("""
        CREATE TABLE ABPerson (ROWID INTEGER PRIMARY KEY, First TEXT, Last TEXT, Organization TEXT);
        CREATE TABLE ABMultiValue (UID INTEGER PRIMARY KEY, record_id INTEGER, property INTEGER, value TEXT);
        INSERT INTO ABPerson VALUES (1,'Anna','Smith',NULL),(2,NULL,NULL,'Example Plumbing');
        INSERT INTO ABMultiValue VALUES (1,1,3,'(617) 555-0101'),(2,2,3,'+1 508-555-0199'),(3,1,4,'anna@example.com');""")
    c.commit(); c.close()
    add("HomeDomain", "Library/AddressBook/AddressBook.sqlitedb", p)

    # Calls
    p = os.path.join(tmp, "calls.db")
    c = sqlite3.connect(p)
    c.execute("""CREATE TABLE ZCALLRECORD (Z_PK INTEGER PRIMARY KEY, ZDATE TIMESTAMP, ZADDRESS BLOB, ZNAME TEXT,
                 ZDURATION FLOAT, ZORIGINATED INTEGER, ZANSWERED INTEGER, ZCALLTYPE INTEGER,
                 ZSERVICE_PROVIDER TEXT, ZISO_COUNTRY_CODE TEXT, ZLOCATION TEXT)""")
    c.executemany("INSERT INTO ZCALLRECORD VALUES (NULL,?,?,?,?,?,?,?,?,?,?)", [
        (at(2026, 12, 1, 14, 5), b"+16175550101", None, 312.4, 0, 1, 1, "com.apple.Telephony", "us", "Boston, MA"),
        (at(2026, 12, 2, 9, 30), "5085550199", None, 0, 0, 0, 1, "com.apple.Telephony", "us", None),
        (at(2026, 12, 3, 18, 0), "+447700900123", None, 95, 1, 1, 1, "com.apple.Telephony", "gb", "United Kingdom"),
        (at(2026, 12, 4, 20, 15), "anna@example.com", None, 1800, 1, 1, 8, "com.apple.FaceTime", None, None),
        (at(2026, 12, 4, 21, 0), "+15555550000", "Bob (WhatsApp)", 60, 0, 1, 1, "net.whatsapp.WhatsApp", None, None),
    ])
    c.commit(); c.close()
    add("HomeDomain", "Library/CallHistoryDB/CallHistory.storedata", p)

    # Messages
    p = os.path.join(tmp, "sms.db")
    c = sqlite3.connect(p)
    c.executescript("""
        CREATE TABLE handle (ROWID INTEGER PRIMARY KEY, id TEXT, service TEXT);
        CREATE TABLE chat (ROWID INTEGER PRIMARY KEY, chat_identifier TEXT, display_name TEXT);
        CREATE TABLE chat_handle_join (chat_id INTEGER, handle_id INTEGER);
        CREATE TABLE chat_message_join (chat_id INTEGER, message_id INTEGER);
        CREATE TABLE attachment (ROWID INTEGER PRIMARY KEY, filename TEXT, mime_type TEXT, transfer_name TEXT);
        CREATE TABLE message_attachment_join (message_id INTEGER, attachment_id INTEGER);
        CREATE TABLE message (ROWID INTEGER PRIMARY KEY, guid TEXT, text TEXT, attributedBody BLOB, handle_id INTEGER,
          date INTEGER, date_read INTEGER, is_from_me INTEGER, service TEXT, associated_message_type INTEGER,
          item_type INTEGER, subject TEXT);
        INSERT INTO handle VALUES (1,'+16175550101','iMessage'),(2,'+15085550199','SMS'),(3,'+19785550123','iMessage');
        INSERT INTO chat VALUES (1,'+16175550101',''),(2,'+15085550199',''),(3,'chat123','Family');
        INSERT INTO chat_handle_join VALUES (1,1),(2,2),(3,1),(3,3);
        INSERT INTO attachment VALUES (1,'~/Library/SMS/Attachments/ab/11/GUID1/IMG_0001.jpg','image/jpeg','IMG_0001.jpg');
        INSERT INTO message_attachment_join VALUES (3,1);""")
    ns = lambda *a: int(at(*a) * 1e9)
    long_text = "This is a long message stored only in attributedBody. " * 4
    rows = [  # rowid, text, attributedBody, handle, date, from_me, service, assoc_type, item_type, chat
        (1, "Hi Anna, are we still on for Friday?", None, 1, ns(2026, 11, 28, 10, 0), 1, "iMessage", 0, 0, 1),
        (2, None, attributed_body("Yes! See you at 7 \U0001F642"), 1, ns(2026, 11, 28, 10, 2), 0, "iMessage", 0, 0, 1),
        (3, "￼", None, 1, ns(2026, 11, 28, 10, 3), 0, "iMessage", 0, 0, 1),
        (4, "Loved “Yes! See you at 7”", None, 1, ns(2026, 11, 28, 10, 4), 1, "iMessage", 2000, 0, 1),
        (5, "Your plumber will arrive between 9-11am <b>tomorrow</b>", None, 2, ns(2026, 12, 1, 8, 0), 0, "SMS", 0, 0, 2),
        (6, None, attributed_body(long_text), 2, ns(2026, 12, 1, 8, 5), 1, "SMS", 0, 0, 2),
        (7, "Dinner Sunday?", None, 3, ns(2026, 12, 2, 17, 0), 0, "iMessage", 0, 0, 3),
        (8, "I'm in", None, 0, ns(2026, 12, 2, 17, 1), 1, "iMessage", 0, 0, 3),
        (9, None, None, 3, ns(2026, 12, 2, 17, 2), 0, "iMessage", 0, 2, 3),  # group rename event: skipped
    ]
    for rid, text, body, h, d, me, svc, assoc, item, chat in rows:
        c.execute("INSERT INTO message VALUES (?,?,?,?,?,?,0,?,?,?,?,NULL)", (rid, f"g{rid}", text, body, h, d, me, svc, assoc, item))
        c.execute("INSERT INTO chat_message_join VALUES (?,?)", (chat, rid))
    c.commit(); c.close()
    add("HomeDomain", "Library/SMS/sms.db", p)
    img = os.path.join(tmp, "img.jpg")
    with open(img, "wb") as f:
        f.write(b"\xff\xd8\xff\xe0fakejpeg")
    add("MediaDomain", "Library/SMS/Attachments/ab/11/GUID1/IMG_0001.jpg", img)

    # Voicemail: 3 listed (one in "Deleted Messages" with no audio), 1 permanently deleted (record only)
    p = os.path.join(tmp, "vm.db")
    c = sqlite3.connect(p)
    c.executescript("""
        CREATE TABLE voicemail (ROWID INTEGER PRIMARY KEY, remote_uid INTEGER, date INTEGER, token TEXT,
          sender TEXT, callback_num TEXT, duration INTEGER, expiration INTEGER, trashed_date INTEGER, flags INTEGER);
        CREATE TABLE deleted (ROWID INTEGER PRIMARY KEY, remote_uid INTEGER, date INTEGER, token TEXT,
          sender TEXT, callback_num TEXT, duration INTEGER, expiration INTEGER, trashed_date INTEGER, flags INTEGER);""")
    c.executemany("INSERT INTO voicemail VALUES (?,?,?,?,?,?,?,?,?,?)", [
        (1, 100, unix(2026, 11, 30, 15, 0), "t1", "+16175550101", None, 23, 0, 0, 3),
        (2, 101, unix(2026, 12, 2, 9, 31), "t2", "5085550199", None, 41, 0, 0, 3),
        (3, 102, unix(2026, 12, 3, 11, 0), "t3", "+16175559999", None, 12, 0, 5000, 3),
    ])
    c.execute("INSERT INTO deleted VALUES (1, 50, ?, 't0', '+16175550101', NULL, 30, 0, 0, 4362)",
              (unix(2023, 11, 14, 17, 13),))
    c.commit(); c.close()
    add("HomeDomain", "Library/Voicemail/voicemail.db", p)
    for n, ext, freq in ((1, ".amr", 400), (2, ".m4a", 600), (7, ".amr", 800)):
        a = os.path.join(tmp, f"{n}{ext}")
        tone(a, freq)
        add("HomeDomain", f"Library/Voicemail/{n}{ext}", a)
    # Transcript iOS made on the phone for voicemail 1 (an NSKeyedArchiver plist)
    t = os.path.join(tmp, "1.transcript")
    with open(t, "wb") as f:
        plistlib.dump({"$version": 100000, "$archiver": "NSKeyedArchiver", "$top": {"root": plistlib.UID(1)},
                       "$objects": ["$null",
                                    {"$class": plistlib.UID(2), "transcriptionString": plistlib.UID(3),
                                     "confidence": 0.89, "segments": plistlib.UID(0), "confidenceRating": 3},
                                    {"$classname": "VMVoicemailTranscript", "$classes": ["VMVoicemailTranscript", "NSObject"]},
                                    TRANSCRIPT]}, f, fmt=plistlib.FMT_BINARY)
    add("HomeDomain", "Library/Voicemail/1.transcript", t)
    # iOS 27 keeps a second copy of each recording in an account folder, under another number
    add("HomeDomain", "Library/Voicemail/A-TEST/50.amr", os.path.join(tmp, "1.amr"))
    # The block list (Settings > Phone > Blocked Contacts), in the order the numbers were blocked
    b = os.path.join(tmp, "com.apple.cmfsyncagent.plist")
    with open(b, "wb") as f:
        plistlib.dump({"__kCMFBlockListStoreTopLevelKey": {
            "__kCMFBlockListStoreArrayKey": [
                {"__kCMFItemPhoneNumberCountryCodeKey": "us", "__kCMFItemPhoneNumberUnformattedKey": "+16175559999",
                 "__kCMFItemTypeKey": 0, "__kCMFItemVersionKey": 1},
                {"__kCMFItemEmailUnformattedKey": "spam@example.com", "__kCMFItemTypeKey": 1, "__kCMFItemVersionKey": 1}],
            "__kCMFBlockListStoreRevisionKey": 2, "__kCMFBlockListStoreVersionKey": 1,
            "__kCMFBlockListStoreRevisionTimestampKey": datetime(2026, 12, 3, 16, 0),
            "__kCMFBlockListStoreTypeKey": "CMFBlockListStore"}}, f, fmt=plistlib.FMT_BINARY)
    add("HomeDomain", "Library/Preferences/com.apple.cmfsyncagent.plist", b)

    manifest.commit()
    manifest.close()
    shutil.rmtree(tmp)
    return bk


if __name__ == "__main__":
    print("fake backup at", build(sys.argv[1]))
