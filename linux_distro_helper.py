import concurrent.futures
import fnmatch
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import threading
import time
from pathlib import Path
from collections.abc import Callable
from typing import Any, ClassVar

from constants import USER_SHELLS, ARCH_KERNEL_VARIANTS, PKG_NAME_RE
from state import logger
from translations import tr

__all__ = ["ARCH_KERNEL_VARIANTS", "SESSIONS", "USER_SHELLS", "LinuxDistroHelper", "is_valid_pkg_name", "_SBIN_DIRS", "_which"]

_MIN_PARALLEL = 5
_INSTALLED_TTL = 30.0

_SBIN_DIRS = ("/usr/local/sbin", "/usr/sbin", "/sbin")


def _which(name: str) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    extra = os.pathsep.join(d for d in _SBIN_DIRS if os.path.isdir(d))
    return shutil.which(name, path=extra) if extra else None


_DISTROS_ARCH = {"arch", "manjaro", "garuda", "endeavouros", "omarchy", "archman", "rebornos", "cachyos", "artix",
                 "arcolinux", "blendos", "crystal", "archcraft", "archbang", "archlabs", "steamos", "parabola",
                 "hyperbola", "obarun", "arch32", "archarm", "archlinux", "arch-linux", "athena", "biglinux",
                 "bluestar", "chakra", "ctlos", "instantos", "kaos", "mabox", "msys2", "puppyarch", "snal",
                 "tearch", "ninjaos"}

_DISTROS_DEBIAN = {"debian", "ubuntu", "pop", "pop-os", "popos", "mint", "linuxmint", "elementary", "lmde", "kali",
                   "parrot", "zorin", "zorinos", "mxlinux", "mx", "antix", "raspbian", "raspios", "peppermint",
                   "deepin", "lite", "q4os", "linuxlite", "tails", "siduction", "sparky", "sparkylinux", "bodhi",
                   "bunsenlabs", "pureos", "ubuntu-budgie", "devuan", "refracta", "kubuntu", "xubuntu", "lubuntu",
                   "ubuntu-mate", "neon", "tuxedo", "trisquel", "pika", "pikaos", "vanilla", "vanillaos", "nitrux",
                   "endless", "endlessos", "kdeneon", "crunchbang", "handylinux", "armbian", "proxmox", "pve",
                   "univention", "astra", "rosa-debian", "wattos", "voyager", "spiral", "spirallinux"}

_VER_PKG = re.compile(r"[-_]\d[\w.+~:-]*$")

_DISTROS_FEDORA = {"fedora", "rhel", "centos", "rocky", "almalinux", "nobara", "ultramarine", "mageia",
                   "openmandriva", "amzn", "ol", "oracle", "scientific", "springdale", "eurolinux", "navylinux",
                   "circle", "miraclelinux", "openela", "risios", "qubes", "berry", "korora", "rhel-ha",
                   "anolis", "alinux", "opencloudos", "tencentos", "openeuler"}

_DISTROS_FEDORA_ATOMIC = {"fedora-silverblue", "fedora-kinoite", "fedora-sericea", "fedora-onyx", "silverblue",
                          "kinoite", "bazzite", "bluefin", "aurora", "ucore", "ublue", "nobara-atomic",
                          "fedora-iot", "fedora-coreos"}

_DISTROS_SUSE = {"opensuse", "opensuse-leap", "opensuse-tumbleweed", "opensuse-slowroll", "suse", "sled", "sles",
                 "geckolinux", "gecko"}

_DISTROS_SUSE_IMMUTABLE = {"opensuse-microos", "opensuse-aeon", "opensuse-kalpa", "opensuse-leap-micro",
                           "sle-micro", "opensuse-microos-desktop"}

_DISTROS_GENTOO = {"gentoo", "funtoo", "calculate", "sabayon", "redcore", "pentoo"}

_DISTROS_SLACKWARE = {"slackware", "salix", "porteus", "slax", "absolute", "zenwalk"}

_DISTROS_ALPINE = {"alpine", "postmarketos"}

_DISTROS_VOID = {"void"}

_DISTROS_NIXOS = {"nixos"}

_DISTROS_SOLUS = {"solus"}


def _run_capture(cmd: list[str], timeout: int = 25) -> list[str]:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                           stdin=subprocess.DEVNULL, check=False)
        return [line.strip() for line in r.stdout.splitlines() if line.strip()]
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("_run_capture %s: %s", cmd[0] if cmd else "?", exc)
        return []


def is_valid_pkg_name(name: str) -> bool:
    stripped = name.strip()
    return bool(stripped) and len(stripped) <= 255 and bool(PKG_NAME_RE.match(stripped))


_DISTRO_FAMILY_MAP: dict[str, str] = {
    distro_id: family
    for family, distro_set in [("arch", _DISTROS_ARCH), ("debian", _DISTROS_DEBIAN), ("fedora", _DISTROS_FEDORA),
                               ("fedora-atomic", _DISTROS_FEDORA_ATOMIC),
                               ("suse", _DISTROS_SUSE), ("suse-immutable", _DISTROS_SUSE_IMMUTABLE),
                               ("gentoo", _DISTROS_GENTOO), ("slackware", _DISTROS_SLACKWARE),
                               ("void", _DISTROS_VOID), ("nixos", _DISTROS_NIXOS), ("alpine", _DISTROS_ALPINE),
                               ("solus", _DISTROS_SOLUS)] for distro_id in distro_set}

del (_DISTROS_ARCH, _DISTROS_DEBIAN, _DISTROS_FEDORA, _DISTROS_FEDORA_ATOMIC, _DISTROS_SUSE,
     _DISTROS_SUSE_IMMUTABLE, _DISTROS_GENTOO, _DISTROS_SLACKWARE, _DISTROS_ALPINE, _DISTROS_VOID,
     _DISTROS_NIXOS, _DISTROS_SOLUS)


_FAMILY_ALIASES: dict[str, str] = {
    "arch": "arch", "debian": "debian", "ubuntu": "debian", "fedora": "fedora", "rhel": "fedora",
    "centos": "fedora", "suse": "suse", "opensuse": "suse", "gentoo": "gentoo", "alpine": "alpine",
    "void": "void", "nixos": "nixos", "slackware": "slackware", "solus": "solus",
}

_BINARY_FAMILY: tuple[tuple[str, str], ...] = (
    ("transactional-update", "suse-immutable"),
    ("rpm-ostree", "fedora-atomic"),
    ("pacman", "arch"),
    ("apt-get", "debian"),
    ("dnf", "fedora"),
    ("zypper", "suse"),
    ("xbps-install", "void"),
    ("emerge", "gentoo"),
    ("eopkg", "solus"),
    ("apk", "alpine"),
    ("slackpkg", "slackware"),
    ("nix-env", "nixos"),
    ("yum", "amazon2"),
)


_SHELL_BINARIES: dict[str, str] = {"nushell": "nu", "powershell": "pwsh", "powershell-bin": "pwsh"}

_SHELL_PKG_MAP: dict[str, str] = {"bash": "bash", "zsh": "zsh", "fish": "fish", "elvish": "elvish",
                                  "nushell": "nushell", "xonsh": "xonsh", "ngs": "ngs"}

SESSIONS = ["KDE", "GNOME", "XFCE", "Cinnamon", "MATE", "LXDE", "LXQt", "Budgie", "Deepin", "Openbox", "i3", "Sway",
            "Hyprland", "bspwm", "dwm", "awesome", "qtile", "xmonad", "Wayfire", "River", "niri", "COSMIC"]

_SESSION_LOWER: dict[str, str] = {s.lower(): s for s in SESSIONS}
_SESSION_LOWER.update({
    "plasma": "KDE", "plasmax11": "KDE", "plasmawayland": "KDE", "kde-plasma": "KDE", "plasma-bigscreen": "KDE",
    "gnome-xorg": "GNOME", "gnome-classic": "GNOME", "gnome-wayland": "GNOME", "ubuntu": "GNOME",
    "xfce4": "XFCE", "lxqt-wayland": "LXQt", "i3-with-shmlog": "i3", "sway-session": "Sway",
    "hyprland-session": "Hyprland", "cosmic-session": "COSMIC",
})

_PKG_MGR_NAME: dict[str, str] = {"arch": "pacman", "debian": "apt", "fedora": "dnf", "amazon2": "yum",
                                 "suse": "zypper", "solus": "eopkg", "void": "xbps", "gentoo": "emerge",
                                 "nixos": "nix-env", "alpine": "apk", "slackware": "slackpkg",
                                 "suse-immutable": "transactional-update", "fedora-atomic": "rpm-ostree",
                                 "unknown": "unknown"}


def _nixos_check(p: str) -> list[str]:
    pattern = f"^{re.escape(p)}-[0-9]"
    return ["sh", "-c", "nix-env -q --installed 2>/dev/null | grep -qE -- " + shlex.quote(pattern)]


def _slackware_check(p: str) -> list[str]:
    return ["sh", "-c", f"ls /var/log/packages/{shlex.quote(p)}-[0-9]* >/dev/null 2>&1"]


def _solus_check(p: str) -> list[str]:
    pattern = f"^{re.escape(p)}[[:space:]]*-[[:space:]]"
    return ["sh", "-c", "eopkg list-installed -N 2>/dev/null | grep -qE -- " + shlex.quote(pattern)]


_GENTOO_CHECK_SCRIPT = (
    'case "$1" in */*) c=${1%/*}; n=${1#*/};; *) c="*"; n=$1;; esac; '
    'for d in /var/db/pkg/$c/$n-[0-9]*; do [ -d "$d" ] && exit 0; done; exit 1'
)


def _gentoo_check(p: str) -> list[str]:
    return ["sh", "-c", _GENTOO_CHECK_SCRIPT, "sh", p]


def _alpine_check(p: str) -> list[str]:
    return ["sh", "-c", f"apk info -e -- {shlex.quote(p)} 2>/dev/null | grep -q ."]


_PKG: dict[str, dict[str, Any]] = {
    "arch": {
        "check": lambda p: ["pacman", "-Qi", p],
        "install": "sudo pacman -S --needed --noconfirm {p}",
        "update": "sudo pacman -Syu --noconfirm",
        "remove": "sudo pacman -Rns --noconfirm {p}",
        "clean": "sudo pacman -Sc --noconfirm",
        "orphans": "pacman -Qdtq",
        "has_aur": True,
        "kernel": "linux-headers",
    },
    "debian": {
        "check": lambda p: ["sh", "-c", f"dpkg-query -W -f='${{Status}}' {shlex.quote(p)} 2>/dev/null | grep -q '^install ok installed$'"],
        "install": "sudo env DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a APT_LISTCHANGES_FRONTEND=none apt-get install -yq -o DPkg::Lock::Timeout=180 -o Acquire::Retries=3 -o Dpkg::Options::='--force-confdef' -o Dpkg::Options::='--force-confold' {p}",
        "update": "sudo env DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a APT_LISTCHANGES_FRONTEND=none apt-get update -o Acquire::Retries=3 && sudo env DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a APT_LISTCHANGES_FRONTEND=none apt-get upgrade -yq -o DPkg::Lock::Timeout=180 -o Acquire::Retries=3 --with-new-pkgs -o Dpkg::Options::='--force-confdef' -o Dpkg::Options::='--force-confold'",
        "remove": "sudo env DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a APT_LISTCHANGES_FRONTEND=none apt-get autoremove -yq -o DPkg::Lock::Timeout=180 {p}",
        "clean": "sudo apt-get clean",
        "orphans": "apt-get --dry-run autoremove",
        "has_aur": False,
        "kernel": "linux-headers-generic",
    },
    "fedora": {
        "check": lambda p: ["rpm", "-q", p],
        "install": "sudo dnf install -y {p}",
        "update": "sudo dnf upgrade -y --refresh",
        "remove": "sudo dnf remove -y {p}",
        "clean": "sudo dnf clean all",
        "orphans": "dnf repoquery --unneeded",
        "has_aur": False,
        "kernel": "kernel-devel",
    },
    "amazon2": {
        "check": lambda p: ["rpm", "-q", p],
        "install": "sudo yum install -y {p}",
        "update": "sudo yum update -y",
        "remove": "sudo yum remove -y {p}",
        "clean": "sudo yum clean all",
        "orphans": "",
        "has_aur": False,
        "kernel": "kernel-devel",
    },
    "suse": {
        "check": lambda p: ["rpm", "-q", p],
        "install": "sudo zypper --non-interactive --gpg-auto-import-keys install {p}",
        "update": "sudo zypper --non-interactive --gpg-auto-import-keys update",
        "remove": "sudo zypper --non-interactive --gpg-auto-import-keys remove {p}",
        "clean": "sudo zypper clean --all",
        "orphans": "zypper --no-refresh packages --unneeded",
        "has_aur": False,
        "kernel": "kernel-default-devel",
    },
    "void": {
        "check": lambda p: ["xbps-query", p],
        "install": "sudo xbps-install -Sy {p}",
        "update": "sudo xbps-install -Sy xbps && sudo xbps-install -Syu",
        "remove": "sudo xbps-remove -y {p}",
        "clean": "sudo xbps-remove -O",
        "orphans": "xbps-query -O",
        "has_aur": False,
        "kernel": "linux-headers",
    },
    "gentoo": {
        "check": _gentoo_check,
        "install": "sudo emerge --ask=n --noreplace {p}",
        "update": "sudo emerge --sync && sudo emerge -uDU @world",
        "remove": "sudo emerge --depclean {p}",
        "clean": "sudo eclean-dist --deep",
        "orphans": "",
        "has_aur": False,
        "kernel": "sys-kernel/linux-headers",
    },
    "nixos": {
        "check": _nixos_check,
        "install": "nix-env -iA nixpkgs.{p}",
        "update": "sudo nixos-rebuild switch --upgrade",
        "remove": "nix-env -e {p}",
        "clean": "sudo nix-collect-garbage -d",
        "orphans": "",
        "has_aur": False,
        "kernel": "linuxPackages.kernel",
    },
    "alpine": {
        "check": _alpine_check,
        "install": "sudo apk add -U {p}",
        "update": "sudo apk update && sudo apk upgrade",
        "remove": "sudo apk del {p}",
        "clean": "sudo apk cache clean || sudo rm -rf /var/cache/apk/*",
        "orphans": "",
        "has_aur": False,
        "kernel": "linux-headers",
    },
    "slackware": {
        "check": _slackware_check,
        "install": "sudo slackpkg -batch=on -default_answer=y install {p}",
        "update": "sudo slackpkg update && sudo slackpkg install-new && sudo slackpkg upgrade-all",
        "remove": "sudo removepkg {p}",
        "clean": "sudo mkdir -p /var/cache/packages && sudo find /var/cache/packages -mindepth 1 -delete",
        "orphans": "",
        "has_aur": False,
        "kernel": "kernel-headers",
    },
    "solus": {
        "check": _solus_check,
        "install": "sudo eopkg install -y {p}",
        "update": "sudo eopkg upgrade -y",
        "remove": "sudo eopkg remove -y {p}",
        "clean": "sudo eopkg delete-cache",
        "orphans": "",
        "has_aur": False,
        "kernel": "linux-headers",
    },
    "suse-immutable": {
        "check": lambda p: ["rpm", "-q", p],
        "install": "echo 'This is a transactional (read-only) openSUSE system. "
                   "Install packages with: sudo transactional-update pkg install {p} (a reboot is required "
                   "afterwards). System Manager package installation is not supported here.'",
        "update": "echo 'This is a transactional (read-only) openSUSE system. "
                  "Update with: sudo transactional-update up / dup (a reboot is required afterwards). "
                  "System Manager updates are not supported here.'",
        "remove": "echo 'This is a transactional (read-only) openSUSE system. "
                  "Remove packages with: sudo transactional-update pkg remove {p} (a reboot is required "
                  "afterwards). System Manager package removal is not supported here.'",
        "clean": "echo 'Cache cleaning is not applicable on a transactional (read-only) openSUSE system.'",
        "orphans": "",
        "has_aur": False,
        "kernel": "kernel-default-devel",
    },
    "fedora-atomic": {
        "check": lambda p: ["rpm", "-q", p],
        "install": "echo 'This is an image based (rpm-ostree) system. "
                   "Layer packages with: sudo rpm-ostree install {p} (a reboot is required afterwards). "
                   "System Manager package installation is not supported here.'",
        "update": "echo 'This is an image based (rpm-ostree) system. "
                  "Update with: sudo rpm-ostree upgrade (a reboot is required afterwards). "
                  "System Manager updates are not supported here.'",
        "remove": "echo 'This is an image based (rpm-ostree) system. "
                  "Remove layered packages with: sudo rpm-ostree uninstall {p} (a reboot is required "
                  "afterwards). System Manager package removal is not supported here.'",
        "clean": "echo 'Cache cleaning is not applicable on an image based (rpm-ostree) system. "
                 "Use: sudo rpm-ostree cleanup -m'",
        "orphans": "",
        "has_aur": False,
        "kernel": "kernel-devel",
    },
    "unknown": {
        "check": lambda p: ["which", p],
        "install": "echo 'No package manager detected: {p}'",
        "update": "echo 'Update not available'",
        "remove": "echo 'Remove not available: {p}'",
        "clean": "echo 'Clean not available'",
        "orphans": "",
        "has_aur": False,
        "kernel": "linux-headers",
    },
}


_RPM_LIST = ["rpm", "-qa", "--qf", "%{NAME}\n"]

_INSTALLED_LIST_CMD: dict[str, list[str]] = {
    "arch": ["pacman", "-Qq"],
    "debian": ["sh", "-c", "dpkg-query -W -f='${Status}|${Package}|${Architecture}\\n' 2>/dev/null "
                           "| awk -F'|' '$1==\"install ok installed\"{print $2; print $2\":\"$3}'"],
    "fedora": _RPM_LIST,
    "fedora-atomic": _RPM_LIST,
    "amazon2": _RPM_LIST,
    "suse": _RPM_LIST,
    "suse-immutable": _RPM_LIST,
    "void": ["sh", "-c", "xbps-query -l 2>/dev/null | awk '{print $2}'"],
    "alpine": ["sh", "-c", "apk info 2>/dev/null"],
    "gentoo": ["sh", "-c", "qlist -I -C 2>/dev/null"],
    "nixos": ["sh", "-c", "nix-env -q 2>/dev/null"],
    "slackware": ["sh", "-c", "ls -1 /var/log/packages 2>/dev/null"],
    "solus": ["sh", "-c", "eopkg list-installed -N 2>/dev/null"],
}

_STRIP_VERSION_FAMILIES = frozenset({"void", "nixos", "slackware"})

_RPM_FAMILIES = frozenset({"fedora", "fedora-atomic", "amazon2", "suse", "suse-immutable"})
_VERSIONED_NAME_RE = re.compile(r"-\d")


_SSH_PKGS: dict = {
    "debian":    ["openssh-server"],
    "fedora":    ["openssh-server"],
    "fedora-atomic": ["openssh-server"],
    "amazon2":   ["openssh-server"],
    "suse":      ["openssh"],
    "suse-immutable": ["openssh"],
    "void":      ["openssh"],
    "alpine":    ["openssh"],
    "arch":      ["openssh"],
    "gentoo":    ["net-misc/openssh"],
    "nixos":     ["openssh"],
    "slackware": ["openssh"],
    "solus":     ["openssh"],
    None:        ["openssh-server"],
}
_SSH_SVC  = {"debian": "ssh", None: "sshd"}
_SAMBA_SVC = {"debian": "smbd", "void": "smbd", "alpine": "samba", "gentoo": "samba", "slackware": "samba",
              None: "smb"}
_SAMBA_PKGS: dict = {
    "debian":    ["samba", "samba-common-bin"],
    "fedora":    ["samba", "samba-common"],
    "fedora-atomic": ["samba", "samba-common"],
    "amazon2":   ["samba", "samba-common"],
    "suse":      ["samba"],
    "suse-immutable": ["samba"],
    "arch":      ["samba"],
    "void":      ["samba"],
    "alpine":    ["samba"],
    "gentoo":    ["net-fs/samba"],
    "nixos":     ["samba"],
    "slackware": ["samba"],
    "solus":     ["samba"],
    None:        ["samba"],
}
_CRON_SVC = {"debian": "cron", "fedora": "crond", "fedora-atomic": "crond", "amazon2": "crond", "suse": "cron",
             "suse-immutable": "cron", "alpine": "crond", None: "cronie"}
_CRON_PKGS: dict = {
    "debian": ["cron"],
    "fedora": ["cronie", "cronie-anacron"],
    "fedora-atomic": ["cronie"],
    "amazon2": ["cronie"],
    "suse":   ["cron"],
    "suse-immutable": ["cron"],
    "arch":   ["cronie"],
    "void":   ["cronie"],
    "alpine": [],
    "slackware": [],
    "nixos":  ["cronie"],
    "solus":  ["cronie"],
    "gentoo": ["sys-process/cronie"],
    None:     ["cronie"],
}
_BT_PKGS: dict = {
    "arch":   ["bluez", "bluez-utils"],
    "debian": ["bluez", "bluez-tools"],
    "fedora": ["bluez", "bluez-tools"],
    "fedora-atomic": ["bluez", "bluez-tools"],
    "amazon2": ["bluez"],
    "suse":   ["bluez"],
    "suse-immutable": ["bluez"],
    "void":   ["bluez"],
    "alpine": ["bluez"],
    "gentoo": ["net-wireless/bluez"],
    "solus":  ["bluez"],
    "slackware": ["bluez"],
    None:     ["bluez", "bluez-tools"],
}


_PRINTER_PKGS: dict = {
    "debian": ["cups", "ghostscript", "system-config-printer", "printer-driver-gutenprint"],
    "gentoo": ["net-print/cups", "app-text/ghostscript-gpl", "app-admin/system-config-printer", "net-print/gutenprint"],
    "nixos":  ["cups", "ghostscript", "system-config-printer", "gutenprint"],
    "alpine": ["cups", "ghostscript"],
    None:     ["cups", "ghostscript", "system-config-printer", "gutenprint"],
}
_AT_PKGS: dict = {
    "gentoo": ["sys-process/at"],
    None:     ["at"],
}
_FLATPAK_PKGS: dict = {
    "gentoo": ["sys-apps/flatpak"],
    "fedora-atomic": [],
    None:     ["flatpak"],
}
_SNAP_PKGS: dict = {
    "gentoo": ["app-containers/snapd"],
    "nixos":  [],
    "slackware": [],
    "fedora-atomic": [],
    "suse-immutable": [],
    "suse":   [],
    "void":   [],
    "alpine": [],
    "solus":  [],
    "amazon2": [],
    None:     ["snapd"],
}


_UCODE_PKGS: dict[str, dict[str, str]] = {
    "intel": {
        "arch":     "intel-ucode",
        "debian":   "intel-microcode",
        "fedora":   "microcode_ctl",
        "amazon2":  "microcode_ctl",
        "suse":     "ucode-intel",
        "suse-immutable": "ucode-intel",
        "void":     "intel-ucode",
        "alpine":   "intel-ucode",
        "gentoo":   "sys-firmware/intel-microcode",
        "nixos":    "hardware.cpu.intel.updateMicrocode",
        "fedora-atomic": "", "slackware": "", "solus": "", "unknown": "",
    },
    "amd": {
        "arch":     "amd-ucode",
        "debian":   "amd64-microcode",
        "fedora":   "linux-firmware",
        "amazon2":  "linux-firmware",
        "suse":     "ucode-amd",
        "suse-immutable": "ucode-amd",
        "void":     "linux-firmware-amd",
        "alpine":   "amd-ucode",
        "gentoo":   "sys-firmware/linux-firmware",
        "nixos":    "hardware.cpu.amd.updateMicrocode",
        "fedora-atomic": "", "slackware": "", "solus": "", "unknown": "",
    },
}

_WM_PROCS: dict[str, str] = {
    "kwin_wayland":   "KDE",
    "kwin_x11":       "KDE",
    "gnome-shell":    "GNOME",
    "xfce4-session":  "XFCE",
    "cinnamon":       "Cinnamon",
    "mate-session":   "MATE",
    "lxsession":      "LXDE",
    "lxqt-session":   "LXQt",
    "budgie-wm":      "Budgie",
    "deepin-session": "Deepin",
    "openbox":        "Openbox",
    "i3":             "i3",
    "sway":           "Sway",
    "hyprland":       "Hyprland",
    "wayfire":        "Wayfire",
    "river":          "River",
    "niri":           "niri",
    "cosmic-comp":    "COSMIC",
    "bspwm":          "bspwm",
    "dwm":            "dwm",
    "awesome":        "awesome",
    "qtile":          "qtile",
    "xmonad":         "xmonad",
}

_ALPINE_FLAVORS = frozenset({"lts", "virt", "edge", "rpi", "rpi4"})

_KERNEL_TAGS: tuple[str, ...] = ("lts", "zen", "hardened", "rt", "xanmod", "cachyos", "bore", "tkg")
_KERNEL_TOKEN_RE = re.compile(r"[-._+]")


def _kernel_tag(release: str) -> str | None:
    tokens = set(_KERNEL_TOKEN_RE.split(release.lower()))
    for tag in _KERNEL_TAGS:
        if tag in tokens:
            return tag
    return None


def _lookup(table: dict[Any, list[Any]], family: str) -> list[Any]:
    result: list[Any] | None = table.get(family)
    if result is not None:
        return result
    return table.get(None) or []


_session_cache: list = []
_bootloader_cache: list = []
_esp_cache: list = []
_cpu_vendor_cache: list = []
_default_kernel_cache: dict[str, str | None] = {}
_priv_reader: list = []
_esp_cand_cache: list = []
_ESP_CAND_TTL = 30.0
_boot_lock = threading.Lock()

_SD_BOOT_GUID = "4a67b082-0a4c-41cf-b6c7-440b29bb8c4f"
_EFIVARS_DIR = Path("/sys/firmware/efi/efivars")
_VMLINUZ_RE = re.compile(r"vmlinuz-(linux[\w.+-]*)")
_PLAIN_VMLINUZ_RE = re.compile(r"vmlinuz-linux(?![\w-])")
_PLAIN_LINUX_RE = re.compile(r"(?:^|[^\w-])(?:linux|arch)(?![\w-])")
_GRUB_ENTRY_RE = re.compile(r"""^(menuentry|submenu)\s+['"]([^'"]*)['"]""")
_MOUNT_ESCAPE_RE = re.compile(r"\\([0-7]{3})")


def _unescape_mount_field(value: str) -> str:
    return _MOUNT_ESCAPE_RE.sub(lambda m: chr(int(m.group(1), 8)), value)


class LinuxDistroHelper:

    def __init__(self) -> None:
        self.distro_id_raw, self.distro_pretty_name, self.distro_version_id, self._id_like = self._read_os_release()
        self._installed_names: frozenset[str] | None = None
        self._installed_ts: float = 0.0
        self._installed_lock = threading.Lock()
        self._init_pkg()

    @staticmethod
    def _read_os_release() -> tuple[str, str, str, str]:
        d_id = d_pretty = d_like = d_version_id = ""
        parsed = False
        read_errors: list[Exception] = []

        for path in ("/etc/os-release", "/usr/lib/os-release"):
            try:
                with open(path, encoding="utf-8", errors="replace") as fh:
                    for line in fh:
                        k, sep, v = line.partition("=")
                        if not sep:
                            continue
                        k = k.strip()
                        v = v.strip().strip('"').strip("'")
                        if k == "ID":
                            d_id = v.lower()
                        elif k == "PRETTY_NAME":
                            d_pretty = v
                        elif k == "ID_LIKE":
                            d_like = v.lower()
                        elif k == "VERSION_ID":
                            d_version_id = v
                parsed = True
                break
            except Exception as exc:
                read_errors.append(exc)

        if not parsed:
            logger.error("os-release: %s", read_errors[-1] if read_errors else None)

        if not d_pretty:
            d_pretty = d_id.capitalize() if d_id else tr("Unknown Linux Distribution")

        return (d_id or "unknown"), d_pretty, d_version_id, d_like

    def _resolve_family(self) -> str:
        raw_id = self.distro_id_raw
        family = _DISTRO_FAMILY_MAP.get(raw_id)
        if family:
            return family

        for candidate in self._id_like.split():
            candidate = candidate.strip()
            family = _DISTRO_FAMILY_MAP.get(candidate) or _FAMILY_ALIASES.get(candidate)
            if family:
                logger.info("distro '%s' unknown; resolved family '%s' via ID_LIKE '%s'", raw_id, family, candidate)
                return family

        probed = self._probe_family_by_binaries()
        if probed:
            logger.info("distro '%s' unknown; resolved family '%s' by package manager probe", raw_id, probed)
            return probed

        logger.warning("Unknown distro '%s', using generic commands.", raw_id)
        return "unknown"

    @staticmethod
    def _probe_family_by_binaries() -> str | None:
        for binary, family in _BINARY_FAMILY:
            if _which(binary):
                return family
        return None

    def _init_pkg(self) -> None:
        raw_family = self._resolve_family()

        if raw_family == "fedora":
            if self.distro_id_raw == "amzn":
                major = self.distro_version_id.split(".", 1)[0]
                if major.isdigit() and int(major) < 2023:
                    raw_family = "amazon2"
            elif Path("/run/ostree-booted").exists() or (
                    _which("rpm-ostree") and not _which("dnf")):
                raw_family = "fedora-atomic"
            elif not _which("dnf") and _which("yum"):
                raw_family = "amazon2"

        if raw_family == "suse" and _which("transactional-update") and not _which("zypper"):
            raw_family = "suse-immutable"

        cfg = _PKG.get(raw_family)
        if cfg is None:
            self._family: str = "unknown"
            cfg = _PKG["unknown"]
            logger.warning("No package profile for family '%s', using generic commands.", raw_family)
        else:
            self._family = raw_family

        self.distro_id = self.distro_id_raw
        self._check_fn: Callable[[str], list[str]] = cfg["check"]
        self._install: str = cfg["install"]
        self._update: str = cfg["update"]
        self._remove: str = cfg["remove"]
        self._clean: str = cfg["clean"]
        self._orphans: str = cfg["orphans"]
        self.has_aur: bool = bool(cfg["has_aur"])
        self._kernel_pkg: str = cfg["kernel"]

        if self._family == "suse":
            ident = {self.distro_id_raw, *self._id_like.split()}
            if any("tumbleweed" in tok or "slowroll" in tok for tok in ident):
                self._update = "sudo zypper --non-interactive --gpg-auto-import-keys dup"

    def family(self) -> str:
        return self._family

    def pkg_manager_name(self) -> str:
        return _PKG_MGR_NAME.get(self.family(), "unknown")

    _UNSUPPORTED_FAMILIES = frozenset({"unknown", "suse-immutable", "fedora-atomic"})

    def pkg_mgmt_supported(self) -> bool:
        return self.family() not in self._UNSUPPORTED_FAMILIES

    @staticmethod
    def valid(name: str) -> bool:
        return is_valid_pkg_name(name)

    def invalidate_installed_cache(self) -> None:
        with self._installed_lock:
            self._installed_names = None
            self._installed_ts = 0.0

    def installed_names(self, *, refresh: bool = False) -> frozenset[str] | None:
        now = time.monotonic()
        with self._installed_lock:
            if not refresh and self._installed_names is not None and now - self._installed_ts < _INSTALLED_TTL:
                return self._installed_names

        cmd = _INSTALLED_LIST_CMD.get(self.family())
        if not cmd:
            return None

        raw = _run_capture(cmd, timeout=40)
        if not raw:
            return None

        fam = self.family()
        names: set[str] = set()
        for line in raw:
            name = line.split(" - ", 1)[0].strip() if fam == "solus" else line
            if not name:
                continue
            if fam in _STRIP_VERSION_FAMILIES:
                name = _VER_PKG.sub("", name).strip()
            if not name:
                continue
            names.add(name)
            if "/" in name:
                names.add(name.rsplit("/", 1)[1])

        result = frozenset(names)
        with self._installed_lock:
            self._installed_names = result
            self._installed_ts = time.monotonic()
        return result

    @staticmethod
    def _in_set(pkg: str, names: frozenset[str]) -> bool:
        if pkg in names:
            return True
        return "/" in pkg and pkg.rsplit("/", 1)[1] in names

    def package_is_installed(self, pkg: str, *, allow_bulk: bool = True) -> bool:
        if not self.valid(pkg):
            return False
        pkg = pkg.strip()
        if allow_bulk:
            names = self.installed_names()
            if names is not None:
                if self._in_set(pkg, names):
                    return True
                if not self._needs_exact_check(pkg):
                    return False
        try:
            r = subprocess.run(self._check_fn(pkg), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               stdin=subprocess.DEVNULL, timeout=10, check=False)
            return r.returncode == 0
        except (subprocess.TimeoutExpired, FileNotFoundError, OSError) as exc:
            logger.warning("pkg check '%s': %s", pkg, exc)
            return False

    def _needs_exact_check(self, pkg: str) -> bool:
        return self.family() in _RPM_FAMILIES and bool(_VERSIONED_NAME_RE.search(pkg))

    def filter_not_installed(self, packages: list[str], *, refresh: bool = False) -> list[str]:
        valid = [p.strip() for p in packages if self.valid(p)]
        if not valid:
            return []

        names = self.installed_names(refresh=refresh)
        if names is not None:
            return [p for p in valid if not self._in_set(p, names)
                    and not (self._needs_exact_check(p) and self.package_is_installed(p, allow_bulk=False))]

        if len(valid) < _MIN_PARALLEL:
            return [p for p in valid if not self.package_is_installed(p, allow_bulk=False)]
        return self._parallel_check(valid)

    def _parallel_check(self, packages: list[str]) -> list[str]:
        workers = min(8, len(packages))
        adaptive_timeout = max(15.0, len(packages) * 2.0)
        results: dict[str, bool] = dict.fromkeys(packages, False)
        pending: dict[concurrent.futures.Future, str]
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=workers)
        try:
            pending = {pool.submit(self.package_is_installed, p, allow_bulk=False): p for p in packages}
            try:
                for fut in concurrent.futures.as_completed(pending, timeout=adaptive_timeout):
                    try:
                        results[pending[fut]] = fut.result()
                    except Exception as exc:
                        logger.warning("parallel check '%s': %s", pending[fut], exc)
            except concurrent.futures.TimeoutError:
                logger.warning("parallel package check timed out after %.0fs", adaptive_timeout)
                for fut, pkg in pending.items():
                    if fut.done():
                        try:
                            results[pkg] = fut.result()
                        except Exception as exc:
                            logger.warning("parallel check timeout '%s': %s", pkg, exc)
        except Exception as exc:
            logger.error("parallel check failed: %s", exc)
            return [p for p in packages if not self.package_is_installed(p, allow_bulk=False)]
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

        return [pkg for pkg in packages if not results[pkg]]

    def get_pkg_install_cmd(self, package: str) -> str:
        return self._install.format(p=shlex.quote(package))

    def get_update_system_cmd(self)             -> str:
        return self._update

    def get_update_steps(self) -> list[tuple[str, bool]]:
        if self.family() == "debian":
            refresh, sep, upgrade = self._update.partition(" && ")
            if sep:
                return [(refresh, True), (upgrade, False)]
        return [(self._update, False)]

    def get_clean_cache_cmd(self)               -> str:
        return self._clean

    def get_find_orphans_cmd(self)              -> str:
        return self._orphans

    _DIRECT_ORPHAN_REMOVAL: ClassVar[dict[str, str]] = {
        "solus": "sudo eopkg remove-orphans -y",
        "fedora": "sudo dnf autoremove -y",
        "void": "sudo xbps-remove -oy",
        "gentoo": "sudo emerge --ask=n --depclean",
    }

    def get_direct_orphan_removal_cmd(self) -> str:
        return self._DIRECT_ORPHAN_REMOVAL.get(self.family(), "")

    def get_batch_install_cmd(self, packages: list[str]) -> str:
        if not packages:
            return ""
        if self.family() == "nixos":
            return "nix-env -iA " + " ".join("nixpkgs." + shlex.quote(p) for p in packages)
        return self._install.format(p=" ".join(shlex.quote(p) for p in packages))

    def get_batch_remove_cmd(self, packages: list[str]) -> str:
        if not packages:
            return ""
        safe_pkgs = " ".join(shlex.quote(p) for p in packages)
        if self.family() == "nixos":
            return "nix-env -e " + safe_pkgs
        return self._remove.format(p=safe_pkgs)

    def parse_orphan_output(self, raw: str) -> list[str]:
        fam   = self.family()
        lines = raw.strip().splitlines()

        if fam == "suse":
            pkgs = []
            for line in lines:
                line = line.strip()
                if line.startswith(("i ", "i+")):
                    parts = [p.strip() for p in line.split("|")]
                    if len(parts) >= 3:
                        name = parts[2].strip()
                        if name and self.valid(name):
                            pkgs.append(name)
            return pkgs

        if fam == "debian":
            return [parts[1] for line in lines
                    if (parts := line.strip().split()) and line.strip().startswith("Remv ")
                    and len(parts) >= 2 and self.valid(parts[1])]

        if fam in ("fedora", "amazon2"):
            pkgs = []
            for line in lines:
                line = line.strip()
                if not line or line.startswith(("Last metadata", "Extra")):
                    continue
                name = re.sub(r"^\d+:", "", line)
                name = re.sub(r"-\d+:.*$", "", name) if re.search(r"-\d+:", name) else re.sub(r"-\d.*$", "", name)
                if name and self.valid(name):
                    pkgs.append(name)
            return pkgs

        if fam == "void":
            pkgs = []
            for line in lines:
                name = _VER_PKG.sub("", line.strip()).strip()
                if name and self.valid(name):
                    pkgs.append(name)
            return pkgs

        return [name for line in lines if (name := line.strip()) and self.valid(name)]

    def get_kernel_headers_pkg(self) -> str:
        try:
            kv  = os.uname().release
            fam = self.family()
            if fam == "arch":
                if not self.arch_kernel_names() and self.distro_id_raw.startswith(("manjaro", "biglinux")):
                    m = re.match(r"(\d+)\.(\d+)", kv)
                    if m:
                        return f"linux{m.group(1)}{m.group(2)}-headers"
                tag = _kernel_tag(kv)
                return f"linux-{tag}-headers" if tag in ("hardened", "lts", "zen", "rt", "xanmod", "cachyos") \
                    else "linux-headers"
            if fam == "debian":
                return f"linux-headers-{kv}"
            if fam in ("fedora", "amazon2", "fedora-atomic"):
                return f"kernel-devel-{kv}"
            if fam in ("suse", "suse-immutable"):
                flavor = kv.rsplit("-", 1)[-1]
                return f"kernel-{flavor}-devel" if flavor in ("default", "azure", "rt", "64kb", "longterm") \
                    else "kernel-default-devel"
            if fam == "void":
                m = re.match(r"(\d+)\.(\d+)", kv)
                return f"linux{m.group(1)}.{m.group(2)}-headers" if m else "linux-headers"
            if fam == "alpine":
                flavor = kv.rsplit("-", 1)[-1]
                return f"linux-{flavor}-dev" if flavor in _ALPINE_FLAVORS else "linux-headers"
            if fam == "solus":
                return "linux-lts-headers" if _kernel_tag(kv) == "lts" else "linux-current-headers"
            if fam == "gentoo":
                return "sys-kernel/linux-headers"
        except Exception as exc:
            logger.error("kernel headers pkg: %s", exc)
        return self._kernel_pkg

    def get_kernel_headers_fallbacks(self) -> list[str]:
        fam = self.family()
        primary = self.get_kernel_headers_pkg()
        out: list[str] = []
        if fam == "debian":
            arch = _run_capture(["dpkg", "--print-architecture"])
            if arch:
                out.append(f"linux-headers-{arch[0]}")
            rpi = re.search(r"-(rpi-\w+)$", os.uname().release)
            if rpi:
                out.append(f"linux-headers-{rpi.group(1)}")
                out.append("raspberrypi-kernel-headers")
            out.append("linux-headers-generic")
        elif fam in ("fedora", "amazon2"):
            out.append("kernel-devel")
        return [p for p in dict.fromkeys(out) if p != primary]

    def kernel_headers_supported(self) -> bool:
        return self.pkg_mgmt_supported() and self.family() != "nixos"

    _CUSTOM_KERNEL_DISTROS = ("manjaro", "biglinux", "steamos", "parabola", "hyperbola", "archarm")

    def arch_kernel_names(self) -> bool:
        if self.family() != "arch":
            return False
        return not any(self.distro_id_raw.startswith(d) for d in self._CUSTOM_KERNEL_DISTROS)

    _EMPTY_RESULT_OK = frozenset({"fedora-atomic", "nixos"})
    _GENTOO_ATOM_RE = re.compile(r"^([<>=~!]*)([^:\[\s]+)")
    _GENTOO_VERSION_RE = re.compile(r"-\d[\w.]*(?:-r\d+)?\*?$")
    _ALPINE_CONSTRAINT_RE = re.compile(r"[<>=~@]")

    def get_explicitly_installed_packages(self) -> tuple[list[str], list[str]]:
        basic, aur = self._collect_explicit_packages()
        basic_clean = sorted({n.strip() for n in basic if self.valid(n)})
        aur_clean = sorted({n.strip() for n in aur if self.valid(n)})
        if not basic_clean and not aur_clean and self.family() not in self._EMPTY_RESULT_OK:
            raise RuntimeError(tr("Could not read the list of installed packages ({pm}).", pm=self.pkg_manager_name()))
        return basic_clean, aur_clean

    @staticmethod
    def _read_lines(path: str) -> list[str] | None:
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                return [ln.strip() for ln in fh if ln.strip() and not ln.lstrip().startswith("#")]
        except OSError:
            return None

    @staticmethod
    def _ostree_layered_packages() -> list[str] | None:
        if _which("rpm-ostree") is None:
            return None
        raw = _run_capture(["rpm-ostree", "status", "--json"], timeout=40)
        try:
            data = json.loads("\n".join(raw))
        except ValueError:
            return None
        deployments = data.get("deployments") if isinstance(data, dict) else None
        if not isinstance(deployments, list):
            return None
        for dep in deployments:
            if isinstance(dep, dict) and dep.get("booted"):
                requested = dep.get("requested-packages")
                if isinstance(requested, list):
                    return sorted({str(p) for p in requested})
        return None

    def _alpine_world_packages(self) -> list[str] | None:
        lines = self._read_lines("/etc/apk/world")
        if lines is None:
            return None
        names: set[str] = set()
        for line in lines:
            for token in line.split():
                if token.startswith("!"):
                    continue
                name = self._ALPINE_CONSTRAINT_RE.split(token, maxsplit=1)[0].strip()
                if name and ":" not in name:
                    names.add(name)
        return sorted(names)

    def _gentoo_world_packages(self) -> list[str] | None:
        lines = self._read_lines("/var/lib/portage/world")
        if lines is None:
            return None
        names: set[str] = set()
        for line in lines:
            if line.startswith("@"):
                continue
            m = self._GENTOO_ATOM_RE.match(line)
            if not m:
                continue
            op, atom = m.groups()
            if op.startswith("!"):
                continue
            if op:
                atom = self._GENTOO_VERSION_RE.sub("", atom)
            if "/" in atom:
                names.add(atom)
        return sorted(names)

    def _collect_explicit_packages(self) -> tuple[list[str], list[str]]:
        fam = self.family()

        if fam == "arch":
            foreign = set(_run_capture(["pacman", "-Qqm"]))
            explicit = set(_run_capture(["pacman", "-Qqe"]))
            aur = sorted(foreign & explicit)
            basic = sorted(explicit - foreign)
            return basic, aur

        if fam == "debian":
            return sorted(_run_capture(["apt-mark", "showmanual"])), []

        if fam in ("fedora", "fedora-atomic"):
            if fam == "fedora-atomic":
                layered = self._ostree_layered_packages()
                if layered is not None:
                    return layered, []
            raw = _run_capture(["sh", "-c",
                                "dnf repoquery --userinstalled -q --queryformat '%{name}\\n' 2>/dev/null"], timeout=90)
            if not raw:
                raw = _run_capture(["sh", "-c", "rpm -qa --qf '%{NAME}\\n' 2>/dev/null"])
            return sorted(set(raw)), []

        if fam == "amazon2":
            raw = _run_capture(["sh", "-c", "yumdb search reason user 2>/dev/null"])
            names = []
            for entry in raw:
                entry = entry.strip()
                if not entry or ":" not in entry and "-" not in entry:
                    continue
                entry = entry.split(":", 1)[1] if re.match(r"^\d+:", entry) else entry
                name = _VER_PKG.sub("", entry).strip()
                if name:
                    names.append(name)
            return sorted({n for n in names if self.valid(n)}), []

        if fam in ("suse", "suse-immutable"):
            raw = _run_capture(["zypper", "--no-refresh", "--non-interactive", "search", "--installed-only"])
            marked: set[str] = set()
            every: set[str] = set()
            for line in raw:
                cols = [c.strip() for c in line.split("|")]
                if len(cols) < 3 or not cols[0].startswith("i") or not self.valid(cols[1]):
                    continue
                every.add(cols[1])
                if cols[0].startswith("i+"):
                    marked.add(cols[1])
            return sorted(marked or every), []

        if fam == "void":
            raw = _run_capture(["xbps-query", "-m"])
            return sorted(_VER_PKG.sub("", entry).strip() for entry in raw if entry), []

        if fam == "alpine":
            world = self._alpine_world_packages()
            if world:
                return world, []
            return sorted(_run_capture(["apk", "info"])), []

        if fam == "gentoo":
            world = self._gentoo_world_packages()
            if world:
                return world, []
            return sorted(_run_capture(["sh", "-c", "qlist -I -C 2>/dev/null"])), []

        if fam == "nixos":
            raw = _run_capture(["nix-env", "-q"])
            return sorted(_VER_PKG.sub("", entry).strip() for entry in raw if entry), []

        if fam == "slackware":
            raw = _run_capture(["sh", "-c", "ls /var/log/packages/ 2>/dev/null"])
            return sorted(_VER_PKG.sub("", entry).strip() for entry in raw if entry), []

        if fam == "solus":
            raw = _run_capture(["eopkg", "list-installed", "-N"])
            names = [line.split(" - ", 1)[0].strip() for line in raw]
            return sorted(n for n in names if n), []

        raise RuntimeError(f"Package detection not supported for distro family '{fam}'.")

    @staticmethod
    def detect_session() -> str | None:
        if _session_cache:
            return _session_cache[0]

        result: str | None = None
        for var in ("XDG_CURRENT_DESKTOP", "XDG_SESSION_DESKTOP", "DESKTOP_SESSION"):
            for part in os.getenv(var, "").split(":"):
                token = part.strip().lower()
                if token.startswith("x-"):
                    token = token[2:]
                match = _SESSION_LOWER.get(token)
                if match:
                    result = match
                    break
            if result:
                break

        if result is None:
            try:
                _MAX_PROCS = 2000
                _count = 0
                with os.scandir("/proc") as it:
                    for entry in it:
                        if not entry.name.isdigit():
                            continue
                        _count += 1
                        if _count > _MAX_PROCS:
                            break
                        try:
                            with open(f"/proc/{entry.name}/comm", encoding="utf-8", errors="replace") as fh:
                                comm = fh.read().strip().lower()
                        except OSError:
                            continue
                        if comm in _WM_PROCS:
                            result = _WM_PROCS[comm]
                            break
            except Exception as err:
                logger.error("Error detect_session: %s", err)

        if result is not None:
            _session_cache.append(result)
        return result

    @staticmethod
    def systemd_running() -> bool:
        return os.path.isdir("/run/systemd/system") and _which("systemctl") is not None

    @staticmethod
    def systemd_unit_exists(unit: str) -> bool:
        if not LinuxDistroHelper.systemd_running():
            return False
        try:
            r = subprocess.run(["systemctl", "cat", "--no-pager", "--", unit],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               stdin=subprocess.DEVNULL, timeout=10, check=False)
            return r.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    def get_shell_package_name(self, shell_name: str) -> str:
        if shell_name.lower() in ("pwsh", "powershell"):
            return "powershell-bin" if self.family() == "arch" else "powershell"
        return _SHELL_PKG_MAP.get(shell_name.lower(), shell_name.lower())

    def get_shell_binary_name(self, shell_name: str) -> str:
        pkg = self.get_shell_package_name(shell_name)
        return _SHELL_BINARIES.get(pkg, pkg)

    def get_ssh_packages(self)       -> list[Any]:
        return _lookup(_SSH_PKGS, self.family())

    def get_samba_packages(self)     -> list[Any]:
        return _lookup(_SAMBA_PKGS, self.family())

    def get_bluetooth_packages(self) -> list[Any]:
        return _lookup(_BT_PKGS, self.family())

    def get_cron_packages(self)      -> list[Any]:
        return _lookup(_CRON_PKGS, self.family())

    @staticmethod
    def init_system() -> str:
        if LinuxDistroHelper.systemd_running():
            return "systemd"
        if _which("rc-update") and _which("rc-service"):
            return "openrc"
        if _which("dinitctl"):
            return "dinit"
        if _which("sv") and any(os.path.isdir(d) for d in ("/var/service", "/etc/runit/runsvdir/default",
                                                             "/etc/service", "/run/runit/service")):
            return "runit"
        if os.path.isdir("/etc/rc.d") and any(Path("/etc/rc.d").glob("rc.*")):
            return "rc.d"
        if os.path.isdir("/etc/init.d"):
            return "sysv"
        return "unknown"

    def get_bluetooth_service_name(self) -> str:
        if self.distro_id_raw == "artix" or self.family() == "void":
            return "bluetoothd"
        return "bluetooth"

    def get_printer_service_name(self) -> str:
        init = self.init_system()
        if init == "systemd":
            return "cups.socket"
        if init in ("openrc", "runit", "dinit"):
            return "cupsd"
        if os.path.isfile("/etc/rc.d/rc.cups"):
            return "cups"
        return "cupsd" if os.path.isfile("/etc/init.d/cupsd") else "cups"

    def get_ssh_service_name(self)   -> str:
        return _SSH_SVC.get(self.family())   or _SSH_SVC[None]

    def get_samba_service_name(self) -> str:
        if self.distro_id_raw == "artix":
            return "smbd"
        return _SAMBA_SVC.get(self.family()) or _SAMBA_SVC[None]

    def get_cron_service_name(self)  -> str:
        return _CRON_SVC.get(self.family())  or _CRON_SVC[None]

    _FIREWALL_PKGS: ClassVar[dict] = {
        "debian": ["ufw"], "arch": ["ufw"], "void": ["ufw"], "gentoo": ["net-firewall/ufw"],
        "fedora": ["firewalld"], "fedora-atomic": ["firewalld"], "amazon2": ["firewalld"],
        "suse": ["firewalld"], "suse-immutable": ["firewalld"],
        "alpine": ["ufw"], "solus": ["ufw"], "nixos": ["ufw"], "slackware": [], None: ["ufw"],
    }
    _FIREWALL_SVC: ClassVar[dict] = {"fedora": "firewalld", "fedora-atomic": "firewalld", "amazon2": "firewalld",
                           "suse": "firewalld", "suse-immutable": "firewalld", None: "ufw"}

    _FIREWALL_PKGS_BY_BACKEND: ClassVar[dict[str, dict]] = {
        "ufw":       {"gentoo": ["net-firewall/ufw"], "slackware": [], None: ["ufw"]},
        "firewalld": {"gentoo": ["net-firewall/firewalld"], "slackware": [], None: ["firewalld"]},
    }

    def get_firewall_packages(self) -> list[Any]:
        return _lookup(self._FIREWALL_PKGS, self.family())

    def get_firewall_service_name(self) -> str:
        return self._FIREWALL_SVC.get(self.family()) or self._FIREWALL_SVC[None]

    def firewall_supported(self) -> bool:
        return bool(self.get_firewall_packages())

    def get_firewall_packages_for(self, backend: str) -> list[Any]:
        table = self._FIREWALL_PKGS_BY_BACKEND.get((backend or "").strip().lower())
        if table is None:
            return self.get_firewall_packages()
        return _lookup(table, self.family())

    _NTP_PKGS: ClassVar[dict] = {
        "debian": ["systemd-timesyncd"], "arch": [], "fedora": ["chrony"], "fedora-atomic": [], "amazon2": ["chrony"],
        "suse": ["chrony"], "suse-immutable": ["chrony"], "void": ["chrony"], "alpine": ["chrony"],
        "gentoo": ["net-misc/chrony"], "solus": ["chrony"], "nixos": [], "slackware": [], None: [],
    }

    _NTP_SVC: ClassVar[dict[str, str]] = {
        "debian": "systemd-timesyncd", "arch": "systemd-timesyncd", "nixos": "systemd-timesyncd",
        "fedora": "chronyd", "fedora-atomic": "chronyd", "amazon2": "chronyd", "suse": "chronyd",
        "suse-immutable": "chronyd", "solus": "chronyd", "gentoo": "chronyd", "void": "chronyd",
        "alpine": "chronyd",
    }

    def _ntp_without_systemd(self) -> bool:
        return self.family() in ("debian", "arch") and not self.systemd_running()

    def get_ntp_packages(self) -> list[Any]:
        if self._ntp_without_systemd():
            return ["chrony"]
        return _lookup(self._NTP_PKGS, self.family())

    def get_ntp_service_name(self) -> str:
        if self._ntp_without_systemd():
            return "chrony" if self.family() == "debian" else "chronyd"
        svc = self._NTP_SVC.get(self.family())
        if svc:
            return svc
        if _which("timedatectl"):
            return "systemd-timesyncd"
        return "chronyd"

    def ntp_supported(self) -> bool:
        if self.family() in self._NTP_SVC:
            return True
        return bool(_which("timedatectl") or _which("chronyd") or _which("chronyc"))

    def get_printer_packages(self) -> list[Any]:
        return _lookup(_PRINTER_PKGS, self.family())

    def get_at_packages(self)      -> list[Any]:
        return _lookup(_AT_PKGS, self.family())

    def get_flatpak_packages(self) -> list[Any]:
        return _lookup(_FLATPAK_PKGS, self.family())

    def get_snap_packages(self)    -> list[Any]:
        return _lookup(_SNAP_PKGS, self.family())

    @staticmethod
    def flatpak_add_flathub() -> str:
        return "sudo flatpak remote-add --if-not-exists flathub https://dl.flathub.org/repo/flathub.flatpakrepo"

    @staticmethod
    def _sudo_noninteractive_ok() -> bool:
        from privileged import passwordless_sudo
        return passwordless_sudo()

    @staticmethod
    def _privileged_run(args: list[str], timeout: int, *, text: bool) -> subprocess.CompletedProcess | None:
        from privileged import run_privileged
        return run_privileged(args, timeout=timeout, text=text)

    @staticmethod
    def _sudo_capture(args: list[str], timeout: int = 10) -> str | None:
        r = LinuxDistroHelper._privileged_run(args, timeout, text=True)
        return r.stdout if r is not None and r.returncode == 0 else None

    @staticmethod
    def _sudo_capture_bytes(args: list[str], timeout: int = 10) -> bytes | None:
        r = LinuxDistroHelper._privileged_run(args, timeout, text=False)
        return r.stdout if r is not None and r.returncode == 0 else None

    @staticmethod
    def set_privileged_reader(reader: "Callable[[Path], str | None] | None") -> None:
        with _boot_lock:
            _priv_reader[:] = [reader] if reader is not None else []
            _default_kernel_cache.clear()

    @staticmethod
    def _privileged_reader() -> "Callable[[Path], str | None] | None":
        with _boot_lock:
            return _priv_reader[0] if _priv_reader else None

    @staticmethod
    def read_text_priv(path: Path) -> str | None:
        try:
            return path.read_text(encoding="utf-8", errors="replace")
        except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
            return None
        except OSError:
            pass
        reader = LinuxDistroHelper._privileged_reader()
        if reader is not None:
            try:
                text = reader(path)
            except Exception as exc:
                logger.debug("privileged read %s: %s", path, exc)
                text = None
            if text is not None:
                return text
        return LinuxDistroHelper._sudo_capture(["cat", str(path)])

    @staticmethod
    def list_dir_priv(path: Path, suffix: str = "") -> list[str]:
        names: list[str]
        try:
            names = sorted(p.name for p in path.iterdir())
        except (FileNotFoundError, NotADirectoryError):
            names = []
        except OSError:
            out = LinuxDistroHelper._sudo_capture(["ls", "-1", str(path)])
            names = sorted(n.strip() for n in out.splitlines() if n.strip()) if out else []
        low = suffix.lower()
        return [n for n in names if not low or n.lower().endswith(low)]

    @staticmethod
    def path_exists_priv(path: Path, *, directory: bool = False) -> bool:
        try:
            st = os.stat(path)
            return stat.S_ISDIR(st.st_mode) if directory else True
        except PermissionError:
            pass
        except (OSError, ValueError):
            return False
        return LinuxDistroHelper._sudo_capture(["test", "-d" if directory else "-e", str(path)]) is not None

    @staticmethod
    def read_efi_var(name: str, guid: str = _SD_BOOT_GUID) -> str | None:
        var_path = _EFIVARS_DIR / f"{name}-{guid}"
        raw: bytes | None
        try:
            raw = var_path.read_bytes()
        except (FileNotFoundError, NotADirectoryError):
            return None
        except OSError:
            raw = LinuxDistroHelper._sudo_capture_bytes(["cat", str(var_path)])
        if not raw or len(raw) <= 4:
            return None
        return raw[4:].decode("utf-16-le", errors="ignore").replace("\x00", "").strip() or None

    @staticmethod
    def detect_esp() -> Path:
        with _boot_lock:
            if _esp_cache:
                return _esp_cache[0]
        result = LinuxDistroHelper._detect_esp_uncached()
        with _boot_lock:
            if not _esp_cache:
                _esp_cache.append(result)
            return _esp_cache[0]

    @staticmethod
    def _detect_esp_uncached() -> Path:
        candidates = LinuxDistroHelper._iter_esp_candidates()
        for esp in candidates:
            if LinuxDistroHelper._path_has_systemd_boot(esp):
                return esp
        for esp in candidates:
            if LinuxDistroHelper.path_exists_priv(esp / "EFI", directory=True):
                return esp
        return candidates[0] if candidates else Path("/boot")

    @staticmethod
    def detect_uki_mode(esp: Path | None = None) -> bool:
        roots = [esp] if esp is not None else LinuxDistroHelper.esp_roots()
        return any(LinuxDistroHelper.list_dir_priv(root / "EFI" / "Linux", ".efi") for root in roots)

    @staticmethod
    def _iter_esp_candidates() -> list[Path]:
        now = time.monotonic()
        with _boot_lock:
            if _esp_cand_cache and now - _esp_cand_cache[0][0] < _ESP_CAND_TTL:
                return list(_esp_cand_cache[0][1])
        found = LinuxDistroHelper._scan_esp_candidates()
        with _boot_lock:
            _esp_cand_cache[:] = [(time.monotonic(), list(found))]
        return found

    @staticmethod
    def _scan_esp_candidates() -> list[Path]:
        seen: set[Path] = set()
        candidates: list[Path] = []

        def _add(_p: Path) -> None:
            try:
                _r = _p.resolve()
            except (OSError, RuntimeError):
                _r = _p
            if _r in seen:
                return
            try:
                present = _p.exists()
            except (PermissionError, OSError):
                present = True
            if present:
                seen.add(_r)
                candidates.append(_p)

        if _which("bootctl"):
            for cmd in (["bootctl", "--print-esp-path"], ["bootctl", "--print-boot-path"]):
                try:
                    r = subprocess.run(cmd, capture_output=True, text=True, stdin=subprocess.DEVNULL,
                                       timeout=10, check=False)
                    out = r.stdout.strip() if r.returncode == 0 else ""
                except (OSError, subprocess.SubprocessError):
                    out = ""
                if not out:
                    out = (LinuxDistroHelper._sudo_capture(cmd) or "").strip()
                if out:
                    _add(Path(out))

        try:
            with open("/proc/mounts", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    parts = line.split()
                    if len(parts) < 2:
                        continue
                    mp = Path(_unescape_mount_field(parts[1]))
                    fstype = parts[2].lower() if len(parts) >= 3 else ""
                    if fstype in ("vfat", "fat", "fat32", "msdos", "exfat") or mp.name in ("efi", "esp", "boot") or str(mp) in ("/efi", "/boot/efi", "/esp"):
                        _add(mp)
        except OSError:
            pass

        for p in (Path("/efi"), Path("/esp"), Path("/boot/efi"), Path("/boot")):
            _add(p)

        return candidates

    @staticmethod
    def _path_has_systemd_boot(esp: Path) -> bool:
        exists = LinuxDistroHelper.path_exists_priv
        if exists(esp / "loader" / "loader.conf"):
            return True
        return any(exists(esp / "EFI" / "systemd" / f"systemd-boot{arch}.efi")
                   for arch in ("x64", "aa64", "ia32", "arm", "riscv64", "loongarch64"))

    @staticmethod
    def detect_grub_cfg() -> Path | None:
        exists = LinuxDistroHelper.path_exists_priv
        for cfg in (Path("/boot/grub/grub.cfg"), Path("/boot/grub2/grub.cfg")):
            if exists(cfg):
                return cfg
        bases: list[Path] = [Path("/boot/efi/EFI"), Path("/efi/EFI"), Path("/boot/EFI"), Path("/esp/EFI"),
                             Path("/boot/firmware/EFI")]
        for esp in LinuxDistroHelper._iter_esp_candidates():
            bases.append(esp / "EFI")
        seen: set[str] = set()
        for base in bases:
            if str(base) in seen:
                continue
            seen.add(str(base))
            for vendor in LinuxDistroHelper.list_dir_priv(base):
                cfg = base / vendor / "grub.cfg"
                if exists(cfg):
                    return cfg
        return None

    @staticmethod
    def grub_tool(name: str) -> str | None:
        return _which(name) or _which(name.replace("grub-", "grub2-", 1))

    @staticmethod
    def detect_bootloader() -> str:
        with _boot_lock:
            if _bootloader_cache:
                return _bootloader_cache[0]
        result = LinuxDistroHelper._detect_bootloader_uncached()
        if result == "unknown":
            return result
        with _boot_lock:
            if not _bootloader_cache:
                _bootloader_cache.append(result)
            return _bootloader_cache[0]

    @staticmethod
    def _efibootmgr_output() -> str:
        if not _which("efibootmgr"):
            return ""
        try:
            r = subprocess.run(["efibootmgr"], capture_output=True, text=True, stdin=subprocess.DEVNULL,
                               timeout=10, check=False)
            if r.returncode == 0 and r.stdout.strip():
                return r.stdout
        except (OSError, subprocess.SubprocessError):
            pass
        return LinuxDistroHelper._sudo_capture(["efibootmgr"]) or ""

    @staticmethod
    def _detect_bootloader_uncached() -> str:
        loader_info = (LinuxDistroHelper.read_efi_var("LoaderInfo") or "").lower()
        booted_by_other = bool(loader_info) and "systemd-boot" not in loader_info
        if "systemd-boot" in loader_info:
            return "systemd-boot"
        if booted_by_other:
            for key, name in (("refind", "refind"), ("limine", "limine"), ("grub", "grub")):
                if key in loader_info:
                    return name

        if not booted_by_other and _which("bootctl"):
            try:
                r = subprocess.run(["bootctl", "is-installed"], capture_output=True, text=True, timeout=10,
                                   stdin=subprocess.DEVNULL, check=False)
                answer = r.stdout.strip().lower() if r.returncode == 0 else ""
            except (OSError, subprocess.SubprocessError):
                answer = ""
            if not answer:
                answer = (LinuxDistroHelper._sudo_capture(["bootctl", "is-installed"]) or "").strip().lower()
            if answer == "yes":
                return "systemd-boot"

        esp_candidates = LinuxDistroHelper._iter_esp_candidates()
        if not booted_by_other:
            for esp in esp_candidates:
                if LinuxDistroHelper._path_has_systemd_boot(esp):
                    return "systemd-boot"

        if LinuxDistroHelper.detect_grub_cfg() is not None:
            return "grub"

        exists = LinuxDistroHelper.path_exists_priv
        for esp in esp_candidates:
            if exists(esp / "EFI" / "refind" / "refind.conf") or exists(esp / "EFI" / "refind" / "refind_x64.efi"):
                return "refind"
            if any(exists(esp / n) for n in ("limine.conf", "limine.cfg")) or \
                    any(exists(esp / sub / "limine.conf") for sub in ("EFI/limine", "limine", "boot/limine", "boot")):
                return "limine"
        for cfg, name in ((Path("/boot/refind_linux.conf"), "refind"),
                          (Path("/boot/limine.conf"), "limine"),
                          (Path("/boot/limine.cfg"), "limine"),
                          (Path("/boot/limine/limine.conf"), "limine"),
                          (Path("/boot/syslinux/syslinux.cfg"), "syslinux"),
                          (Path("/boot/syslinux/extlinux.conf"), "syslinux"),
                          (Path("/boot/extlinux/extlinux.conf"), "syslinux"),
                          (Path("/etc/lilo.conf"), "lilo"),
                          (Path("/boot/firmware/cmdline.txt"), "rpi"),
                          (Path("/boot/cmdline.txt"), "rpi")):
            if exists(cfg):
                return name

        if Path("/sys/firmware/efi").exists():
            out = LinuxDistroHelper._efibootmgr_output().lower()
            if out:
                if "linux boot manager" in out or "systemd-boot" in out:
                    return "systemd-boot"
                if "refind" in out:
                    return "refind"
                if "limine" in out:
                    return "limine"
                if "grub" in out:
                    return "grub"
                if "vmlinuz" in out or "efistub" in out or "initrd=" in out:
                    return "efistub"
                if any(key in out for key in ("shim", "ubuntu", "debian", "fedora", "opensuse", "centos",
                                              "rocky", "almalinux", "red hat", "suse")):
                    return "grub"

        return "unknown"

    @staticmethod
    def invalidate_boot_caches() -> None:
        with _boot_lock:
            _bootloader_cache.clear()
            _esp_cache.clear()
            _esp_cand_cache.clear()
            _default_kernel_cache.clear()
        from privileged import invalidate_sudo_probe
        invalidate_sudo_probe()

    def get_ucode_package(self) -> str | None:
        cpu_vendor = self.detect_cpu_vendor()
        if not cpu_vendor:
            return None
        pkg = _UCODE_PKGS.get(cpu_vendor, {}).get(self.family(), "")
        if not pkg or pkg.startswith("hardware.cpu"):
            return None
        return pkg

    @staticmethod
    def detect_cpu_vendor() -> str | None:
        if _cpu_vendor_cache:
            return _cpu_vendor_cache[0]
        result: str | None = None
        try:
            with open("/proc/cpuinfo", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if line.startswith(("vendor_id", "CPU implementer")):
                        val = line.split(":", 1)[-1].strip().lower()
                        if "intel" in val:
                            result = "intel"
                        elif "amd" in val:
                            result = "amd"
                        if result:
                            break
        except OSError as exc:
            logger.warning("CPU vendor detection: %s", exc)
        _cpu_vendor_cache.append(result)
        return result

    @staticmethod
    def detect_running_kernel_variant() -> str:
        try:
            tag = _kernel_tag(os.uname().release)
        except OSError:
            tag = None
        if tag in ("hardened", "lts", "zen"):
            return f"linux-{tag}"
        return "linux"

    def detect_installed_kernel_variants(self) -> set[str]:
        if not self.arch_kernel_names():
            return set()
        names = self.installed_names()
        if names is not None:
            return {v for v in ARCH_KERNEL_VARIANTS if v in names}
        return {v for v in ARCH_KERNEL_VARIANTS if self.package_is_installed(v, allow_bulk=False)}

    @staticmethod
    def _variant_from_text(value: str) -> str | None:
        val = value.lower()
        m = _VMLINUZ_RE.search(val)
        if m:
            candidate = m.group(1).rstrip("-.")
            if candidate in ARCH_KERNEL_VARIANTS:
                return candidate
        for tag in ("hardened", "zen", "lts"):
            if re.search(r"(?<![a-z0-9])" + tag + r"(?![a-z0-9])", val):
                return f"linux-{tag}"
        return None

    @staticmethod
    def esp_roots() -> list[Path]:
        roots: list[Path] = []
        seen: set[str] = set()
        for path in (LinuxDistroHelper.detect_esp(), *LinuxDistroHelper._iter_esp_candidates(),
                     Path("/efi"), Path("/boot/efi"), Path("/boot")):
            key = str(path)
            if key not in seen:
                seen.add(key)
                roots.append(path)
        return roots

    @staticmethod
    def _resolve_entry_variant(roots: list[Path], entry: str) -> str | None:
        name = Path(entry.strip().strip('"').replace("\\", "/")).name
        if not name:
            return None

        variant = LinuxDistroHelper._variant_from_text(name)
        if variant:
            return variant

        if name.lower().endswith(".conf"):
            for root in roots:
                content = LinuxDistroHelper.read_text_priv(root / "loader" / "entries" / name)
                if not content:
                    continue
                for line in content.splitlines():
                    key = line.strip().lower()
                    if key.startswith(("linux", "initrd", "efi ", "version", "title")):
                        variant = LinuxDistroHelper._variant_from_text(key)
                        if variant:
                            return variant
                if _PLAIN_VMLINUZ_RE.search(content.lower()):
                    return "linux"

        lower = name.lower()
        if "linux" in lower or "arch" in lower:
            return "linux"
        return None

    @staticmethod
    def _expand_entry_glob(roots: list[Path], pattern: str) -> list[str]:
        names: list[str] = []
        for root in roots:
            names += LinuxDistroHelper.list_dir_priv(root / "loader" / "entries", ".conf")
            names += LinuxDistroHelper.list_dir_priv(root / "EFI" / "Linux", ".efi")
        pat = pattern.lower()
        return [n for n in dict.fromkeys(names) if fnmatch.fnmatchcase(n.lower(), pat)]

    @staticmethod
    def _bootctl_default_blob() -> str:
        if not _which("bootctl"):
            return ""
        try:
            r = subprocess.run(["bootctl", "list", "--json=short"], capture_output=True, text=True,
                               stdin=subprocess.DEVNULL, timeout=15, check=False)
            raw = r.stdout if r.returncode == 0 and r.stdout.strip() else ""
        except (OSError, subprocess.SubprocessError):
            raw = ""
        if not raw:
            raw = LinuxDistroHelper._sudo_capture(["bootctl", "list", "--json=short"], timeout=15) or ""
        if not raw.strip():
            return ""
        try:
            entries = json.loads(raw)
        except ValueError:
            return ""
        if not isinstance(entries, list):
            return ""
        for item in entries:
            if isinstance(item, dict) and item.get("isDefault"):
                fields = [str(item.get(key, "")) for key in ("linux", "id", "path", "version", "sortKey", "title")]
                return " ".join(f for f in fields if f)
        return ""

    @staticmethod
    def _loader_conf_defaults(roots: list[Path]) -> list[str]:
        values: list[str] = []
        for root in roots:
            text = LinuxDistroHelper.read_text_priv(root / "loader" / "loader.conf")
            if not text:
                continue
            for line in text.splitlines():
                stripped = line.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                parts = stripped.split(None, 1)
                if len(parts) == 2 and parts[0].lower() == "default":
                    value = parts[1].strip()
                    if value and value not in values:
                        values.append(value)
                    break
        return values

    @staticmethod
    def _systemd_boot_default_variant() -> str | None:
        roots = LinuxDistroHelper.esp_roots()

        blob = LinuxDistroHelper._bootctl_default_blob()
        if blob:
            variant = LinuxDistroHelper._variant_from_text(blob)
            if variant:
                return variant

        entries: list[str] = []
        efi_default = LinuxDistroHelper.read_efi_var("LoaderEntryDefault")
        if efi_default:
            entries.append(efi_default)
        entries.extend(LinuxDistroHelper._loader_conf_defaults(roots))
        if blob:
            entries.append(blob)

        for raw_entry in entries:
            entry = raw_entry
            if entry.startswith("@"):
                entry = LinuxDistroHelper.read_efi_var(
                    "LoaderEntrySelected" if entry.lower() == "@current" else "LoaderEntryLastBooted") or ""
                if not entry:
                    continue
            if any(ch in entry for ch in "*?["):
                matches = LinuxDistroHelper._expand_entry_glob(roots, entry)
                variants = {v for v in (LinuxDistroHelper._resolve_entry_variant(roots, m) for m in matches) if v}
                if len(variants) == 1:
                    return variants.pop()
                continue
            variant = LinuxDistroHelper._resolve_entry_variant(roots, entry)
            if variant:
                return variant
        logger.debug("systemd-boot default undetermined (roots=%s, privileged=%s)",
                     [str(r) for r in roots], LinuxDistroHelper._sudo_noninteractive_ok())
        return None

    @staticmethod
    def _grub_default_kernel() -> str | None:
        default_val = ""
        text = LinuxDistroHelper.read_text_priv(Path("/etc/default/grub")) or ""
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.upper().startswith("GRUB_DEFAULT="):
                default_val = stripped.split("=", 1)[1].strip().strip("\"'")
                break

        if default_val.lower() == "saved":
            default_val = ""
            editenv = LinuxDistroHelper.grub_tool("grub-editenv")
            if editenv:
                try:
                    r = subprocess.run([editenv, "list"], capture_output=True, text=True,
                                       stdin=subprocess.DEVNULL, timeout=10, check=False)
                    out = r.stdout if r.returncode == 0 else ""
                except (FileNotFoundError, OSError, subprocess.SubprocessError):
                    out = ""
                if not out:
                    out = LinuxDistroHelper._sudo_capture([editenv, "list"]) or ""
                for line in out.splitlines():
                    if line.startswith("saved_entry="):
                        default_val = line.split("=", 1)[1].strip()
                        break

        if not default_val:
            return None

        variant = LinuxDistroHelper._variant_from_text(default_val)
        if variant:
            return variant

        if default_val.isdigit():
            title = LinuxDistroHelper._grub_entry_title(int(default_val))
            if title is None:
                return None
            variant = LinuxDistroHelper._variant_from_text(title)
            if variant:
                return variant
            return "linux" if _PLAIN_LINUX_RE.search(title.lower()) else None

        return "linux" if _PLAIN_LINUX_RE.search(default_val.lower()) else None

    @staticmethod
    def _grub_entry_title(index: int) -> str | None:
        cfg = LinuxDistroHelper.detect_grub_cfg()
        if cfg is None:
            return None
        text = LinuxDistroHelper.read_text_priv(cfg)
        if not text:
            return None
        depth = 0
        position = 0
        target_kind: str | None = None
        first_child_title: str | None = None
        for raw in text.splitlines():
            line = raw.strip()
            match = _GRUB_ENTRY_RE.match(line)
            if match:
                if target_kind == "submenu" and depth == 1 and match.group(1) == "menuentry" \
                        and first_child_title is None:
                    first_child_title = match.group(2)
                if depth == 0:
                    if position == index:
                        if match.group(1) == "menuentry":
                            return match.group(2)
                        target_kind = "submenu"
                    else:
                        position += 1
                if line.endswith("{"):
                    depth += 1
                continue
            if depth:
                depth += line.count("{") - line.count("}")
                depth = max(depth, 0)
                if target_kind == "submenu" and depth == 0:
                    return first_child_title
        return first_child_title if target_kind == "submenu" else None

    @staticmethod
    def detect_system_default_kernel(bootloader: str | None = None) -> str | None:
        bl = bootloader or LinuxDistroHelper.detect_bootloader()
        with _boot_lock:
            if bl in _default_kernel_cache:
                return _default_kernel_cache[bl]
        result = LinuxDistroHelper._detect_default_kernel_uncached(bl)
        if result is not None:
            with _boot_lock:
                _default_kernel_cache[bl] = result
        return result

    @staticmethod
    def _detect_default_kernel_uncached(bootloader: str) -> str | None:
        try:
            if bootloader == "systemd-boot":
                return LinuxDistroHelper._systemd_boot_default_variant()

            if bootloader == "grub":
                return LinuxDistroHelper._grub_default_kernel()
        except OSError as exc:
            logger.debug("detect_system_default_kernel(%s): %s", bootloader, exc)
        return None
