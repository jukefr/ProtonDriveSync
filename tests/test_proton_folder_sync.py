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
        for name in ("report.txt", ".gitignore", "two words", "a..b", "café",
                     "invoice [2026].pdf", "[id].tsx", "a*b", "a?b", " a", "a "):
            with self.subTest(name=name):
                self.assertTrue(valid_component(name))

    def test_rejects_invalid_components(self):
        names = ("", ".", "..", "a/b", "a\\b", "x" * 256, "a" * 22 + "~" + "b" * 22, "\udcff")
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

    def test_proton_session_drains_large_stderr_without_deadlocking(self):
        with tempfile.TemporaryDirectory() as tmp:
            helper = Path(tmp) / "noisy-sdk.py"
            helper.write_text(
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                "if sys.argv[1:] == ['serve']:\n"
                "    for line in sys.stdin:\n"
                "        req = json.loads(line)\n"
                "        if req['command'] == 'noisy':\n"
                "            # Write >128 KiB to stderr (larger than Linux's 64 KiB pipe buffer).\n"
                "            sys.stderr.write(('warn line\\n') * 15000)\n"
                "            sys.stderr.flush()\n"
                "            print(json.dumps({'ok': True, 'result': {'noisy': True}}), flush=True)\n"
                "        elif req['command'] == 'crash':\n"
                "            sys.stderr.write('fatal stderr diagnostic\\n')\n"
                "            sys.stderr.flush()\n"
                "            sys.exit(2)\n"
            )
            helper.chmod(0o755)
            env = {"PROTONDRIVESYNC_SDK": str(helper), "XDG_STATE_HOME": tmp}
            with mock.patch.dict(os.environ, env, clear=False):
                with proton_folder_sync.proton_session():
                    self.assertEqual(proton_folder_sync.proton("noisy", timeout=5), {"noisy": True})
                    with self.assertRaises(proton_folder_sync.CommandFailed) as ctx:
                        proton_folder_sync.proton("crash", timeout=5)
                    self.assertEqual(ctx.exception.detail, "fatal stderr diagnostic")

    def test_scan_local_cache_detects_inode_ctime_replacement_and_skips_vanished_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "local"
            root.mkdir()
            sub = root / "sub"
            sub.mkdir()
            outside = Path(tmp) / "outside"
            outside.mkdir()
            (root / "dir-link").symlink_to(outside, target_is_directory=True)
            f = root / "doc.txt"
            f.write_bytes(b"hello")
            old_ns = time.time_ns() - 10_000_000_000
            os.utime(f, ns=(old_ns, old_ns))
            cache = {}
            dirs = set()
            first = proton_folder_sync.scan_local(root, stat_cache=cache, dirs_out=dirs)
            self.assertEqual(dirs, {"", "sub"})

            # Replace file atomically with same size AND same preserved mtime_ns, different content/inode.
            replacement = root / ".tmp-replace"
            replacement.write_bytes(b"world")
            os.utime(replacement, ns=(old_ns, old_ns))
            replacement.replace(f)
            second = proton_folder_sync.scan_local(root, stat_cache=cache)
            self.assertNotEqual(first["doc.txt"], second["doc.txt"])

            # A transient file vanishing between stat and open must not abort the scan.
            vanish = root / "transient.txt"
            vanish.write_bytes(b"ephemeral")
            real_read = proton_folder_sync.read_local

            def vanishing_read(path, *args, **kwargs):
                if path.name == "transient.txt":
                    return None
                return real_read(path, *args, **kwargs)

            with mock.patch.object(proton_folder_sync, "read_local", side_effect=vanishing_read):
                third = proton_folder_sync.scan_local(root, stat_cache=cache)
            self.assertIn("doc.txt", third)
            self.assertNotIn("transient.txt", third)

    def test_cloud_file_uses_slots_and_release_memory_runs_cleanly(self):
        cf = proton_folder_sync.CloudFile("u1", "r1", "a" * 40)
        self.assertFalse(hasattr(cf, "__dict__"))
        proton_folder_sync._release_unused_memory()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "index.json"
            payload = {"files": {"a.txt": ["a" * 40, "u1", "r1"]}, "folders": {}}
            proton_folder_sync.save(path, payload)
            raw = path.read_text()
            self.assertNotIn(": ", raw)
            self.assertEqual(proton_folder_sync._load_json(path), payload)

    def test_scan_cloud_tree_traverses_depth_first_with_bounded_batch_size(self):
        vol = "a" * 22
        uid = lambda tag: f"{vol}~{tag.ljust(22, '0')}"
        root_uid = uid("root")
        tree = {
            root_uid: [
                {"uid": uid(f"d{i}"), "type": "folder", "name": {"ok": True, "value": f"d{i}"}}
                for i in range(10)
            ],
            uid("d9"): [
                {"uid": uid("d9sub"), "type": "folder", "name": {"ok": True, "value": "sub"}},
            ],
            uid("d9sub"): [
                {
                    "uid": uid("leaf"),
                    "type": "file",
                    "name": {"ok": True, "value": "leaf.txt"},
                    "activeRevision": {"uid": uid("rev1"), "claimedDigests": {"sha1": "b" * 40}},
                }
            ],
        }
        for i in range(9):
            tree[uid(f"d{i}")] = []

        batch_calls = []

        class FakeSession:
            def batch(self, items, *, concurrency=6, timeout=3600):
                batch_calls.append((concurrency, [it["args"][0] for it in items]))
                return [{"ok": True, "result": tree[it["args"][0]]} for it in items]

        def fake_proton(cmd, *args, **kwargs):
            self.assertEqual(cmd, "list-children")
            return tree[args[0]]

        with (
            mock.patch.object(proton_folder_sync, "_ACTIVE_SESSION", FakeSession()),
            mock.patch.object(proton_folder_sync, "proton", side_effect=fake_proton),
        ):
            files, dirs, blocked = proton_folder_sync.scan_cloud_tree("/my-files/root", root_uid=root_uid)

        self.assertEqual(blocked, {})
        self.assertIn("d9/sub/leaf.txt", files)
        self.assertIn("d9/sub", dirs)
        # First batch pops the last 8 children of root (d2..d9) with concurrency=8.
        self.assertEqual(batch_calls[0][0], 8)
        self.assertEqual(len(batch_calls[0][1]), 8)
        self.assertIn(uid("d9"), batch_calls[0][1])
        # Depth-first: d9/sub is visited in the very next batch alongside remaining d0..d1.
        self.assertIn(uid("d9sub"), batch_calls[1][1])


if __name__ == "__main__":
    unittest.main()
