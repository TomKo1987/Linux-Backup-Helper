import hashlib
import os
import re
import stat
import subprocess
from functools import lru_cache as _lru_cache
from pathlib import Path

from PyQt6.QtCore import Qt, QThread, pyqtSignal
from PyQt6.QtWidgets import (
    QHBoxLayout, QLabel, QProgressBar, QSizePolicy, QVBoxLayout, QWidget
)

from dotfiles_manager import first_path
from drive_utils import check_drives_to_mount, mount_required_drives
from linux_distro_helper import LinuxDistroHelper, USER_SHELLS, ARCH_KERNEL_VARIANTS, _which
from state import S, logger, active_pkg_names, active_dotfiles, frozen_safe_env, sort_pkg_list
from themes import current_theme, font_sz
from translations import tr
from ui_utils import color_style

_HTML_TAG_RE = re.compile(r"<[^>]+>")


def _clean_title(text: str) -> str: return _HTML_TAG_RE.sub(" ", text).strip()


def _ep(path_str: str) -> Path: return Path(path_str.strip()).expanduser()


def _stat_or_none(path: Path) -> "os.stat_result | None":
    try:
        return path.stat()
    except OSError:
        return None


def _sha256(path: Path, size: "int | None" = None, limit: int = 8 * 1024 * 1024) -> str | None:
    try:
        if size is None:
            size = path.stat().st_size
        if size > limit:
            return None
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


@_lru_cache(maxsize=1024)
def _sha256_cached(path_str: str, _mtime_ns: int, size: int) -> str | None:
    return _sha256(Path(path_str), size=size)


def _hash_v(p: Path, st: "os.stat_result | None" = None) -> str | None:
    try:
        if st is None:
            st = p.stat()
        return _sha256_cached(str(p), st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _surface_mtime(path: Path, root_st: "os.stat_result | None" = None) -> float:
    st = root_st if root_st is not None else _stat_or_none(path)
    if st is None:
        return 0.0
    best = st.st_mtime
    if stat.S_ISDIR(st.st_mode):
        try:
            with os.scandir(path) as it:
                for entry in it:
                    try:
                        best = max(best, entry.stat().st_mtime)
                    except OSError:
                        pass
        except OSError:
            pass
    return best


_IGNORE_EXACT: frozenset[str] = frozenset({
    "base", "base-devel", "linux", "linux-firmware", "grub",
    "efibootmgr", "systemd", "glibc", "sudo",
    "networkmanager", "wpa_supplicant", "iwd", "dhcpcd", "dhclient",
    "pipewire", "pipewire-audio", "pipewire-alsa", "pipewire-jack",
    "pipewire-pulse", "pipewire-v4l2", "pipewire-zeroconf",
    "wireplumber", "gst-plugin-pipewire", "libpipewire",
    "pulseaudio", "pulseaudio-alsa", "pulseaudio-bluetooth",
    "pulseaudio-jack", "pulseaudio-zeroconf",
    "libpulse", "alsa-utils", "alsa-lib", "alsa-firmware",
    "plasma-desktop", "plasma-workspace",
    "gnome-shell", "gnome-session", "gnome-settings-daemon",
    "xfce4-session", "xfce4-panel", "xfdesktop", "xfwm4",
    "lxqt-session", "lxsession",
    "cinnamon", "mate-session-manager",
    "budgie-desktop", "deepin-session-shell",
    "sddm", "gdm", "lightdm", "lxdm",
    "xorg-server", "xwayland",
    "libappindicator-gtk3", "libappindicator-gtk2",
    "btrfs-progs", "e2fsprogs", "xfsprogs", "f2fs-tools",
    "dosfstools", "exfatprogs", "ntfs-3g", "jfsutils",
    "nilfs-utils", "bcachefs-tools", "reiserfsprogs",
})

_IGNORE_PREFIXES: tuple[str, ...] = (
    "plasma-",
    "kf5-", "kf6-",
    "pipewire-",
    "pulseaudio-",
    "xfce4-",
    "gnome-",
    "libappindicator",
)


_FAMILY_NOISE: dict[str, tuple[frozenset[str], tuple[str, ...]]] = {
    "debian": (frozenset({"base-files", "base-passwd", "network-manager", "gdm3", "sddm", "lightdm", "grub-pc",
                          "shim-signed", "ubuntu-minimal", "ubuntu-standard", "ubuntu-server"}),
               ("linux-image-", "linux-headers-", "linux-modules-", "linux-tools-", "linux-generic",
                "grub-efi", "task-")),
    "fedora": (frozenset({"kernel", "kernel-core", "kernel-modules", "kernel-modules-core", "kernel-modules-extra",
                          "NetworkManager"}),
               ("kernel-", "grub2-", "shim-", "fedora-release")),
    "suse": (frozenset({"kernel-default", "kernel-default-base", "NetworkManager", "grub2"}),
             ("kernel-", "grub2-", "patterns-", "openSUSE-release")),
    "alpine": (frozenset({"alpine-base", "alpine-baselayout", "alpine-keys", "alpine-release", "busybox", "musl",
                          "apk-tools", "openrc", "syslinux", "grub", "grub-efi"}),
               ("linux-", "alpine-", "musl")),
    "gentoo": (frozenset({"sys-apps/baselayout", "sys-apps/openrc"}), ("sys-kernel/", "sys-boot/")),
    "void": (frozenset({"base-system", "linux", "grub", "runit-void"}),
             ("linux5", "linux6", "linux-headers", "linux-firmware", "base-", "grub-")),
}
_FAMILY_NOISE_ALIAS: dict[str, str] = {"fedora-atomic": "fedora", "amazon2": "fedora", "suse-immutable": "suse"}


def _family_noise(helper: LinuxDistroHelper, names: "list[str]") -> frozenset[str]:
    fam = helper.family()
    exact, prefixes = _FAMILY_NOISE.get(_FAMILY_NOISE_ALIAS.get(fam, fam), (frozenset(), ()))
    if not exact and not prefixes:
        return frozenset()
    return frozenset(n for n in names if n in exact or n.startswith(prefixes))


def _specific_applies(entry: dict, session: "str | None") -> bool:
    return bool(session) and entry.get("session") == session


def _add_pkgs_to_profile(basic: "list[str]", aur: "list[str]") -> int:
    changed = 0
    for names, target in ((basic, S.basic_packages), (aur, S.aur_packages)):
        by_name = {p.get("name"): p for p in target if isinstance(p, dict)}
        for name in names:
            existing = by_name.get(name)
            if existing is None:
                entry = {"name": name, "disabled": False}
                target.append(entry)
                by_name[name] = entry
                changed += 1
            elif existing.get("disabled"):
                existing["disabled"] = False
                changed += 1
        sort_pkg_list(target)
    return changed


def _get_sm_managed_packages(helper: LinuxDistroHelper) -> frozenset:
    pkgs: set[str] = {"yay", "paru", "yay-bin", "paru-bin", "yay-git", "paru-git", "reflector"}

    for shell in USER_SHELLS:
        pkgs.add(helper.get_shell_package_name(shell))

    for get_fn in (helper.get_ssh_packages, helper.get_samba_packages,
                   helper.get_bluetooth_packages, helper.get_cron_packages,
                   helper.get_at_packages, helper.get_firewall_packages,
                   lambda: helper.get_firewall_packages_for("ufw"),
                   lambda: helper.get_firewall_packages_for("firewalld"),
                   helper.get_printer_packages, helper.get_flatpak_packages,
                   helper.get_snap_packages, helper.get_ntp_packages):
        try:
            result = get_fn()
            if result:
                pkgs.update(result)
        except (NotImplementedError, OSError, subprocess.SubprocessError):
            pass

    for val in ARCH_KERNEL_VARIANTS.values():
        if val:
            pkgs.add(val[0])
            if len(val) >= 2:
                pkgs.add(val[1])

    try:
        hdr_pkg = helper.get_kernel_headers_pkg()
        if hdr_pkg:
            pkgs.add(hdr_pkg)
        pkgs.update(helper.get_kernel_headers_fallbacks())
    except (NotImplementedError, OSError, subprocess.SubprocessError):
        pass

    pkgs.update({"intel-ucode", "intel-microcode", "microcode_ctl", "ucode-intel", "amd-ucode", "amd64-microcode"})

    try:
        ucode = helper.get_ucode_package()
        if ucode:
            pkgs.add(ucode)
    except (NotImplementedError, OSError, subprocess.SubprocessError):
        pass

    return frozenset(pkgs)


_DE_META_PKGS: tuple[str, ...] = (
    "plasma-desktop", "plasma-meta", "plasma-workspace", "gnome-shell",
    "gnome-session", "xfce4-session", "lxqt-session", "lxsession",
    "cinnamon", "mate-session-manager"
)
_DEP_VER_RE = re.compile(r"[>=<]\S*")


def _get_arch_de_deps(helper: LinuxDistroHelper) -> frozenset[str]:
    if helper.family() != "arch":
        return frozenset()

    result: set[str] = set()
    for meta in _DE_META_PKGS:
        try:
            r = subprocess.run(["pacman", "-Qi", meta],
                               capture_output=True, text=True, timeout=15,
                               env=frozen_safe_env({"LC_ALL": "C"}))
            lines = r.stdout.splitlines()
        except (RuntimeError, subprocess.SubprocessError, OSError):
            continue

        if not lines:
            continue

        in_depends = False
        for line in lines:
            if line.startswith("Depends On"):
                in_depends = True
                _, _, val = line.partition(":")
                for tok in val.split():
                    name = _DEP_VER_RE.sub("", tok).strip()
                    if name and name != "None":
                        result.add(name)
            elif in_depends:
                if not line.startswith((" ", "\t")):
                    break

                for tok in line.split():
                    name = _DEP_VER_RE.sub("", tok).strip()
                    if name and name != "None":
                        result.add(name)

    return frozenset(result)


_OP_SERVICE_ALL: dict[str, str] = {"enable_atd_service": "atd",
                                   "enable_flatpak_integration": "",
                                   "install_snap": "snapd"}

_OP_SERVICE_DYNAMIC_FNS: dict[str, str] = {"enable_bluetooth_service": "get_bluetooth_service_name",
                                           "enable_printer_support": "get_printer_service_name",
                                           "enable_ntp_sync": "get_ntp_service_name",
                                           "enable_ssh_service": "get_ssh_service_name",
                                           "enable_samba_network_filesharing": "get_samba_service_name",
                                           "enable_cronie_service": "get_cron_service_name",
                                           "enable_firewall": "get_firewall_service_name"}


def _resolve_all_ops(helper: LinuxDistroHelper) -> dict[str, str]:
    dynamic = {}
    for op, fn in _OP_SERVICE_DYNAMIC_FNS.items():
        try:
            res = getattr(helper, fn)()
            if op == "enable_firewall":
                res = S.firewall_config.get("backend") or res
            if res:
                dynamic[op] = res
        except Exception as exc:
            logger.debug("Could not resolve dynamic service for %s: %s", op, exc)
    return {**_OP_SERVICE_ALL, **dynamic}


def _get_active_sm_services(helper: LinuxDistroHelper) -> list[tuple[str, str]]:
    all_ops = _resolve_all_ops(helper)
    return [(op, svc) for op, svc in all_ops.items() if op in S.system_manager_ops and svc]


def _get_all_sm_services(helper: LinuxDistroHelper) -> list[tuple[str, str]]:
    return [(op, svc) for op, svc in _resolve_all_ops(helper).items() if svc]


def _unit_name(name: str) -> str:
    return name if name.endswith((".service", ".socket", ".timer")) else f"{name}.service"


def _service_is_active(name: str) -> bool:
    if not os.path.isdir("/run/systemd/system"):
        base = name.split(".", 1)[0]
        for cmd in (["rc-service", base, "status"], ["sv", "status", base], ["dinitctl", "is-started", base]):
            if _which(cmd[0]) is None:
                continue
            try:
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=5, check=False,
                                   stdin=subprocess.DEVNULL, env=frozen_safe_env({"LC_ALL": "C"}))
            except (OSError, subprocess.SubprocessError):
                continue
            out = r.stdout.lower()
            if cmd[0] == "sv":
                return r.returncode == 0 and out.startswith("run")
            if cmd[0] == "dinitctl":
                return r.returncode == 0
            return r.returncode == 0 and "started" in out
        return False
    try:
        r = subprocess.run(["systemctl", "is-active", _unit_name(name)], capture_output=True, text=True,
                           timeout=5, check=False)
        return r.stdout.strip() == "active"
    except (OSError, subprocess.SubprocessError):
        return False


def _ensure_drives_mounted(parent) -> bool:
    needed = check_drives_to_mount(_collect_verify_paths())
    if not needed:
        return True
    return mount_required_drives(needed, parent=parent)


def _collect_verify_paths() -> list[str]:
    paths: list[str] = []
    for sf in active_dotfiles():
        for key in ("source", "destination"):
            v = first_path(sf.get(key, "")).strip()
            if not v:
                continue
            try:
                paths.append(str(_ep(v)))
            except OSError:
                continue
    for entry in S.entries:
        if isinstance(entry, dict):
            for key in ("source", "destination"):
                for p in entry.get(key, []):
                    if not p:
                        continue
                    try:
                        paths.append(str(_ep(p)))
                    except OSError:
                        continue
    return paths


def _check_dotfile_status(sf: dict) -> "dict | None":
    src_raw = first_path(sf.get("source", "")).strip()
    dst_raw = first_path(sf.get("destination", "")).strip()
    if not src_raw or not dst_raw:
        return None
    try:
        src = _ep(src_raw)
        dst = _ep(dst_raw)
    except OSError:
        return {"name": src_raw, "status": "src_missing", "src": src_raw, "dst": dst_raw}
    name = src.name or str(src)
    src_st = _stat_or_none(src)
    dst_st = _stat_or_none(dst)
    if src_st is None:
        status = "src_missing"
    elif dst_st is None:
        status = "dst_missing"
    else:
        h_src, h_dst = _hash_v(src, src_st), _hash_v(dst, dst_st)
        if h_src and h_dst:
            status = "ok" if h_src == h_dst else "changed"
        else:
            status = "ok" if dst_st.st_mtime >= src_st.st_mtime - 2 else "changed"
    return {"name": name, "status": status, "src": str(src), "dst": str(dst)}


class _CaptureWorker(QThread):
    progress = pyqtSignal(str, arguments=[])
    done = pyqtSignal(dict, arguments=[])

    def __init__(self, helper: LinuxDistroHelper) -> None:
        super().__init__()
        self._h = helper

    def run(self) -> None:
        res: dict = {"basic": [], "aur": [], "specific": [], "sys_files": [], "services": [], "error": ""}
        self.progress.emit(tr("Scanning installed packages…"))
        try:
            res["basic"], res["aur"] = self._h.get_explicitly_installed_packages()
        except Exception as exc:
            res["error"] = str(exc)
            logger.error("CaptureWorker: %s", exc)

        self.progress.emit(tr("Checking dotfiles…"))
        try:
            for sf in active_dotfiles():
                entry = _check_dotfile_status(sf)
                if entry is not None:
                    res["sys_files"].append(entry)
        except Exception as exc:
            logger.warning("CaptureWorker: dotfile check failed: %s", exc)

        self.progress.emit(tr("Scanning active services…"))
        try:
            all_services = _get_all_sm_services(self._h)
            for op, svc in all_services:
                res["services"].append({"op": op, "service": svc, "active": _service_is_active(svc),
                                        "in_profile": op in S.system_manager_ops})
        except Exception as exc:
            logger.warning("CaptureWorker: service scan failed: %s", exc)

        self.progress.emit(tr("Checking specific packages…"))
        try:
            spec_entries = [p for p in S.specific_packages if
                            isinstance(p, dict) and not p.get("disabled") and p.get("package")]
            spec_names = [p["package"] for p in spec_entries]
            if spec_names:
                session = self._h.detect_session()
                missing = set(self._h.filter_not_installed(spec_names))
                res["specific"] = [
                    {"name": p["package"], "session": p.get("session", ""), "installed": p["package"] not in missing,
                     "applicable": _specific_applies(p, session)}
                    for p in spec_entries]
        except Exception as exc:
            logger.warning("CaptureWorker: specific package check failed: %s", exc)

        self.progress.emit(tr("Checking profile package status…"))
        try:
            profile_basic_names = active_pkg_names(S.basic_packages)
            profile_aur_names = active_pkg_names(S.aur_packages)
            all_prof = profile_basic_names + profile_aur_names
            if all_prof:
                missing_prof = set(self._h.filter_not_installed(all_prof))
                res["profile_installed_basic"] = {n for n in profile_basic_names if n not in missing_prof}
                res["profile_installed_aur"] = {n for n in profile_aur_names if n not in missing_prof}
            else:
                res["profile_installed_basic"] = set()
                res["profile_installed_aur"] = set()
        except Exception as exc:
            logger.warning("CaptureWorker: profile package install check failed: %s", exc)
            res["profile_installed_basic"] = set()
            res["profile_installed_aur"] = set()

        self.done.emit(res)


class _VerifyWorker(QThread):
    progress = pyqtSignal(str, arguments=[])
    done = pyqtSignal(dict, arguments=[])

    def __init__(self, helper: LinuxDistroHelper) -> None:
        super().__init__()
        self._h = helper

    def run(self) -> None:
        res: dict = {"pkgs": [], "sys_files": [], "backups": [], "services": []}

        self.progress.emit(tr("Checking packages…"))
        try:
            session = self._h.detect_session()
            all_pkgs: list[dict] = [{"name": n, "kind": "basic", "applicable": True}
                                    for n in active_pkg_names(S.basic_packages)]
            all_pkgs += [{"name": n, "kind": "aur", "applicable": True} for n in active_pkg_names(S.aur_packages)]
            for p in S.specific_packages:
                if isinstance(p, dict) and not p.get("disabled") and p.get("package"):
                    applies = _specific_applies(p, session)
                    all_pkgs.append({"name": p["package"], "applicable": applies,
                                     "kind": "specific" if applies else f"specific / {p.get('session') or '—'}"})
            if all_pkgs:
                names = [p["name"] for p in all_pkgs if p["applicable"]]
                missing = set(self._h.filter_not_installed(names)) if names else set()
                res["pkgs"] = [{**p, "installed": p["name"] not in missing} for p in all_pkgs]
        except Exception as exc:
            logger.warning("VerifyWorker: package check failed: %s", exc)

        self.progress.emit(tr("Checking dotfiles…"))
        try:
            for sf in S.dotfiles:
                if not isinstance(sf, dict) or sf.get("disabled"):
                    continue
                entry = _check_dotfile_status(sf)
                if entry is not None:
                    res["sys_files"].append(entry)
        except Exception as exc:
            logger.warning("VerifyWorker: dotfile check failed: %s", exc)

        self.progress.emit(tr("Checking backup entries…"))
        from drive_utils import is_smb, is_ssh

        for entry in S.entries:
            if not isinstance(entry, dict):
                continue
            try:
                issues: list[str] = []
                srcs, dsts = entry.get("source", []), entry.get("destination", [])
                src_stats: list["os.stat_result | None"] = []
                for s in srcs:
                    if is_smb(s) or is_ssh(s):
                        src_stats.append(None)
                        continue
                    st = _stat_or_none(_ep(s))
                    if st is None:
                        issues.append(tr("Source missing: {p}", p=s))
                    src_stats.append(st)

                dst_stats: list["os.stat_result | None"] = []
                for d in dsts:
                    if is_smb(d) or is_ssh(d):
                        dst_stats.append(None)
                        continue
                    st = _stat_or_none(_ep(d))
                    if st is None:
                        issues.append(tr("Destination missing: {p}", p=d))
                    dst_stats.append(st)

                if not issues and srcs and dsts:
                    src_t = max(
                        (_surface_mtime(_ep(s), st) for s, st in zip(srcs, src_stats)
                         if not is_smb(s) and not is_ssh(s)),
                        default=0.0,
                    )
                    dst_t = max(
                        (_surface_mtime(_ep(d), st) for d, st in zip(dsts, dst_stats)
                         if not is_smb(d) and not is_ssh(d)),
                        default=0.0,
                    )
                    if src_t > dst_t + 2:
                        issues.append(tr("Backup may be outdated (source newer than destination)"))
                res["backups"].append({"header": entry.get("header", ""), "title": entry.get("title", ""),
                                       "status": "issues" if issues else "ok", "issues": issues})
            except Exception as exc:
                logger.warning("VerifyWorker: backup entry check failed for '%s': %s",
                               entry.get("title", ""), exc)
                res["backups"].append({"header": entry.get("header", ""), "title": entry.get("title", ""),
                                       "status": "issues",
                                       "issues": [tr("Could not check this entry: {e}", e=exc)]})

        self.progress.emit(tr("Checking services…"))
        try:
            for op, svc in _get_active_sm_services(self._h):
                res["services"].append({"op": op, "service": svc, "active": _service_is_active(svc)})
        except Exception as exc:
            logger.warning("VerifyWorker: service check failed: %s", exc)

        self.done.emit(res)


class _Section(QWidget):

    def __init__(self, icon: str, title: str, ok: int, total: int, ok_color: str, bad_color: str, start_expanded: bool = True) -> None:
        super().__init__()
        t = current_theme()
        self._expanded = start_expanded
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 6)
        outer.setSpacing(0)

        n_bad = total - ok
        arrow = "▼" if start_expanded else "▶"
        color = bad_color if n_bad else ok_color
        if n_bad:
            if n_bad > 1:
                status_txt = tr("⚠  {n} issues   {ok} / {total}", n=n_bad, ok=ok, total=total)
            else:
                status_txt = tr("⚠  {n} issue   {ok} / {total}", n=n_bad, ok=ok, total=total)
        else:
            status_txt = tr("✅  {ok} / {total}", ok=ok, total=total)

        self._arrow_lbl = QLabel(arrow)
        self._arrow_lbl.setFixedWidth(18)
        self._arrow_lbl.setStyleSheet(f"color:{color};font-weight:bold;")

        icon_lbl = QLabel(icon)
        icon_lbl.setStyleSheet(f"color:{color};font-weight:bold;font-size:{font_sz(1)}px;")

        title_lbl = QLabel(f"<b>{title}</b>")
        title_lbl.setTextFormat(Qt.TextFormat.RichText)
        title_lbl.setStyleSheet(color_style(color, font_sz(1)))
        title_lbl.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)

        status_lbl = QLabel(status_txt)
        status_lbl.setStyleSheet(color_style(color, font_sz(-1)))

        hdr = QWidget()
        hdr.setStyleSheet(f"background:{t['bg2']};border:1px solid {t['header_sep']};border-radius:4px;padding:2px;")
        hdr.setCursor(Qt.CursorShape.PointingHandCursor)
        hdr_lay = QHBoxLayout(hdr)
        hdr_lay.setContentsMargins(8, 6, 8, 6)
        hdr_lay.setSpacing(6)
        hdr_lay.addWidget(self._arrow_lbl)
        hdr_lay.addWidget(icon_lbl)
        hdr_lay.addWidget(title_lbl)
        hdr_lay.addWidget(status_lbl)
        outer.addWidget(hdr)

        self._content = QWidget()
        self._content.setStyleSheet(f"background:{t['bg']};border:1px solid {t['header_sep']};"
                                    f"border-top:none;border-radius:0 0 4px 4px;")
        self._content_lay = QVBoxLayout(self._content)
        self._content_lay.setContentsMargins(0, 0, 0, 0)
        self._content_lay.setSpacing(0)
        self._content.setVisible(start_expanded)
        outer.addWidget(self._content)

        hdr.mousePressEvent = lambda _e: self._toggle()

    def _toggle(self) -> None:
        self._expanded = not self._expanded
        self._arrow_lbl.setText("▼" if self._expanded else "▶")
        self._content.setVisible(self._expanded)

    def add_row(self, icon: str, text: str, detail: str, color: str) -> None:
        t = current_theme()
        row = QWidget()
        row.setStyleSheet(f"border-bottom:1px solid {t['bg3']};")
        lay = QHBoxLayout(row)
        lay.setContentsMargins(28, 5, 12, 5)
        lay.setSpacing(8)

        ic = QLabel(icon)
        ic.setFixedWidth(20)
        ic.setStyleSheet(f"color:{color};border:none;")

        tx = QLabel(text)
        tx.setStyleSheet(f"color:{color};border:none;font-family:monospace;")
        tx.setMinimumWidth(120)
        tx.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)

        lay.addWidget(ic)
        lay.addWidget(tx)

        if detail:
            dt = QLabel(detail)
            dt.setStyleSheet(f"color:{t['muted']};border:none;font-size:{font_sz(-1)}px;font-family:monospace;")
            dt.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            dt.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
            lay.addWidget(dt)

        self._content_lay.addWidget(row)

    def add_entry_group(self, label: str, issues: list[str], color: str) -> None:
        t = current_theme()

        grp = QWidget()
        grp.setStyleSheet(f"border-bottom:1px solid {t['bg3']};")
        gl = QVBoxLayout(grp)
        gl.setContentsMargins(28, 4, 12, 4)
        gl.setSpacing(2)

        hdr_row = QHBoxLayout()
        hdr_row.setSpacing(6)
        ic = QLabel("⚠")
        ic.setFixedWidth(20)
        ic.setStyleSheet(f"color:{color};border:none;")
        lbl = QLabel(label)
        lbl.setStyleSheet(f"color:{color};font-family:monospace;border:none;")
        hdr_row.addWidget(ic)
        hdr_row.addWidget(lbl)
        hdr_row.addStretch()
        gl.addLayout(hdr_row)

        for issue in issues:
            il = QHBoxLayout()
            il.setContentsMargins(26, 0, 0, 0)
            dot = QLabel("→")
            dot.setFixedWidth(16)
            dot.setStyleSheet(f"color:{t['muted']};border:none;")
            txt = QLabel(issue)
            txt.setStyleSheet(f"color:{t['muted']};font-size:{font_sz(-1)}px;font-family:monospace;border:none;")
            txt.setWordWrap(False)
            il.addWidget(dot)
            il.addWidget(txt)
            il.addStretch()
            gl.addLayout(il)

        self._content_lay.addWidget(grp)


def _make_progress_widget(initial_text: str = "") -> tuple[QWidget, QLabel, QProgressBar]:
    if not initial_text:
        initial_text = tr("Scanning…")
    widget = QWidget()
    pw = QVBoxLayout(widget)
    pw.setContentsMargins(0, 0, 0, 0)
    label = QLabel(initial_text)
    label.setAlignment(Qt.AlignmentFlag.AlignCenter)
    bar = QProgressBar()
    bar.setRange(0, 0)
    pw.addStretch()
    pw.addWidget(label)
    pw.addWidget(bar)
    pw.addStretch()
    return widget, label, bar
