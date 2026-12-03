# ProtonDriveSync

[![GitHub release](https://img.shields.io/github/v/release/jukefr/ProtonDriveSync?style=flat-square&logo=github)](https://github.com/jukefr/ProtonDriveSync/releases)
[![Downloads](https://img.shields.io/github/downloads/jukefr/ProtonDriveSync/total?style=flat-square&logo=github)](https://github.com/jukefr/ProtonDriveSync/releases)
![Linux](https://img.shields.io/badge/Platform-Linux-FCC624?style=flat-square&logo=linux&logoColor=black)
[![License](https://img.shields.io/badge/license-GPL--3.0-blue?style=flat-square)](https://github.com/jukefr/ProtonDriveSync/blob/main/LICENSE)
[![Ko-fi](https://img.shields.io/badge/Ko--fi-Support-FF5E5B?style=flat-square&logo=ko-fi&logoColor=white)](https://ko-fi.com/cmoswipe)

ProtonDriveSync is an unofficial Linux desktop app that keeps one local folder in sync with one folder in Proton Drive's My files. It gives you a Dropbox-style workflow: browser sign-in, a taskbar status icon, a live activity window with private Drive links, and a background systemd user service.

It bundles the pinned [Proton Drive SDK](https://github.com/ProtonDriveApps/sdk) into a standalone helper binary and stores its own session in your desktop Secret Service keyring. You do not need rclone, the separate Proton Drive CLI, or a standalone Node/Bun runtime once the package is installed.

<p align="center">
  <img src="docs/preview.png" alt="ProtonDriveSync taskbar popover on Linux desktop" width="820">
</p>

## Install

Download the latest release from [GitHub Releases](https://github.com/jukefr/ProtonDriveSync/releases):

- Arch Linux:
  ```sh
  sudo pacman -U protondrivesync-0.4.3-1-x86_64.pkg.tar.zst
  ```
- Debian / Ubuntu:
  ```sh
  sudo apt install ./protondrivesync_0.4.3_amd64.deb
  ```
- AppImage (bundles Qt 6 libraries and QML modules; requires `python3`, `systemd`, `libsecret`, `xdg-desktop-portal`, and `xdg-utils` on the host; keep the AppImage at a stable path because Start sync registers `~/.config/systemd/user/protondrivesync.service` pointing to it):
  ```sh
  chmod +x ProtonDriveSync-0.4.3-x86_64.AppImage
  ./ProtonDriveSync-0.4.3-x86_64.AppImage
  ```
- Generic Linux tarball:
  ```sh
  tar -xzf protondrivesync-0.4.3-linux-x86_64.tar.gz
  cd protondrivesync-0.4.3-linux-x86_64
  sudo ./install.sh
  ```

Install `gnome-keyring` (or another Secret Service provider) for session storage and `inotify-tools` for instant local change detection.

### Build from source

Building requires `bun`, `qmake6`, `g++`, and `make`:

```sh
git clone --recursive https://github.com/jukefr/ProtonDriveSync.git
cd ProtonDriveSync
./bin/install
```

You can also build standalone release packages locally with `./bin/build-deb`, `./bin/build-appimage`, and `./bin/build-tarball`. Note that `./bin/build-deb` and `./bin/build-tarball` link against the build host's Qt 6 version, so build `.deb` packages on the target Debian/Ubuntu release (or use the AppImage, which bundles Qt 6).

## First-time setup

1. Open ProtonDriveSync from your app launcher. On future logins, the taskbar tray icon starts automatically via `/etc/xdg/autostart/protondrivesync-tray.desktop`.
2. Open Config, click Sign in, and finish signing in through your browser. Existing Proton CLI sessions are not imported.
3. Pick a local folder and enter a Drive folder path under My files, such as `Projects` or `Work/Projects`. Click Preview to inspect what will sync. If the final Drive folder does not exist yet (and its parent does), Preview lists the planned creation and Start sync creates it. Try a small test folder before pointing it at your main workspace.
4. Click Start sync to enable and start the background user service (`protondrivesync.service`).

## Everyday use

Once a folder pair is saved, the app opens on the Activity view. It shows the current sync state, a progress bar while files are transferring, quick buttons to open your local folder or Proton Drive in the browser, and recent file activity. Clicking any row marked `↗` opens that item in Proton Drive (you need to be signed into the same Proton account in your browser). Use Details to inspect the raw sync log.

Closing the window hides it to the taskbar tray icon while syncing continues in the background. Left-click the tray icon to reopen the window, or right-click it for quick actions (open local folder, open Proton Drive, pause or resume sync, or quit the tray app). Quitting the tray app does not stop `protondrivesync.service`; use Pause sync when you want to stop syncing, and Resume sync to start an unchanged saved pair again without re-previewing. Changing folders, ignore patterns, or deletion settings requires a fresh Preview before starting.

## How syncing works

- Local changes trigger a scan right away when `inotify-tools` is installed. Remote changes are polled from the Proton Drive volume event feed about every 30 seconds, with a 2-minute full-scan safety fallback.
- Additions, single-side edits, unambiguous file renames and moves, and empty directories sync in both directions. Transfers run up to 6 files in parallel, and remote folder scans run up to 8 folders in parallel with bounded in-memory SDK caches.
- Downloads are staged in temporary directories and verified by SHA-1 before replacing local files. Replaced local files are backed up under `~/.local/state/proton-folder-sync` (or `$XDG_STATE_HOME`). Backups are not pruned automatically.
- Symlinks and Proton-native Docs/Sheets are skipped. There are no online-only virtual files, FUSE mounts, or file-manager emblem badges.

## Deletions and conflicts

Sync file deletions both ways is on by default for new folder pairs. With sync paused, you can toggle it in Config, preview the plan, and start again.

- Local file deletions move the Drive copy to Drive Trash. Drive deletions (including deleting a non-empty folder on Proton Drive web) remove the local file only after confirming the matching item or its trashed parent hierarchy in Drive Trash, and move the local copy into recovery storage under `~/.local/state/proton-folder-sync` (inside the pair's `deleted/` folder). Activity Details prints the exact recovery path. If recovery is on another filesystem, the app leaves the original file alone and reports an error.
- A single pass will never apply more than 25 file deletions. Non-empty directories are never recursively deleted; empty previously synced directories are removed only when confirmed empty (and confirmed in Drive Trash for remote deletions).
- If a file is permanently deleted in Drive before the app sees it in Trash, or if a deletion is interrupted, the surviving copy is held for review. Restoring a deleted file on either side syncs it back as a new file.
- When both sides edit the same file differently, the app keeps both versions: it saves your local edit as a conflict copy next to the file (for example `notes (conflict 2026-11-30).txt`), downloads the Drive version to the original path, and uploads the conflict copy so both sides stay in sync.
- When one side edits a file and the other side deletes it, the edited copy wins and is restored automatically. File-vs-folder conflicts stay untouched and appear in Activity.

## Ignore patterns

With sync paused, edit the Ignore patterns box in Config (one pattern per line), then run Preview before starting. Default exclusions for development caches (`.git`, `node_modules`, `.venv`, `__pycache__`, `.cache`), common credential files (`.env`, `*.pem`, `*.key`, `*.kdbx`, `id_ed25519`), and browser or office temporary files (`*.crdownload`, `*.part`, `*.tmp`, `~$*`, `.~*`) are pre-filled so you can edit, remove, or restore them with Reset defaults. Internal staging paths (`.proton-sync-*`) always stay excluded.

Patterns are case-sensitive shell globs matched against individual file and folder names anywhere in the pair, on both sides (for example `*.log` or `build`). They are not full path patterns or `.gitignore` rules. Ignoring a path does not delete either copy. If you later re-include a previously synced file that disappeared on one side while ignored, the app holds the surviving copy for review instead of deleting it; if both copies exist and differ, the desktop app keeps both via a conflict copy instead of overwriting either version.

The default exclusions are not a complete secret scanner. Keep your desktop keyring unlocked while syncing, and check `journalctl --user -u protondrivesync.service` if something looks stuck. Run the offline test suite with `./bin/test`.

## Design references

See [the macOS sync review](docs/macos-sync-review.md) for how the official Proton Drive macOS client handles event cursors and recovery, and what carries over to Linux.

[DonnieDice's ProtonDrive Linux](https://github.com/DonnieDice/protondrive-linux/blob/main/docs/sync/live-sync-module.md) uses a similar watcher-plus-scan pattern with SQLite metadata. ProtonDriveSync tracks SHA-1 and Drive revision baselines in a private JSON snapshot instead of a time-based suppression window. No code was taken from that project.

## Support

If you find ProtonDriveSync useful, you can support development on [Ko-fi](https://ko-fi.com/cmoswipe).

## License

ProtonDriveSync is licensed under the GNU General Public License v3.0 or later ([LICENSE](LICENSE)). The bundled [Proton Drive SDK](https://github.com/ProtonDriveApps/sdk) is licensed under the MIT License.

Proton Drive is a trademark of Proton AG. This app is unofficial and is not affiliated with Proton AG.
