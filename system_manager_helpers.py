import concurrent.futures
import html
import json
import pwd
import re
import shlex
import shutil
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from PyQt6.QtCore import Qt, QThread, pyqtSignal
from PyQt6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QGridLayout,
    QLineEdit, QMessageBox, QScrollArea, QSizePolicy, QVBoxLayout, QWidget
)

from linux_distro_helper import LinuxDistroHelper, SESSIONS, ARCH_KERNEL_VARIANTS, is_valid_pkg_name
from state import S, _USER, save_profile, sort_pkg_list, sort_specific_pkg_list, logger
from themes import (
    tri_styles, apply_tooltip, style_checkbox_select_all, tri_state_legend_html
)
from tooltips import sm_tooltips
from translations import tr
from ui_utils import ok_cancel_buttons, sep

_STATE_ACTIVE = Qt.CheckState.Checked
_STATE_DISABLED = Qt.CheckState.PartiallyChecked
_STATE_DELETE = Qt.CheckState.Unchecked
_BR_RE = re.compile(r"<br\s*/?>", re.IGNORECASE)


def _raw_to_label_html(raw: dict[str, tuple[str, str]]) -> dict[str, str]:
    return {k: html.escape(text).replace("&lt;br&gt;", "<br>") for k, (text, _) in raw.items()}


def _raw_to_checkbox_text(raw: dict[str, tuple[str, str]]) -> dict[str, str]:
    return {k: _BR_RE.sub(" ", text).replace("&", "&&") for k, (text, _) in raw.items()}


def _raw_to_tips(raw: dict[str, tuple[str, str]]) -> dict[str, str]:
    return {k: tip for k, (_, tip) in raw.items()}


class TriCheckBox(QCheckBox):

    def __init__(self, text: str = "", _parent=None):
        super().__init__(text, _parent)
        self.setTristate(True)

    def nextCheckState(self) -> None:
        s = self.checkState()
        next_state = (
            _STATE_DISABLED if s == _STATE_ACTIVE else _STATE_DELETE if s == _STATE_DISABLED else _STATE_ACTIVE)
        self.setCheckState(next_state)
        _update_tri_style(self)


def _update_tri_style(cb: QCheckBox) -> None:
    ss_active, ss_disabled, ss_delete = tri_styles()
    cb.setStyleSheet(
        {_STATE_ACTIVE: ss_active, _STATE_DISABLED: ss_disabled, _STATE_DELETE: ss_delete}[cb.checkState()])


def _make_tri_cb(text: str, disabled: bool, tooltip: str = "") -> TriCheckBox:
    cb = TriCheckBox(text)
    cb.setCheckState(_STATE_DISABLED if disabled else _STATE_ACTIVE)
    _update_tri_style(cb)
    apply_tooltip(cb, tooltip, wrap=False)
    return cb


def _scroll_dlg(_parent, title: str, body: QWidget, on_save=None) -> tuple[QDialog, QVBoxLayout]:
    dlg = QDialog(_parent)
    dlg.setWindowTitle(title)
    dlg.setWindowModality(Qt.WindowModality.ApplicationModal)
    lay = QVBoxLayout(dlg)
    sa = QScrollArea()
    sa.setWidgetResizable(True)
    sa.setFocusPolicy(Qt.FocusPolicy.NoFocus)
    sa.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
    sa.setWidget(body)
    lay.addWidget(sa)
    bb = ok_cancel_buttons(dlg, lambda: on_save(dlg) if on_save else dlg.accept(), cancel_label=tr("Close"))
    lay.addWidget(bb)
    body.adjustSize()
    sz = body.sizeHint()
    scr = QApplication.primaryScreen()
    if scr:
        sg = scr.availableGeometry()
        width = min(max(sz.width() + 150, 950), sg.width() - 50)
        height = min(sz.height() + 225, int(sg.height() * 0.9))
        dlg.resize(width, height)
    cancel_btn = bb.button(QDialogButtonBox.StandardButton.Cancel)
    if cancel_btn:
        cancel_btn.setFocus()
    return dlg, lay


def _detect_boot_info(parent=None) -> tuple[str, str, str]:
    bootloader = LinuxDistroHelper.detect_bootloader()
    current_variant = LinuxDistroHelper.detect_running_kernel_variant()
    system_default = LinuxDistroHelper.detect_system_default_kernel(bootloader) or ""

    if not system_default and bootloader != "unknown" and parent is not None:
        from privileged import SudoSession, authenticate, is_root, passwordless_sudo, release_session
        if not (is_root() or passwordless_sudo(force=True)):
            had_password = SudoSession.instance().has_password()
            if authenticate(parent):
                try:
                    LinuxDistroHelper.invalidate_boot_caches()
                    system_default = LinuxDistroHelper.detect_system_default_kernel(bootloader) or ""
                finally:
                    if not had_password:
                        release_session()

    return bootloader, current_variant, system_default


def _is_specific(pkg_type: str) -> bool:
    return pkg_type == "specific_packages"


def _commit_pkgs(pkg_type: str, updated: list) -> None:
    if _is_specific(pkg_type):
        sort_specific_pkg_list(updated)
    else:
        sort_pkg_list(updated)
    setattr(S, pkg_type, updated)
    save_profile()


def _pkg_checkboxes(packages: list, is_specific: bool) -> list[TriCheckBox]:
    result = []
    legend = tri_state_legend_html()
    for p in packages:
        if isinstance(p, dict):
            name = p.get("package" if is_specific else "name", str(p))
            disabled = p.get("disabled", False)
        else:
            name, disabled = str(p), False
        tip = tr("<b>Package:</b> {name}<br><br><i>Left-click package to change status. "
                 "Right-click to edit.</i><br><br>{legend}", name=name, legend=legend)
        cb = _make_tri_cb(name, disabled, tip)
        cb.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        result.append(cb)
    return result


def _add_select_all_tri(layout, checkboxes: list[TriCheckBox], cols: int = 1) -> None:
    sa = TriCheckBox(tr("Set All: Active / Disabled / Delete"))
    sa.setStyleSheet(style_checkbox_select_all())
    all_active = all(cb.checkState() == _STATE_ACTIVE for cb in checkboxes)
    sa.setCheckState(_STATE_ACTIVE if all_active else _STATE_DISABLED)
    _update_tri_style(sa)

    def _sync_sa(*_):
        states = {cb.checkState() for cb in checkboxes}
        new_state = states.pop() if len(states) == 1 else _STATE_DISABLED
        sa.blockSignals(True)
        sa.setCheckState(new_state)
        sa.blockSignals(False)
        _update_tri_style(sa)

    def _toggle(_state=None):
        target = sa.checkState()
        for cb in checkboxes:
            cb.blockSignals(True)
            cb.setCheckState(target)
            _update_tri_style(cb)
            cb.blockSignals(False)
        _sync_sa()

    sa.stateChanged.connect(_toggle)
    for cb in checkboxes:
        cb.stateChanged.connect(_sync_sa)

    if isinstance(layout, QGridLayout):
        row = layout.rowCount()
        layout.addWidget(sep(), row, 0, 1, cols)
        layout.addWidget(sa, row + 1, 0, 1, cols)
    else:
        layout.addWidget(sep())
        layout.addWidget(sa)


def _compute_op_status(distro: LinuxDistroHelper, aur_helper_installed: bool, system_default_variant: str | None,
                       installed_kernels: set | None = None) -> dict[str, bool]:
    status: dict[str, bool] = {}

    try:
        target = S.effective_shell
        binary = distro.get_shell_binary_name(target)
        current = pwd.getpwnam(_USER).pw_shell
        status["shell_ok"] = (Path(current).name == binary)
    except (KeyError, OSError):
        status["shell_ok"] = False

    ucode_pkg = distro.get_ucode_package()
    status["ucode_installed"] = bool(ucode_pkg and distro.package_is_installed(ucode_pkg))

    _ik: set = installed_kernels if installed_kernels is not None else distro.detect_installed_kernel_variants()
    targets_kti = S.effective_kernels
    status["kernels_all_installed"] = (
            not targets_kti or all(v in _ik for v in targets_kti if v in ARCH_KERNEL_VARIANTS))

    if distro.arch_kernel_names():
        future_kernels = _ik.union(set(targets_kti))

        def _header_ok(v: str) -> bool:
            pkgs = ARCH_KERNEL_VARIANTS.get(v)
            return pkgs is None or len(pkgs) < 2 or distro.package_is_installed(pkgs[1])

        status["kernel_headers_installed"] = all(_header_ok(v) for v in future_kernels)
    else:
        hpkg = distro.get_kernel_headers_pkg()
        status["kernel_headers_installed"] = bool(hpkg and distro.package_is_installed(hpkg))

    status["aur_helper_installed"] = aur_helper_installed

    effective_dk = (S.default_kernel or system_default_variant or "").strip()
    status["default_kernel_ok"] = bool(
        effective_dk and system_default_variant and effective_dk == system_default_variant)

    return status


def _build_op_text(distro: LinuxDistroHelper, session: str | None = None, aur_helper_installed: bool | None = None,
                   system_default_variant: str | None = None, op_status: dict | None = None,
                   installed_kernels: set | None = None, kernels_to_install_override: list | None = None,
                   default_kernel_override: str | None = None, aur_helper_override: str | None = None) -> dict[
    str, tuple[str, str]]:
    helper = aur_helper_override or S.aur_helper
    tips = sm_tooltips()
    _NO_CHANGE = tr(" (No changes necessary.)")

    def _done(key: str) -> str:
        return _NO_CHANGE if (op_status and op_status.get(key)) else ""

    def _tip(key: str) -> str:
        return tips.get(key, "") if tips is not None else ""

    def pkglist(fn) -> str:
        try:
            pkgs = fn()
            return ", ".join(pkgs) if pkgs else "—"
        except (OSError, AttributeError):
            return "—"

    if aur_helper_installed is None:
        aur_helper_installed = distro.has_aur and (
                distro.package_is_installed(helper) or shutil.which(helper) is not None
        )
        if op_status is not None:
            op_status.setdefault("aur_helper_installed", aur_helper_installed)

    _installed_helper_for_update: str | None = None
    _installed_helpers_for_cache: list[str] = []
    if distro.has_aur:
        _present = [c for c in ("paru", "yay") if _is_helper_present(distro, c)]
        _installed_helpers_for_cache = list(_present)
        _installed_helper_for_update = helper if helper in _present else (_present[0] if _present else None)
        if aur_helper_override and aur_helper_override not in _installed_helpers_for_cache:
            _installed_helpers_for_cache.append(aur_helper_override)

    if distro.pkg_mgmt_supported():
        install_cmd = distro.get_pkg_install_cmd("...")
    else:
        install_cmd = tr("not supported for {pm}", pm=distro.pkg_manager_name())
    if session is None:
        session = distro.detect_session() or tr("current session")

    pm_name = distro.pkg_manager_name()
    _fw_backend = S.firewall_config.get("backend") or distro.get_firewall_service_name()
    cron_svc = distro.get_cron_service_name()

    cpu_vendor = LinuxDistroHelper.detect_cpu_vendor() or "unknown"
    ucode_pkg = (distro.get_ucode_package()
                 or {"intel": "intel-ucode", "amd": "amd-ucode"}.get(cpu_vendor, "intel-ucode / amd-ucode"))
    printer_svc = distro.get_printer_service_name()
    bluetooth_svc = distro.get_bluetooth_service_name()
    cpu_label = {"intel": "Intel", "amd": "AMD"}.get(cpu_vendor, cpu_vendor.capitalize())

    _ik = installed_kernels if installed_kernels is not None else distro.detect_installed_kernel_variants()
    kti = kernels_to_install_override if kernels_to_install_override is not None else S.effective_kernels

    missing_kernels = sorted(str(k) for k in kti if k and k not in _ik)

    if not missing_kernels:
        kernels_text = tr("Install kernel(s): (No changes necessary.)")
    else:
        kernels_list = ", ".join(missing_kernels)
        kernels_text = tr("Install kernel(s): {kernels_list}{done}", kernels_list=kernels_list,
                          done=_done('kernels_all_installed'))

    if distro.arch_kernel_names():
        _future_hdr = set(_ik) | set(kti)
        _missing_hdrs = [
            ARCH_KERNEL_VARIANTS[v][1]
            for v in sorted(_future_hdr)
            if ARCH_KERNEL_VARIANTS.get(v) and len(ARCH_KERNEL_VARIANTS[v]) >= 2 and not distro.package_is_installed(
                ARCH_KERNEL_VARIANTS[v][1])
        ]
        headers_text = (
            tr("Install kernel headers: (Headers for installed kernel(s) already installed. No changes necessary.)")
            if not _missing_hdrs
            else tr("Install kernel headers: {hdrs}", hdrs=', '.join(_missing_hdrs)))
    else:
        _hpkg = str(distro.get_kernel_headers_pkg() or "linux-headers")
        _hdr_done = tr(" (No changes necessary)") if (op_status and op_status.get("kernel_headers_installed")) else ""
        headers_text = tr("Install kernel header(s) (Package: '{hpkg}'){done}", hpkg=_hpkg, done=_hdr_done)

    dk = ((default_kernel_override if default_kernel_override is not None else S.default_kernel) or "")
    dk_pkg = dk or system_default_variant or tr("(not selected)")
    if not system_default_variant:
        sys_def_info = tr(" [System default: {sdv}]", sdv=tr("unknown"))
    elif system_default_variant != dk_pkg:
        sys_def_info = tr(" [System default: {sdv}]", sdv=system_default_variant)
    else:
        sys_def_info = ""
    dk_note = tr(" (Is already default. No changes necessary.)") if (
            op_status and op_status.get("default_kernel_ok")) else sys_def_info

    return {"copy_dotfiles": (tr("Copy 'Dotfiles' (Using 'sudo cp')"), _tip("copy_dotfiles")),
            "update_mirrors": (
                tr("Mirror update<br>(Install 'reflector' and get the 10 fastest servers in your country, or worldwide if location is not detected)"),
                _tip("update_mirrors")),
            "set_user_shell": (
                tr("Change shell for current user (Install shell package and set as default.){done}",
                   done=_done('shell_ok')),
                _tip("set_user_shell")),
            "update_system": (
                tr("System update (Using '{cmd} -Syu --noconfirm')", cmd=_installed_helper_for_update)
                if _installed_helper_for_update else
                tr("System update: not supported for {pm}", pm=distro.pkg_manager_name())
                if not distro.pkg_mgmt_supported() else
                tr("System update (Using '{cmd}')", cmd=distro.get_update_system_cmd()),
                _tip("update_system")),
            "install_ucode": (
                tr("Install {cpu_label} CPU microcode updates (Package: '{ucode_pkg}'){done}",
                   cpu_label=cpu_label, ucode_pkg=ucode_pkg, done=_done('ucode_installed')),
                _tip("install_ucode")),
            "install_kernels": (kernels_text, _tip("install_kernels")),
            "install_kernel_headers": (headers_text, _tip("install_kernel_headers")),
            "set_default_kernel": (tr("Set default boot kernel to: {dk_pkg}{dk_note}", dk_pkg=dk_pkg, dk_note=dk_note),
                                   _tip("set_default_kernel")),
            "install_basic_packages": (tr("Install 'Basic Packages' (Using '{cmd}')", cmd=install_cmd),
                                       _tip("install_basic_packages")),
            "install_aur_helper": (tr("Install '{helper}' (required for 'AUR Packages'){done}",
                                      helper=helper, done=_done('aur_helper_installed')),
                                   _tip("install_aur_helper")),
            "install_aur_packages": (tr("Install 'AUR Packages' ('{helper}' required. Using '{helper} -S --needed ...')",
                                        helper=helper),
                                     _tip("install_aur_packages")),
            "install_specific_packages": (tr("Install 'Specific Packages' for {session} (Using '{cmd}')",
                                             session=session, cmd=install_cmd),
                                          _tip("install_specific_packages")),
            "enable_flatpak_integration": (
                tr("Enable Flatpak integration (Install '{pkgs}' and add Flathub remote)",
                   pkgs=pkglist(distro.get_flatpak_packages)),
                _tip("enable_flatpak_integration")),
            "enable_printer_support": (
                tr("Initialise printer support<br>(Install '{pkgs}'. Enable & start 'cups.socket' — CUPS then starts on demand)",
                   pkgs=pkglist(distro.get_printer_packages))
                if printer_svc == "cups.socket" else
                tr("Initialise printer support<br>(Install '{pkgs}'. Enable & start '{svc}')",
                   pkgs=pkglist(distro.get_printer_packages), svc=printer_svc),
                _tip("enable_printer_support")),
            "enable_ssh_service": (
                tr("Initialise SSH server (Install '{pkgs}'. Enable & start '{svc}.service')",
                   pkgs=pkglist(distro.get_ssh_packages), svc=distro.get_ssh_service_name()),
                _tip("enable_ssh_service")),
            "enable_samba_network_filesharing": (
                tr("Initialise Samba (network file-sharing). (Install '{pkgs}'. "
                   "Enable & start '{svc}.service')",
                   pkgs=pkglist(distro.get_samba_packages), svc=distro.get_samba_service_name()),
                _tip("enable_samba_network_filesharing")),
            "enable_bluetooth_service": (
                tr("Initialise Bluetooth (Install '{pkgs}'. Enable & start 'bluetooth.service')",
                   pkgs=pkglist(distro.get_bluetooth_packages))
                if bluetooth_svc == "bluetooth" else
                tr("Initialise Bluetooth (Install '{pkgs}'. Enable & start '{svc}')",
                   pkgs=pkglist(distro.get_bluetooth_packages), svc=bluetooth_svc),
                _tip("enable_bluetooth_service")),
            "enable_atd_service": (
                tr("Initialise atd (Install '{pkgs}'. Enable & start 'atd.service')",
                   pkgs=pkglist(distro.get_at_packages)),
                _tip("enable_atd_service")),
            "enable_cronie_service": (
                tr("Initialise {svc} (Install '{pkgs}'. Enable & start '{svc}.service')",
                   svc=cron_svc, pkgs=pkglist(distro.get_cron_packages)),
                _tip("enable_cronie_service")),
            "install_snap": (
                tr("Initialise Snap (Install '{pkgs}'. Enable & start 'snapd.service')",
                   pkgs=pkglist(distro.get_snap_packages)),
                _tip("install_snap")),
            "enable_ntp_sync": (
                tr("Enable network time synchronisation (Install '{pkgs}'. "
                   "Enable & start '{svc}.service')", pkgs=pkglist(distro.get_ntp_packages),
                   svc=distro.get_ntp_service_name())
                if distro.get_ntp_packages() else
                tr("Enable network time synchronisation (Already provided by the base system. "
                   "Enable & start '{svc}.service')", svc=distro.get_ntp_service_name()),
                _tip("enable_ntp_sync")),
            "enable_firewall": (
                tr("Initialise firewall (Install '{pkgs}'. "
                   "Enable & start '{svc}.service' and apply rules.)",
                   pkgs=", ".join(distro.get_firewall_packages_for(_fw_backend)) or "—", svc=_fw_backend),
                _tip("enable_firewall")),
            "enable_fstrim_timer": (tr("Enable periodic SSD TRIM (Enable & start 'fstrim.timer')"),
                                    _tip("enable_fstrim_timer")),
            "remove_orphaned_packages": (tr("Remove orphaned package(s) (and unused Flatpak runtimes if installed)"),
                                         _tip("remove_orphaned_packages")),
            "clean_cache": (tr("Clean cache (for '{pm_name}'{extra})", pm_name=pm_name,
                               extra=_quoted_helper_list(_installed_helpers_for_cache)), _tip("clean_cache")),
            "clean_journal_logs": (
                tr("Clean systemd journal logs (Limit size to 100M using 'sudo journalctl --vacuum-size=100M')"),
                _tip("clean_journal_logs"))}


def _quoted_helper_list(names: list[str]) -> str:
    if not names:
        return ""
    if len(names) == 1:
        return f" and '{names[0]}'"
    return ", '" + "', '".join(names[:-1]) + f"' and '{names[-1]}'"


def _read_import_file(_parent, path: str) -> list[str] | None:
    try:
        return Path(path).read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError) as e:
        QMessageBox.critical(_parent, tr("Error"), tr("Read failed: {e}", e=e))
        return None


def _pkg_form_dialog(_parent, title: str, *, prefill_name: str = "", prefill_sess: str | None = None) -> tuple | None:
    with_session = prefill_sess is not None
    dlg = QDialog(_parent)
    dlg.setWindowModality(Qt.WindowModality.ApplicationModal)
    dlg.setWindowTitle(title)
    dlg.setMinimumWidth(620)
    lay = QVBoxLayout(dlg)
    form = QFormLayout()
    name_ed = QLineEdit(prefill_name)
    name_ed.setMinimumHeight(36)
    form.addRow(tr("Package:"), name_ed)

    sess_cb = None
    if with_session:
        sess_cb = QComboBox()
        sess_cb.addItems(SESSIONS)
        if prefill_sess:
            sess_cb.setCurrentText(prefill_sess)
        sess_cb.setMinimumHeight(36)
        form.addRow(tr("Session:"), sess_cb)

    lay.addLayout(form)
    lay.addWidget(ok_cancel_buttons(dlg, dlg.accept))

    if dlg.exec() != QDialog.DialogCode.Accepted:
        return None

    name = name_ed.text().strip()
    if not name:
        QMessageBox.warning(_parent, tr("Error"), tr("Package name required."))
        return None
    if not is_valid_pkg_name(name):
        QMessageBox.warning(
            _parent, tr("Error"),
            tr("'{name}' is not a valid package name.\n\n"
               "Allowed: letters, digits, '.', '_', '+', '-' (must not start with a separator).",
               name=name)
        )
        return None

    if with_session and sess_cb is not None:
        return name, sess_cb.currentText()
    return (name,)


def _check_aur_helper_installed(distro: LinuxDistroHelper) -> bool:
    return distro.has_aur and _is_helper_present(distro, S.aur_helper)


class _AurHelperCacheMixin:
    _distro: LinuxDistroHelper
    _aur_helper_installed_cache: bool | None = None

    @property
    def aur_helper_installed(self) -> bool:
        if self._aur_helper_installed_cache is None:
            self._aur_helper_installed_cache = _check_aur_helper_installed(self._distro)
        return bool(self._aur_helper_installed_cache)


def _is_helper_present(distro: LinuxDistroHelper, helper: str) -> bool:
    return distro.package_is_installed(helper) or shutil.which(helper) is not None


def _detect_effective_aur_helper(distro: LinuxDistroHelper) -> tuple[str, bool]:
    helper = S.aur_helper
    if _is_helper_present(distro, helper):
        return helper, True
    alt = "paru" if helper == "yay" else "yay"
    if _is_helper_present(distro, alt):
        return alt, True
    return helper, False


class PackageVerifierThread(QThread):
    progress = pyqtSignal(int, int, arguments=[])
    result = pyqtSignal(list, list, arguments=[])

    def __init__(self, packages, pkg_type, distro_family):
        super().__init__()
        self.packages = packages
        self.pkg_type = pkg_type
        self.distro_family = distro_family
        self._is_cancelled = False

    def cancel(self):
        self._is_cancelled = True

    def run(self):
        valid = []
        invalid = []

        names: list[str] = []
        is_specific = (self.pkg_type == "specific_packages")
        for p in self.packages:
            name = p.get("package" if is_specific else "name", "") if isinstance(p, dict) else str(p)
            if name:
                names.append(name)
        names = sorted(set(names))
        total = len(names)
        processed = 0

        if not names:
            self.result.emit([], [])
            return

        if self.pkg_type == "aur_packages":
            from system_manager import SystemManagerThread
            ssl_ctx = SystemManagerThread.ssl_context()
            batch_size = 100
            for i in range(0, total, batch_size):
                if self._is_cancelled:
                    break
                batch = names[i:i + batch_size]
                args = "&".join(f"arg[]={urllib.parse.quote(p)}" for p in batch)
                url = f"https://aur.archlinux.org/rpc/v5/info?{args}"

                try:
                    req = urllib.request.Request(url, headers={'User-Agent': 'BackupHelper-Verifier'})
                    with urllib.request.urlopen(req, timeout=10, context=ssl_ctx) as r:
                        data = json.loads(r.read().decode("utf-8"))
                        found = {res.get("Name") for res in data.get("results", [])}
                        for p in batch:
                            if p in found:
                                valid.append(p)
                            else:
                                invalid.append(p)
                except (urllib.error.URLError, json.JSONDecodeError, OSError) as e:
                    logger.warning("AUR Verify error: %s", e)
                    valid.extend(batch)

                processed += len(batch)
                self.progress.emit(processed, total)
        else:
            def check_pkg(_pkg):
                if self._is_cancelled:
                    return _pkg, True
                if not is_valid_pkg_name(_pkg):
                    return _pkg, False
                cmd = None
                fam = self.distro_family

                if fam == "arch":
                    cmd = ["sh", "-c", 'pacman -Si -- "$1" >/dev/null 2>&1 || pacman -Sg -- "$1" 2>/dev/null | grep -q .',
                           "sh", _pkg]
                elif fam == "debian":
                    cmd = ["apt-cache", "show", _pkg]
                elif fam == "fedora":
                    cmd = ["dnf", "info", _pkg]
                elif fam == "amazon2":
                    cmd = ["yum", "info", _pkg]
                elif fam in ("suse", "suse-immutable"):
                    cmd = ["zypper", "info", _pkg]
                elif fam == "void":
                    cmd = ["xbps-query", "-R", _pkg]
                elif fam == "alpine":
                    cmd = ["sh", "-c", f"apk search -e -- {shlex.quote(_pkg)} 2>/dev/null | grep -q ."]
                elif fam == "solus":
                    cmd = ["eopkg", "info", _pkg]
                elif fam == "gentoo":
                    cmd = None
                elif fam == "nixos":
                    cmd = ["sh", "-c", f"nix-env -qa --available {shlex.quote(_pkg)} 2>/dev/null | grep -q ."]
                elif fam == "slackware":
                    cmd = None

                if cmd is None:
                    return _pkg, True

                try:
                    res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5,
                                         check=False)
                    if fam in ("suse", "suse-immutable"):
                        return _pkg, res.returncode != 104
                    return _pkg, (res.returncode == 0)
                except (OSError, subprocess.SubprocessError):
                    return _pkg, True

            with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
                futures = [pool.submit(check_pkg, p) for p in names]
                for fut in concurrent.futures.as_completed(futures):
                    if self._is_cancelled:
                        break
                    try:
                        pkg, is_valid = fut.result()
                        if is_valid:
                            valid.append(pkg)
                        else:
                            invalid.append(pkg)
                    except (concurrent.futures.CancelledError, concurrent.futures.TimeoutError):
                        pass
                    except Exception as e:
                        logger.debug("Verification error: %s", e)

                    processed += 1
                    self.progress.emit(processed, total)

        if not self._is_cancelled:
            self.result.emit(valid, invalid)
