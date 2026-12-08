"""End-to-end test on a made-up backup. Run: python -m unittest discover tests"""
import csv
import json
import os
import re
import shutil
import subprocess
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
TMP = os.path.join(HERE, "_tmp")
sys.path.insert(0, HERE)
import make_fake_backup  # noqa: E402


def read_csv(path):
    with open(path, encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


class ExportTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        shutil.rmtree(TMP, ignore_errors=True)
        cls.backup = make_fake_backup.build(os.path.join(TMP, "backup"))
        cls.out = os.path.join(TMP, "export")
        r = subprocess.run([sys.executable, os.path.join(ROOT, "iphone_export.py"),
                            "--backup", cls.backup, "--out", cls.out], capture_output=True, text=True)
        cls.log = r.stdout + r.stderr
        assert r.returncode == 0, cls.log

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(TMP, ignore_errors=True)

    def test_calls(self):
        calls = read_csv(os.path.join(self.out, "calls.csv"))
        self.assertEqual(len(calls), 5)
        by_number = {c["Number"]: c for c in calls}
        self.assertEqual(by_number["+16175550101"]["Name"], "Anna Smith")
        self.assertEqual(by_number["+16175550101"]["Direction"], "Incoming")
        self.assertEqual(by_number["5085550199"]["Direction"], "Missed")
        self.assertEqual(by_number["anna@example.com"]["Type"], "FaceTime Video")
        self.assertEqual(by_number["+15555550000"]["Type"], "WhatsApp")
        self.assertEqual(by_number["+16175550101"]["Name source"], "contacts")
        self.assertEqual(by_number["+16175550101"]["In contacts"], "yes")
        self.assertEqual(by_number["+15555550000"]["Name source"], "caller ID")
        self.assertEqual(by_number["+15555550000"]["In contacts"], "no")
        self.assertEqual(by_number["+447700900123"]["Name source"], "")

    def test_messages(self):
        msgs = read_csv(os.path.join(self.out, "messages.csv"))
        self.assertEqual(len(msgs), 8)  # the group rename event is skipped
        texts = [m["Text"] for m in msgs]
        self.assertIn("Yes! See you at 7 \U0001F642", texts)            # short attributedBody
        self.assertTrue(any(t.startswith("This is a long message") and len(t) > 200 for t in texts))
        self.assertEqual(sum(m["Kind"] == "reaction" for m in msgs), 1)
        self.assertIn("Family", {m["Conversation"] for m in msgs})
        received = {m["Sender address"]: m["Sender in contacts"] for m in msgs if m["Direction"] == "Received"}
        self.assertEqual(received["+16175550101"], "yes")
        self.assertEqual(received["+19785550123"], "no")

    def test_voicemail(self):
        vms = read_csv(os.path.join(self.out, "voicemails.csv"))
        files = os.listdir(os.path.join(self.out, "voicemail"))
        self.assertFalse(any(f.startswith("unlisted_50") for f in files), "duplicate copy should be skipped")
        self.assertTrue(any(f.startswith("unlisted_7") for f in files), "unique unlisted recording is kept")
        anna = [v for v in vms if v["Date"].startswith("2026-11-30")][0]
        self.assertEqual(anna["Transcript"], make_fake_backup.TRANSCRIPT)
        self.assertEqual(anna["Transcript confidence"], "89%")
        record_only = [v for v in vms if v["Date"].startswith("2023-11-14")]
        self.assertEqual(len(record_only), 1)
        self.assertEqual(record_only[0]["Deleted"], "yes")
        self.assertEqual(record_only[0]["Audio files"], "")
        try:
            import imageio_ffmpeg  # noqa: F401
        except ImportError:
            self.skipTest("imageio-ffmpeg not installed: MP3 conversion not tested")
        self.assertTrue(any(f.endswith(".mp3") for f in files))

    def test_blocked(self):
        rows = read_csv(os.path.join(self.out, "blocked.csv"))
        self.assertEqual([(r["Order"], r["Number or email"], r["Kind"]) for r in rows],
                         [("1", "+16175559999", "phone"), ("2", "spam@example.com", "email")])
        with open(os.path.join(self.out, "export_info.json"), encoding="utf-8") as f:
            self.assertTrue(json.load(f)["blocked_list_changed"].startswith("2026-12-0"))

    def test_report_is_one_file(self):
        with open(os.path.join(self.out, "report.html"), encoding="utf-8") as f:
            page = f.read()
        self.assertFalse(os.path.exists(os.path.join(self.out, "conversations")))
        self.assertIn('rel="icon"', page)
        blob = re.search(r'<script type="application/json" id="data">(.*?)</script>', page, re.S).group(1)
        data = json.loads(blob)
        self.assertEqual(len(data["calls"]), 5)
        self.assertEqual(sum(len(c["m"]) for c in data["convs"]), 8)
        # Message text containing HTML must not break out of the data block
        self.assertNotIn("<b>tomorrow</b>", blob)
        self.assertTrue(any(v[5].startswith("data:audio/") for v in data["vms"]))
        self.assertIn(make_fake_backup.TRANSCRIPT, [v[7] for v in data["vms"]])

    def test_rebuild(self):
        os.remove(os.path.join(self.out, "report.html"))
        r = subprocess.run([sys.executable, os.path.join(ROOT, "iphone_export.py"), "--rebuild", self.out],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(os.path.exists(os.path.join(self.out, "report.html")))


if __name__ == "__main__":
    unittest.main()
