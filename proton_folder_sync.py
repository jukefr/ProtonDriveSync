#!/usr/bin/env python3
"""Two-way file sync using the Proton Drive SDK and a Python local scanner."""

import argparse
import collections
import contextlib
import ctypes
from dataclasses import dataclass
from datetime import datetime, timezone
import errno
import fcntl
from fnmatch import fnmatchcase
import gc
import hashlib
import json
import os
from pathlib import Path
import re
import select
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time


DIRS = frozenset('.git .ssh .gnupg node_modules .venv .next .nuxt .svelte-kit .turbo __pycache__ .cache'.split())
PATTERNS = '.env .env.* .envrc .npmrc .netrc .pypirc *.pem *.key *.p12 *.pfx *.kdbx id_rsa id_ed25519 .proton-sync-*'.split()
INTERNAL_PATTERNS = ('.proton-sync-*',)
DEFAULT_IGNORE_PATTERNS = (
    '.git', '.ssh', '.gnupg', 'node_modules', '.venv', '.next', '.nuxt',
    '.svelte-kit', '.turbo', '__pycache__', '.cache',
    '.env', '.env.*', '.envrc', '.npmrc', '.netrc', '.pypirc',
    '*.pem', '*.key', '*.p12', '*.pfx', '*.kdbx', 'id_rsa', 'id_ed25519',
    '*.crdownload', '*.download', '*.partial', '*.part', '*.temp', '*.tmp', '*.~tmp',
    '~$*', '.~*',
)
HEX_SHA1 = re.compile(r'[a-fA-F0-9]{40}')
EMPTY_SHA1 = hashlib.sha1(b'').hexdigest()
ROOT = '/my-files'
MAX_DELETIONS = 25
UID_PART = r'(?:[a-zA-Z0-9=_-]{88,108}|[a-zA-Z0-9_-]{22})'
NODE_UID = re.compile(fr'{UID_PART}~{UID_PART}')
EVENT_ID = re.compile(r'[a-zA-Z0-9=_-]{1,256}')
EVENT_INTERVAL = 30
PASS_ERRORS = (OSError, ValueError, RuntimeError, subprocess.SubprocessError)
UNSUPPORTED_NAME_REASON = (
    'Unsupported filename (cannot contain slashes, backslashes, control characters, non-UTF-8 bytes, or exceed 255 characters)'
)


@dataclass(frozen=True, slots=True)
class CloudFile:
    uid: str
    revision: str
    sha1: str | None


_MALLOC_TRIM = None


def _release_unused_memory() -> None:
    global _MALLOC_TRIM
    gc.collect()
    if sys.platform != 'linux':
        return
    if _MALLOC_TRIM is None:
        try:
            fn = ctypes.CDLL('libc.so.6').malloc_trim
            fn.argtypes = [ctypes.c_size_t]
            fn.restype = ctypes.c_int
            _MALLOC_TRIM = fn
        except (OSError, AttributeError):
            _MALLOC_TRIM = False
    if _MALLOC_TRIM:
        _MALLOC_TRIM(0)


def _load_json(path: Path) -> dict:
    with path.open('r', encoding='utf-8') as fh:
        return json.load(fh)


def valid_component(name: str) -> bool:
    return (
        bool(name) and name not in ('.', '..')
        and len(name.encode('utf-16-le', errors='surrogatepass')) // 2 <= 255
        and not NODE_UID.fullmatch(name)
        and not any(c in '/\\' or ord(c) < 32 or ord(c) == 127 or 0xD800 <= ord(c) <= 0xDFFF for c in name)
    )


def validate_ignore_patterns(value: object) -> tuple[str, ...]:
    """Accept additive, case-sensitive shell globs for individual path components."""
    if not isinstance(value, list) or len(value) > 100:
        raise ValueError('ignorePatterns must be an array of at most 100 basename patterns')
    for pattern in value:
        if (not isinstance(pattern, str) or not pattern or len(pattern.encode('utf-16-le', errors='surrogatepass')) // 2 > 255 or pattern in ('.', '..')
                or any(c in '/\\' or ord(c) < 32 or ord(c) == 127
                       or 0xD800 <= ord(c) <= 0xDFFF for c in pattern)):
            raise ValueError('Invalid ignorePatterns basename pattern')
        # Reject malformed character classes rather than silently treating them as literals.
        i = 0
        while i < len(pattern):
            if pattern[i] == ']':
                raise ValueError('Invalid ignorePatterns character class')
            if pattern[i] == '[':
                start = i + 1
                if start < len(pattern) and pattern[start] == '!':
                    start += 1
                end = pattern.find(']', start + (start < len(pattern) and pattern[start] == ']'))
                if end < 0 or end == start:
                    raise ValueError('Invalid ignorePatterns character class')
                chars = pattern[start:end]
                if any(chars[j] == '-' and chars[j-1] > chars[j+1]
                       for j in range(1, len(chars)-1)):
                    raise ValueError('Invalid ignorePatterns character range')
                i = end
            i += 1
    return tuple(value)


def ignored(name: str, patterns: tuple[str, ...] = (), *, replace_defaults: bool = False) -> bool:
    if replace_defaults:
        return any(fnmatchcase(name, pattern) for pattern in (*INTERNAL_PATTERNS, *patterns))
    return name in DIRS or any(fnmatchcase(name, pattern) for pattern in (*PATTERNS, *patterns))


def ignored_path(rel: str, patterns: tuple[str, ...] = (), *, replace_defaults: bool = False) -> bool:
    return any(ignored(part, patterns, replace_defaults=replace_defaults) for part in rel.split('/'))


def decide(local: str | None, cloud: CloudFile | None, previous: tuple[str, str, str] | None,
           *, propagate_deletions: bool = False) -> str:
    if local is not None and cloud is not None and local == cloud.sha1:
        return 'equal'
    if local is None and cloud is None:
        return 'gone'
    if previous is None:
        if local is None:
            return 'download'
        return 'upload' if cloud is None else 'conflict'
    if local is None:
        if (cloud.uid, cloud.revision) != tuple(previous[1:]) or (cloud.sha1 and cloud.sha1 != previous[0]):
            return 'delete-conflict'
        return 'trash-drive' if propagate_deletions else 'held-deletion'
    if cloud is None:
        if local != previous[0]:
            return 'delete-conflict'
        return 'trash-local' if propagate_deletions else 'held-deletion'
    local_changed = local != previous[0]
    cloud_changed = (cloud.uid, cloud.revision) != tuple(previous[1:])
    if local_changed and cloud_changed:
        return 'conflict'
    if local_changed:
        return 'upload'
    return 'download' if cloud_changed else 'same'


class CommandFailed(RuntimeError):
    def __init__(self, program: str, action: str, code: int, detail: str):
        self.detail = detail
        super().__init__(f'{program} {action} failed: {detail[:400]!r}' if detail
                         else f'{program} {action} failed ({code})')


def run_json(program: str, *args: str, timeout: int = 120) -> dict | list:
    result = subprocess.run([program, *args], stdin=subprocess.DEVNULL, capture_output=True,
                            text=True, timeout=timeout)
    if result.returncode:
        detail = (result.stderr or result.stdout).strip().splitlines()
        raise CommandFailed(Path(program).name, args[0], result.returncode, detail[-1] if detail else '')
    try:
        return json.loads(result.stdout)
    except ValueError as exc:
        raise RuntimeError(f'{program} {args[0]} did not return valid JSON') from exc


def _sdk_helper() -> Path:
    override = os.environ.get('PROTONDRIVESYNC_SDK')
    root = Path(__file__).resolve().parent
    helper = Path(override) if override else root / 'protondrivesync-sdk'
    if not override and not helper.is_file():
        helper = root / 'build' / 'protondrivesync-sdk'
    if not helper.is_file():
        raise RuntimeError('ProtonDriveSync SDK helper is missing; rebuild or reinstall the app')
    return helper.resolve()


class SessionBusy(RuntimeError):
    pass


@contextlib.contextmanager
def _session_lock(timeout: float = 10.0):
    # The SDK refreshes tokens in-process. Serialize calls so a separate process
    # cannot refresh the same session while a previous call is updating it.
    state = Path(os.environ.get('XDG_STATE_HOME') or Path.home() / '.local/state') / 'protondrivesync-sdk'
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (state / 'session.lock').open('a') as lock:
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise SessionBusy('Another Proton Drive operation is running; try again shortly') from None
                time.sleep(min(0.1, remaining))
        yield


class _ProtonSession:
    def __init__(self, helper: Path):
        self.helper = helper
        self.proc = subprocess.Popen(
            [str(helper), 'serve'],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )
        self._stdout_buf = bytearray()
        self._stderr_lines: collections.deque[str] = collections.deque(maxlen=32)
        self._stderr_thread: threading.Thread | None = None
        if self.proc.stderr is not None:
            self._stderr_thread = threading.Thread(
                target=self._drain_stderr,
                args=(self.proc.stderr, self._stderr_lines),
                daemon=True,
            )
            self._stderr_thread.start()

    @staticmethod
    def _drain_stderr(pipe, lines: collections.deque[str]) -> None:
        buf = bytearray()
        try:
            while True:
                chunk = pipe.read(4096)
                if not chunk:
                    break
                buf.extend(chunk)
                while True:
                    nl = buf.find(b'\n')
                    if nl < 0:
                        break
                    line = bytes(buf[:nl]).decode('utf-8', 'replace').strip()
                    del buf[:nl + 1]
                    if line:
                        lines.append(line)
                if len(buf) > 16384:
                    del buf[:-4096]
            if buf:
                line = bytes(buf).decode('utf-8', 'replace').strip()
                if line:
                    lines.append(line)
        except OSError:
            pass

    def _read_line(self, label: str, timeout: int) -> bytes:
        assert self.proc.stdout is not None
        fd = self.proc.stdout.fileno()
        deadline = time.monotonic() + timeout
        while True:
            nl = self._stdout_buf.find(b'\n')
            if nl >= 0:
                line = bytes(self._stdout_buf[:nl + 1])
                del self._stdout_buf[:nl + 1]
                return line
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self.close()
                raise subprocess.TimeoutExpired([str(self.helper), label], timeout)
            ready, _, _ = select.select([fd], [], [], remaining)
            if not ready:
                self.close()
                raise subprocess.TimeoutExpired([str(self.helper), label], timeout)
            chunk = os.read(fd, 65536)
            if not chunk:
                if self._stdout_buf:
                    line = bytes(self._stdout_buf)
                    self._stdout_buf.clear()
                    return line
                return b''
            self._stdout_buf.extend(chunk)

    def _request(self, payload_obj: dict, label: str, timeout: int) -> dict | list:
        if self.proc.poll() is not None or self.proc.stdin is None or self.proc.stdout is None:
            raise RuntimeError('Proton SDK session closed unexpectedly')
        payload = (json.dumps(payload_obj) + '\n').encode('utf-8')
        try:
            self.proc.stdin.write(payload)
            self.proc.stdin.flush()
        except OSError as exc:
            raise RuntimeError('Could not send request to Proton SDK session') from exc
        raw_line = self._read_line(label, timeout)
        if not raw_line:
            if self._stderr_thread is not None:
                self._stderr_thread.join(timeout=0.5)
            detail = self._stderr_lines[-1] if self._stderr_lines else ''
            code = self.proc.wait(timeout=2) if self.proc.poll() is None else self.proc.returncode
            raise CommandFailed(self.helper.name, label, code or 1, detail)
        try:
            resp = json.loads(raw_line.decode('utf-8'))
        except ValueError as exc:
            raise RuntimeError(f'{self.helper.name} {label} did not return valid JSON') from exc
        if not isinstance(resp, dict) or resp.get('ok') is not True:
            detail = resp.get('error', '') if isinstance(resp, dict) else ''
            raise CommandFailed(self.helper.name, label, 1, str(detail))
        return resp['result']

    def call(self, command: str, *args: str, timeout: int = 120) -> dict | list:
        return self._request({'command': command, 'args': list(args)}, command, timeout)

    def batch(self, items: list[dict], *, concurrency: int = 6, timeout: int = 3600) -> list[dict]:
        result = self._request({'command': 'batch', 'items': items, 'concurrency': concurrency}, 'batch', timeout)
        if not isinstance(result, list) or len(result) != len(items):
            raise RuntimeError('Proton SDK batch returned an unexpected response')
        return result

    def close(self) -> None:
        if self.proc.stdin is not None:
            with contextlib.suppress(OSError):
                self.proc.stdin.close()
        if self.proc.poll() is None:
            try:
                self.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait()
        if self._stderr_thread is not None:
            self._stderr_thread.join(timeout=1.0)
        for pipe in (self.proc.stdout, self.proc.stderr):
            if pipe is not None:
                with contextlib.suppress(OSError):
                    pipe.close()


_ACTIVE_SESSION: _ProtonSession | None = None


@contextlib.contextmanager
def proton_session(lock_timeout: float = 10.0):
    """Reuse one warm SDK helper process across all calls in a sync pass."""
    global _ACTIVE_SESSION
    if (_ACTIVE_SESSION is not None and _ACTIVE_SESSION.proc.poll() is None) or proton is not _default_proton:
        yield
        return
    if _ACTIVE_SESSION is not None:
        _ACTIVE_SESSION.close()
        _ACTIVE_SESSION = None
    helper = _sdk_helper()
    with _session_lock(lock_timeout):
        session = _ProtonSession(helper)
        _ACTIVE_SESSION = session
        try:
            yield
        finally:
            _ACTIVE_SESSION = None
            session.close()


def proton(command: str, *args: str, timeout: int = 120, lock_timeout: float = 10.0) -> dict | list:
    if _ACTIVE_SESSION is not None and _ACTIVE_SESSION.proc.poll() is None and command not in ('login', 'version'):
        return _ACTIVE_SESSION.call(command, *args, timeout=timeout)
    helper = _sdk_helper()
    with _session_lock(min(lock_timeout, float(timeout))):
        return run_json(str(helper), command, *args, timeout=timeout)


_default_proton = proton


def remote_name(node: dict) -> str:
    result = node.get('name')
    if not isinstance(result, dict) or result.get('ok') is not True or not isinstance(result.get('value'), str):
        raise RuntimeError('Drive returned a node with an unreadable name; no sync performed')
    return result['value']


def cloud_file(node: dict) -> CloudFile:
    rev = node.get('activeRevision') or {}
    digest = (rev.get('claimedDigests') or {}).get('sha1')
    uid, revision = node.get('uid'), rev.get('uid')
    if not isinstance(uid, str) or not uid or not isinstance(revision, str) or not revision:
        raise RuntimeError('Drive returned a file without its node and revision IDs')
    return CloudFile(uid, revision, digest.lower() if isinstance(digest, str) and HEX_SHA1.fullmatch(digest) else None)


def scan_cloud_tree(root: str, patterns: tuple[str, ...] = (), *,
                    replace_defaults: bool = False, root_uid: str = '',
                    nonempty_dirs: set[str] | None = None) -> tuple[dict[str, CloudFile], dict[str, str], dict[str, str]]:
    files, dirs, blocked = {}, {'': root_uid}, {}
    queue = [('', root_uid)]
    seen_uids = set()
    while queue:
        chunk_start = max(0, len(queue) - 8)
        if _ACTIVE_SESSION is not None and len(queue) > 1 and all(uid and NODE_UID.fullmatch(uid) for _, uid in queue[chunk_start:]):
            batch_chunk = queue[chunk_start:]
            del queue[chunk_start:]
            responses = _ACTIVE_SESSION.batch(
                [{'command': 'list-children', 'args': [uid]} for _, uid in batch_chunk],
                concurrency=8,
            )
            results = []
            for (parent, _uid), resp in zip(batch_chunk, responses):
                if not isinstance(resp, dict) or resp.get('ok') is not True:
                    detail = resp.get('error', '') if isinstance(resp, dict) else ''
                    raise CommandFailed('protondrivesync-sdk', 'list-children', 1, str(detail))
                results.append((parent, resp['result']))
        else:
            parent, folder_uid = queue.pop()
            if _ACTIVE_SESSION is not None and folder_uid and NODE_UID.fullmatch(folder_uid):
                rows = proton('list-children', folder_uid)
            else:
                rows = proton('list', f'{root}/{parent}' if parent else root)
            results = [(parent, rows)]

        for parent, rows in results:
            if not isinstance(rows, list):
                raise RuntimeError('Drive directory listing was not an array')
            names = set()
            for node in rows:
                name = remote_name(node)
                if name in names:
                    raise RuntimeError(f'Duplicate Drive name in {parent!r}: {name!r}')
                names.add(name)
                if ignored(name, patterns, replace_defaults=replace_defaults):
                    if nonempty_dirs is not None:
                        nonempty_dirs.add(parent)
                    continue
                rel = f'{parent}/{name}' if parent else name
                if not valid_component(name):
                    blocked[rel] = UNSUPPORTED_NAME_REASON
                    if nonempty_dirs is not None:
                        nonempty_dirs.add(parent)
                    continue
                kind = node.get('type')
                if kind == 'folder':
                    uid = node.get('uid')
                    if not uid or uid in seen_uids:
                        raise RuntimeError(f'Invalid or repeated Drive folder ID at {rel!r}')
                    seen_uids.add(uid)
                    dirs[rel] = uid
                    queue.append((rel, uid))
                elif (node.get('mediaType') or '').startswith('application/vnd.proton.'):
                    blocked[rel] = 'Native Proton item; export it in the browser and upload it as a regular file'
                    if nonempty_dirs is not None:
                        nonempty_dirs.add(parent)
                elif kind == 'file' and node.get('activeRevision'):
                    files[rel] = cloud_file(node)
                else:
                    blocked[rel] = 'Drive item has an unsupported type or no downloadable revision'
                    if nonempty_dirs is not None:
                        nonempty_dirs.add(parent)
    return files, dirs, blocked


def scan_cloud(root: str, patterns: tuple[str, ...] = (), *,
               replace_defaults: bool = False) -> tuple[dict[str, CloudFile], set[str], dict[str, str]]:
    files, dir_uids, blocked = scan_cloud_tree(root, patterns, replace_defaults=replace_defaults)
    return files, set(dir_uids), blocked


def scan_local(root: Path, expected_root: os.stat_result | None = None,
               patterns: tuple[str, ...] = (), *, replace_defaults: bool = False,
               stat_cache: dict[str, list] | None = None,
               dirs_out: set[str] | None = None,
               skipped_out: dict[str, str] | None = None) -> dict[str, str]:
    def fail(exc: OSError) -> None:
        if not isinstance(exc, FileNotFoundError):
            raise exc

    def safe_rel(parent: str, name: str) -> str:
        return (Path(parent) / name).as_posix().encode('utf-8', 'surrogateescape').decode('utf-8', 'replace')

    files = {}
    if dirs_out is not None:
        dirs_out.add('')
    safe_mtime_cutoff = time.time_ns() - 2_000_000_000
    root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        identity = os.fstat(root_fd)
        if expected_root is not None and not os.path.samestat(expected_root, identity):
            raise RuntimeError('The selected local folder was replaced before scanning')
        walk = os.fwalk('.', topdown=True, onerror=fail, follow_symlinks=False, dir_fd=root_fd)
        with contextlib.closing(walk) as directories:
            for parent, subdirs, names, dir_fd in directories:
                kept_subdirs = []
                for name in subdirs:
                    if ignored(name, patterns, replace_defaults=replace_defaults):
                        continue
                    if not valid_component(name):
                        if skipped_out is not None:
                            skipped_out[safe_rel(parent, name)] = UNSUPPORTED_NAME_REASON
                        continue
                    try:
                        st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    if not stat.S_ISDIR(st.st_mode):
                        continue
                    kept_subdirs.append(name)
                    if dirs_out is not None:
                        dirs_out.add((Path(parent) / name).as_posix())
                subdirs[:] = kept_subdirs
                for name in names:
                    if ignored(name, patterns, replace_defaults=replace_defaults):
                        continue
                    if not valid_component(name):
                        if skipped_out is not None:
                            skipped_out[safe_rel(parent, name)] = UNSUPPORTED_NAME_REASON
                        continue
                    try:
                        st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    if not stat.S_ISREG(st.st_mode):
                        continue
                    rel = (Path(parent) / name).as_posix()
                    cached = stat_cache.get(rel) if stat_cache is not None else None
                    if (isinstance(cached, list) and len(cached) == 5
                            and cached[0] == st.st_mtime_ns and cached[1] == st.st_size
                            and cached[2] == st.st_ino and cached[3] == st.st_ctime_ns
                            and st.st_mtime_ns < safe_mtime_cutoff
                            and isinstance(cached[4], str) and HEX_SHA1.fullmatch(cached[4])):
                        files[rel] = cached[4]
                        continue
                    digest = read_local(Path(name), dir_fd=dir_fd)
                    if digest is None:
                        # Transient file vanished mid-walk; skip rather than aborting the whole pass.
                        continue
                    files[rel] = digest
                    if stat_cache is not None:
                        stat_cache[rel] = [st.st_mtime_ns, st.st_size, st.st_ino, st.st_ctime_ns, digest]
        verify_local_root(root, identity)
        return files
    finally:
        os.close(root_fd)


def scan_local_dirs(root: Path, expected_root: os.stat_result | None = None,
                    patterns: tuple[str, ...] = (), *, replace_defaults: bool = False) -> set[str]:
    dirs: set[str] = set()
    scan_local(root, expected_root, patterns, replace_defaults=replace_defaults, dirs_out=dirs)
    return dirs


def ensure_local_dir(root: Path, expected_root: os.stat_result, rel_dir: str) -> None:
    verify_local_root(root, expected_root)
    parts = rel_dir.split('/')
    if not all(valid_component(part) for part in parts):
        raise RuntimeError(f'Unsafe directory path: {rel_dir!r}')
    path = root
    for part in parts:
        path /= part
        if path.is_symlink() or (path.exists() and not path.is_dir()):
            raise RuntimeError(f'Not a regular directory: {str(path)!r}')
        path.mkdir(exist_ok=True)
    verify_local_root(root, expected_root)


def verify_local_root(root: Path, expected: os.stat_result) -> None:
    if not os.path.samestat(root.stat(follow_symlinks=False), expected):
        raise RuntimeError('The selected local folder was replaced during sync')


def destination(root: Path, rel: str, *, create: bool = False) -> Path:
    parts = rel.split('/')
    if not all(valid_component(part) for part in parts):
        raise RuntimeError(f'Unsafe path: {rel!r}')
    path = root
    for part in parts[:-1]:
        path /= part
        if create:
            path.mkdir(exist_ok=True)
        if path.is_symlink() or (path.exists() and not path.is_dir()):
            raise RuntimeError(f'Not a regular directory: {str(path)!r}')
    return path / parts[-1]


def read_local(path: Path, stage: Path | None = None, *, dir_fd: int | None = None) -> str | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, 'rb') as src:
        if not stat.S_ISREG(os.fstat(src.fileno()).st_mode):
            raise RuntimeError(f'Not a regular file: {str(path)!r}')
        if stage is None:
            return hashlib.file_digest(src, 'sha1').hexdigest()
        with stage.open('xb') as dst:
            shutil.copyfileobj(src, dst)
    return read_local(stage)


def checked_transfer(command: str, *args: str) -> None:
    result = proton(command, *args, timeout=3600)
    if not isinstance(result, dict) or result.get('failedItems') != 0 or result.get('transferredItems') != 1:
        raise RuntimeError(f'{command} did not report one successful transfer')


def save(path: Path, value: dict) -> None:
    with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False) as tmp:
        try:
            json.dump(value, tmp, sort_keys=True, separators=(',', ':'))
            tmp.flush()
            os.fsync(tmp.fileno())
            os.replace(tmp.name, path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)


def remote_folder(remote: str) -> dict | None:
    parent, name = remote.rsplit('/', 1)
    try:
        info = proton('info', remote)
    except CommandFailed as exc:
        if exc.detail != f'Node not found: {name}':
            raise
        # Confirm the direct parent exists and the name is actually available.
        children = proton('list', parent)
        if not isinstance(children, list) or any(remote_name(node) == name for node in children):
            raise RuntimeError('Could not confirm the Drive folder is missing') from exc
        return None
    if not isinstance(info, dict) or info.get('type') != 'folder' or not info.get('uid'):
        raise RuntimeError('The selected Drive path is not a folder')
    return info


def _status_payload(remote: str, status: str, **extra: object) -> dict[str, object]:
    payload: dict[str, object] = {'remote': remote, 'status': status, **extra}
    invocation = os.environ.get('INVOCATION_ID', '')
    if invocation:
        payload['invocation'] = invocation
    return payload


def progress(remote: str, done: int, total: int) -> None:
    print('@protondrivesync ' + json.dumps(_status_payload(remote, 'syncing', done=done, total=total),
                                           ensure_ascii=True, separators=(',', ':')), flush=True)


def activity(remote: str, path: str, action: str, *, uid: str = '', folder: bool = False) -> None:
    print('@protondrivesync ' + json.dumps({'remote': remote, 'path': path, 'action': action,
                                      'uid': uid, 'folder': folder,
                                      'time': datetime.now(timezone.utc).isoformat(timespec='seconds')},
                                     ensure_ascii=True, separators=(',', ':')), flush=True)


def conflict_copy_rel(rel: str, taken: set[str], root: Path) -> str:
    p = Path(rel)
    stamp = datetime.now(timezone.utc).strftime('%Y-%m-%d')
    parent = '' if p.parent == Path('.') else p.parent.as_posix()
    for n in range(1, 1000):
        tag = f' (conflict {stamp})' if n == 1 else f' (conflict {stamp} {n})'
        name = f'{p.stem}{tag}{p.suffix}'
        candidate = f'{parent}/{name}' if parent else name
        if valid_component(name) and candidate not in taken and not (root / candidate).exists():
            taken.add(candidate)
            return candidate
    raise RuntimeError(f'Could not choose a conflict copy name for {rel!r}')


def move_local(root: Path, local_stat: os.stat_result, old_rel: str, new_rel: str, expected_sha1: str) -> None:
    verify_local_root(root, local_stat)
    old_path = destination(root, old_rel)
    if read_local(old_path) != expected_sha1:
        raise RuntimeError('Local file changed before move')
    new_path = destination(root, new_rel, create=True)
    # No-clobber move: link then unlink so an existing target is never overwritten.
    os.link(old_path, new_path)
    try:
        if read_local(new_path) != expected_sha1:
            raise RuntimeError('Local file changed during move')
        os.unlink(old_path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(new_path)
        raise
    verify_local_root(root, local_stat)


def move_drive(root: Path, local_stat: os.stat_result, remote: str, root_uid: str, old_rel: str, new_rel: str,
               entry: CloudFile, expected_sha1: str, dirs: set[str],
               ignore_patterns: tuple[str, ...] = (), *, replace_defaults: bool = False,
               dir_uids: dict[str, str] | None = None) -> CloudFile:
    if not NODE_UID.fullmatch(entry.uid):
        raise RuntimeError('Cannot safely move a Drive item without a valid node ID')
    folder = remote_folder(remote)
    if folder is None or folder['uid'] != root_uid:
        raise RuntimeError('The selected Drive folder changed before move')
    if not local_missing(root, local_stat, old_rel, ignore_patterns, replace_defaults=replace_defaults):
        raise RuntimeError('Original local path still exists before move')
    if read_local(destination(root, new_rel)) != expected_sha1:
        raise RuntimeError('Moved local file changed before Drive move')
    parent = ''
    for part in new_rel.split('/')[:-1]:
        child = f'{parent}/{part}' if parent else part
        if child not in dirs:
            created = proton('create-folder', f'{remote}/{parent}' if parent else remote, part)
            dirs.add(child)
            if dir_uids is not None and isinstance(created, dict) and isinstance(created.get('uid'), str) and created['uid']:
                dir_uids[child] = created['uid']
        parent = child
    new_parent_remote = f'{remote}/{parent}' if parent else remote
    new_name = new_rel.rsplit('/', 1)[-1]
    result = proton('move', f'{remote}/{old_rel}', new_parent_remote, new_name, entry.uid, entry.revision)
    if not isinstance(result, dict) or result.get('type') != 'file':
        raise RuntimeError('Drive did not confirm moving this file')
    return cloud_file(result)


def resolve_content_conflict(root: Path, remote: str, rel: str, lhash: str, entry: CloudFile,
                             state_dir: Path, taken: set[str]) -> tuple[str, str, CloudFile]:
    conflict_rel = conflict_copy_rel(rel, taken, root)
    src_path = destination(root, rel)
    dst_path = destination(root, conflict_rel, create=True)
    if read_local(src_path, dst_path) != lhash:
        dst_path.unlink(missing_ok=True)
        raise RuntimeError('Local file changed while saving conflict copy')
    new_hash, after = download(root, remote, rel, lhash, entry, state_dir)
    return conflict_rel, new_hash, after


def sync(root: Path, remote: str, state_dir: Path, *, preview: bool, propagate_deletions: bool = False,
         event_checkpoint: dict | None = None, ignore_patterns: tuple[str, ...] = (),
         replace_defaults: bool = False, resolve_conflicts: bool = False,
         local_writes: dict[str, tuple[int, int] | str | None] | None = None) -> int:
    with proton_session():
        return _sync_pass(root, remote, state_dir, preview=preview, propagate_deletions=propagate_deletions,
                          event_checkpoint=event_checkpoint, ignore_patterns=ignore_patterns,
                          replace_defaults=replace_defaults, resolve_conflicts=resolve_conflicts,
                          local_writes=local_writes)


_default_sync = sync


def _sync_pass(root: Path, remote: str, state_dir: Path, *, preview: bool, propagate_deletions: bool = False,
               event_checkpoint: dict | None = None, ignore_patterns: tuple[str, ...] = (),
               replace_defaults: bool = False, resolve_conflicts: bool = False,
               local_writes: dict[str, tuple[int, int] | str | None] | None = None) -> int:
    local_stat = root.stat(follow_symlinks=False)
    if not stat.S_ISDIR(local_stat.st_mode):
        raise RuntimeError('Local folder is unavailable')
    state_path = state_dir / 'index.json'
    state = _load_json(state_path) if state_path.exists() else None
    info = remote_folder(remote)
    if state is not None and (info is None or state['identity'] != [local_stat.st_dev, local_stat.st_ino, info['uid']]):
        raise RuntimeError('One of the selected folders is missing or has been replaced; stopped without transferring')
    local_cache = state['localCache'] if isinstance(state, dict) and isinstance(state.get('localCache'), dict) else {}
    local_dirs: set[str] = set()
    local_skipped: dict[str, str] = {}
    local = scan_local(root, local_stat, ignore_patterns, replace_defaults=replace_defaults,
                       stat_cache=local_cache, dirs_out=local_dirs, skipped_out=local_skipped)
    nonempty_cloud_dirs: set[str] = set()
    if info is not None:
        cloud, dir_uids, blocked = scan_cloud_tree(
            remote, ignore_patterns, replace_defaults=replace_defaults,
            root_uid=info['uid'], nonempty_dirs=nonempty_cloud_dirs,
        )
        dirs = set(dir_uids)
        verify_local_root(root, local_stat)
    else:
        print(f'create folder in My files: {remote.removeprefix(ROOT + "/")!r}', flush=True)
        cloud, dir_uids, dirs, blocked = {}, {'': ''}, {''}, {}
        if not preview:
            parent, name = remote.rsplit('/', 1)
            info = proton('create-folder', parent, name)
            if not isinstance(info, dict) or info.get('type') != 'folder' or not info.get('uid'):
                raise RuntimeError('Drive did not confirm the new folder; stopped without transferring')
        activity(remote, remote.rsplit('/', 1)[1], 'will-create' if preview else 'created',
                 uid=info['uid'] if info is not None else '', folder=True)
    if state is None:
        state = {'identity': [local_stat.st_dev, local_stat.st_ino, info['uid'] if info is not None else None], 'files': {}}
        if not preview:
            save(state_path, state)
    previous = state['files']
    pending = state.setdefault('pendingDeletes', {})
    prev_folders = state.setdefault('folders', {})
    # Remember exclusions until matching copies are verified after re-inclusion.
    # Otherwise a disappearance while ignored could be propagated as deletion.
    excluded = set(state.get('excludedFiles', []))
    excluded.update(rel for rel in previous if ignored_path(rel, ignore_patterns, replace_defaults=replace_defaults))
    if not preview and excluded and sorted(excluded) != state.get('excludedFiles', []):
        state['excludedFiles'] = sorted(excluded)
        save(state_path, state)
    held = transferred = problems = 0
    root_uid = info['uid'] if info is not None else ''
    all_skipped = {**local_skipped, **blocked}
    for rel, reason in sorted(all_skipped.items()):
        print(f'skipped: {rel!r} — {reason}', flush=True)
        # Docs deep links require a browser-specific account index.
        activity(remote, rel, 'skipped', uid=root_uid, folder=True)
    # Detect unambiguous 1-to-1 renames/moves before planning deletions/uploads/downloads.
    def is_remote_obstructed(rel: str) -> bool:
        return rel in dirs or rel in blocked or any(str(p) in cloud or str(p) in blocked for p in Path(rel).parents)

    def is_local_obstructed(rel: str) -> bool:
        if rel in local or rel in local_dirs or any(str(p) in local for p in Path(rel).parents):
            return True
        return not local_missing(root, local_stat, rel, ignore_patterns, replace_defaults=replace_defaults)

    def record_local_write(rel: str, kind: str) -> None:
        if local_writes is None:
            return
        if kind == 'gone':
            local_writes[rel] = None
        elif kind == 'dir':
            local_writes[rel] = 'dir'
        else:
            try:
                st = (root / rel).lstat()
            except OSError:
                return
            if stat.S_ISREG(st.st_mode):
                local_writes[rel] = (st.st_mtime_ns, st.st_size)

    def record_local_parents(rel: str) -> None:
        if '/' not in rel:
            return
        parent = Path(rel).parent
        while parent != Path('.'):
            p_rel = parent.as_posix()
            if p_rel not in local_dirs:
                local_dirs.add(p_rel)
                record_local_write(p_rel, 'dir')
            parent = parent.parent

    remote_moves: dict[str, str] = {}
    local_moves: dict[str, str] = {}
    moved_paths: set[str] = set()

    # 1) Remote rename/move -> local move (matched unambiguously by Drive node UID).
    cloud_added_by_uid: dict[str, list[str]] = {}
    for rel, entry in cloud.items():
        if rel not in local and rel not in previous and rel not in pending and rel not in excluded:
            if not ignored_path(rel, ignore_patterns, replace_defaults=replace_defaults):
                cloud_added_by_uid.setdefault(entry.uid, []).append(rel)
    remote_missing_by_uid: dict[str, list[str]] = {}
    for rel, prev in previous.items():
        if rel in local and rel not in cloud and rel not in pending and rel not in excluded:
            if not ignored_path(rel, ignore_patterns, replace_defaults=replace_defaults) and local[rel] == prev[0]:
                remote_missing_by_uid.setdefault(prev[1], []).append(rel)
    for uid, old_rels in remote_missing_by_uid.items():
        new_rels = cloud_added_by_uid.get(uid)
        if len(old_rels) == 1 and new_rels and len(new_rels) == 1:
            old_rel, new_rel = old_rels[0], new_rels[0]
            if not is_local_obstructed(new_rel):
                remote_moves[old_rel] = new_rel
                moved_paths.update((old_rel, new_rel))

    # 2) Local rename/move -> Drive move (matched unambiguously 1-to-1 by non-empty content SHA-1).
    if propagate_deletions:
        local_added_by_sha: dict[str, list[str]] = {}
        for rel, digest in local.items():
            if digest == EMPTY_SHA1:
                continue
            if rel not in cloud and rel not in previous and rel not in pending and rel not in excluded and rel not in moved_paths:
                if not ignored_path(rel, ignore_patterns, replace_defaults=replace_defaults) and not is_remote_obstructed(rel):
                    local_added_by_sha.setdefault(digest, []).append(rel)
        local_missing_by_sha: dict[str, list[str]] = {}
        for rel, prev in previous.items():
            if prev[0] == EMPTY_SHA1:
                continue
            if rel not in local and rel in cloud and rel not in pending and rel not in excluded and rel not in moved_paths:
                entry = cloud[rel]
                if (not ignored_path(rel, ignore_patterns, replace_defaults=replace_defaults)
                        and (entry.uid, entry.revision) == tuple(prev[1:])
                        and NODE_UID.fullmatch(entry.uid)
                        and local_missing(root, local_stat, rel, ignore_patterns, replace_defaults=replace_defaults)):
                    local_missing_by_sha.setdefault(prev[0], []).append(rel)
        for digest, old_rels in local_missing_by_sha.items():
            new_rels = local_added_by_sha.get(digest)
            if len(old_rels) == 1 and new_rels and len(new_rels) == 1:
                old_rel, new_rel = old_rels[0], new_rels[0]
                local_moves[old_rel] = new_rel
                moved_paths.update((old_rel, new_rel))

    plan = {}
    trash_cache: dict[str, set[str]] = {}
    present_uids = {entry.uid for entry in cloud.values()}
    for rel in sorted(local.keys() | cloud.keys() | previous.keys()):
        # Keep excluded baselines and interrupted deletions for safe re-inclusion.
        if ignored_path(rel, ignore_patterns, replace_defaults=replace_defaults) or rel in moved_paths:
            continue
        lhash, entry = local.get(rel), cloud.get(rel)
        action = decide(lhash, entry, previous.get(rel), propagate_deletions=propagate_deletions)
        if rel in excluded:
            if action == 'equal':
                if not preview:
                    excluded.discard(rel)
            else:
                action = 'held-deletion' if lhash is None or entry is None else 'conflict'
        remote_obstructed = is_remote_obstructed(rel)
        local_obstructed = lhash is None and is_local_obstructed(rel)
        if rel in pending and action not in ('equal', 'gone'):
            print(f'Interrupted deletion needs review: {rel!r}', flush=True)
            action = 'held-deletion'
        if action == 'gone' and (remote_obstructed or local_obstructed):
            action = 'conflict'
        if action in ('upload', 'trash-local') and remote_obstructed:
            action = 'conflict'
        if action == 'download' and local_obstructed:
            action = 'conflict'
        if action == 'conflict' and resolve_conflicts and lhash is not None and entry is not None and not remote_obstructed:
            action = 'conflict-copy'
        if action == 'delete-conflict' and resolve_conflicts:
            # Edit always wins: restore the surviving edited copy to the side that deleted it.
            if lhash is not None and entry is None and not remote_obstructed:
                action = 'upload'
            elif lhash is None and entry is not None and not local_obstructed:
                action = 'download'
        if action == 'trash-drive' and local_obstructed:
            action = 'conflict'
        if action == 'trash-local':
            # Missing by name is not proof: a Drive rename/move must not remove the local copy.
            old_uid = previous[rel][1]
            if old_uid in present_uids or not is_confirmed_trashed(old_uid, 'file', rel, prev_folders, trash_cache):
                print(f'Deletion not confirmed in Drive Trash: {rel!r}', flush=True)
                action = 'held-deletion'
        plan[rel] = action

    # Execute detected moves first.
    for old_rel, new_rel in sorted(remote_moves.items()):
        entry = cloud[new_rel]
        print(f'move-local: {old_rel!r} -> {new_rel!r}', flush=True)
        if preview:
            activity(remote, new_rel, 'will-move-local', uid=entry.uid)
            continue
        try:
            old_sha1, old_uid, old_rev = previous[old_rel]
            move_local(root, local_stat, old_rel, new_rel, old_sha1)
            del previous[old_rel]
            previous[new_rel] = [old_sha1, old_uid, old_rev]
            save(state_path, state)
            record_local_parents(new_rel)
            record_local_write(old_rel, 'gone')
            record_local_write(new_rel, 'file')
            if entry.revision != old_rev and (entry.sha1 is None or entry.sha1 != old_sha1):
                lhash, entry = download(root, remote, new_rel, old_sha1, entry, state_dir)
                record_local_write(new_rel, 'file')
            else:
                lhash = old_sha1
            previous[new_rel] = [lhash, entry.uid, entry.revision]
            save(state_path, state)
        except PASS_ERRORS as exc:
            print(f'held move {old_rel!r} -> {new_rel!r}: {exc}', file=sys.stderr, flush=True)
            activity(remote, new_rel, 'error', uid=entry.uid)
            problems += 1
            continue
        transferred += 1
        activity(remote, new_rel, 'moved-local', uid=entry.uid)

    for old_rel, new_rel in sorted(local_moves.items()):
        entry = cloud[old_rel]
        print(f'move-drive: {old_rel!r} -> {new_rel!r}', flush=True)
        if preview:
            activity(remote, new_rel, 'will-move-drive', uid=entry.uid)
            continue
        try:
            after = move_drive(root, local_stat, remote, root_uid, old_rel, new_rel, entry,
                               previous[old_rel][0], dirs, ignore_patterns, replace_defaults=replace_defaults,
                               dir_uids=dir_uids)
            del previous[old_rel]
            previous[new_rel] = [local[new_rel], after.uid, after.revision]
            save(state_path, state)
        except PASS_ERRORS as exc:
            print(f'held move {old_rel!r} -> {new_rel!r}: {exc}', file=sys.stderr, flush=True)
            activity(remote, new_rel, 'error', uid=entry.uid)
            problems += 1
            continue
        transferred += 1
        activity(remote, new_rel, 'moved-drive', uid=after.uid)

    taken_paths = set(local.keys()) | set(cloud.keys()) | set(previous.keys())
    trash_actions = ('trash-drive', 'trash-local')
    too_many = sum(action in trash_actions for action in plan.values()) > MAX_DELETIONS
    if too_many:
        print(f'Deletion safety limit: more than {MAX_DELETIONS} files are missing. No deletions applied.', flush=True)

    planned_work = sum(
        1 for act in plan.values()
        if act in ('upload', 'download', 'conflict-copy') or (act in trash_actions and not too_many)
    )
    total_work = transferred + planned_work
    if not preview and total_work > 0:
        progress(remote, transferred, total_work)

    # Fast parallel transfer batches when a live SDK serve session is active.
    batched_rels: set[str] = set()
    if not preview and _ACTIVE_SESSION is not None:
        upload_rels = [rel for rel, act in sorted(plan.items()) if act == 'upload']
        download_rels = [rel for rel, act in sorted(plan.items()) if act == 'download']
        failed_dirs: set[str] = set()

        for chunk_start in range(0, len(upload_rels), 6):
            chunk = upload_rels[chunk_start:chunk_start + 6]
            # Create only the missing parent folders needed for this chunk so uploads begin immediately.
            for rel in chunk:
                parent = ''
                for part in rel.split('/')[:-1]:
                    child = f'{parent}/{part}' if parent else part
                    if child in failed_dirs:
                        break
                    if child not in dirs:
                        parent_target = dir_uids.get(parent) if (parent in dir_uids and NODE_UID.fullmatch(dir_uids[parent])) else (f'{remote}/{parent}' if parent else remote)
                        try:
                            created = proton('create-folder', parent_target, part)
                            dirs.add(child)
                            folder_uid = created.get('uid', root_uid) if isinstance(created, dict) else root_uid
                            if isinstance(folder_uid, str) and folder_uid:
                                dir_uids[child] = folder_uid
                            activity(remote, child, 'created', uid=folder_uid, folder=True)
                        except PASS_ERRORS as exc:
                            print(f'held folder {child!r}: {exc}', file=sys.stderr, flush=True)
                            failed_dirs.add(child)
                            break
                    parent = child
            with contextlib.ExitStack() as stack:
                batch_items = []
                batch_meta = []
                for rel in chunk:
                    batched_rels.add(rel)
                    lhash, entry = local.get(rel), cloud.get(rel)
                    print(f'upload: {rel!r}', flush=True)
                    try:
                        path = destination(root, rel)
                        staging_root = state_dir / 'staging'
                        staging_root.mkdir(mode=0o700, exist_ok=True)
                        tmp = stack.enter_context(tempfile.TemporaryDirectory(prefix='upload-', dir=staging_root))
                        staged = Path(tmp) / path.name
                        if read_local(path, staged) != lhash:
                            raise RuntimeError('Local file changed during scan')
                        parent_rel = rel.rsplit('/', 1)[0] if '/' in rel else ''
                        if entry is not None:
                            target = entry.uid if NODE_UID.fullmatch(entry.uid) else (f'{remote}/{parent_rel}' if parent_rel else remote)
                        else:
                            p_uid = dir_uids.get(parent_rel, '')
                            target = p_uid if NODE_UID.fullmatch(p_uid) else (f'{remote}/{parent_rel}' if parent_rel else remote)
                        batch_items.append({
                            'command': 'upload',
                            'args': [target, str(staged), lhash, entry.uid if entry else '', entry.revision if entry else ''],
                        })
                        batch_meta.append((rel, lhash, entry))
                    except PASS_ERRORS as exc:
                        print(f'held {rel!r}: {exc}', file=sys.stderr, flush=True)
                        activity(remote, rel, 'error', uid=entry.uid if entry else root_uid, folder=entry is None)
                        problems += 1
                if batch_items:
                    responses = _ACTIVE_SESSION.batch(batch_items, concurrency=6)
                    for (rel, lhash, entry), resp in zip(batch_meta, responses):
                        if not isinstance(resp, dict) or resp.get('ok') is not True:
                            err = resp.get('error', 'upload failed') if isinstance(resp, dict) else 'upload failed'
                            print(f'held {rel!r}: {err}', file=sys.stderr, flush=True)
                            activity(remote, rel, 'error', uid=entry.uid if entry else root_uid, folder=entry is None)
                            problems += 1
                            continue
                        res = resp.get('result') or {}
                        uid = res.get('uid')
                        rev = res.get('revision')
                        if isinstance(uid, str) and uid and isinstance(rev, str) and rev:
                            after = CloudFile(uid, rev, lhash)
                        else:
                            try:
                                after = cloud_file(proton('info', f'{remote}/{rel}'))
                            except PASS_ERRORS as exc:
                                print(f'held {rel!r}: {exc}', file=sys.stderr, flush=True)
                                activity(remote, rel, 'error', uid=entry.uid if entry else root_uid, folder=entry is None)
                                problems += 1
                                continue
                        transferred += 1
                        activity(remote, rel, 'uploaded', uid=after.uid)
                        previous[rel] = [lhash, after.uid, after.revision]
                    save(state_path, state)
                    if total_work > 0:
                        progress(remote, min(transferred, total_work), total_work)

        for chunk_start in range(0, len(download_rels), 6):
            chunk = download_rels[chunk_start:chunk_start + 6]
            with contextlib.ExitStack() as stack:
                batch_items = []
                batch_meta = []
                for rel in chunk:
                    batched_rels.add(rel)
                    lhash, entry = local.get(rel), cloud.get(rel)
                    print(f'download: {rel!r}', flush=True)
                    try:
                        path = destination(root, rel, create=True)
                        tmp = stack.enter_context(tempfile.TemporaryDirectory(prefix='.proton-sync-', dir=path.parent))
                        staged = Path(tmp) / path.name
                        target = entry.uid if NODE_UID.fullmatch(entry.uid) else f'{remote}/{rel}'
                        batch_items.append({'command': 'download', 'args': [target, str(staged), entry.revision]})
                        batch_meta.append((rel, path, staged, lhash, entry))
                    except PASS_ERRORS as exc:
                        print(f'held {rel!r}: {exc}', file=sys.stderr, flush=True)
                        activity(remote, rel, 'error', uid=entry.uid)
                        problems += 1
                if batch_items:
                    responses = _ACTIVE_SESSION.batch(batch_items, concurrency=6)
                    for (rel, path, staged, lhash, entry), resp in zip(batch_meta, responses):
                        if not isinstance(resp, dict) or resp.get('ok') is not True:
                            err = resp.get('error', 'download failed') if isinstance(resp, dict) else 'download failed'
                            print(f'held {rel!r}: {err}', file=sys.stderr, flush=True)
                            activity(remote, rel, 'error', uid=entry.uid)
                            problems += 1
                            continue
                        try:
                            digest = read_local(staged)
                            if digest is None or (entry.sha1 and digest != entry.sha1):
                                raise RuntimeError('Downloaded file missing or checksum differs')
                            if lhash is None:
                                os.link(staged, path)
                            else:
                                backups = state_dir / 'backups'
                                backups.mkdir(exist_ok=True)
                                backup_dir = Path(tempfile.mkdtemp(prefix='previous-', dir=backups))
                                backup = backup_dir / path.name
                                if read_local(path, backup) != lhash or read_local(path) != lhash:
                                    raise RuntimeError('Local file changed during download')
                                os.chmod(staged, stat.S_IMODE(path.stat().st_mode) & 0o777)
                                os.replace(staged, path)
                        except PASS_ERRORS as exc:
                            print(f'held {rel!r}: {exc}', file=sys.stderr, flush=True)
                            activity(remote, rel, 'error', uid=entry.uid)
                            problems += 1
                            continue
                        transferred += 1
                        record_local_parents(rel)
                        record_local_write(rel, 'file')
                        activity(remote, rel, 'downloaded', uid=entry.uid)
                        previous[rel] = [digest, entry.uid, entry.revision]
                    save(state_path, state)
                    if total_work > 0:
                        progress(remote, min(transferred, total_work), total_work)

    for rel, action in sorted(plan.items(), key=lambda item: item[1] in trash_actions):
        if rel in batched_rels:
            continue
        lhash, entry = local.get(rel), cloud.get(rel)
        if action in trash_actions and (too_many or problems):
            action = 'held-deletion'
        if action in ('upload', 'download', 'conflict', 'conflict-copy', 'delete-conflict', 'held-deletion', *trash_actions):
            print(f'{action}: {rel!r}', flush=True)
        if action in ('conflict', 'delete-conflict', 'held-deletion'):
            held += 1
            activity(remote, rel, action, uid=entry.uid if entry else root_uid, folder=entry is None)
        if preview:
            if action in ('upload', 'download', 'conflict-copy', *trash_actions):
                activity(remote, rel, f'will-{action}', uid=entry.uid if entry else root_uid, folder=entry is None)
            elif action == 'equal':
                activity(remote, rel, 'current', uid=entry.uid)
            continue
        if action == 'gone':
            del previous[rel]
            pending.pop(rel, None)
        elif action == 'equal':
            previous[rel] = [lhash, entry.uid, entry.revision]
            pending.pop(rel, None)
        elif action == 'conflict-copy':
            try:
                conflict_rel, new_hash, after = resolve_content_conflict(
                    root, remote, rel, lhash, entry, state_dir, taken_paths
                )
            except PASS_ERRORS as exc:
                print(f'held {rel!r}: {exc}', file=sys.stderr, flush=True)
                activity(remote, rel, 'error', uid=entry.uid)
                problems += 1
                continue
            transferred += 1
            record_local_parents(rel)
            record_local_write(conflict_rel, 'file')
            record_local_write(rel, 'file')
            previous[rel] = [new_hash, after.uid, after.revision]
            excluded.discard(rel)
            save(state_path, state)
            activity(remote, conflict_rel, 'conflict-copy', uid=root_uid, folder=True)
            activity(remote, rel, 'downloaded', uid=after.uid)
            # Upload the saved local conflict copy right away so both sides see both versions.
            try:
                c_hash, c_entry = upload(root, remote, conflict_rel, lhash, None, dirs,
                                         dir_uids=dir_uids, state_dir=state_dir)
            except PASS_ERRORS as exc:
                print(f'held conflict copy {conflict_rel!r}: {exc}', file=sys.stderr, flush=True)
            else:
                previous[conflict_rel] = [c_hash, c_entry.uid, c_entry.revision]
                save(state_path, state)
                activity(remote, conflict_rel, 'uploaded', uid=c_entry.uid)
        elif action in ('upload', 'download', *trash_actions):
            try:
                if action == 'upload':
                    lhash, entry = upload(root, remote, rel, lhash, entry, dirs,
                                          dir_uids=dir_uids, state_dir=state_dir)
                elif action == 'download':
                    lhash, entry = download(root, remote, rel, lhash, entry, state_dir)
                    record_local_parents(rel)
                    record_local_write(rel, 'file')
                else:
                    pending[rel] = action
                    save(state_path, state)
                    if action == 'trash-drive':
                        trash_drive(root, local_stat, remote, root_uid, rel, entry, ignore_patterns, replace_defaults=replace_defaults)
                    else:
                        trash_local(root, local_stat, remote, root_uid, rel, previous[rel][1], lhash, state_dir,
                                    ignore_patterns, replace_defaults=replace_defaults, prev_folders=prev_folders)
                        record_local_write(rel, 'gone')
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                print(f'held {rel!r}: {exc}', file=sys.stderr, flush=True)
                activity(remote, rel, 'error', uid=entry.uid if entry else root_uid, folder=entry is None)
                problems += 1
                continue
            transferred += 1
            if action in trash_actions:
                # Treat a restored file as an addition, even if it is restored before the next scan.
                del previous[rel]
                del pending[rel]
                save(state_path, state)
                activity(remote, rel, 'trashed-drive' if action == 'trash-drive' else 'trashed-local',
                         uid=root_uid, folder=True)
            else:
                activity(remote, rel, 'uploaded' if action == 'upload' else 'downloaded', uid=entry.uid)
                previous[rel] = [lhash, entry.uid, entry.revision]
                save(state_path, state)
            if total_work > 0:
                progress(remote, min(transferred, total_work), total_work)

    # Sync empty directories in both directions, and safely remove empty previously-synced directories.

    # 1) Remove empty previously-synced Drive folders deleted locally (deepest first).
    if propagate_deletions and not too_many and not problems:
        for rel_dir in sorted(dirs - {''}, key=lambda d: d.count('/'), reverse=True):
            if rel_dir in local_dirs or rel_dir not in prev_folders:
                continue
            if ignored_path(rel_dir, ignore_patterns, replace_defaults=replace_defaults):
                continue
            uid = dir_uids.get(rel_dir, '')
            if not uid or uid != prev_folders[rel_dir] or not NODE_UID.fullmatch(uid):
                continue
            prefix = rel_dir + '/'
            if (rel_dir in nonempty_cloud_dirs
                    or any(p.startswith(prefix) for p in previous)
                    or any(p.startswith(prefix) for p in blocked)
                    or any(p.startswith(prefix) for p in cloud if plan.get(p) != 'trash-drive' and p not in local_moves)
                    or any(d.startswith(prefix) for d in dirs if d != rel_dir)):
                continue
            if not local_missing(root, local_stat, rel_dir, ignore_patterns, replace_defaults=replace_defaults):
                continue
            print(f'trash-drive-folder: {rel_dir!r}', flush=True)
            if preview:
                activity(remote, rel_dir, 'will-trash-drive', uid=uid, folder=True)
                continue
            try:
                trash_empty_drive_folder(root, local_stat, remote, root_uid, rel_dir, uid,
                                         ignore_patterns, replace_defaults=replace_defaults)
                dirs.discard(rel_dir)
                dir_uids.pop(rel_dir, None)
                prev_folders.pop(rel_dir, None)
                save(state_path, state)
            except PASS_ERRORS as exc:
                print(f'held folder {rel_dir!r}: {exc}', file=sys.stderr, flush=True)
                activity(remote, rel_dir, 'error', uid=uid, folder=True)
                problems += 1
                continue
            transferred += 1
            activity(remote, rel_dir, 'trashed-drive', uid=root_uid, folder=True)

        # 2) Remove empty previously-synced local folders confirmed trashed in Drive (deepest first).
        for rel_dir in sorted(local_dirs - {''}, key=lambda d: d.count('/'), reverse=True):
            if rel_dir in dirs or rel_dir not in prev_folders:
                continue
            if ignored_path(rel_dir, ignore_patterns, replace_defaults=replace_defaults):
                continue
            old_uid = prev_folders[rel_dir]
            if old_uid in dir_uids.values() or not is_confirmed_trashed(old_uid, 'folder', rel_dir, prev_folders, trash_cache):
                continue
            local_dir_path = root / rel_dir
            if not local_dir_path.is_dir() or local_dir_path.is_symlink() or any(local_dir_path.iterdir()):
                continue
            print(f'trash-local-folder: {rel_dir!r}', flush=True)
            if preview:
                activity(remote, rel_dir, 'will-trash-local', uid=root_uid, folder=True)
                continue
            try:
                remove_empty_local_dir(root, local_stat, rel_dir, ignore_patterns, replace_defaults=replace_defaults)
                local_dirs.discard(rel_dir)
                record_local_write(rel_dir, 'gone')
                prev_folders.pop(rel_dir, None)
                save(state_path, state)
            except PASS_ERRORS as exc:
                print(f'held folder {rel_dir!r}: {exc}', file=sys.stderr, flush=True)
                activity(remote, rel_dir, 'error', uid=root_uid, folder=True)
                problems += 1
                continue
            transferred += 1
            activity(remote, rel_dir, 'trashed-local', uid=root_uid, folder=True)

    # 3) Create missing directories in both directions.
    for rel_dir in sorted(dirs - {''}):
        if rel_dir in local_dirs or ignored_path(rel_dir, ignore_patterns, replace_defaults=replace_defaults):
            continue
        if propagate_deletions and rel_dir in prev_folders:
            continue
        if is_local_obstructed(rel_dir):
            continue
        print(f'create local folder: {rel_dir!r}', flush=True)
        if preview:
            activity(remote, rel_dir, 'will-create-local', uid=root_uid, folder=True)
            continue
        try:
            ensure_local_dir(root, local_stat, rel_dir)
            record_local_parents(rel_dir)
            local_dirs.add(rel_dir)
            record_local_write(rel_dir, 'dir')
        except PASS_ERRORS as exc:
            print(f'held folder {rel_dir!r}: {exc}', file=sys.stderr, flush=True)
            activity(remote, rel_dir, 'error', uid=root_uid, folder=True)
            problems += 1
            continue
        transferred += 1
        activity(remote, rel_dir, 'created-local', uid=root_uid, folder=True)

    for rel_dir in sorted(local_dirs - {''}):
        if rel_dir in dirs or ignored_path(rel_dir, ignore_patterns, replace_defaults=replace_defaults):
            continue
        if propagate_deletions and rel_dir in prev_folders:
            continue
        if rel_dir in cloud or is_remote_obstructed(rel_dir):
            continue
        print(f'create Drive folder: {rel_dir!r}', flush=True)
        if preview:
            activity(remote, rel_dir, 'will-create', uid=root_uid, folder=True)
            continue
        try:
            parent_rel, name = rel_dir.rsplit('/', 1) if '/' in rel_dir else ('', rel_dir)
            parent_remote = f'{remote}/{parent_rel}' if parent_rel else remote
            created = proton('create-folder', parent_remote, name)
            dirs.add(rel_dir)
            folder_uid = created.get('uid', root_uid) if isinstance(created, dict) else root_uid
            if folder_uid:
                dir_uids[rel_dir] = folder_uid
        except PASS_ERRORS as exc:
            print(f'held folder {rel_dir!r}: {exc}', file=sys.stderr, flush=True)
            activity(remote, rel_dir, 'error', uid=root_uid, folder=True)
            problems += 1
            continue
        transferred += 1
        activity(remote, rel_dir, 'created', uid=folder_uid, folder=True)

    if not preview:
        for rel_dir in sorted((local_dirs & dirs) - {''}):
            if dir_uids.get(rel_dir):
                prev_folders[rel_dir] = dir_uids[rel_dir]
        for rel_dir in list(prev_folders):
            if rel_dir not in local_dirs and rel_dir not in dirs and not ignored_path(rel_dir, ignore_patterns, replace_defaults=replace_defaults):
                del prev_folders[rel_dir]
        for rel in [rel for rel in local_cache if rel not in local]:
            del local_cache[rel]
        state['localCache'] = local_cache
        if excluded:
            state['excludedFiles'] = sorted(excluded)
        else:
            state.pop('excludedFiles', None)
        # Commit the cursor with the reconciled baseline, never on a failed pass.
        if event_checkpoint is not None and not problems:
            state['driveEvents'] = event_checkpoint
        save(state_path, state)
        print(f'Scan finished: {transferred} transferred, {held} held, {len(all_skipped)} unsupported, {problems} errors.', flush=True)
        if problems:
            raise RuntimeError('Some transfers did not complete; see the activity log')
    else:
        print(f'Preview complete: {len(local)} local files, {len(cloud)} Drive files considered, '
              f'{len(all_skipped)} unsupported. No files changed.')
    return held


@contextlib.contextmanager
def local_parent(root: Path, identity: os.stat_result, rel: str,
                 patterns: tuple[str, ...] = (), *, replace_defaults: bool = False):
    parts = rel.split('/')
    if not all(valid_component(part) and not ignored(part, patterns, replace_defaults=replace_defaults) for part in parts):
        raise RuntimeError(f'Unsafe path: {rel!r}')
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(root, flags)
    try:
        if not os.path.samestat(os.fstat(fd), identity):
            raise RuntimeError('The selected local folder was replaced during sync')
        for part in parts[:-1]:
            child_fd = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child_fd
        yield fd, parts[-1]
    finally:
        os.close(fd)


def local_missing(root: Path, identity: os.stat_result, rel: str,
                  patterns: tuple[str, ...] = (), *, replace_defaults: bool = False) -> bool:
    verify_local_root(root, identity)
    try:
        with local_parent(root, identity, rel, patterns, replace_defaults=replace_defaults) as (parent_fd, name):
            os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        verify_local_root(root, identity)
        return True
    except NotADirectoryError:
        return False
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return False
        raise
    return False


def trash_drive(root: Path, identity: os.stat_result, remote: str, root_uid: str, rel: str, entry: CloudFile,
                patterns: tuple[str, ...] = (), *, replace_defaults: bool = False) -> None:
    if not NODE_UID.fullmatch(entry.uid):
        raise RuntimeError('Cannot safely trash a Drive item without a valid node ID')
    folder = remote_folder(remote)
    if folder is None or folder['uid'] != root_uid:
        raise RuntimeError('The selected Drive folder changed before deletion')
    info = proton('info', f'{remote}/{rel}')
    if (not isinstance(info, dict) or info.get('type') != 'file' or cloud_file(info) != entry
            or not local_missing(root, identity, rel, patterns, replace_defaults=replace_defaults)):
        raise RuntimeError('Drive or local file changed before deletion')
    result = proton('trash', f'{remote}/{rel}', entry.uid, entry.revision)
    if (not isinstance(result, list) or len(result) != 1 or not isinstance(result[0], dict)
            or result[0].get('ok') is not True or result[0].get('uid') != entry.uid):
        raise RuntimeError('Drive did not confirm moving this file to Trash')


def drive_trash_sets() -> dict[str, set[str]]:
    rows = proton('list', '/trash')
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise RuntimeError('Could not verify items in Drive Trash')
    return {
        'file': {row['uid'] for row in rows if row.get('type') == 'file' and isinstance(row.get('uid'), str)},
        'folder': {row['uid'] for row in rows if row.get('type') == 'folder' and isinstance(row.get('uid'), str)},
    }


def drive_trash_uids() -> set[str]:
    return drive_trash_sets()['file']


def drive_trash_folder_uids() -> set[str]:
    return drive_trash_sets()['folder']


def is_confirmed_trashed(uid: str, kind: str, rel: str, prev_folders: dict[str, str],
                         trash_cache: dict[str, set[str]] | None = None) -> bool:
    if _ACTIVE_SESSION is not None and _ACTIVE_SESSION.proc.poll() is None and NODE_UID.fullmatch(uid):
        res = proton('is-trashed', uid, kind)
        if not isinstance(res, dict) or not isinstance(res.get('trashed'), bool):
            raise RuntimeError('Could not verify Drive Trash status')
        return res['trashed']
    if trash_cache is None:
        sets = drive_trash_sets()
    else:
        if not trash_cache:
            trash_cache.update(drive_trash_sets())
        sets = trash_cache
    if uid in sets[kind]:
        return True
    if sets['folder'] and NODE_UID.fullmatch(uid):
        parent = Path(rel).parent
        while parent != Path('.'):
            anc_uid = prev_folders.get(parent.as_posix(), '')
            if anc_uid and anc_uid in sets['folder']:
                res = proton('is-trashed', uid, kind)
                if not isinstance(res, dict) or not isinstance(res.get('trashed'), bool):
                    raise RuntimeError('Could not verify Drive Trash status')
                return res['trashed']
            parent = parent.parent
    return False


def trash_empty_drive_folder(root: Path, identity: os.stat_result, remote: str, root_uid: str, rel_dir: str, uid: str,
                             patterns: tuple[str, ...] = (), *, replace_defaults: bool = False) -> None:
    if not NODE_UID.fullmatch(uid):
        raise RuntimeError('Cannot safely trash a Drive folder without a valid node ID')
    folder = remote_folder(remote)
    if folder is None or folder['uid'] != root_uid:
        raise RuntimeError('The selected Drive folder changed before deletion')
    if not local_missing(root, identity, rel_dir, patterns, replace_defaults=replace_defaults):
        raise RuntimeError('Local folder reappeared before deletion')
    result = proton('trash-folder', f'{remote}/{rel_dir}', uid)
    if (not isinstance(result, list) or len(result) != 1 or not isinstance(result[0], dict)
            or result[0].get('ok') is not True or result[0].get('uid') != uid):
        raise RuntimeError('Drive did not confirm moving this folder to Trash')


def remove_empty_local_dir(root: Path, identity: os.stat_result, rel_dir: str,
                           patterns: tuple[str, ...] = (), *, replace_defaults: bool = False) -> None:
    verify_local_root(root, identity)
    with local_parent(root, identity, rel_dir, patterns, replace_defaults=replace_defaults) as (parent_fd, name):
        st = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        if not stat.S_ISDIR(st.st_mode):
            raise RuntimeError(f'Not a regular directory: {rel_dir!r}')
        os.rmdir(name, dir_fd=parent_fd)
    verify_local_root(root, identity)


def trash_local(root: Path, identity: os.stat_result, remote: str, root_uid: str, rel: str,
                uid: str, expected: str, state_dir: Path,
                patterns: tuple[str, ...] = (), *, replace_defaults: bool = False,
                prev_folders: dict[str, str] | None = None) -> None:
    info = remote_folder(remote)
    if info is None or info['uid'] != root_uid:
        raise RuntimeError('The selected Drive folder changed before deletion')
    try:
        proton('info', f'{remote}/{rel}')
    except CommandFailed as exc:
        if exc.detail not in {f'Node not found: {part}' for part in rel.split('/')}:
            raise
    else:
        raise RuntimeError('The Drive path is no longer missing')
    if not is_confirmed_trashed(uid, 'file', rel, prev_folders or {}):
        raise RuntimeError('The file is no longer confirmed in Drive Trash')
    recovery_root = state_dir / 'deleted'
    recovery_root.mkdir(mode=0o700, exist_ok=True)
    with local_parent(root, identity, rel, patterns, replace_defaults=replace_defaults) as (parent_fd, name):
        before = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        if not stat.S_ISREG(before.st_mode) or read_local(Path(name), dir_fd=parent_fd) != expected:
            raise RuntimeError('Local file changed before deletion')
        recovery = Path(tempfile.mkdtemp(prefix='deletion-', dir=recovery_root)) / rel
        recovery.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Atomic move; if this crosses filesystems, leave the original in place.
        os.rename(name, recovery, src_dir_fd=parent_fd)
        moved = recovery.lstat()
        if not os.path.samestat(moved, before) or not stat.S_ISREG(moved.st_mode) or read_local(recovery) != expected:
            # Keep the recovery copy; put the changed object back only if the name is still free.
            if stat.S_ISREG(moved.st_mode):
                try:
                    os.link(recovery, name, dst_dir_fd=parent_fd, follow_symlinks=False)
                except OSError:
                    pass
            raise RuntimeError(f'Local file changed during deletion; recovery copy at {str(recovery)!r}')
        print(f'Local recovery copy: {str(recovery)!r}', flush=True)


def upload(root: Path, remote: str, rel: str, expected: str, entry: CloudFile | None,
           dirs: set[str], *, dir_uids: dict[str, str] | None = None,
           state_dir: Path | None = None) -> tuple[str, CloudFile]:
    path = destination(root, rel)
    staging_root = None
    if state_dir is not None:
        staging_root = state_dir / 'staging'
        staging_root.mkdir(mode=0o700, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='proton-sync-upload-', dir=staging_root) as tmp:
        staged = Path(tmp) / path.name
        if read_local(path, staged) != expected:
            raise RuntimeError('Local file changed during scan')
        parent = ''
        for part in rel.split('/')[:-1]:
            child = f'{parent}/{part}' if parent else part
            if child not in dirs:
                created = proton('create-folder', f'{remote}/{parent}' if parent else remote, part)
                dirs.add(child)
                if dir_uids is not None and isinstance(created, dict) and isinstance(created.get('uid'), str) and created['uid']:
                    dir_uids[child] = created['uid']
            parent = child
        if entry is not None and cloud_file(proton('info', f'{remote}/{rel}')) != entry:
            raise RuntimeError('Drive file changed during scan')
        # An empty revision selects create-only, never overwrite a concurrent creation.
        checked_transfer('upload', f'{remote}/{parent}' if parent else remote, str(staged), expected,
                         entry.uid if entry else '', entry.revision if entry else '')
        after = cloud_file(proton('info', f'{remote}/{rel}'))
        if after.sha1 != expected:
            raise RuntimeError('Drive did not confirm the uploaded checksum')
        return expected, after


def download(root: Path, remote: str, rel: str, expected: str | None, entry: CloudFile,
             state_dir: Path) -> tuple[str, CloudFile]:
    path = destination(root, rel, create=True)
    with tempfile.TemporaryDirectory(prefix='.proton-sync-', dir=path.parent) as tmp:
        staged = Path(tmp) / path.name
        checked_transfer('download', f'{remote}/{rel}', str(staged), entry.revision)
        digest = read_local(staged)
        if digest is None or (entry.sha1 and digest != entry.sha1):
            raise RuntimeError('Downloaded file missing or checksum differs')
        if cloud_file(proton('info', f'{remote}/{rel}')) != entry:
            raise RuntimeError('Drive file changed during download')
        if expected is None:
            os.link(staged, path)  # No clobber, including symlinks and unscanned files.
        else:
            backups = state_dir / 'backups'
            backups.mkdir(exist_ok=True)
            backup_dir = Path(tempfile.mkdtemp(prefix='previous-', dir=backups))
            backup = backup_dir / path.name
            if read_local(path, backup) != expected or read_local(path) != expected:
                raise RuntimeError('Local file changed during download')
            os.chmod(staged, stat.S_IMODE(path.stat().st_mode) & 0o777)
            os.replace(staged, path)
        return digest, entry


_ERE_SPECIAL = frozenset('.^$+(){}|\\')


def _glob_to_ere(pattern: str) -> str:
    """Convert a validated basename shell glob into a single-component POSIX ERE."""
    out: list[str] = []
    i = 0
    n = len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == '*':
            out.append('[^/]*')
        elif ch == '?':
            out.append('[^/]')
        elif ch == '[':
            j = i + 1
            neg = False
            if j < n and pattern[j] == '!':
                neg = True
                j += 1
            if j < n and pattern[j] == ']':
                j += 1
            end = pattern.find(']', j)
            if end < 0:
                out.append(r'\[')
            else:
                body = pattern[i + 1 + (1 if neg else 0):end]
                if neg:
                    prefix = ']' if body.startswith(']') else ''
                    rest = body[1:] if prefix else body
                    if rest.startswith('-'):
                        rest = rest[1:] + '-'
                    out.append(f'[^{prefix}/{rest}]')
                elif body == '^':
                    out.append(r'\^')
                elif body.startswith('^'):
                    out.append(f'([{body[1:]}]|\\^)')
                else:
                    out.append(f'[{body}]')
                i = end
        elif ch in _ERE_SPECIAL:
            out.append('\\' + ch)
        else:
            out.append(ch)
        i += 1
    return ''.join(out)


def _escape_ere(text: str) -> str:
    return ''.join('\\' + ch if ch in _ERE_SPECIAL or ch in '*?[]' else ch for ch in text)


def _watcher_exclude_regex(folder: Path, ignore_patterns: tuple[str, ...] = (), *,
                           replace_defaults: bool = False) -> str:
    if replace_defaults:
        active = (*INTERNAL_PATTERNS, *ignore_patterns)
    else:
        active = (*sorted(DIRS), *PATTERNS, *ignore_patterns)
    seen: set[str] = set()
    parts: list[str] = []
    for pat in active:
        if pat not in seen:
            seen.add(pat)
            parts.append(_glob_to_ere(pat))
    root_ere = _escape_ere(str(folder).rstrip('/'))
    return fr'^{root_ere}(/.+)?/({"|".join(parts)})(/|$)'


@contextlib.contextmanager
def local_watcher(folder: Path, enabled: bool, ignore_patterns: tuple[str, ...] = (), *, replace_defaults: bool = False):
    executable = shutil.which('inotifywait') if enabled else None
    if executable is None:
        yield None
        return
    # Only wake reconciliation; event paths are never used as transfer inputs.
    watcher = subprocess.Popen([executable, '--monitor', '--recursive', '--quiet', '--format', '%w%f',
                                '--exclude', _watcher_exclude_regex(folder, ignore_patterns, replace_defaults=replace_defaults),
                                '--event', 'close_write,create,delete,move', '--', str(folder)],
                               stdout=subprocess.PIPE)
    try:
        yield watcher.stdout
    finally:
        watcher.terminate()
        try:
            watcher.wait(timeout=2)
        except subprocess.TimeoutExpired:
            watcher.kill()
            watcher.wait()
        watcher.stdout.close()


def _event_rel_path(raw_line: bytes, folder: Path, root_resolved: Path) -> str | None:
    line = os.fsdecode(raw_line).rstrip('/')
    try:
        return Path(line).relative_to(folder).as_posix()
    except ValueError:
        try:
            return Path(line).relative_to(root_resolved).as_posix()
        except ValueError:
            return None


def drain_self_events(events, folder: Path, local_writes: dict[str, tuple[int, int] | str | None],
                      ignore_patterns: tuple[str, ...] = (), *, replace_defaults: bool = False) -> bool:
    """Drain queued inotifywait lines after sync; return True if any external change was observed."""
    if events is None or events.closed or not local_writes:
        return False
    buf = b''
    deadline = time.monotonic() + 0.2
    wait = 0.05
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        if not select.select([events], [], [], min(wait, remaining))[0]:
            break
        chunk = os.read(events.fileno(), 65536)
        if not chunk:
            events.close()
            break
        buf += chunk
        wait = 0.02
    if not buf:
        return False
    if not buf.endswith(b'\n'):
        return True
    root_resolved = folder.resolve()
    for raw_line in buf.splitlines():
        rel = _event_rel_path(raw_line, folder, root_resolved)
        if rel is None:
            return True
        if rel == '.':
            continue
        if ignored_path(rel, ignore_patterns, replace_defaults=replace_defaults):
            continue
        if rel not in local_writes:
            return True
        expected = local_writes[rel]
        target = folder / rel
        if expected is None:
            if target.exists() or target.is_symlink():
                return True
        elif expected == 'dir':
            if not target.is_dir() or target.is_symlink():
                return True
        else:
            try:
                st = target.lstat()
            except OSError:
                return True
            if not stat.S_ISREG(st.st_mode) or (st.st_mtime_ns, st.st_size) != expected:
                return True
    return False


def wait_for_local_change(events, interval: float, folder: Path | None = None,
                          ignore_patterns: tuple[str, ...] = (), *, replace_defaults: bool = False) -> bool:
    if events is None or events.closed:
        time.sleep(interval)
        return False
    end = time.monotonic() + interval
    root_resolved = folder.resolve() if folder is not None else None
    while True:
        remaining = max(0.0, end - time.monotonic())
        if not select.select([events], [], [], remaining)[0]:
            return False
        chunk = os.read(events.fileno(), 65536)
        if not chunk:
            events.close()  # Watcher exited; future waits use timers without spinning.
            return False
        if folder is not None and chunk.endswith(b'\n'):
            saw_tracked = False
            for raw_line in chunk.splitlines():
                rel = _event_rel_path(raw_line, folder, root_resolved)
                if rel is None or (rel != '.' and not ignored_path(rel, ignore_patterns, replace_defaults=replace_defaults)):
                    saw_tracked = True
                    break
            if not saw_tracked:
                if time.monotonic() >= end:
                    return False
                continue
        break
    # Coalesce a burst but don't postpone indefinitely for a busy folder.
    deadline = time.monotonic() + 4
    while time.monotonic() < deadline:
        if not select.select([events], [], [], min(1, max(0, deadline - time.monotonic())))[0]:
            break
        if not os.read(events.fileno(), 65536):
            events.close()
            break
    return True


_default_wait_for_local_change = wait_for_local_change


def valid_checkpoint(value: object) -> bool:
    return isinstance(value, dict) and all(
        isinstance(value.get(key), str) and EVENT_ID.fullmatch(value[key]) for key in ('scope', 'cursor')
    )


def poll_drive(checkpoint: dict | None) -> tuple[dict, bool]:
    scope, cursor = (checkpoint['scope'], checkpoint['cursor']) if checkpoint else ('', '')
    result = proton('events', scope, cursor, timeout=16)
    if not valid_checkpoint(result) or not isinstance(result.get('changed'), bool):
        raise RuntimeError('Drive returned an invalid event checkpoint')
    next_checkpoint = {key: result[key] for key in ('scope', 'cursor')}
    return next_checkpoint, result['changed'] or next_checkpoint != checkpoint


_default_poll_drive = poll_drive


@contextlib.contextmanager
def _watch_cycle_session():
    if proton is not _default_proton or poll_drive is not _default_poll_drive or sync is not _default_sync:
        yield
        return
    with proton_session():
        yield


def watch_sync(folder: Path, remote: str, state_dir: Path, propagate_deletions: bool, interval: int, events,
               ignore_patterns: tuple[str, ...] = (), *, replace_defaults: bool = False,
               resolve_conflicts: bool = False) -> None:
    index = state_dir / 'index.json'
    checkpoint = _load_json(index).get('driveEvents') if index.exists() else None
    if not valid_checkpoint(checkpoint):
        checkpoint = None
    _release_unused_memory()
    next_poll = next_scan = 0.0
    poll_delay = EVENT_INTERVAL
    event_failures = 0
    event_outage = False
    dirty = True
    status = 'checking'
    shown_status = None

    def publish_status():
        nonlocal shown_status
        value = (status, event_outage)
        if value != shown_status:
            print('@protondrivesync ' + json.dumps(_status_payload(remote, status, periodicFallback=event_outage)), flush=True)
            shown_status = value

    publish_status()
    while True:
        now = time.monotonic()
        candidate = None
        sync_failed = False
        if now >= next_poll or dirty or now >= next_scan:
            with _watch_cycle_session():
                if now >= next_poll:
                    try:
                        # After repeated failures, an invalid server cursor must not
                        # leave us on fallback forever. Bootstrap before a full scan.
                        candidate, changed = poll_drive(None if event_failures >= 2 else checkpoint)
                    except PASS_ERRORS as exc:
                        event_failures += 1
                        if not event_outage:
                            print(f'Drive events unavailable; using periodic scans: {exc}', file=sys.stderr, flush=True)
                        event_outage = True
                        poll_delay = min(poll_delay * 2, 300)
                    else:
                        if event_outage:
                            print('Drive events reconnected.', flush=True)
                        event_outage = False
                        event_failures = 0
                        poll_delay = EVENT_INTERVAL
                        dirty |= changed
                    next_poll = time.monotonic() + poll_delay
                if dirty or time.monotonic() >= next_scan:
                    status = 'checking'
                    publish_status()
                    local_writes: dict[str, tuple[int, int] | str | None] = {}
                    try:
                        sync_kwargs = {
                            'preview': False,
                            'propagate_deletions': propagate_deletions,
                            'event_checkpoint': candidate,
                            'ignore_patterns': ignore_patterns,
                            'replace_defaults': replace_defaults,
                            'resolve_conflicts': resolve_conflicts,
                        }
                        if sync is _default_sync:
                            sync_kwargs['local_writes'] = local_writes
                        held = sync(folder, remote, state_dir, **sync_kwargs)
                    except PASS_ERRORS as exc:
                        print(f'Sync stopped for this pass: {exc}', file=sys.stderr, flush=True)
                        status = 'retrying'
                        publish_status()
                        sync_failed = True
                    else:
                        if candidate is not None:
                            checkpoint = candidate
                        dirty = drain_self_events(events, folder, local_writes, ignore_patterns,
                                                  replace_defaults=replace_defaults)
                        status = 'held' if held else 'current'
                        next_scan = time.monotonic() + interval
        if sync_failed:
            # Avoid retry loops from our own filesystem writes or a replayed event.
            _release_unused_memory()
            time.sleep(min(interval, EVENT_INTERVAL))
            dirty = True
            continue
        publish_status()
        if not dirty:
            _release_unused_memory()
            delay = max(0, min(next_poll, next_scan) - time.monotonic())
            if wait_for_local_change is _default_wait_for_local_change:
                dirty = wait_for_local_change(events, delay, folder, ignore_patterns,
                                              replace_defaults=replace_defaults)
            else:
                dirty = wait_for_local_change(events, delay)


def main() -> int:
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['login', 'auth-check', 'preview', 'once', 'watch'])
    parser.add_argument('folder', nargs='?', help='local folder; omit to open the folder picker')
    parser.add_argument('--remote', help='Drive folder; defaults to /my-files/<local folder name>')
    parser.add_argument('--pair-file', type=Path, help='load the saved desktop folder pair')
    parser.add_argument('--interval', default=120, type=int, help='seconds between watch scans (minimum 30)')
    parser.add_argument('--propagate-deletions', action='store_true', help='move deleted synced files to recoverable storage')
    parser.add_argument('--resolve-conflicts', action='store_true', help='save local edits as a conflict copy and keep the Drive version')
    parser.add_argument('--ignore-pattern', action='append', default=[], help='basename glob; repeat for multiple patterns')
    parser.add_argument('--replace-default-ignores', action='store_true', help='use only the supplied ignore patterns instead of built-in defaults')
    args = parser.parse_args()
    propagate_deletions = args.propagate_deletions
    replace_defaults = args.replace_default_ignores
    resolve_conflicts = args.resolve_conflicts
    if args.command == 'login':
        result = proton('login', timeout=620)
        return 0 if isinstance(result, dict) and result.get('signedIn') is True else 1
    if args.command == 'auth-check':
        try:
            info = proton('info', ROOT, timeout=15)
        except SessionBusy:
            return 75
        return 0 if isinstance(info, dict) and info.get('type') == 'folder' and info.get('uid') else 1
    if args.interval < 30:
        parser.error('--interval must be at least 30 seconds')
    selected = args.folder
    try:
        ignore_patterns = validate_ignore_patterns(args.ignore_pattern)
    except ValueError as exc:
        parser.error(str(exc))
    if args.pair_file:
        if args.ignore_pattern or args.replace_default_ignores:
            parser.error('--ignore-pattern and --replace-default-ignores cannot be combined with --pair-file')
        if selected is not None or args.remote is not None:
            parser.error('--pair-file replaces the folder and --remote options')
        pair = json.loads(args.pair_file.read_text())
        if not isinstance(pair, dict):
            parser.error('pair file must contain an object')
        try:
            ignore_patterns = validate_ignore_patterns(pair.get('ignorePatterns', []))
        except ValueError as exc:
            parser.error(str(exc))
        selected, args.remote = pair['folder'], pair['remote']
        propagate_deletions = propagate_deletions or pair.get('propagateDeletions') is True
        replace_defaults = pair.get('replaceDefaultIgnores') is True
        resolve_conflicts = resolve_conflicts or pair.get('resolveConflicts') is True
    if selected is None:
        result = subprocess.run(['zenity', '--file-selection', '--directory', '--title=Choose folder to sync with Proton Drive'],
                                text=True, stdout=subprocess.PIPE)
        if result.returncode:
            return result.returncode
        selected = result.stdout.removesuffix('\n')
    folder = Path(selected).expanduser().resolve(strict=True)
    remote = args.remote or f'{ROOT}/{folder.name}'
    if not folder.is_dir() or folder in (Path('/'), Path.home()) or not remote.startswith(ROOT + '/') or not all(
        valid_component(part) and part == part.strip() for part in remote[len(ROOT) + 1:].split('/')
    ):
        parser.error('choose a local subfolder and a Drive folder under /my-files')
    state_root = Path(os.environ.get('XDG_STATE_HOME') or Path.home() / '.local/state') / 'proton-folder-sync'
    if state_root.resolve().is_relative_to(folder):
        parser.error('the local folder cannot contain the sync state directory')
    state_dir = state_root / hashlib.sha256(json.dumps([str(folder), remote]).encode()).hexdigest()
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (state_dir / 'lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError('This folder pair is already running') from None
        if args.command == 'watch':
            with local_watcher(folder, True, ignore_patterns, replace_defaults=replace_defaults) as events:
                watch_sync(folder, remote, state_dir, propagate_deletions, args.interval, events,
                           ignore_patterns, replace_defaults=replace_defaults, resolve_conflicts=resolve_conflicts)
        else:
            try:
                sync(folder, remote, state_dir, preview=args.command == 'preview',
                     propagate_deletions=propagate_deletions, ignore_patterns=ignore_patterns,
                     replace_defaults=replace_defaults, resolve_conflicts=resolve_conflicts)
            except PASS_ERRORS as exc:
                print(f'Sync stopped for this pass: {exc}', file=sys.stderr, flush=True)
                return 1
    return 0


if __name__ == '__main__':
    os.umask(0o077)
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
    except (OSError, RuntimeError) as exc:
        sys.exit(str(exc))
