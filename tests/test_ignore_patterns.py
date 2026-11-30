import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import proton_folder_sync as engine
import test_reconciliation as fixtures

sha = fixtures.sha


class PatternTests(unittest.TestCase):
    def test_validation(self):
        self.assertEqual(engine.validate_ignore_patterns(['*.tmp', '[!a-c]*', 'café']),
                         ('*.tmp', '[!a-c]*', 'café'))
        for value in (None, 'x', {}, [1], [''], ['.'], ['..'], ['a/b'], ['a\\b'],
                      ['\x00'], ['\udcff'], ['[abc'], ['abc]'], ['[]'], ['[z-a]']):
            with self.subTest(value=value), self.assertRaises(ValueError):
                engine.validate_ignore_patterns(value)

    def test_local_and_remote_component_matching(self):
        patterns = ('*.tmp', 'skip?', '[ab]ox')
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for directory in ('keep', 'skip1', 'box', '.git'):
                (root / directory).mkdir()
                for name in ('file.txt', 'bad.tmp', 'BAD.TMP', '.env'):
                    (root / directory / name).write_bytes(b'data')
            local = engine.scan_local(root, patterns=patterns)
            def listing(action, path):
                self.assertEqual(action, 'list')
                if path == '/my-files/pair':
                    return [{'name': {'ok': True, 'value': name}, 'type': 'folder', 'uid': name}
                            for name in ('keep', 'skip1', 'box', '.git')]
                self.assertEqual(path, '/my-files/pair/keep')
                return [{'name': {'ok': True, 'value': name}, 'type': 'file', 'uid': name,
                         'activeRevision': {'uid': 'rev', 'claimedDigests': {'sha1': sha(b'data')}}}
                        for name in ('file.txt', 'bad.tmp', 'BAD.TMP', '.env')]
            with patch.object(engine, 'proton', listing):
                cloud, dirs, blocked = engine.scan_cloud('/my-files/pair', patterns)
            self.assertEqual(set(local), {'keep/file.txt', 'keep/BAD.TMP'})
            self.assertEqual(set(cloud), set(local))
            self.assertEqual(dirs, {'', 'keep'})
            self.assertEqual(blocked, {})
            self.assertTrue(engine.ignored_path('skip1/deep/file.txt', patterns))
            self.assertFalse(engine.ignored_path('skip12/deep/file.txt', patterns))

    def test_invalid_pair_config_fails_before_state_or_network(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pair = root / 'pair.json'
            state = root / 'state'
            for invalid in (None, 'x', [42], ['bad/path'], ['[broken']):
                pair.write_text(json.dumps({'folder': str(root), 'remote': '/my-files/Pair',
                                            'ignorePatterns': invalid}))
                with self.subTest(invalid=invalid), patch.object(sys, 'argv', ['sync', 'once', '--pair-file', str(pair)]), \
                        patch.dict('os.environ', {'XDG_STATE_HOME': str(state)}), \
                        patch.object(engine, 'proton') as proton, contextlib.redirect_stderr(io.StringIO()), \
                        self.assertRaises(SystemExit):
                    engine.main()
                proton.assert_not_called()
                self.assertFalse(state.exists())

    def test_pair_patterns_reach_preview_once_and_watch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / 'folder'
            folder.mkdir()
            pair = root / 'pair.json'
            pair.write_text(json.dumps({'folder': str(folder), 'remote': '/my-files/Pair',
                                        'ignorePatterns': ['*.tmp']}))
            for command in ('preview', 'once', 'watch'):
                with self.subTest(command=command), patch.object(sys, 'argv', ['sync', command, '--pair-file', str(pair)]), \
                        patch.dict('os.environ', {'XDG_STATE_HOME': str(root / 'state')}), \
                        patch.object(engine, 'sync') as sync, patch.object(engine, 'watch_sync') as watch, \
                        patch.object(engine, 'local_watcher', return_value=contextlib.nullcontext(None)):
                    self.assertEqual(engine.main(), 0)
                    if command == 'watch':
                        self.assertEqual(watch.call_args.args[-1], ('*.tmp',))
                        self.assertFalse(watch.call_args.kwargs['replace_defaults'])
                    else:
                        self.assertEqual(sync.call_args.kwargs['ignore_patterns'], ('*.tmp',))
                        self.assertFalse(sync.call_args.kwargs['replace_defaults'])
                        self.assertEqual(sync.call_args.kwargs['preview'], command == 'preview')

    def test_replace_defaults_allows_editing_defaults_but_keeps_internal_staging_ignored(self):
        self.assertTrue(engine.ignored('.git'))
        self.assertTrue(engine.ignored('.env'))
        self.assertFalse(engine.ignored('.git', (), replace_defaults=True))
        self.assertFalse(engine.ignored('.env', ('*.tmp',), replace_defaults=True))
        self.assertTrue(engine.ignored('a.tmp', ('*.tmp',), replace_defaults=True))
        self.assertTrue(engine.ignored('.proton-sync-abc', (), replace_defaults=True))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / 'folder'
            folder.mkdir()
            pair = root / 'pair.json'
            pair.write_text(json.dumps({'folder': str(folder), 'remote': '/my-files/Pair',
                                        'replaceDefaultIgnores': True, 'ignorePatterns': ['*.tmp']}))
            with patch.object(sys, 'argv', ['sync', 'once', '--pair-file', str(pair)]), \
                    patch.dict('os.environ', {'XDG_STATE_HOME': str(root / 'state')}), \
                    patch.object(engine, 'sync') as sync:
                self.assertEqual(engine.main(), 0)
                self.assertEqual(sync.call_args.kwargs['ignore_patterns'], ('*.tmp',))
                self.assertTrue(sync.call_args.kwargs['replace_defaults'])


class IgnoreBaselineTests(unittest.TestCase):
    setUp = fixtures.FolderPairTests.setUp
    publish = fixtures.FolderPairTests.publish
    node = fixtures.FolderPairTests.node
    proton = fixtures.FolderPairTests.proton
    run_pass = fixtures.FolderPairTests.run_pass

    def test_reinclusion_uses_original_baseline_for_conflicts(self):
        path = self.root / 'file.tmp'
        path.write_bytes(b'original')
        self.publish('file.tmp', b'original')
        self.run_pass()
        original = json.loads((self.state / 'index.json').read_text())['files']
        path.write_bytes(b'local edit')
        self.publish('file.tmp', b'remote edit')
        with patch.object(engine, 'proton', self.proton), contextlib.redirect_stdout(io.StringIO()):
            engine.sync(self.root, self.remote, self.state, preview=False, ignore_patterns=('*.tmp',))
        self.assertIn('conflict', self.run_pass())
        self.assertEqual(path.read_bytes(), b'local edit')
        self.assertEqual(self.cloud['file.tmp'][0], b'remote edit')
        self.assertEqual(json.loads((self.state / 'index.json').read_text())['files'], original)

    def test_excluded_baseline_and_pending_survive_preview_apply_and_reinclusion(self):
        (self.root / 'file.tmp').write_bytes(b'original')
        self.publish('file.tmp', b'original')
        self.run_pass()
        index = self.state / 'index.json'
        state = json.loads(index.read_text())
        state['pendingDeletes'] = {'file.tmp': 'trash-drive'}
        index.write_text(json.dumps(state))
        (self.root / 'file.tmp').unlink()
        self.publish('file.tmp', b'changed remotely')
        for preview in (True, False):
            for deletions in (False, True):
                with self.subTest(preview=preview, deletions=deletions), \
                        patch.object(engine, 'proton', self.proton), contextlib.redirect_stdout(io.StringIO()) as out:
                    engine.sync(self.root, self.remote, self.state, preview=preview,
                                propagate_deletions=deletions, ignore_patterns=('*.tmp',))
                self.assertNotIn('file.tmp', out.getvalue())
                saved = json.loads(index.read_text())
                self.assertEqual(saved['files'], state['files'])
                self.assertEqual(saved['pendingDeletes'], state['pendingDeletes'])
                if not preview:
                    self.assertEqual(saved['excludedFiles'], ['file.tmp'])
                self.assertEqual(self.cloud['file.tmp'][0], b'changed remotely')
                self.assertEqual(self.trash, [])
        self.assertIn('held-deletion', self.run_pass(deletions=True))
        self.assertEqual(json.loads(index.read_text())['files'], state['files'])

    def test_ignored_ancestor_retains_missing_baseline(self):
        index = self.state / 'index.json'
        identity = self.root.stat()
        state = {'identity': [identity.st_dev, identity.st_ino, 'pair'],
                 'files': {'archive/nested/file': ['hash', 'uid', 'revision']},
                 'pendingDeletes': {'archive/nested/file': 'trash-local'}}
        index.write_text(json.dumps(state))
        with patch.object(engine, 'proton', self.proton), contextlib.redirect_stdout(io.StringIO()):
            engine.sync(self.root, self.remote, self.state, preview=False, propagate_deletions=True,
                        ignore_patterns=('archive',))
        saved = json.loads(index.read_text())
        self.assertEqual(saved['files'], state['files'])
        self.assertEqual(saved['pendingDeletes'], state['pendingDeletes'])
        self.assertEqual(saved['excludedFiles'], ['archive/nested/file'])

    def test_reinclusion_never_propagates_deletion_during_exclusion(self):
        path = self.root / 'file.tmp'
        path.write_bytes(b'original')
        self.publish('file.tmp', b'original')
        self.run_pass()
        path.unlink()
        with patch.object(engine, 'proton', self.proton), contextlib.redirect_stdout(io.StringIO()):
            engine.sync(self.root, self.remote, self.state, preview=False, ignore_patterns=('*.tmp',))
        self.assertIn('held-deletion', self.run_pass(deletions=True))
        self.assertIn('file.tmp', self.cloud)
        self.assertFalse(self.trash)
        path.write_bytes(b'original')
        self.run_pass(deletions=True)
        self.assertNotIn('excludedFiles', json.loads((self.state / 'index.json').read_text()))
