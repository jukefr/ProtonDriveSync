import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import proton_folder_sync as engine


def sha(data):
    return hashlib.sha1(data).hexdigest()


def events(output):
    return {event['path']: event for line in output.splitlines()
            if line.startswith('@protondrivesync ')
            for event in [json.loads(line.removeprefix('@protondrivesync '))]
            if 'path' in event}


class LocalScannerTests(unittest.TestCase):
    def test_scans_regular_files_and_skips_excluded_paths_and_special_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'local'
            root.mkdir()
            outside = Path(tmp) / 'outside'
            outside.mkdir()
            (outside / 'private.txt').write_bytes(b'do not index')
            (root / 'dir').mkdir()
            (root / 'dir' / 'café.txt').write_bytes(b'local bytes')
            (root / 'zero').touch()
            (root / 'file-link').symlink_to(outside / 'private.txt')
            (root / 'dir-link').symlink_to(outside, target_is_directory=True)
            (root / 'dir' / 'broken-link').symlink_to(outside / 'missing')
            os.mkfifo(root / 'fifo')
            for name in ('.git', 'node_modules', '.env.private', 'bad\\dir'):
                (root / name).mkdir()
                (root / name / 'private.txt').write_bytes(b'do not index')
            (root / '[Archive]').mkdir()
            (root / '[Archive]' / 'invoice [2026].pdf').write_bytes(b'bracketed')
            for name in ('.env', 'deploy.pem', 'bad\\file', os.fsdecode(b'byte\xff')):
                (root / 'dir' / name).write_bytes(b'do not index')
            self.assertEqual(engine.scan_local(root), {
                '[Archive]/invoice [2026].pdf': sha(b'bracketed'),
                'dir/café.txt': sha(b'local bytes'),
                'zero': sha(b''),
            })


class FolderPairTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / 'local'
        self.state = Path(self.temp.name) / 'state'
        self.root.mkdir()
        self.state.mkdir()
        self.remote = '/my-files/Pair'
        self.cloud = {}
        self.uids = {}
        self.cloud_dirs = set()
        self.trash = []
        self.revisions = 0

    def publish(self, name, data, uid=None):
        self.revisions += 1
        self.cloud[name] = (data, str(self.revisions))
        if uid is not None:
            self.uids[name] = uid
        elif name not in self.uids:
            self.uids[name] = 'v' * 22 + '~' + sha(name.encode())[:22]

    def node(self, name):
        data, revision = self.cloud[name]
        uid = self.uids.get(name, 'v' * 22 + '~' + sha(name.encode())[:22])
        return {'name': {'ok': True, 'value': name}, 'type': 'file', 'uid': uid,
                'activeRevision': {'uid': revision, 'claimedDigests': {'sha1': sha(data)}}}

    def proton(self, action, *args, **kwargs):
        if action == 'info':
            if args[0] == self.remote:
                return {'type': 'folder', 'uid': 'pair'}
            name = args[0].split('/')[-1]
            if name not in self.cloud:
                raise engine.CommandFailed('proton-drive', 'filesystem info', 1, f'Node not found: {name}')
            return self.node(name)
        if action == 'list':
            if args == ('/trash',):
                return self.trash
            if args[0] == self.remote:
                rows = [self.node(name) for name in self.cloud]
                rows.extend({'name': {'ok': True, 'value': d}, 'type': 'folder',
                             'uid': 'd' * 22 + '~' + sha(d.encode())[:22]} for d in sorted(self.cloud_dirs))
                return rows
            rel_dir = args[0].removeprefix(self.remote + '/')
            if rel_dir in self.cloud_dirs:
                return []
            self.fail(f'Unexpected list path: {args}')
        if action == 'create-folder':
            parent, name = args
            self.assertEqual(parent, self.remote)
            self.cloud_dirs.add(name)
            return {'type': 'folder', 'uid': 'd' * 22 + '~' + sha(name.encode())[:22]}
        if action == 'trash-folder':
            path, uid = args
            name = path.split('/')[-1]
            expected_uid = 'd' * 22 + '~' + sha(name.encode())[:22]
            self.assertEqual(uid, expected_uid)
            self.cloud_dirs.remove(name)
            self.trash.append({'name': {'ok': True, 'value': name}, 'type': 'folder', 'uid': uid})
            return [{'uid': uid, 'ok': True}]
        if action == 'move':
            old_path, new_parent, new_name, uid, revision = args
            old_name = old_path.split('/')[-1]
            self.assertEqual(new_parent, self.remote)
            self.assertEqual((uid, revision), (self.node(old_name)['uid'], self.cloud[old_name][1]))
            data, rev = self.cloud.pop(old_name)
            old_uid = self.uids.pop(old_name)
            self.cloud[new_name] = (data, rev)
            self.uids[new_name] = old_uid
            return self.node(new_name)
        if action == 'trash':
            path, uid, revision = args
            name = path.split('/')[-1]
            self.assertEqual((uid, revision), (self.node(name)['uid'], self.cloud[name][1]))
            self.trash.append(self.node(name))
            del self.cloud[name]
            return [{'uid': self.trash[-1]['uid'], 'ok': True}]
        if action == 'upload':
            parent, staged, expected, uid, revision = args
            source = Path(staged)
            self.assertEqual(parent, self.remote)
            self.assertEqual(sha(source.read_bytes()), expected)
            if uid:
                self.assertEqual((uid, revision), (self.node(source.name)['uid'], self.cloud[source.name][1]))
            else:
                self.assertNotIn(source.name, self.cloud)
            self.publish(source.name, source.read_bytes())
        elif action == 'download':
            path, staged, revision = args
            name = path.split('/')[-1]
            self.assertEqual(revision, self.cloud[name][1])
            Path(staged).write_bytes(self.cloud[name][0])
        else:
            self.fail(f'Unexpected Proton command: {action}')
        return {'failedItems': 0, 'transferredItems': 1}

    def run_pass(self, preview=False, deletions=False, resolve_conflicts=False):
        out = io.StringIO()
        with patch.object(engine, 'proton', self.proton), contextlib.redirect_stdout(out):
            engine.sync(self.root, self.remote, self.state, preview=preview,
                        propagate_deletions=deletions, resolve_conflicts=resolve_conflicts)
        return out.getvalue()

    def test_replaced_local_root_aborts_before_any_transfer_or_state_write(self):
        def proton(action, *args, **kwargs):
            self.assertEqual((action, args), ('info', (self.remote,)))
            self.root.rename(self.root.with_name('original'))
            self.root.mkdir()
            (self.root / 'unrelated.txt').write_bytes(b'do not upload')
            return {'type': 'folder', 'uid': 'pair'}

        with patch.object(engine, 'proton', proton):
            with self.assertRaisesRegex(RuntimeError, 'replaced before scanning'):
                engine.sync(self.root, self.remote, self.state, preview=False)
        self.assertFalse((self.state / 'index.json').exists())

    def test_creates_missing_remote_only_on_apply_and_never_recreates_synced_root(self):
        created = False
        writes = []

        def proton(action, *args, **kwargs):
            nonlocal created
            if action == 'info' and args == (self.remote,) and not created:
                raise engine.CommandFailed('proton-drive', 'filesystem info', 1, 'Node not found: Pair')
            if action == 'list' and args == ('/my-files',):
                return []
            if action == 'create-folder':
                self.assertEqual(args, ('/my-files', 'Pair'))
                writes.append(args)
                created = True
                return {'type': 'folder', 'uid': 'pair'}
            return self.proton(action, *args, **kwargs)

        with patch.object(engine, 'proton', proton), contextlib.redirect_stdout(io.StringIO()) as output:
            engine.sync(self.root, self.remote, self.state, preview=True)
            self.assertIn("create folder in My files: 'Pair'", output.getvalue())
            self.assertEqual(writes, [])
            self.assertFalse((self.state / 'index.json').exists())
            engine.sync(self.root, self.remote, self.state, preview=False)
            self.assertEqual(len(writes), 1)
            created = False
            with self.assertRaisesRegex(RuntimeError, 'is missing or has been replaced'):
                engine.sync(self.root, self.remote, self.state, preview=False)
            self.assertEqual(len(writes), 1)

    def test_drive_cursor_is_saved_only_after_successful_apply(self):
        a, b = ({'scope': 'scope', 'cursor': k} for k in ('a', 'b'))
        index = self.state / 'index.json'
        self.publish('file', b'first version')
        with patch.object(engine, 'proton', self.proton), contextlib.redirect_stdout(io.StringIO()):
            engine.sync(self.root, self.remote, self.state, preview=True, event_checkpoint=a)
            self.assertFalse(index.exists())
            engine.sync(self.root, self.remote, self.state, preview=False, event_checkpoint=a)
            self.assertEqual(json.loads(index.read_text())['driveEvents'], a)
            self.publish('file', b'new version')

        def fail_download(action, *args, **kwargs):
            if action == 'download':
                raise RuntimeError('simulated transfer failure')
            return self.proton(action, *args, **kwargs)

        with (patch.object(engine, 'proton', fail_download), contextlib.redirect_stdout(io.StringIO()),
              contextlib.redirect_stderr(io.StringIO()), self.assertRaisesRegex(RuntimeError, 'Some transfers')):
            engine.sync(self.root, self.remote, self.state, preview=False, event_checkpoint=b)
        self.assertEqual((self.root / 'file').read_bytes(), b'first version')
        self.assertEqual(json.loads(index.read_text())['driveEvents'], a)

        with patch.object(engine, 'proton', self.proton), contextlib.redirect_stdout(io.StringIO()):
            engine.sync(self.root, self.remote, self.state, preview=False, event_checkpoint=b)
        self.assertEqual((self.root / 'file').read_bytes(), b'new version')
        self.assertEqual(json.loads(index.read_text())['driveEvents'], b)

    def test_preview_explains_why_native_docs_are_skipped(self):
        def proton(action, *args, **kwargs):
            if action == 'list':
                return [{'name': {'ok': True, 'value': 'Browser doc'}, 'type': 'file',
                         'mediaType': 'application/vnd.proton.doc'}]
            return self.proton(action, *args, **kwargs)

        with patch.object(engine, 'proton', proton), contextlib.redirect_stdout(io.StringIO()) as output:
            engine.sync(self.root, self.remote, self.state, preview=True)
            self.assertIn("skipped: 'Browser doc' — Native Proton item", output.getvalue())
            self.assertIn('1 unsupported', output.getvalue())
            event = events(output.getvalue())['Browser doc']
            self.assertEqual((event['action'], event['uid'], event['folder']), ('skipped', 'pair', True))
            self.assertFalse((self.root / 'Browser doc').exists())

    def test_deletions_preview_then_recoverably_propagate(self):
        local_delete = self.root / 'local-delete'
        drive_delete = self.root / 'drive-delete'
        local_delete.write_bytes(b'local')
        drive_delete.write_bytes(b'drive')
        self.run_pass()
        local_delete.unlink()
        self.trash.append(self.node('drive-delete'))
        del self.cloud['drive-delete']
        preview = events(self.run_pass(preview=True, deletions=True))
        self.assertEqual(preview['local-delete']['action'], 'will-trash-drive')
        self.assertEqual(preview['drive-delete']['action'], 'will-trash-local')
        self.assertTrue(drive_delete.exists())
        self.assertIn('local-delete', self.cloud)
        applied = events(self.run_pass(deletions=True))
        self.assertEqual(applied['local-delete']['action'], 'trashed-drive')
        self.assertEqual(applied['drive-delete']['action'], 'trashed-local')
        self.assertFalse(drive_delete.exists())
        self.assertFalse(self.cloud)
        self.assertEqual(next((self.state / 'deleted').glob('*/drive-delete')).read_bytes(), b'drive')
        self.assertFalse(json.loads((self.state / 'index.json').read_text())['files'])
        # Undo from either side before another scan: restores must sync as additions.
        self.publish('local-delete', b'local')
        drive_delete.write_bytes(b'drive')
        restored = events(self.run_pass(deletions=True))
        self.assertEqual(restored['local-delete']['action'], 'downloaded')
        self.assertEqual(restored['drive-delete']['action'], 'uploaded')

    def test_trash_evidence_is_checked_again_and_interruption_is_held(self):
        path = self.root / 'file'
        path.write_bytes(b'local')
        self.run_pass()
        self.trash.append(self.node('file'))
        del self.cloud['file']
        lists = 0

        def proton(action, *args, **kwargs):
            nonlocal lists
            if action == 'list' and args == ('/trash',):
                lists += 1
                if lists > 1:
                    return []  # Restored outside the paired path between planning and execution.
            return self.proton(action, *args, **kwargs)

        with patch.object(engine, 'proton', proton), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaisesRegex(RuntimeError, 'Some transfers did not complete'):
                engine.sync(self.root, self.remote, self.state, preview=False, propagate_deletions=True)
        self.assertEqual(path.read_bytes(), b'local')
        self.assertEqual(events(self.run_pass(deletions=True))['file']['action'], 'held-deletion')
        self.assertEqual(path.read_bytes(), b'local')

    def test_conflicts_and_unproven_deletion_preserve_survivors(self):
        for name in ('local-delete', 'drive-delete', 'missing', 'symlink'):
            (self.root / name).write_bytes(b'original')
        self.run_pass()
        (self.root / 'local-delete').unlink()
        self.publish('local-delete', b'cloud edit')
        (self.root / 'drive-delete').write_bytes(b'local edit')
        self.trash.append(self.node('drive-delete'))
        del self.cloud['drive-delete']
        del self.cloud['missing']
        (self.root / 'symlink').unlink()
        (self.root / 'symlink').symlink_to('absent')
        result = events(self.run_pass(deletions=True))
        self.assertEqual({name: row['action'] for name, row in result.items()},
                         {'local-delete': 'delete-conflict', 'drive-delete': 'delete-conflict',
                          'missing': 'held-deletion', 'symlink': 'conflict'})
        self.assertEqual((self.root / 'drive-delete').read_bytes(), b'local edit')
        self.assertEqual(self.cloud['local-delete'][0], b'cloud edit')
        self.assertTrue((self.root / 'missing').exists())
        self.assertIn('symlink', self.cloud)

    def test_mass_deletion_holds_all_candidates(self):
        for number in range(engine.MAX_DELETIONS + 1):
            (self.root / str(number)).write_bytes(b'original')
        self.run_pass()
        for path in self.root.iterdir():
            path.unlink()
        result = self.run_pass(deletions=True)
        self.assertIn('Deletion safety limit:', result)
        self.assertTrue(all(row['action'] == 'held-deletion' for row in events(result).values()))
        self.assertEqual(len(self.cloud), engine.MAX_DELETIONS + 1)

    def test_preview_and_two_way_reconciliation(self):
        outgoing = self.root / 'out.txt'
        incoming = self.root / 'in.txt'
        outgoing.write_bytes(b'local')
        (self.root / '.env').write_text('secret')
        self.publish('in.txt', b'cloud')
        preview = self.run_pass(preview=True)
        self.assertIn("upload: 'out.txt'", preview)
        self.assertIn("download: 'in.txt'", preview)
        planned = events(preview)
        self.assertEqual((planned['out.txt']['action'], planned['out.txt']['uid'], planned['out.txt']['folder']),
                         ('will-upload', 'pair', True))
        self.assertEqual((planned['in.txt']['action'], planned['in.txt']['uid'], planned['in.txt']['folder']),
                         ('will-download', self.node('in.txt')['uid'], False))
        self.assertNotIn('.env', preview)
        self.assertFalse(incoming.exists())
        self.assertEqual(list(self.cloud), ['in.txt'])
        self.assertFalse((self.state / 'index.json').exists())

        transferred = events(self.run_pass())
        self.assertEqual((transferred['out.txt']['action'], transferred['out.txt']['uid']), ('uploaded', self.node('out.txt')['uid']))
        self.assertEqual((transferred['in.txt']['action'], transferred['in.txt']['uid']), ('downloaded', self.node('in.txt')['uid']))
        self.assertEqual(events(self.run_pass(preview=True))['in.txt']['action'], 'current')
        self.assertEqual(incoming.read_bytes(), b'cloud')
        self.assertEqual(self.cloud['out.txt'][0], b'local')

        outgoing.write_bytes(b'LOCAL')  # Same size; the checksum detects the edit.
        self.publish('in.txt', b'CLOUD')
        self.run_pass()
        self.assertEqual(incoming.read_bytes(), b'CLOUD')
        self.assertEqual(self.cloud['out.txt'][0], b'LOCAL')
        self.assertEqual(next((self.state / 'backups').glob('*/in.txt')).read_bytes(), b'cloud')

        self.publish('in.txt', b'remote-edit')
        incoming.write_bytes(b'local-edit')
        outgoing.unlink()
        report = self.run_pass()
        self.assertIn("conflict: 'in.txt'", report)
        self.assertIn("held-deletion: 'out.txt'", report)
        self.assertEqual(incoming.read_bytes(), b'local-edit')
        self.assertEqual(self.cloud['in.txt'][0], b'remote-edit')
        self.assertEqual(self.cloud['out.txt'][0], b'LOCAL')
        self.assertFalse(outgoing.exists())

    def test_remote_rename_moves_local_file_without_redownload(self):
        (self.root / 'old.txt').write_bytes(b'hello')
        self.run_pass()
        uid = self.uids['old.txt']
        data, rev = self.cloud.pop('old.txt')
        self.uids.pop('old.txt')
        self.cloud['renamed.txt'] = (data, rev)
        self.uids['renamed.txt'] = uid
        report = self.run_pass(deletions=True)
        self.assertIn("move-local: 'old.txt' -> 'renamed.txt'", report)
        self.assertFalse((self.root / 'old.txt').exists())
        self.assertEqual((self.root / 'renamed.txt').read_bytes(), b'hello')

    def test_local_rename_moves_drive_file_without_reupload(self):
        (self.root / 'before.txt').write_bytes(b'unique-body')
        self.run_pass()
        original_uid = self.uids['before.txt']
        (self.root / 'before.txt').rename(self.root / 'after.txt')
        report = self.run_pass(deletions=True)
        self.assertIn("move-drive: 'before.txt' -> 'after.txt'", report)
        self.assertNotIn('before.txt', self.cloud)
        self.assertEqual(self.uids['after.txt'], original_uid)
        self.assertEqual(self.cloud['after.txt'][0], b'unique-body')

    def test_conflict_copy_preserves_both_versions_and_settles(self):
        path = self.root / 'doc.txt'
        path.write_bytes(b'base')
        self.run_pass()
        path.write_bytes(b'local-v2')
        self.publish('doc.txt', b'cloud-v2')
        report = self.run_pass(resolve_conflicts=True)
        self.assertIn("conflict-copy: 'doc.txt'", report)
        self.assertEqual(path.read_bytes(), b'cloud-v2')
        copies = list(self.root.glob('doc (conflict *).txt'))
        self.assertEqual(len(copies), 1)
        self.assertEqual(copies[0].read_bytes(), b'local-v2')
        self.assertEqual(self.cloud[copies[0].name][0], b'local-v2')
        # Subsequent pass should be completely settled with zero transfers.
        next_report = self.run_pass(resolve_conflicts=True)
        self.assertIn('0 transferred, 0 held', next_report)

    def test_empty_directories_sync_both_ways(self):
        (self.root / 'local-empty').mkdir()
        self.cloud_dirs.add('remote-empty')
        report = self.run_pass()
        self.assertIn("create local folder: 'remote-empty'", report)
        self.assertIn("create Drive folder: 'local-empty'", report)
        self.assertTrue((self.root / 'remote-empty').is_dir())
        self.assertIn('local-empty', self.cloud_dirs)

        # Delete local-empty locally -> trashed on Drive.
        (self.root / 'local-empty').rmdir()
        # Trash remote-empty on Drive -> removed locally.
        self.cloud_dirs.remove('remote-empty')
        remote_uid = 'd' * 22 + '~' + sha(b'remote-empty')[:22]
        self.trash.append({'name': {'ok': True, 'value': 'remote-empty'}, 'type': 'folder', 'uid': remote_uid})
        report2 = self.run_pass(deletions=True)
        self.assertIn("trash-drive-folder: 'local-empty'", report2)
        self.assertIn("trash-local-folder: 'remote-empty'", report2)
        self.assertNotIn('local-empty', self.cloud_dirs)
        self.assertFalse((self.root / 'remote-empty').exists())

    def test_edit_vs_delete_conflict_restores_edited_copy(self):
        local_kept = self.root / 'local-edited.txt'
        remote_kept = self.root / 'remote-edited.txt'
        local_kept.write_bytes(b'v1')
        remote_kept.write_bytes(b'v1')
        self.run_pass()

        # Local edited while Drive deleted -> local edit wins (uploaded).
        local_kept.write_bytes(b'local-v2')
        del self.cloud['local-edited.txt']
        # Drive edited while local deleted -> Drive edit wins (downloaded).
        remote_kept.unlink()
        self.publish('remote-edited.txt', b'cloud-v2', uid=self.uids['remote-edited.txt'])

        report = self.run_pass(deletions=True, resolve_conflicts=True)
        self.assertIn("upload: 'local-edited.txt'", report)
        self.assertIn("download: 'remote-edited.txt'", report)
        self.assertEqual(self.cloud['local-edited.txt'][0], b'local-v2')
        self.assertEqual(remote_kept.read_bytes(), b'cloud-v2')

    def test_local_file_vs_folder_and_symlink_obstructions_are_held_without_errors(self):
        # 1) Local empty folder vs Drive file -> conflict held (no download, no create-folder error).
        (self.root / 'docs').mkdir()
        self.publish('docs', b'remote-file')
        # 2) Local broken symlink vs Drive file -> conflict held.
        (self.root / 'broken-link').symlink_to('missing-target')
        self.publish('broken-link', b'remote-bytes')
        # 3) Local regular file vs Drive folder containing a file and a subfolder -> both held, 0 errors.
        (self.root / 'collide').write_bytes(b'local-file')
        # 4) Local symlink-to-dir vs Drive folder containing a file -> held, 0 errors.
        outside = Path(self.temp.name) / 'outside'
        outside.mkdir()
        (self.root / 'linked').symlink_to(outside, target_is_directory=True)

        nested_files = {
            'collide/child.txt': (b'nested-remote', '100'),
            'linked/child.txt': (b'linked-remote', '101'),
        }

        def proton(action, *args, **kwargs):
            if action == 'list' and args[0] == self.remote:
                rows = self.proton(action, *args, **kwargs)
                for folder in ('collide', 'linked'):
                    rows.append({'name': {'ok': True, 'value': folder}, 'type': 'folder',
                                 'uid': 'd' * 22 + '~' + sha(folder.encode())[:22]})
                return rows
            if action == 'list' and args[0] == f'{self.remote}/collide':
                return [
                    {'name': {'ok': True, 'value': 'child.txt'}, 'type': 'file',
                     'uid': 'v' * 22 + '~' + sha(b'collide/child.txt')[:22],
                     'activeRevision': {'uid': '100', 'claimedDigests': {'sha1': sha(b'nested-remote')}}},
                    {'name': {'ok': True, 'value': 'sub'}, 'type': 'folder',
                     'uid': 'd' * 22 + '~' + sha(b'collide/sub')[:22]},
                ]
            if action == 'list' and args[0] == f'{self.remote}/collide/sub':
                return []
            if action == 'list' and args[0] == f'{self.remote}/linked':
                return [
                    {'name': {'ok': True, 'value': 'child.txt'}, 'type': 'file',
                     'uid': 'v' * 22 + '~' + sha(b'linked/child.txt')[:22],
                     'activeRevision': {'uid': '101', 'claimedDigests': {'sha1': sha(b'linked-remote')}}},
                ]
            if action in ('download', 'create-folder'):
                self.fail(f'Unexpected {action} for obstructed path: {args}')
            return self.proton(action, *args, **kwargs)

        with patch.object(engine, 'proton', proton), contextlib.redirect_stdout(io.StringIO()) as preview_out:
            engine.sync(self.root, self.remote, self.state, preview=True,
                        propagate_deletions=True, resolve_conflicts=True)
        preview_events = events(preview_out.getvalue())
        for path in ('docs', 'broken-link', 'collide', 'collide/child.txt', 'linked/child.txt'):
            self.assertEqual(preview_events[path]['action'], 'conflict', path)

        with patch.object(engine, 'proton', proton), contextlib.redirect_stdout(io.StringIO()) as apply_out:
            held = engine.sync(self.root, self.remote, self.state, preview=False,
                               propagate_deletions=True, resolve_conflicts=True)
        self.assertEqual(held, 5)
        self.assertIn('0 errors.', apply_out.getvalue())
        self.assertTrue((self.root / 'docs').is_dir())
        self.assertTrue((self.root / 'broken-link').is_symlink())
        self.assertEqual((self.root / 'collide').read_bytes(), b'local-file')
        self.assertFalse((outside / 'child.txt').exists())

    def test_remote_move_into_broken_symlink_is_held_without_errors(self):
        (self.root / 'orig.txt').write_bytes(b'body')
        self.run_pass()
        (self.root / 'target.txt').symlink_to('missing')
        uid = self.uids.pop('orig.txt')
        data, rev = self.cloud.pop('orig.txt')
        self.cloud['target.txt'] = (data, rev)
        self.uids['target.txt'] = uid
        report = self.run_pass(deletions=True, resolve_conflicts=True)
        self.assertIn('0 errors.', report)
        ev = events(report)
        self.assertEqual(ev['target.txt']['action'], 'conflict')
        self.assertEqual(ev['orig.txt']['action'], 'held-deletion')
        self.assertEqual((self.root / 'orig.txt').read_bytes(), b'body')
        self.assertTrue((self.root / 'target.txt').is_symlink())

    def test_deleting_local_folder_with_remote_doc_or_ignored_file_does_not_fail(self):
        self.cloud_dirs.update(('doc-folder', 'ignored-folder'))
        extra_children = {
            'doc-folder': [{'name': {'ok': True, 'value': 'Budget'}, 'type': 'file',
                            'mediaType': 'application/vnd.proton.doc'}],
            'ignored-folder': [{'name': {'ok': True, 'value': '.env'}, 'type': 'file',
                                'uid': 'v' * 22 + '~' + sha(b'.env')[:22],
                                'activeRevision': {'uid': '1', 'claimedDigests': {'sha1': sha(b'secret')}}}],
        }

        def proton(action, *args, **kwargs):
            if action == 'list' and args[0].startswith(self.remote + '/'):
                rel_dir = args[0].removeprefix(self.remote + '/')
                if rel_dir in extra_children:
                    return extra_children[rel_dir]
            if action == 'trash-folder':
                self.fail(f'Must not try to trash non-empty Drive folder: {args}')
            return self.proton(action, *args, **kwargs)

        with patch.object(engine, 'proton', proton), contextlib.redirect_stdout(io.StringIO()):
            engine.sync(self.root, self.remote, self.state, preview=False, propagate_deletions=True)
        self.assertTrue((self.root / 'doc-folder').is_dir())
        self.assertTrue((self.root / 'ignored-folder').is_dir())

        (self.root / 'doc-folder').rmdir()
        (self.root / 'ignored-folder').rmdir()
        with patch.object(engine, 'proton', proton), contextlib.redirect_stdout(io.StringIO()) as out:
            engine.sync(self.root, self.remote, self.state, preview=False, propagate_deletions=True)
        self.assertIn('0 errors.', out.getvalue())
        self.assertIn('doc-folder', self.cloud_dirs)
        self.assertIn('ignored-folder', self.cloud_dirs)
        self.assertFalse((self.root / 'doc-folder').exists())
        self.assertFalse((self.root / 'ignored-folder').exists())

    def test_partial_remote_move_and_edit_download_failure_does_not_create_conflict_copy(self):
        (self.root / 'old.txt').write_bytes(b'v1')
        self.run_pass(resolve_conflicts=True)
        uid = self.uids.pop('old.txt')
        self.cloud.pop('old.txt')
        self.publish('new.txt', b'v2-remote', uid=uid)

        def fail_download(action, *args, **kwargs):
            if action == 'download':
                raise RuntimeError('transient network error')
            return self.proton(action, *args, **kwargs)

        with (patch.object(engine, 'proton', fail_download), contextlib.redirect_stdout(io.StringIO()),
              contextlib.redirect_stderr(io.StringIO()), self.assertRaisesRegex(RuntimeError, 'Some transfers')):
            engine.sync(self.root, self.remote, self.state, preview=False, resolve_conflicts=True)
        # Local file moved and baseline persisted at new path before download failed.
        self.assertFalse((self.root / 'old.txt').exists())
        self.assertEqual((self.root / 'new.txt').read_bytes(), b'v1')

        # Retry cleanly downloads v2 without creating a spurious conflict copy.
        report = self.run_pass(resolve_conflicts=True)
        self.assertIn("download: 'new.txt'", report)
        self.assertNotIn('conflict-copy', report)
        self.assertEqual((self.root / 'new.txt').read_bytes(), b'v2-remote')
        self.assertEqual(list(self.root.glob('*conflict*')), [])

    def test_trashed_nonempty_folder_propagates_child_file_and_folder_deletions(self):
        tree_files = {
            'project/notes.txt': (b'note body', '1', 'f' * 22 + '~' + sha(b'project/notes.txt')[:22]),
            'project/sub/doc.txt': (b'doc body', '1', 'f' * 22 + '~' + sha(b'project/sub/doc.txt')[:22]),
        }
        tree_dirs = {
            'project': 'd' * 22 + '~' + sha(b'project')[:22],
            'project/sub': 'd' * 22 + '~' + sha(b'project/sub')[:22],
        }
        trashed_top = []
        trashed_hierarchy = {}

        def tree_proton(action, *args, **kwargs):
            if action == 'info':
                if args[0] == self.remote:
                    return {'type': 'folder', 'uid': 'pair'}
                rel = args[0].removeprefix(self.remote + '/')
                if rel in tree_files:
                    data, rev, uid = tree_files[rel]
                    return {'name': {'ok': True, 'value': rel.rsplit('/', 1)[-1]}, 'type': 'file', 'uid': uid,
                            'activeRevision': {'uid': rev, 'claimedDigests': {'sha1': sha(data)}}}
                raise engine.CommandFailed('proton-drive', 'filesystem info', 1, f'Node not found: {rel.rsplit("/", 1)[-1]}')
            if action == 'list':
                if args == ('/trash',):
                    return list(trashed_top)
                rel_dir = '' if args[0] == self.remote else args[0].removeprefix(self.remote + '/')
                prefix = f'{rel_dir}/' if rel_dir else ''
                rows = []
                for frel, (data, rev, uid) in tree_files.items():
                    if frel.startswith(prefix) and '/' not in frel[len(prefix):]:
                        rows.append({'name': {'ok': True, 'value': frel[len(prefix):]}, 'type': 'file', 'uid': uid,
                                     'activeRevision': {'uid': rev, 'claimedDigests': {'sha1': sha(data)}}})
                for drel, duid in sorted(tree_dirs.items()):
                    if drel.startswith(prefix) and '/' not in drel[len(prefix):]:
                        rows.append({'name': {'ok': True, 'value': drel[len(prefix):]}, 'type': 'folder', 'uid': duid})
                return rows
            if action == 'download':
                path, staged, rev = args
                rel = path.removeprefix(self.remote + '/')
                data, expected_rev, _ = tree_files[rel]
                self.assertEqual(rev, expected_rev)
                Path(staged).write_bytes(data)
                return {'failedItems': 0, 'transferredItems': 1}
            if action == 'is-trashed':
                uid, kind = args
                return {'trashed': trashed_hierarchy.get((uid, kind), False)}
            self.fail(f'Unexpected command: {action} {args}')

        # Initial sync downloads the nested folder and files.
        with patch.object(engine, 'proton', tree_proton), contextlib.redirect_stdout(io.StringIO()):
            engine.sync(self.root, self.remote, self.state, preview=False, propagate_deletions=True)
        self.assertEqual((self.root / 'project' / 'notes.txt').read_bytes(), b'note body')
        self.assertEqual((self.root / 'project' / 'sub' / 'doc.txt').read_bytes(), b'doc body')

        # Simulate trashing the top-level 'project' folder on Drive web:
        # /trash only contains 'project', while descendants confirm trashed via is-trashed.
        trashed_top.append({'name': {'ok': True, 'value': 'project'}, 'type': 'folder', 'uid': tree_dirs['project']})
        for frel, (_, _, uid) in tree_files.items():
            trashed_hierarchy[(uid, 'file')] = True
        for drel, duid in tree_dirs.items():
            trashed_hierarchy[(duid, 'folder')] = True
        tree_files.clear()
        tree_dirs.clear()

        with patch.object(engine, 'proton', tree_proton), contextlib.redirect_stdout(io.StringIO()) as out:
            held = engine.sync(self.root, self.remote, self.state, preview=False, propagate_deletions=True)
        self.assertEqual(held, 0)
        self.assertIn('0 errors.', out.getvalue())
        self.assertNotIn('held-deletion', out.getvalue())
        self.assertFalse((self.root / 'project').exists())
        recovered = sorted(p.relative_to(self.state / 'deleted').as_posix().split('/', 1)[1]
                           for p in (self.state / 'deleted').rglob('*.txt'))
        self.assertEqual(recovered, ['project/notes.txt', 'project/sub/doc.txt'])

    def test_file_moved_out_before_folder_trashed_is_held_not_deleted(self):
        tree_files = {
            'project/notes.txt': (b'note body', '1', 'f' * 22 + '~' + sha(b'project/notes.txt')[:22]),
            'project/moved.txt': (b'keep me', '1', 'f' * 22 + '~' + sha(b'project/moved.txt')[:22]),
        }
        project_uid = 'd' * 22 + '~' + sha(b'project')[:22]
        tree_dirs = {'project': project_uid}
        trashed_top = []
        trashed_uids = set()

        def tree_proton(action, *args, **kwargs):
            if action == 'info':
                if args[0] == self.remote:
                    return {'type': 'folder', 'uid': 'pair'}
                rel = args[0].removeprefix(self.remote + '/')
                if rel in tree_files:
                    data, rev, uid = tree_files[rel]
                    return {'name': {'ok': True, 'value': rel.rsplit('/', 1)[-1]}, 'type': 'file', 'uid': uid,
                            'activeRevision': {'uid': rev, 'claimedDigests': {'sha1': sha(data)}}}
                raise engine.CommandFailed('proton-drive', 'filesystem info', 1, f'Node not found: {rel.rsplit("/", 1)[-1]}')
            if action == 'list':
                if args == ('/trash',):
                    return list(trashed_top)
                rel_dir = '' if args[0] == self.remote else args[0].removeprefix(self.remote + '/')
                prefix = f'{rel_dir}/' if rel_dir else ''
                rows = []
                for frel, (data, rev, uid) in tree_files.items():
                    if frel.startswith(prefix) and '/' not in frel[len(prefix):]:
                        rows.append({'name': {'ok': True, 'value': frel[len(prefix):]}, 'type': 'file', 'uid': uid,
                                     'activeRevision': {'uid': rev, 'claimedDigests': {'sha1': sha(data)}}})
                for drel, duid in sorted(tree_dirs.items()):
                    if drel.startswith(prefix) and '/' not in drel[len(prefix):]:
                        rows.append({'name': {'ok': True, 'value': drel[len(prefix):]}, 'type': 'folder', 'uid': duid})
                return rows
            if action == 'download':
                path, staged, rev = args
                rel = path.removeprefix(self.remote + '/')
                Path(staged).write_bytes(tree_files[rel][0])
                return {'failedItems': 0, 'transferredItems': 1}
            if action == 'is-trashed':
                uid, kind = args
                return {'trashed': (uid, kind) in trashed_uids}
            self.fail(f'Unexpected command: {action} {args}')

        with patch.object(engine, 'proton', tree_proton), contextlib.redirect_stdout(io.StringIO()):
            engine.sync(self.root, self.remote, self.state, preview=False, propagate_deletions=True)

        notes_uid = tree_files['project/notes.txt'][2]
        trashed_top.append({'name': {'ok': True, 'value': 'project'}, 'type': 'folder', 'uid': project_uid})
        trashed_uids.add((notes_uid, 'file'))
        trashed_uids.add((project_uid, 'folder'))
        # moved.txt was moved outside the sync folder before project was trashed, so it is NOT in trashed_uids.
        tree_files.clear()
        tree_dirs.clear()

        with patch.object(engine, 'proton', tree_proton), contextlib.redirect_stdout(io.StringIO()) as out:
            held = engine.sync(self.root, self.remote, self.state, preview=False, propagate_deletions=True)
        self.assertEqual(held, 1)
        self.assertFalse((self.root / 'project' / 'notes.txt').exists())
        self.assertEqual((self.root / 'project' / 'moved.txt').read_bytes(), b'keep me')
        self.assertEqual(events(out.getvalue())['project/moved.txt']['action'], 'held-deletion')

    def test_is_confirmed_trashed_uses_direct_sdk_check_when_session_active(self):
        uid = 'f' * 22 + '~' + sha(b'file')[:22]
        calls = []

        class FakeProc:
            def poll(self):
                return None

        class FakeSession:
            proc = FakeProc()

        def fake_proton(action, *args, **kwargs):
            calls.append((action, args))
            self.assertEqual(action, 'is-trashed')
            return {'trashed': True}

        with patch.object(engine, '_ACTIVE_SESSION', FakeSession()), patch.object(engine, 'proton', fake_proton):
            self.assertTrue(engine.is_confirmed_trashed(uid, 'file', 'sub/file.txt', {}, {}))
        self.assertEqual(calls, [('is-trashed', (uid, 'file'))])

    def test_local_move_skips_empty_files_and_respects_propagate_deletions_false(self):
        (self.root / 'data.txt').write_bytes(b'unique content')
        (self.root / 'empty.txt').write_bytes(b'')
        self.run_pass(deletions=True)

        # With propagate_deletions=False, local rename must not invoke Drive move.
        (self.root / 'data.txt').rename(self.root / 'renamed.txt')
        actions = []

        def record_proton(action, *args, **kwargs):
            actions.append(action)
            if action == 'move':
                self.fail('Must not move Drive file when propagate_deletions=False or file is empty')
            return self.proton(action, *args, **kwargs)

        with patch.object(engine, 'proton', record_proton), contextlib.redirect_stdout(io.StringIO()) as out:
            held = engine.sync(self.root, self.remote, self.state, preview=False, propagate_deletions=False)
        self.assertEqual(held, 1)
        self.assertIn('renamed.txt', self.cloud)
        self.assertIn('data.txt', self.cloud)
        self.assertEqual(events(out.getvalue())['data.txt']['action'], 'held-deletion')

        # Even with propagate_deletions=True, renaming a 0-byte file must not match via EMPTY_SHA1.
        (self.root / 'empty.txt').rename(self.root / 'empty2.txt')
        with patch.object(engine, 'proton', record_proton), contextlib.redirect_stdout(io.StringIO()) as out:
            engine.sync(self.root, self.remote, self.state, preview=False, propagate_deletions=True)
        self.assertNotIn('move', actions)
        self.assertIn('empty2.txt', self.cloud)
        self.assertNotIn('empty.txt', self.cloud)

    def test_unsupported_local_and_remote_filenames_are_reported_as_skipped(self):
        (self.root / 'invoice [2026].pdf').write_bytes(b'local pdf')
        (self.root / 'bad\\file.txt').write_bytes(b'local backslash')
        (self.root / 'bad\tdir').mkdir()
        (self.root / 'bad\tdir' / 'nested.txt').write_bytes(b'nested')
        (self.root / 'ok.txt').write_bytes(b'synced')

        def proton_with_invalid_remote(action, *args, **kwargs):
            if action == 'list' and args == (self.remote,):
                rows = self.proton(action, *args, **kwargs)
                rows.append({
                    'name': {'ok': True, 'value': 'bad\\remote.txt'},
                    'type': 'file',
                    'uid': 'f' * 22 + '~' + sha(b'bad\\remote.txt')[:22],
                    'activeRevision': {'uid': '1', 'claimedDigests': {'sha1': sha(b'remote')}},
                })
                return rows
            return self.proton(action, *args, **kwargs)

        with patch.object(engine, 'proton', proton_with_invalid_remote), contextlib.redirect_stdout(io.StringIO()) as out:
            engine.sync(self.root, self.remote, self.state, preview=True)
        preview_report = out.getvalue()
        ev = events(preview_report)
        self.assertEqual(ev['invoice [2026].pdf']['action'], 'will-upload')
        self.assertEqual(ev['bad\\file.txt']['action'], 'skipped')
        self.assertEqual(ev['bad\tdir']['action'], 'skipped')
        self.assertEqual(ev['bad\\remote.txt']['action'], 'skipped')
        self.assertIn('3 unsupported.', preview_report)
        self.assertEqual(ev['ok.txt']['action'], 'will-upload')
