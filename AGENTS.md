# Instructions for working on ProtonDriveSync

## Project and intent

ProtonDriveSync is an unofficial Linux desktop app that syncs one local folder with one folder under Proton Drive's My files in both directions. The goal is a straightforward Dropbox-like experience: browser sign-in, folder selection, a live Activity feed with clickable private Drive links, a taskbar tray icon with sync status, and a background user service. Focus on improving the existing folder sync; do not add photos, computer backup, online-only virtual files, FUSE mounts, or sharing unless asked.

The repository lives at `/home/user/Projects/protondrivesync` (it was moved from `/home/user/Work/protondrivesync`; do not use the old path). Read `README.md` and `docs/macos-sync-review.md` before changing sync behavior. Keep the Config text button in the header without a cogwheel, and keep the UI app-neutral with no Omarchy branding.

## Architecture

- `proton_folder_sync.py`: local scanner with `(mtime_ns, size)` SHA-1 stat caching (`localCache`), two-way reconciliation, 1-to-1 move/rename detection, conflict-copy and edit-vs-delete resolution, bidirectional empty-directory sync, Drive event polling, and safe deletion logic. Uses Python's standard library SHA-1, not rclone.
- `src/drive-sdk.ts`: bundled Bun helper over the official Proton Drive JavaScript SDK, pinned as the `vendor/proton-drive-sdk` Git submodule (commit `9071ff8b54abfd76d7f125ac8aa3faf51ffc3abf`). Initialize with `git submodule update --init --recursive`. Supports one-shot commands plus a persistent `serve` JSON-lines mode with direct-UID operations and in-process `batch` concurrency (16 for remote folder scans, 6 for file uploads and downloads, matching `mac-drive`). Do not replace the official SDK with undocumented raw APIs or require rclone or the separate Proton CLI without discussing the tradeoff.
- `src/backend.h`, `src/backend.cpp`, `src/tray.h`, `src/tray.cpp`, `src/Main.qml`, `src/main.cpp`: Qt Quick + Qt Widgets desktop app. Activity is the default view for a saved pair and shows live transfer progress and full recent journal history. Background timer refreshes use `m_refreshing` so they never flicker `m_busy` or drop user clicks. `TrayController` draws dynamic status icons (including a radial progress arc) and hides the window to the tray on close. Single-instance activation uses D-Bus (`org.protondrivesync.App`).
- `pkgbuild/`: Arch `PKGBUILD`, desktop launcher, XDG tray autostart (`protondrivesync-tray.desktop`), and `protondrivesync.service` user unit. `bin/build`, `bin/test`, and `bin/install` wrap the build, test, and packaging steps.
- The SDK helper stores its session in the desktop Secret Service keyring, separate from the official CLI. Never log or request passwords, tokens, sign-in URLs, or keyring contents. Cross-process SDK calls are serialized with `session.lock` (bounded 10s wait) to prevent token-refresh races; concurrent transfers happen only inside one `serve` process sharing one `httpClient`. Preserve this lock invariant.

## Sync safety invariants

This app modifies real local files and real Proton Drive data. Do not start sync, change the user's saved pair, toggle deletions, or make live Drive mutations just to test without explicit user authorization. Preview is read-only. Use isolated mocks and temporary directories for tests, and state clearly when live behavior has not been tested.

- Scans compare per-file local SHA-1 against remote UID/revision baselines. The local `(mtime_ns, size)` cache skips re-hashing unchanged files older than 2 seconds, while every actual upload, move, or local deletion re-verifies SHA-1 from disk. The SDK has no atomic compare-and-swap; keep concurrent-write caveats accurate.
- In the desktop app, `propagateDeletions`, `resolveConflicts`, and `replaceDefaultIgnores` default to `true` in `pair.json`, while the low-level CLI flags stay opt-in so existing tests and CLI defaults stay conservative.
- Local file deletions move the Drive copy to Drive Trash. Cloud deletions remove a local file only with matching Drive Trash evidence and move it to local recovery storage (`deleted/`). Preserve pending-deletion records, identity/revision checks, the 25-file safety cap, and the rule that non-empty directories are never recursively deleted (only verified-empty previously synced directories may be removed).
- Content conflicts (`resolveConflicts`) save the local edit as a side-by-side conflict copy (`name (conflict YYYY-MM-DD).ext`), download the Drive version to the original path, and upload the conflict copy. Edit-vs-delete conflicts restore the surviving edited copy. File-vs-folder conflicts stay held for review.
- Unambiguous 1-to-1 file moves/renames propagate natively (matched by Drive UID for remote moves with no-clobber link+unlink locally, and by unique content SHA-1 for local moves via SDK `moveNodes`/`renameNode`).
- Downloads are staged and verified, with backups before replacing existing local files. Keep all protections against changed roots, symlinks, invalid path components, and files modified mid-transfer. Never silently delete backups or recovery copies.
- Local `inotifywait` events wake reconciliation; the SDK event feed is polled every 30 seconds. Remote events are hints that wake a full scan, never direct mutation instructions. Capture the cursor before scanning and persist it with the baseline only after a successful pass; retry without advancing on failure. Keep the 120-second full-scan fallback and backoff logic. See `docs/macos-sync-review.md` and derive ideas from `windows-drive`/`mac-drive` without copying GPL code.
- Default ignore patterns (development caches, common credentials, and browser/office temp and lock files) are pre-filled and editable in Config; `.proton-sync-*` always remains excluded internally. Per-pair basename globs apply symmetrically and preserve excluded baselines so re-included divergent or missing copies are held for review.

## Build and verification

From the repository root:

```sh
./bin/test
./bin/build
(cd pkgbuild && makepkg -f)
```

Install only when requested, using `./bin/install` or `pacman -U`. Keep `!strip` in `PKGBUILD` because stripping Bun's standalone binary removes its embedded program. The last installed version in this session was `protondrivesync 0.3.0-1`; check `pacman -Q protondrivesync` and `systemctl --user is-active protondrivesync.service` instead of assuming their state. Do not start or enable `protondrivesync.service` as a side effect of a build.

Watch out for Linux's 15-character `comm` truncation: `protondrivesync` and `protondrivesync-sdk` share the same 15-character `comm` name, so never run `pkill -x protondrivesync` while the sync service is active or you will kill `protondrivesync-sdk` mid-transfer.

Runtime state lives under `~/.local/state/proton-folder-sync` and `~/.local/state/protondrivesync-sdk`; pair configuration lives under `~/.config/protondrivesync`. Treat these as user data and do not reset or migrate them casually. Inspect logs with `journalctl --user -u protondrivesync.service` and redact private paths or identifiers when reporting them.

The repository currently has untracked work and a staged SDK submodule; do not discard, reset, or commit anything without the user's direction. Update this file and `README.md` whenever project behavior changes.
