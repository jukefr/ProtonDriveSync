# ProtonDriveSync

ProtonDriveSync is an unofficial Linux desktop app that keeps one local folder in sync with one folder in Proton Drive's My files. It gives you a Dropbox-style workflow: browser sign-in, a taskbar status icon, a live activity window with private Drive links, and a background systemd user service.

It bundles the pinned [Proton Drive SDK](https://github.com/ProtonDriveApps/sdk) into a standalone helper binary and stores its own session in your desktop Secret Service keyring. You do not need rclone, the separate Proton Drive CLI, or a standalone Node/Bun runtime once the package is installed.

## Install and set up

1. Clone this repository and initialize the SDK submodule:
   ```sh
   git submodule update --init --recursive
   ```
   Building requires `bun`, `qmake6`, `g++`, and `make`.
2. Build and install the Arch package:
   ```sh
   ./bin/install
   ```
   Runtime dependencies are `qt6-declarative`, `python`, `systemd`, `xdg-desktop-portal`, `xdg-utils`, and `libsecret`. Install `gnome-keyring` (or another Secret Service provider) for session storage and `inotify-tools` for instant local change detection.
3. Open ProtonDriveSync from your app launcher. On future logins, the taskbar tray icon starts automatically via `/etc/xdg/autostart/protondrivesync-tray.desktop`.
4. Open Config, click Sign in, and finish signing in through your browser. Existing Proton CLI sessions are not imported.
5. Pick a local folder and enter a Drive folder path under My files, such as `Projects` or `Work/Projects`. Click Preview to inspect what will sync. If the final Drive folder does not exist yet (and its parent does), Preview lists the planned creation and Start sync creates it. Try a small test folder before pointing it at your main workspace.
6. Click Start sync to enable and start the background user service (`protondrivesync.service`).

## Everyday use

Once a folder pair is saved, the app opens on the Activity view. It shows the current sync state, a progress bar while files are transferring, quick buttons to open your local folder or Proton Drive in the browser, and recent file activity. Clicking any row marked `↗` opens that item in Proton Drive (you need to be signed into the same Proton account in your browser). Use Details to inspect the raw sync log.

Closing the window hides it to the taskbar tray icon while syncing continues in the background. Left-click the tray icon to reopen the window, or right-click it for quick actions (open local folder, open Proton Drive, pause or resume sync, or quit the tray app). Quitting the tray app does not stop `protondrivesync.service`; use Pause sync when you want to stop syncing.

## How syncing works

- Local changes trigger a scan right away when `inotify-tools` is installed. Remote changes are polled from the Proton Drive volume event feed about every 30 seconds, with a 2-minute full-scan safety fallback.
- Additions, single-side edits, unambiguous file renames and moves, and empty directories sync in both directions. Transfers run up to 6 files in parallel, and remote folder scans run up to 16 folders in parallel.
- Downloads are staged in temporary directories and verified by SHA-1 before replacing local files. Replaced local files are backed up under `~/.local/state/proton-folder-sync` (or `$XDG_STATE_HOME`). Backups are not pruned automatically.
- Symlinks and Proton-native Docs/Sheets are skipped. There are no online-only virtual files, FUSE mounts, or file-manager emblem badges.

## Deletions and conflicts

Sync file deletions both ways is on by default for new folder pairs. With sync paused, you can toggle it in Config, preview the plan, and start again.

- Local file deletions move the Drive copy to Drive Trash. Drive deletions remove the local file only after confirming the matching file ID in Drive Trash, and move the local copy into recovery storage under `~/.local/state/proton-folder-sync` (inside the pair's `deleted/` folder). Activity Details prints the exact recovery path. If recovery is on another filesystem, the app leaves the original file alone and reports an error.
- A single pass will never apply more than 25 file deletions. Non-empty directories are never recursively deleted; empty previously synced directories are removed only when confirmed empty (and confirmed in Drive Trash for remote deletions).
- If a file is permanently deleted in Drive before the app sees it in Trash, or if a deletion is interrupted, the surviving copy is held for review. Restoring a deleted file on either side syncs it back as a new file.
- When both sides edit the same file differently, the app keeps both versions: it saves your local edit as a conflict copy next to the file (for example `notes (conflict 2026-11-30).txt`), downloads the Drive version to the original path, and uploads the conflict copy so both sides stay in sync.
- When one side edits a file and the other side deletes it, the edited copy wins and is restored automatically. File-vs-folder conflicts stay untouched and appear in Activity.

## Ignore patterns

With sync paused, edit the Ignore patterns box in Config (one pattern per line), then run Preview before starting. Default exclusions for development caches (`.git`, `node_modules`, `.venv`, `__pycache__`, `.cache`), common credential files (`.env`, `*.pem`, `*.key`, `*.kdbx`, `id_ed25519`), and browser or office temporary files (`*.crdownload`, `*.part`, `*.tmp`, `~$*`, `.~*`) are pre-filled so you can edit, remove, or restore them with Reset defaults. Internal staging paths (`.proton-sync-*`) always stay excluded.

Patterns are case-sensitive shell globs matched against individual file and folder names anywhere in the pair, on both sides (for example `*.log` or `build`). They are not full path patterns or `.gitignore` rules. Ignoring a path does not delete either copy. If you later re-include a previously synced file whose copies no longer match, the app holds it for review instead of overwriting or deleting it.

The default exclusions are not a complete secret scanner. Keep your desktop keyring unlocked while syncing, and check `journalctl --user -u protondrivesync.service` if something looks stuck. Run the offline test suite with `./bin/test`.

## Design references

See [the macOS sync review](docs/macos-sync-review.md) for how the official Proton Drive macOS client handles event cursors and recovery, and what carries over to Linux.

[DonnieDice's ProtonDrive Linux](https://github.com/DonnieDice/protondrive-linux/blob/main/docs/sync/live-sync-module.md) uses a similar watcher-plus-scan pattern with SQLite metadata. ProtonDriveSync tracks SHA-1 and Drive revision baselines in a private JSON snapshot instead of a time-based suppression window. No code was taken from that project.
