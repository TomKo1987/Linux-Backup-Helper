# Linux-Backup-Helper

**Linux-Backup-Helper** is a graphical Python tool for backups and system management under Linux.  
The idea behind this project is to automatically configure a newly installed Linux system — packages, services, system files, and all the configuration you need, with a single click.

> Since this is my first project and I'm still new to programming, I'd really appreciate any feedback or suggestions. I'm still learning, so please don't expect everything to be perfect. But at least on my system, it runs very quickly and smoothly. Of course, this app was created with the help of AI, mainly using Claude.

---

## Features

- Backup and restore with a modern GUI (PyQt6)
- Supports all major Linux distributions
- Mount and unmount drives with graphical dialogs
- Package management (pacman/yay and others) with full system operations
- Samba/SMB share support with secure credential storage
- Advanced configuration options and multi-session support
- Customizable headers and layouts for different backup types
- **Scan & Verify** — scan your system and compare it against your profile
- **Dry Run** — preview backup or restore operations (new/updated/skipped files) before anything is actually copied
- **Integrity Checker** — check file by file that local backup destinations are complete and up to date
- **Mirror Mode** — optionally delete destination files that no longer exist in the source
- **Versioned Archives** — optionally keep every backup run as its own snapshot folder
- **Disk Analyzer** — scan disk usage and identify space usage
- **Dotfiles Manager** — deploy and back up dotfiles with diff view before overwriting
- **Scheduler** — automate backups via systemd user timers, with configurable interval and AC-power-only option
- **Pre/Post Hooks** — run custom scripts before and after backup steps
- **Profile Compare** — compare two backup profiles against each other
- **Backup History** — browse past backup runs, with CSV/JSON export
- **Backup Stats** — visual statistics dashboard for backup activity
- **Quick Backup** — one-click backup of individual headers from the system tray menu
- **SSH / Remote Backup Support** — copy files to and from remote hosts via SSH (rsync)
- **Firewall Settings** — configure `ufw`/`firewalld` rules from within System Manager
- System tray integration for background operation
- Theming support with multiple built-in themes
- **Multi-language UI** — English, German, French, and Spanish, switchable at runtime without restarting
- Extensive error handling and user feedback

---

## How Files are Copied and When They are Skipped

**Local copies:**
- A file is copied if the destination is missing, its size differs, or its modification time differs from the source by more than the timestamp precision of the file systems involved (in either direction, not only when the source is newer).
- A file is skipped if the size matches and the modification time is within that tolerance. If only permissions (or, when running as root, the owner) differ, the content is not copied again; the metadata is updated in place and the file is counted as copied.
- Symlinks are preserved as symlinks, hardlinks between files copied in the same run are recreated, and extended attributes and ACLs are copied along.

**SMB shares:**
- A file is copied if it is missing on the target or its size differs. If the sizes match and the remote timestamp can be read, the modification time decides as well, with a tolerance of 2 seconds.
- Uploads skip a file if the remote copy is not more than 2 seconds older than the source. Downloads skip a file only if the size matches and the timestamps are within 2 seconds.

**SSH (rsync):**
- rsync's own quick-check (size and modification time) decides what is copied.

**Always skipped:**
- Lock, cache and temporary files such as `SingletonLock`, `lockfile`, `*.sqlite-shm`, `*.tmp`, `Thumbs.db` or `.DS_Store` (matched case-insensitively, at any depth).
- Source paths that do not exist (shown with the reason *"Path does not exist — skipping"*).

SQLite side files (`-wal`, `-journal`) are **not** skipped, because they can hold data that is not yet written to the database itself. Outdated side files left next to a copied database at the destination are removed.

Skipped files are shown in the **Skipped** tab, files that are already current with the reason *"Up to date"*.

**Errors:**  
If an error occurs during copying (permission denied, network issues, etc.) the file is not copied and the error is shown in the **Errors** tab.

**Summary:**  
The summary shows the total number of processed, copied, skipped, and error files.  
The tooltip colour-codes the results: green = copied, yellow = skipped, red = errors.

---

## Mirror Mode and Versioned Archives

Both options are set per backup entry, are disabled by default and only apply to backups, never to restores.

**Mirror mode** deletes files and folders in the destination that no longer exist in the source. Excluded items and files on the skip-list are left untouched.

- Supported for local-to-local paths and for pairs with an SSH source or destination. It is not supported if SMB is involved.
- Nothing is deleted if a local source folder is missing, empty or unreadable.
- A confirmation listing the items to be deleted is shown by default. Runs without an interactive session (e.g. scheduled runs) delete nothing while this confirmation is enabled.

**Versioned archive folders** create a new subfolder named `<number> - <date> <time>` in a local destination on every run.

- Unchanged files are hardlinked to the previous version if the file system supports it, so they take no additional space.
- A limit for the number of versions to keep can be set; `0` keeps all of them.
- A run that ends with errors is kept as an incomplete version. Restore reads from the newest complete version.
- Mirror mode is ignored while this option is enabled.

---

## Scan & Verify

The **Scan & Verify** dialog (accessible from the main menu via **🔍 Scan & Verify**) consists of three tabs: **System Scan**, **Verify Profile** and **Package Diff**.

### 🔍 System Scan

Scans your currently installed system and compares the result against your active profile.

**Packages:**
- Detects all installed packages (basic and AUR on Arch, manually installed on other distros).
- Packages already tracked in the profile are shown as "already in profile" and excluded from the selection.
- System-critical packages (kernel, base, firmware, microcode) and packages managed by System Manager (e.g. yay, samba, openssh, bluetooth) are automatically excluded.
- New packages can be selected individually or all at once with **Select All New**, then added to the profile with **⬆ Add Selected to Profile**.

**Specific Packages:**
- Packages that should only be installed for a specific desktop session (e.g. KDE-only or Hyprland-only packages) can be marked as **Specific Packages**.
- Select the target session from the dropdown, tick the packages, and click **⬆ Add Selected as Specific**.
- Adding a package as Specific automatically removes it from Basic Packages if it was listed there.

**Services:**
- Active system services (SSH, Samba, Bluetooth, Firewall, CUPS, Cron, Snapd, atd) are listed with their current status.
- Services already configured in System Manager Operations are shown greyed out.
- Tick any service you want System Manager to manage, then click **⬆ Add Selected Services to Profile**.

### 📦 Package Diff

Compares the packages installed on the system with the packages tracked in your profile.

- **Installed, not in profile** lists packages that are installed but not tracked. Select them (or use **Select All New**) and click **⬆ Add Selected to Profile**.
- **In profile, not installed** lists tracked packages that are missing on the system.
- Click **🔄 Check Now** to run the comparison.

### ✅ Verify Profile

Runs a full check of your active profile against the current system state.

| Check | What is verified |
|---|---|
| **Packages** | Every package in the profile (basic, AUR, specific) is checked for installation |
| **System Files** | Source and destination of every system file entry are compared (hash for files ≤ 8 MB, mtime otherwise) |
| **Backup Entries** | Source and destination paths are checked for existence; outdated backups are flagged |
| **Services** | All services referenced in System Manager Operations are checked for active status |

Results are grouped in collapsible sections with colour-coded status icons. A summary banner at the top shows the overall result at a glance.  
Required drives that are not yet mounted are automatically detected and the user is prompted to mount them before the check runs.

**Re-run Check** reruns the verification at any time without reopening the dialog.

---

## System Manager

### Usage

1. Optionally select **System Files** — these are copied using `sudo` for root privileges (e.g. `pacman.conf`, `smb.conf` → `/etc/`).
2. Under **System Manager Operations**, choose which actions to execute. Actions run sequentially; uncheck any you want to skip.

### Package types

| Type | Description |
|---|---|
| **Basic Packages** | Installed with the default package manager of your distribution |
| **AUR Packages** | Installed from the Arch User Repository via **yay** or **paru** (selectable in the profile; the helper is installed by the *Install AUR helper* operation) |
| **Specific Packages** | Installed with the default package manager, but only when the corresponding session is detected (supports full desktop environments and window managers such as Hyprland) |

---

## Dry Run

The **🔎 Dry Run** dialog previews a backup or restore operation without copying, deleting, or modifying anything.

- Choose between **Backup Preview** (source → destination) and **Restore Preview** (destination → source) mode from the mode selector.
- Results are grouped per entry, showing files that would be **new**, **updated**, or **skipped**, with a global overview across all entries.
- Switch between backup and restore preview at any time from within the dialog without closing it.
- Useful for verifying what a run would do before committing to it, especially after changing entries or excludes.

---

## Integrity Checker

The **Integrity Checker** compares every file of each backup entry with its destination (both must be local; SMB and SSH paths are reported as not checked) and flags:

- a missing source or destination,
- files that are missing in the destination,
- files whose size, modification time or permissions differ from the source,
- items that could not be read.

Excluded items and files on the skip-list are ignored. For entries with versioned archive folders, the source is compared with the previous version. File contents are only compared if **Verify file contents (slow)** is enabled.

---

## Disk Analyzer

The **Disk Analyzer** scans a directory tree and reports disk space usage, helping identify what is consuming space before or after a backup.

---

## Dotfiles Manager

The **Dotfiles Manager** deploys tracked dotfiles from your backup into place (or backs up existing ones into your profile).

- Shows a diff before overwriting any existing file, so changes are never applied blindly.
- Supports deploying selected files individually or all at once.

---

## Scheduler

The **Scheduler** automates backups using **systemd timers** — no cron setup required.

- Choose hourly, daily, every 2 days, weekly, monthly or a custom time, and optionally restrict runs to when the system is on AC power (useful for laptops).
- The timer is installed as a systemd user timer. It can be installed, removed, or checked for its next scheduled run time directly from the dialog.
- Requires systemd.

---

## Pre/Post Hooks

Custom shell commands can be configured to run **before** and/or **after** a backup:

- Hooks run sequentially in the order listed and can be reordered.
- If a "before" hook fails, the backup of that entry is aborted by default (configurable). "After" hooks also run after a failed "before" hook, and their failures are only logged.

---

## Profile Compare

The **Profile Compare** dialog compares two backup profiles side by side — packages, system files, backup entries, and services — highlighting what differs between them. Useful when maintaining multiple machine profiles or checking drift after manual changes.

---

## Backup History & Stats

- **History** — every backup run is logged and browsable afterward, with the ability to export the log as CSV or JSON.
- **Backup Stats** — a visual dashboard summarising backup activity over time (files copied, skipped, errors, run durations).

---

## SSH / Remote Backup Support

Linux-Backup-Helper can copy files to and from a remote host over SSH, using `rsync` as the transfer engine. Source and/or destination paths can be given as a standard SSH/rsync target:

```
host:/rest-of-path
```
or
```
ssh://user@host/rest-of-path
```

**Example:**
```
192.168.0.53:/home/user/data
```

### Requirements for SSH support

- `rsync` must be installed locally. The `install.sh` script will ask you whether to install it.
- Connections run non-interactively, so key-based or agent-based login must already be set up.
- An SSH client must be installed (rsync uses it as transport).
- New SSH host keys are trusted automatically on first connection (`StrictHostKeyChecking=accept-new`); if a host's key later changes, the connection is refused rather than silently accepted, protecting against man-in-the-middle attacks after the first successful connection.

---

## Firewall Settings

System Manager can configure a basic firewall (`ufw` or `firewalld`) as part of setting up a new system, based on a list of custom allow/deny rules you define.

- **Default policy:** incoming traffic is denied by default, outgoing traffic is allowed by default; your custom rules are then applied on top.
- **Built-in SSH-lockout protection:** if none of your rules explicitly allow incoming SSH (port 22), a rule allowing it is added automatically before the firewall is enabled, so that applying a fresh configuration over an SSH session cannot lock you out. This still applies even if you don't intend to use SSH — you can remove the auto-added rule afterwards once you've confirmed access another way.
- Requires `ufw` or `firewalld` to be installed (see Requirements).

---

## Samba / SMB Support

Linux-Backup-Helper can copy files to and from Samba network shares. Source and/or destination paths must follow this pattern:

```
smb://ip/rest-of-path
```

**Example:**
```
smb://192.168.0.53/share/mydata
```

### Requirements for SMB support

**On your local machine** (`smbclient` is needed to communicate with the share):

- `smbclient` must be installed locally. The `install.sh` script will ask you whether to install it.
- On Arch-based systems: `sudo pacman -S smbclient`
- On Debian/Ubuntu: `sudo apt install smbclient`
- On Fedora: `sudo dnf install samba-client`
- On openSUSE: `sudo zypper install samba-client`

To **mount** an SMB share as a drive (rather than copying via `smbclient` directly), the `mount.cifs` helper from the `cifs-utils` package is required as well. The `install.sh` script will ask you whether to install `cifs-utils` alongside `smbclient`.

- On Arch-based systems, `cifs-utils` is a dependency of `smbclient` and is installed automatically alongside it — no separate step needed.
- On Debian/Ubuntu: `sudo apt install cifs-utils`
- On Fedora: `sudo dnf install cifs-utils`
- On openSUSE: `sudo zypper install cifs-utils`

**On the remote machine** (the system hosting the share):

- Samba must be **installed and correctly configured** on the target system.
- The share must be accessible and the firewall must allow SMB traffic (port 445).
- Without a properly configured Samba server on the remote side, all SMB operations will fail with a connection error.

### Credentials & Security

- Credentials are **never stored in plain text**.
- They are stored securely via **KWallet** (KDE, using `kwallet-query`) or your **system keyring** (using `secret-tool` from libsecret, which also needs a running keyring service such as gnome-keyring).
- If KWallet is available and already contains an entry starting with `smb-`, that entry is used automatically.
- Otherwise, credentials can be managed directly in the application under **Samba Credentials**.
- If no secure store is available, the password is not saved; it is never written to an unencrypted file.
- The SMB password is written to a temporary credential file (permissions 0600) in a RAM-backed directory (`$XDG_RUNTIME_DIR`, `/run/user/<uid>` or `/dev/shm`, whichever is available first) and passed to smbclient via the `-A` flag.  
  The file is overwritten with zeros and deleted immediately after use. If no RAM-backed directory is available, the connection is aborted.

### Connection order

1. If a user name and password are stored, they are used. If the login fails, the share is reported as an authentication error; there is no fallback to guest.
2. If no credentials (or a user name without a password) are stored, a **guest/anonymous** connection is tried.
3. If the connection fails, all SMB tasks for that share are marked as errors with a corresponding note.

---

## Installation

### Quick install (recommended)

```bash
git clone https://github.com/TomKo1987/Linux-Backup-Helper.git
cd Linux-Backup-Helper
chmod +x install.sh
./install.sh
```

The script installs `inxi` and PyQt6 automatically. It will also ask whether you want to install `rsync` (for SSH/remote backup support), `smbclient` and `cifs-utils` (for SMB/Samba share support, see [Requirements for SMB support](#requirements-for-smb-support)), `secret-tool` (to store Samba credentials in the system keyring) and a firewall backend (`ufw`/`firewalld`, for the Firewall Settings feature).

### Install as a package (pipx)

This method installs the app as a Python package and registers the `backup-helper` command.

```bash
git clone https://github.com/TomKo1987/Linux-Backup-Helper.git
cd Linux-Backup-Helper
pipx install .
```

On distributions that mark the system Python as externally managed (PEP 668), `pip install --user .` is refused, which is why `pipx` is recommended.

After installation, the app can be launched from anywhere:

```bash
backup-helper
```

To uninstall:

```bash
pipx uninstall linux-backup-helper
```

> **Note:** `inxi` and, optionally, `rsync`, `smbclient`, `cifs-utils`, `secret-tool` and a firewall backend still need to be installed separately via your system package manager (see Quick install above or the Requirements section).

### Manual install

```bash
git clone https://github.com/TomKo1987/Linux-Backup-Helper.git
cd Linux-Backup-Helper

python3 -m venv venv
source venv/bin/activate

pip install -r requirements.txt

python3 main.py
```

### Optional: standalone binary with PyInstaller

```bash
pip install pyinstaller
pyinstaller --onefile main.py
```

---

## Requirements

- **OS:** Linux (tested on Arch Linux; should work on most distributions)
- **Python:** 3.10+
- **Python packages:** PyQt6
- **System packages:**
  - `sudo` or `doas` (required for System Manager operations and system files)
  - `inxi` (recommended — used by the System Info dialog; installed by `install.sh`)
  - `systemd` (optional — only needed for the Scheduler)
  - `rsync` (optional — only needed for SSH/remote backups, see [SSH / Remote Backup Support](#ssh--remote-backup-support))
  - `smbclient` (optional — only needed for SMB/Samba share support)
  - `cifs-utils` (optional — only needed to mount SMB shares via `mount.cifs`; on Arch this comes automatically with `smbclient`)
  - `secret-tool` (libsecret) or `kwallet-query` (KWallet) (optional — only needed to store Samba credentials; the system keyring also needs a running keyring service)
  - `notify-send` (libnotify) (optional — desktop notifications)
  - `ufw` or `firewalld` (optional — only needed for the Firewall Settings feature)

---

## Screenshots

**Main Window**  
![Main Window](images/Main.png)

**Scan & Verify**  
![Scan & Verify](images/Scan%20&%20Verify.png)

**Backup Window**  
![Backup Window](images/Backup%20Window.png)

**Entry Manager**  
![Entry Manager](images/Entry%20Manager.png)

**Copy Worker**  
![Copy Worker](images/Copy%20Worker.png)

**Copied Files**  
![Copied](images/Copied.png)

**Skipped Files**  
![Skipped](images/Skipped.png)

**System Manager Launcher**  
![System Manager Launcher](images/System%20Manager%20Launcher.png)

**System Manager**  
![System Manager](images/System%20Manager.png)

**Basic Packages**  
![Basic Packages](images/Basic%20Packages.png)

**Themes**  
![Themes](images/Themes.png)

**Dry Run**  
![Dry Run](images/Dry%20Run.png)

**Integrity Check**  
![Integrity Check](images/Integrity%20Check.png)

---

## Language / Localization

The UI is available in **English, German (Deutsch), French (Français), and Spanish (Español)**.

- Change the language via **Settings → Theme and Font Settings → Select Language**.
- The switch takes effect immediately across the whole application — no restart required.
- The selected language is saved to your profile and used again on the next launch.

Want to add another language or improve an existing translation? UI strings live in [`translations.py`](translations.py), [`translations_backup.py`](translations_backup.py) and [`firewall_translations.py`](firewall_translations.py) as plain dictionaries — no build step or extraction tooling needed. Pull requests adding new languages are welcome.

---

## License

This project is licensed under the MIT License. See the [LICENSE](LICENSE.txt) file for details.

---

## Contributing

Contributions, bug reports, and feature requests are very welcome!  
Please open an issue or a pull request.

---

## Disclaimer

This software is provided "as is", without warranty of any kind.  
Always test your backup and restore operations carefully before relying on them.