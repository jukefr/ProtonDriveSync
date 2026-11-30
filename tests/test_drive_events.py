import contextlib
import io
import json
from pathlib import Path
import tempfile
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
