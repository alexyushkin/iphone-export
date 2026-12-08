<img src="icon.svg" width="72" alt="">

# iPhone Export

A free, open-source tool that gets these off your iPhone and onto your computer:

- **Call history:** phone, FaceTime and app calls (such as WhatsApp), with names from your contacts.
- **Text messages:** SMS, iMessage and RCS, including group chats, with optional photos and files.
- **Voicemail:** the recordings, converted to MP3, plus who called, when, and for how long,
  and the text transcript the iPhone made of each message (no AI service involved: iOS writes it on the phone).
  Voicemails you deleted for good are listed too (date, caller and length), though the audio is gone.

You get one HTML report you can browse, search and filter, plus CSV files for Excel.
You can also pick a few calls, messages or voicemails and save them as a small file to send to someone.

**Private by design:** everything runs on your own computer. The tool reads a backup of your phone
and never connects to Apple or any other service. No account, no fees, no limits.

## Step 1: Get the tool

1. Install **Python** from [python.org](https://www.python.org/downloads/).
   On Windows, tick **Add python.exe to PATH** during setup.
2. Download this tool: click the green **Code** button on this page, then **Download ZIP**, and unzip it.
   Or, with git: `git clone https://github.com/alexyushkin/iphone-export.git`

## Step 2: Back up the iPhone to your computer (one time)

**Windows:**

1. Install **Apple Devices** from the Microsoft Store. It's free and made by Apple.
2. Connect the iPhone with a cable. Unlock it and tap **Trust**, then enter your passcode.
3. In Apple Devices, open the iPhone → **General** → **Backups**:
   - Choose **Back up all of the data on your iPhone to this computer**.
   - Turn on **Encrypt local backup** and set a password you'll remember.
     **This matters:** without encryption, iPhone backups leave out call history.
4. Click **Back Up Now** and wait until it finishes.

**Mac:** do the same in **Finder**: select the iPhone in the sidebar, tick **Encrypt local backup**, then **Back Up Now**.

**Voicemail** recordings and transcripts only exist on the phone if your carrier supports **Visual Voicemail**,
the voicemail list in the Phone app. Voicemail you can only reach by dialling in stays with the carrier.

### iPhone not showing up?

- **Use a data cable.** Many USB-C cables only charge and carry no data. The cable from the
  iPhone box works. When a data cable is plugged in, Windows plays its "device connected" sound.
- **Unlock the phone while plugging it in,** and answer **Allow accessory to connect?** and
  **Trust This Computer?** on the phone.
- Check **Settings → Privacy & Security → Wired Accessories** on the iPhone and allow new accessories.
- Plug straight into the computer, not through a hub or monitor.

## Step 3: Export

**Windows:** double-click **`Export iPhone.bat`**. It installs what it needs the first time.

**Mac or terminal:**

```
python -m pip install -r requirements.txt
python iphone_export.py
```

The tool finds your backups, asks which one to use if there are several, asks for the backup
password, and writes everything to a new folder named `iPhone Export - <phone name> - <date>`.

| Option | What it does |
|---|---|
| `--attachments` | Also copies photos, videos and files sent in messages (can be several GB) |
| `--backup "<folder>"` | Uses a specific backup folder, the one containing `Manifest.db` |
| `--out "<folder>"` | Writes the export to a folder you choose |
| `--list` | Only lists the backups that were found |
| `--no-mp3` | Skips converting voicemail to MP3 |
| `--rebuild "<export folder>"` | Rebuilds `report.html` of an earlier export from its CSV files. No backup or password needed |

## What you get

| File | Contents |
|---|---|
| `report.html` | **Everything in one file**: calls, voicemail you can play, and every conversation as a chat view |
| `calls.csv` | Every call: date, name, number, incoming/outgoing/missed, type, duration, whether the number is in your Contacts, and where the name came from (Contacts, caller ID or a carrier spam label) |
| `messages.csv` | Every message: date, conversation, sender, service, text, attachments, whether the sender is in your Contacts |
| `voicemails.csv` | Every voicemail: date, caller, length, deleted or not, audio file names, transcript, whether the caller is in your Contacts |
| `blocked.csv` | The numbers and emails you blocked on the phone, in the order you blocked them (the phone keeps no date per number; `export_info.json` has when the list last changed) |
| `voicemail/` | The recordings: the phone's original files, `.mp3` copies and the phone's `.transcript` files |
| `attachments/` | Message photos and files, sorted by conversation (with `--attachments`) |
| `export_info.json` | Which phone and backup the export came from |

In the report you can:

- Filter **calls** by **Incoming**, **Outgoing** or **Missed**, and search by name or number.
- Filter calls, voicemails and conversations by **In Contacts** or **Not in Contacts**. Each name is tagged
  **Contact**, **caller ID** (a name sent by the carrier) or **carrier label** (such as "Scam Likely").
- Filter **messages** by **Received** or **Sent**, and search names and message text.
- Play every **voicemail** right in the page, read its transcript, search by what the caller said,
  and hide or show deleted ones.

## Sending part of it to someone

`report.html` is a single file: the text and the voicemail audio are stored inside it,
so it works on its own on any computer or phone.

1. Open `report.html` and tick the calls, voicemails or messages you want.
   In Messages, tick single messages, or the box next to a conversation to take all of it
   (with a Received or Sent filter on, that takes only the messages shown).
2. Click **Save selected as one file** in the bar at the bottom.
3. Send the downloaded `iPhone selection <date>.html`. The person opens it in any browser.

Message photos (with `--attachments`) are stored inside the file too, if they are JPEG, PNG,
GIF or WebP and under 3 MB. Other attachments, such as videos or iPhone HEIC photos, stay as
separate files in `attachments/`.

## Notes

- Tested with an encrypted backup of an iPhone on iOS 27.2.1, on Windows 11 with Python 3.14.
- Deleted messages and calls aren't recovered. The tool exports what the phone still holds.
- Deleted voicemails: the phone keeps a record of every voicemail deleted for good (date, caller
  and length), so these are listed as *deleted*, with no recording. The recordings themselves
  can't be recovered: iOS erases them. Voicemails still in the phone's "Deleted Messages" list
  are exported with their audio.
- The databases inside iPhone backups can change between iOS versions. If a section comes out
  empty or wrong after an iOS update, please [open an issue](https://github.com/alexyushkin/iphone-export/issues)
  and say which iOS version you have. Never attach your backup or export: they hold your private data.

## Development

The tests build a small made-up backup and export it:

```
python -m unittest discover tests
```

Encrypted backups are unlocked with [iphone_backup_decrypt](https://github.com/jsharkey13/iphone_backup_decrypt),
and voicemail is converted with the ffmpeg build from [imageio-ffmpeg](https://github.com/imageio/imageio-ffmpeg).

## License

MIT. See [LICENSE](LICENSE).

iPhone is a trademark of Apple Inc. This project is not affiliated with or endorsed by Apple.
