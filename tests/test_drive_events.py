import contextlib
import io
import json
from pathlib import Path
import re
import select
import shutil
import tempfile
import time
import unittest
from unittest.mock import patch

import proton_folder_sync as engine


class DriveEventsTests(unittest.TestCase):
    def test_poll_validates_checkpoint_and_detects_scope_change(self):
        previous = {'scope': 'before', 'cursor': 'a'}
        with patch.object(engine, 'proton', return_value={'scope': 'after', 'cursor': 'b', 'changed': False}) as sdk:
            self.assertEqual(engine.poll_drive(previous), ({'scope': 'after', 'cursor': 'b'}, True))
            sdk.assert_called_once_with('events', 'before', 'a', timeout=16)
        with patch.object(engine, 'proton', return_value={'scope': 'after', 'cursor': '../b', 'changed': True}):
            with self.assertRaisesRegex(RuntimeError, 'invalid event checkpoint'):
                engine.poll_drive(previous)

    def test_event_wakes_sync_without_local_changes_or_regular_scan_due(self):
        a, b = ({'scope': 'scope', 'cursor': k} for k in ('a', 'b'))
        self.assertEqual(self.simulate([(a, True), (b, True), (b, False)], limit=61),
                         [('poll', 0, None), ('sync', 0, a), ('poll', 30, a), ('sync', 30, b), ('poll', 60, b)])

    def test_failed_sync_replays_previous_cursor(self):
        a = {'scope': 'scope', 'cursor': 'a'}
        self.assertEqual(self.simulate([(a, True), (a, True)], limit=31, fail_first_scan=True),
                         [('poll', 0, None), ('sync', 0, a), ('poll', 30, None), ('sync', 30, a)])

    def test_scan_fallback_and_rebootstrap_when_events_keep_failing(self):
        a, b = ({'scope': 'scope', 'cursor': k} for k in ('a', 'b'))
        self.assertEqual(self.simulate([RuntimeError('offline'), RuntimeError('invalid cursor'), (b, True)],
                                       limit=181, existing=a),
                         [('poll', 0, a), ('sync', 0, None), ('poll', 60, a), ('sync', 120, None),
                          ('poll', 180, None), ('sync', 180, b)])

    def test_status_payload_includes_systemd_invocation_id_when_present(self):
        with patch.dict('os.environ', {}, clear=False):
            import os
            os.environ.pop('INVOCATION_ID', None)
            self.assertEqual(engine._status_payload('/my-files/Pair', 'current', periodicFallback=False),
                             {'remote': '/my-files/Pair', 'status': 'current', 'periodicFallback': False})
        with patch.dict('os.environ', {'INVOCATION_ID': 'inv-1234'}, clear=False):
            self.assertEqual(engine._status_payload('/my-files/Pair', 'syncing', done=2, total=5),
                             {'remote': '/my-files/Pair', 'status': 'syncing', 'done': 2, 'total': 5,
                              'invocation': 'inv-1234'})

    def test_watcher_exclude_regex_handles_globs_and_character_classes(self):
        expr = engine._watcher_exclude_regex(Path('/home/user/sync'),
                                             ('*.tmp', '~$*', '[!a-c]*', '[^x]', 'build', 'a+b.log'),
                                             replace_defaults=True)
        compiled = re.compile(expr)
        # Ancestor components above sync root must never trigger exclusion.
        self.assertIsNone(compiled.search('/home/user/sync/afile'))
        self.assertIsNone(compiled.search('/home/user/sync/a'))
        self.assertIsNotNone(compiled.search('/home/user/sync/notes.tmp'))
        self.assertIsNotNone(compiled.search('/home/user/sync/~$report.docx'))
        self.assertIsNotNone(compiled.search('/home/user/sync/build/out.o'))
        self.assertIsNotNone(compiled.search('/home/user/sync/a+b.log'))
        self.assertIsNotNone(compiled.search('/home/user/sync/.proton-sync-123/part'))
        self.assertIsNotNone(compiled.search('/home/user/sync/zfile'))
        self.assertIsNotNone(compiled.search('/home/user/sync/^'))
        self.assertIsNotNone(compiled.search('/home/user/sync/x'))

    def test_local_watcher_filters_user_ignores_and_drains_self_writes(self):
        if shutil.which('inotifywait') is None:
            self.skipTest('inotifywait not installed')
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / 'pre_build').mkdir()
            patterns = ('*.tmp', 'build', 'pre_build')
            with engine.local_watcher(folder, True, patterns, replace_defaults=True) as events:
                self.assertIsNotNone(events)
                # Give inotifywait a brief moment to establish watches.
                time.sleep(0.15)
                # Pre-existing ignored dirs and newly created ignored files/dirs must not wake wait_for_local_change.
                (folder / 'pre_build' / 'cached.o').write_bytes(b'ignored')
                (folder / 'scratch.tmp').write_bytes(b'ignored')
                (folder / 'build').mkdir()
                (folder / 'build' / 'artifact.o').write_bytes(b'ignored')
                self.assertFalse(engine.wait_for_local_change(events, 0.25, folder, patterns, replace_defaults=True))

                # Self-writes recorded in local_writes should be drained cleanly without triggering rescan.
                synced = folder / 'downloaded.txt'
                synced.write_bytes(b'from drive')
                st = synced.lstat()
                self.assertFalse(engine.drain_self_events(events, folder, {
                    'downloaded.txt': (st.st_mtime_ns, st.st_size),
                }, patterns, replace_defaults=True))

                # If the file is modified concurrently after local_writes was recorded, drain must return True.
                synced.write_bytes(b'user edited right away')
                self.assertTrue(engine.drain_self_events(events, folder, {
                    'downloaded.txt': (st.st_mtime_ns, st.st_size),
                }, patterns, replace_defaults=True))

                # Unrecorded external file creation must return True.
                (folder / 'external.txt').write_bytes(b'new user file')
                self.assertTrue(engine.drain_self_events(events, folder, {
                    'downloaded.txt': (st.st_mtime_ns, st.st_size),
                }, patterns, replace_defaults=True))

    def test_watch_cycle_session_reuses_single_session_when_unmocked(self):
        entered = 0

        @contextlib.contextmanager
        def fake_session():
            nonlocal entered
            entered += 1
            yield

        with patch.object(engine, 'proton_session', fake_session):
            with engine._watch_cycle_session():
                pass
        self.assertEqual(entered, 1)

        with patch.object(engine, 'proton_session', fake_session), patch.object(engine, 'poll_drive', lambda _: ({}, False)):
            with engine._watch_cycle_session():
                pass
        self.assertEqual(entered, 1)

    def simulate(self, answers, *, limit, existing=None, fail_first_scan=False):
        class Stop(Exception):
            pass

        now = 0
        calls = []
        outcomes = iter(answers)
        should_fail = fail_first_scan

        def poll(checkpoint):
            calls.append(('poll', now, checkpoint))
            result = next(outcomes)
            if isinstance(result, Exception):
                raise result
            return result

        def scan(*args, event_checkpoint, **kwargs):
            nonlocal should_fail
            calls.append(('sync', now, event_checkpoint))
            if should_fail:
                should_fail = False
                raise RuntimeError('transfer failed')
            return 0

        def wait(seconds):
            nonlocal now
            now += seconds
            if now >= limit:
                raise Stop
            return False

        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            if existing:
                (state / 'index.json').write_text(json.dumps({'driveEvents': existing}))
            with (patch.object(engine, 'poll_drive', poll), patch.object(engine, 'sync', scan),
                  patch.object(engine.time, 'monotonic', lambda: now), patch.object(engine.time, 'sleep', wait),
                  patch.object(engine, 'wait_for_local_change', lambda events, delay: wait(delay)),
                  contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()),
                  self.assertRaises(Stop)):
                engine.watch_sync(state, '/my-files/Pair', state, False, 120, None)
        return calls
