import fcntl
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest import mock

import proton_folder_sync
from proton_folder_sync import CloudFile, decide, valid_component


BASE_SHA1 = "a" * 40
LOCAL_SHA1 = "b" * 40
REMOTE_SHA1 = "c" * 40
PREVIOUS = (BASE_SHA1, "file-1", "rev-1")


class DecideTests(unittest.TestCase):
    def test_initial_sync(self):
        cases = (
            ("local only", BASE_SHA1, None, "upload"),
            ("remote only", None, CloudFile("file-1", "rev-1", BASE_SHA1), "download"),
            ("remote only without a hash", None, CloudFile("file-1", "rev-1", None), "download"),
            ("matching hashes", BASE_SHA1, CloudFile("file-1", "rev-1", BASE_SHA1), "equal"),
            ("different hashes", LOCAL_SHA1, CloudFile("file-1", "rev-1", REMOTE_SHA1), "conflict"),
        )
        for label, local, cloud, expected in cases:
            with self.subTest(case=label):
                self.assertEqual(decide(local, cloud, None), expected)

    def test_previously_synced_file(self):
        unchanged_cloud = CloudFile("file-1", "rev-1", None)
        changed_cloud = CloudFile("file-1", "rev-2", REMOTE_SHA1)
        cases = (
            ("local missing", None, unchanged_cloud, "held-deletion"),
            ("remote missing", BASE_SHA1, None, "held-deletion"),
            ("both missing", None, None, "gone"),
            ("neither changed and remote hash unavailable", BASE_SHA1, unchanged_cloud, "same"),
            ("local changed", LOCAL_SHA1, CloudFile("file-1", "rev-1", BASE_SHA1), "upload"),
            ("remote revision changed", BASE_SHA1, changed_cloud, "download"),
            ("remote UID changed", BASE_SHA1, CloudFile("file-2", "rev-1", REMOTE_SHA1), "download"),
            ("both changed differently", LOCAL_SHA1, changed_cloud, "conflict"),
            ("both changed to matching hashes", REMOTE_SHA1, changed_cloud, "equal"),
            ("unchanged with matching hashes", BASE_SHA1, CloudFile("file-1", "rev-1", BASE_SHA1), "equal"),
        )
        for label, local, cloud, expected in cases:
            with self.subTest(case=label):
                self.assertEqual(decide(local, cloud, PREVIOUS), expected)


class ValidComponentTests(unittest.TestCase):
    def test_accepts_single_components(self):
        for name in ("report.txt", ".gitignore", "two words", "a..b", "café"):
            with self.subTest(name=name):
                self.assertTrue(valid_component(name))

    def test_rejects_invalid_components(self):
        names = ("", ".", "..", "a/b", "a\\b", "a*b", "a?b", "a[b", "a]b", " a", "a ")
        for name in names:
            with self.subTest(name=name):
                self.assertFalse(valid_component(name))

    def test_rejects_ascii_controls_even_inside_a_name(self):
        for code in (*range(32), 127):
            with self.subTest(code=code):
                self.assertFalse(valid_component(f"a{chr(code)}b"))


class SessionLockTests(unittest.TestCase):
    def test_waits_for_brief_lock_and_times_out_when_held(self):
        with tempfile.TemporaryDirectory() as tmp:
            helper = Path(tmp) / "fake-sdk"
            helper.write_text("#!/bin/sh\n")
            lock_dir = Path(tmp) / "protondrivesync-sdk"
            lock_dir.mkdir(mode=0o700)
            lock_path = lock_dir / "session.lock"
            env = {
                "PROTONDRIVESYNC_SDK": str(helper),
                "XDG_STATE_HOME": tmp,
            }
            with mock.patch.dict(os.environ, env, clear=False), \
                 mock.patch.object(proton_folder_sync, "run_json", return_value={"ok": True}) as run_json:
                with lock_path.open("a") as holder:
                    fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    with self.assertRaisesRegex(RuntimeError, "Another Proton Drive operation is running"):
                        proton_folder_sync.proton("info", "/my-files", lock_timeout=0.05)

                    def release_soon():
                        time.sleep(0.08)
                        fcntl.flock(holder, fcntl.LOCK_UN)

                    t = threading.Thread(target=release_soon)
                    t.start()
                    try:
                        self.assertEqual(
                            proton_folder_sync.proton("info", "/my-files", lock_timeout=1.0),
                            {"ok": True},
                        )
                    finally:
                        t.join()
                run_json.assert_called_once()

    def test_proton_session_reuses_single_serve_process(self):
        with tempfile.TemporaryDirectory() as tmp:
            helper = Path(tmp) / "fake-sdk.py"
            helper.write_text(
                "#!/usr/bin/env python3\n"
                "import json, os, sys\n"
                "if sys.argv[1:] == ['serve']:\n"
                "    for line in sys.stdin:\n"
                "        req = json.loads(line)\n"
                "        if req['command'] == 'fail':\n"
                "            print(json.dumps({'ok': False, 'error': 'Node not found: missing'}), flush=True)\n"
                "        else:\n"
                "            print(json.dumps({'ok': True, 'result': {'pid': os.getpid(), 'cmd': req['command']}}), flush=True)\n"
            )
            helper.chmod(0o755)
            env = {"PROTONDRIVESYNC_SDK": str(helper), "XDG_STATE_HOME": tmp}
            with mock.patch.dict(os.environ, env, clear=False):
                with proton_folder_sync.proton_session():
                    first = proton_folder_sync.proton("info", "/my-files")
                    second = proton_folder_sync.proton("list", "/my-files")
                    self.assertEqual(first["pid"], second["pid"])
                    with self.assertRaises(proton_folder_sync.CommandFailed) as ctx:
                        proton_folder_sync.proton("fail")
                    self.assertEqual(ctx.exception.detail, "Node not found: missing")

    def test_scan_local_uses_stat_cache_for_unchanged_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            f = root / "doc.txt"
            f.write_bytes(b"hello")
            old_ns = time.time_ns() - 10_000_000_000
            os.utime(f, ns=(old_ns, old_ns))
            cache = {}
            first = proton_folder_sync.scan_local(root, stat_cache=cache)
            self.assertIn("doc.txt", cache)
            with mock.patch.object(proton_folder_sync, "read_local", side_effect=AssertionError("should use cache")):
                second = proton_folder_sync.scan_local(root, stat_cache=cache)
            self.assertEqual(first, second)
            f.write_bytes(b"updated!")
            third = proton_folder_sync.scan_local(root, stat_cache=cache)
            self.assertNotEqual(first["doc.txt"], third["doc.txt"])

    def test_auth_check_returns_75_when_session_lock_is_busy(self):
        with mock.patch.object(proton_folder_sync, "proton",
                               side_effect=proton_folder_sync.SessionBusy("busy")), \
             mock.patch("sys.argv", ["sync", "auth-check"]):
            self.assertEqual(proton_folder_sync.main(), 75)


if __name__ == "__main__":
    unittest.main()
