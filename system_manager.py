import html as _html
import os
import pwd
import queue
import re
import select as _select
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
import ssl
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import ClassVar
from pathlib import Path
from types import SimpleNamespace

from PyQt6.QtCore import Qt, QElapsedTimer, QThread, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QIcon, QTextCursor, QCloseEvent, QKeyEvent
from PyQt6.QtWidgets import (
    QApplication, QDialog, QFileDialog, QGraphicsDropShadowEffect, QHBoxLayout, QLabel, QLineEdit,
    QListWidget, QListWidgetItem, QMessageBox, QPushButton, QTextEdit, QVBoxLayout, QWidget,
)

from dotfiles_manager import first_path
from firewall_rules import build_firewalld_commands, build_ufw_commands
from linux_distro_helper import LinuxDistroHelper, ARCH_KERNEL_VARIANTS, _which
from privileged import (
    SudoSession, clean_env, priv_tool, pw_stdin as _pw_bytes, sudo_prefix as _sudo_prefix, zero_buffer as _zero,
)
from state import (S, _HOME, _USER, logger, apply_replacements, _ANSI_RE, active_pkg_names, active_dotfiles)
from sudo_password import SecureString
from themes import current_theme, font_sz
from translations import tr
from ui_utils import fit_button_width, _StandardKeysMixin


_UNSET_TIMEOUT = -1
_SUDO_PROMPT = "[sudo] password: "

_ATOMIC_WRITE_SCRIPT = (
    'src=$1; dst=$(readlink -f -- "$2" 2>/dev/null) || dst=$2; [ -n "$dst" ] || dst=$2; new="$dst.bh-new"; '
    'cp -p -- "$dst" "$new" 2>/dev/null; '
    'if cat "$src" > "$new" && mv -f "$new" "$dst"; then exit 0; fi; '
    'rm -f "$new"; cat "$src" > "$dst"'
)

_ABORT_ON_FAILURE = frozenset({"copy_dotfiles", "update_system", "install_kernels", "install_aur_helper"})

_TIME_SYNC_UNITS = (
    "chronyd.service", "chrony.service", "ntpd.service", "ntp.service", "ntpsec.service",
    "openntpd.service", "systemd-timesyncd.service",
)


_INFO_RE = re.compile(
    r"INFO:|rating|mirror|download|synchroniz|\$srcdir/|Success|Branch|Transmission|"
    r"avg speed|=====|\bOK\b|Status Explanation|Status Legend:|Clone|PGP|MiB|Done|\.\.\.",
    re.IGNORECASE,
)


_PACMAN_PROGRESS_RE = re.compile(r'\[[-Cof ]+]\s*\d+%')


_PKG_LOCK_HINT_RE = re.compile(r"db\.lck|dpkg/lock|archives/lock|metadata_lock|\.rpm\.lock|zypp\.lock|"
                               r"xbps-lock|apk/db/lock|\.update_lock", re.IGNORECASE)

_PKG_LOCK_INFO: tuple[tuple[str, str, str], ...] = (
    ("/var/lib/pacman/db.lck",           "pacman",   "sudo rm /var/lib/pacman/db.lck"),
    ("/var/lib/dpkg/lock-frontend",      "dpkg/apt", "sudo rm -f /var/lib/dpkg/lock-frontend /var/lib/dpkg/lock"),
    ("/var/lib/dpkg/lock",               "dpkg/apt", "sudo rm -f /var/lib/dpkg/lock-frontend /var/lib/dpkg/lock"),
    ("/var/cache/apt/archives/lock",     "apt",      "sudo rm -f /var/cache/apt/archives/lock"),
    ("/var/cache/dnf/metadata_lock.pid", "dnf",      "sudo rm -f /var/cache/dnf/metadata_lock.pid"),
    ("/var/lib/rpm/.rpm.lock",           "rpm",      "sudo rm -f /var/lib/rpm/.rpm.lock"),
    ("zypp.lock",                        "zypper",   "sudo rm -f /run/zypp.pid"),
    ("/var/lib/xbps/.xbps-lock",         "xbps",     "sudo rm -f /var/lib/xbps/.xbps-lock"),
    ("/lib/apk/db/lock",                 "apk",      "sudo rm -f /lib/apk/db/lock"),
    (".update_lock",                     "portage",  "sudo rm -f /var/lib/portage/.update_lock"),
)


class _Status:
    PENDING, IN_PROGRESS, SUCCESS, WARNING, ERROR = ("pending", "in_progress", "success", "warning", "error")


_REFLECTOR_SAFE_IDS = frozenset({
    "arch", "archlinux", "arch-linux", "endeavouros", "cachyos", "garuda", "arcolinux", "rebornos",
    "archcraft", "blendos", "crystal", "archbang", "archlabs", "omarchy", "archman",
})


_OTHER_BOOTLOADERS = frozenset({"refind", "limine", "syslinux", "lilo", "rpi", "efistub"})

_MANUAL_ENTRY_BOOTLOADERS = frozenset({"limine", "syslinux", "lilo", "efistub"})


def _process_running(name: str) -> bool:
    try:
        with os.scandir("/proc") as it:
            for entry in it:
                if not entry.name.isdigit():
                    continue
                try:
                    with open(f"/proc/{entry.name}/comm", encoding="utf-8", errors="replace") as fh:
                        if fh.read().strip() == name:
                            return True
                except OSError:
                    continue
    except OSError:
        return False
    return False


def _kernel_image_re(kernel_pkg: str) -> "re.Pattern[str]":
    return re.compile(r"vmlinuz-" + re.escape(kernel_pkg) + r"(?![\w-])", re.IGNORECASE)


def _replace_or_add_line(text: str, pattern: str, new_line: str, *, append: bool = False) -> str:
    rx = re.compile(pattern, re.MULTILINE | re.IGNORECASE)
    if rx.search(text):
        return rx.sub(lambda _m: new_line, text, count=1)
    body = text if text.endswith("\n") or not text else text + "\n"
    return body + new_line + "\n" if append else new_line + "\n" + body


def _sub_literal(pattern: str, repl: str, text: str) -> str:
    def _literal(_m: "re.Match[str]") -> str:
        return repl
    return re.compile(pattern, re.MULTILINE).sub(_literal, text)


def _refind_set_default(text: str, kernel_pkg: str) -> "str | None":
    return _replace_or_add_line(text, r"^[ \t]*default_selection\b.*$",
                                f'default_selection "vmlinuz-{kernel_pkg}"', append=True)


def _limine_set_default(text: str, kernel_pkg: str) -> "str | None":
    rx = _kernel_image_re(kernel_pkg)
    lines = text.splitlines()
    new_fmt = any(re.match(r"^/", ln) for ln in lines)
    head_re = re.compile(r"^(/+)") if new_fmt else re.compile(r"^(:)")
    top = 0
    cur_top = 0
    cur_depth = 0
    found: int | None = None
    for ln in lines:
        m = head_re.match(ln)
        if m:
            cur_depth = len(m.group(1)) if new_fmt else 1
            if cur_depth == 1:
                top += 1
                cur_top = top
            continue
        if cur_top and rx.search(ln) and re.search(r"(kernel_path|path|kernel)\s*[:=]", ln, re.IGNORECASE):
            if cur_depth == 1:
                found = cur_top
                break
            return None
    if found is None:
        return None
    if new_fmt:
        return _replace_or_add_line(text, r"^[ \t]*default_entry[ \t]*:.*$", f"default_entry: {found}")
    return _replace_or_add_line(text, r"^[ \t]*DEFAULT_ENTRY[ \t]*=.*$", f"DEFAULT_ENTRY={found}")


def _syslinux_set_default(text: str, kernel_pkg: str) -> "str | None":
    rx = _kernel_image_re(kernel_pkg)
    label: str | None = None
    cur: str | None = None
    for ln in text.splitlines():
        m = re.match(r"^\s*label\s+(\S+)", ln, re.IGNORECASE)
        if m:
            cur = m.group(1)
            continue
        if cur and re.match(r"^\s*(linux|kernel)\s", ln, re.IGNORECASE) and rx.search(ln):
            label = cur
            break
    if label is None:
        return None
    text = re.sub(r"^[ \t]*menu[ \t]+default[ \t]*\n", "", text, flags=re.MULTILINE | re.IGNORECASE)
    return _replace_or_add_line(text, r"^[ \t]*default[ \t]+\S.*$", f"DEFAULT {label}")


def _lilo_set_default(text: str, kernel_pkg: str) -> "str | None":
    rx = _kernel_image_re(kernel_pkg)
    label: str | None = None
    image_matches = False
    in_image = False
    for ln in text.splitlines():
        if re.match(r"^\s*image\s*=", ln, re.IGNORECASE):
            in_image = True
            image_matches = bool(rx.search(ln))
            continue
        if in_image and image_matches:
            m = re.match(r"^\s*label\s*=\s*\"?([^\s\"]+)\"?", ln, re.IGNORECASE)
            if m:
                label = m.group(1)
                break
    if label is None:
        return None
    return _replace_or_add_line(text, r"^[ \t]*default[ \t]*=.*$", f"default={label}")


def _rpi_set_kernel(text: str, kernel_file: str) -> str:
    return _replace_or_add_line(text, r"^[ \t]*kernel[ \t]*=.*$", f"kernel={kernel_file}", append=True)


def _efibootmgr_new_order(listing: str, kernel_pkg: str) -> "tuple[str | None, str]":
    rx = _kernel_image_re(kernel_pkg)
    order_m = re.search(r"^BootOrder:\s*([0-9A-Fa-f,]+)", listing, re.MULTILINE)
    if not order_m:
        return None, ""
    order = [x.upper() for x in order_m.group(1).split(",") if x]
    num = ""
    for ln in listing.splitlines():
        m = re.match(r"^Boot([0-9A-Fa-f]{4})\*?\s+(.*)$", ln)
        if m and rx.search(m.group(2)):
            num = m.group(1).upper()
            break
    if not num:
        return None, ""
    return ",".join([num] + [x for x in order if x != num]), num


_FONT_MONO = "DejaVu Sans Mono, Noto Sans Mono, monospace"
_FONT_ALT = "Hack, DejaVu Sans Mono, Noto Sans Mono, monospace"


class _Style:
    KIND_CFG: ClassVar[dict[str, tuple]] = {"operation": (_FONT_MONO, 16, 1.2, "info"), "info": (_FONT_MONO, 15, 1.0, "success"),
                                  "subprocess":(_FONT_ALT, 13, 0.85, "text"), "success": (_FONT_MONO, 15, 1.0, "success"),
                                  "warning": (_FONT_MONO, 15, 1.0, "warning"), "error": (_FONT_MONO, 15, 1.0, "error"),
                                  "dimmed": (_FONT_ALT, 12, 0.95, "muted")}

    STATUS_CFG: ClassVar[dict[str, tuple]] = {_Status.SUCCESS: ("success", "dialog-ok-apply"), _Status.ERROR: ("error", "dialog-error"),
                                    _Status.WARNING: ("warning", "dialog-warning"),  _Status.IN_PROGRESS: ("info", "media-playback-start")}

    @classmethod
    def style_str(cls, kind: str) -> str:
        cfg = cls.KIND_CFG.get(kind)
        if not cfg:
            return ""
        font, size, lh, ck = cfg
        theme = current_theme()
        color = theme.get(ck, theme["text"])
        return f"font-family:{font};font-size:{size}px;color:{color};padding:5px;line-height:{lh};word-break:break-word;"

    @staticmethod
    def border_style() -> str:
        p = current_theme()["accent"]
        return (f"border-radius:8px;border-right:1px solid {p};border-top:1px solid {p};"
                f"border-bottom:1px solid {p};border-left:4px solid {p};")


def _fmt_html(text: str, kind: str) -> str:
    t, style = current_theme(), _Style.style_str(kind)
    if kind == "operation":
        return (f"<hr style='border:none;margin:15px 30px;border-top:1px dashed {t['header_sep']};'>"
                f"<div style='padding:10px;border-radius:8px;margin:5px 0;'>"
                f"<p style='{style}'>{_html.escape(apply_replacements(text))}</p></div><br>")
    lines = [f"<p style='{style}'>{_html.escape(apply_replacements(ln))}</p>"
             for ln in text.splitlines() if ln.strip()]
    return "\n".join(lines) + "<br>"


class _PackageCache:
    _TTL, _MAX = 600, 1000

    def __init__(self, distro) -> None:
        self._distro = distro
        self._cache: dict[str, tuple[bool, float]] = {}
        self._lock = threading.Lock()

    def is_installed(self, pkg: str) -> bool:
        now = time.monotonic()
        with self._lock:
            entry = self._cache.get(pkg)
            if entry is not None and now - entry[1] < self._TTL:
                return entry[0]
        result = self._distro.package_is_installed(pkg)
        with self._lock:
            if len(self._cache) >= self._MAX:
                oldest = min(self._cache, key=lambda k: self._cache[k][1])
                del self._cache[oldest]
            self._cache[pkg] = (result, time.monotonic())
        return result

    def mark_installed(self, pkg: str) -> None:
        with self._lock:
            self._cache[pkg] = (True, time.monotonic())


class SystemManagerDialog(_StandardKeysMixin, QDialog):
    DIALOG_SIZE = (1875, 1000)
    BUTTON_SIZE = (160, 50)
    RIGHT_W = 370
    cancelRequested = pyqtSignal(arguments=[])
    inputProvided   = pyqtSignal(str, arguments=[])

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle(tr("System Manager"))
        self._task_status: dict[str, str] = {}
        self._done = self._auth_failed = self._has_error = False
        self._timer, self._ticker = QElapsedTimer(), QTimer(self)
        self._build_ui()

    def _build_ui(self) -> None:
        t, bs = current_theme(), _Style.border_style()
        grad = f"background:qlineargradient(x1:0,y1:0,x2:1,y2:0,stop:0 {t['bg2']},stop:1 {t['header_sep']});"

        self.setWindowFlags(Qt.WindowType.Dialog | Qt.WindowType.FramelessWindowHint)
        min_w, min_h = self.DIALOG_SIZE
        screen = QApplication.primaryScreen()
        if screen is not None:
            avail = screen.availableGeometry()
            min_w, min_h = min(min_w, avail.width()), min(min_h, avail.height())
        self.setMinimumSize(min_w, min_h)
        self.setStyleSheet(f"QTextEdit{{background:qlineargradient(x1:0,y1:0,x2:1,y2:0,stop:0 {t['bg']},stop:1 {t['bg2']});"
                           f"color:{t['text']};border:none;border-radius:8px;}}")

        self._text_edit = QTextEdit()
        self._text_edit.setReadOnly(True)
        self._text_edit.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
        self._text_edit.setHtml(f"<p style='color:{t['success']};font-size:{font_sz(6)}px;text-align:center;margin-top:25px;'>"
                                f"<b>{tr('System Manager')}</b><br>{tr('Initialising…')}</p>")

        self._fail_lbl = QLabel()
        self._fail_lbl.setWordWrap(True)
        self._fail_lbl.setVisible(False)
        self._fail_lbl.setMinimumHeight(52)
        self._fail_lbl.setStyleSheet(f"color:{t['error']};font-size:{font_sz(2)}px;font-weight:bold;padding:10px;"
                                     f"margin-top:8px;border-radius:8px;background-color:{t['bg3']};border-left:4px solid {t['error']};")

        shadow = QGraphicsDropShadowEffect()
        shadow.setBlurRadius(80)
        shadow.setXOffset(15)
        shadow.setYOffset(15)

        self._checklist_lbl = QLabel(tr("Pending Operations:"))
        self._checklist_lbl.setMinimumWidth(self.RIGHT_W)
        self._checklist_lbl.setStyleSheet(f"color:{t['info']};font-size:{font_sz(4)}px;font-weight:bold;padding:10px;{grad}{bs}")

        self._checklist = QListWidget()
        self._checklist.setMinimumWidth(self.RIGHT_W)
        self._checklist.setStyleSheet(f"QListWidget{{font-size:{font_sz()}px;padding:4px;{grad}{bs}}}"
                                      "QListWidget::item{padding:4px;border-radius:4px;border:1px solid transparent;}")

        self._elapsed_lbl = QLabel(tr("Elapsed time:\n{s}", s="00s"))
        self._elapsed_lbl.setGraphicsEffect(shadow)
        self._elapsed_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._elapsed_lbl.setMinimumSize(self.RIGHT_W, 75)
        self._elapsed_lbl.setStyleSheet(
            f"color:{t['info']};font-size:{font_sz(3)}px;font-weight:bold;padding:3px;text-align:center;{grad}{bs}")

        self._close_btn = QPushButton(tr("Close"))
        self._close_btn.setEnabled(False)
        self._close_btn.setMinimumSize(*self.BUTTON_SIZE)
        self._close_btn.clicked.connect(self.accept)

        self._save_log_btn = QPushButton(tr("Save Log"))
        self._save_log_btn.setMinimumSize(*self.BUTTON_SIZE)
        self._save_log_btn.clicked.connect(self._save_log)

        btn_row = QHBoxLayout()
        btn_row.addWidget(self._save_log_btn)
        btn_row.addStretch()
        btn_row.addWidget(self._close_btn)

        self._input_panel = QWidget()
        self._input_panel.setVisible(False)
        ip_layout = QVBoxLayout(self._input_panel)
        ip_layout.setContentsMargins(0, 6, 0, 0)
        ip_layout.setSpacing(4)

        self._input_prompt_lbl = QLabel()
        self._input_prompt_lbl.setWordWrap(True)
        self._input_prompt_lbl.setStyleSheet(f"color:{t['warning']};font-size:{font_sz(1)}px;font-weight:bold;"
                                             f"padding:6px 8px;border-left:3px solid {t['warning']};background:{t['bg3']};")
        ip_layout.addWidget(self._input_prompt_lbl)

        ip_row = QHBoxLayout()
        ip_row.setSpacing(6)
        self._input_edit = QLineEdit()
        self._input_edit.setFixedHeight(36)
        self._input_edit.returnPressed.connect(self._on_input_confirmed)
        self._input_send_btn = QPushButton(f"↵  {tr('Send')}")
        self._input_send_btn.setFixedHeight(36)
        fit_button_width(self._input_send_btn, min_floor=90)
        self._input_send_btn.clicked.connect(self._on_input_confirmed)
        ip_row.addWidget(self._input_edit, 1)
        ip_row.addWidget(self._input_send_btn)
        ip_layout.addLayout(ip_row)

        left = QVBoxLayout()
        left.addWidget(self._text_edit)
        left.addWidget(self._fail_lbl)
        left.addWidget(self._input_panel)

        right = QVBoxLayout()
        right.addWidget(self._checklist_lbl)
        right.addWidget(self._checklist)
        right.addStretch(1)
        right.addWidget(self._elapsed_lbl)
        right.addStretch(1)
        right.addLayout(btn_row)

        main = QHBoxLayout(self)
        main.setContentsMargins(8, 8, 8, 8)
        main.setSpacing(10)
        main.addLayout(left, 4)
        main.addLayout(right, 1)

        self._ticker.timeout.connect(self._update_elapsed)
        self._timer.start()
        self._ticker.start(1000)

    def on_output(self, text: str, kind: str) -> None:
        if _PKG_LOCK_HINT_RE.search(text) and "waiting for" not in text.lower():
            for needle, pm_name, hint in _PKG_LOCK_INFO:
                if needle in text:
                    self._show_db_lock_error(pm_name, hint)
                    return
        if kind == "finish":
            self._show_completion()
            return
        if kind in _Style.KIND_CFG:
            self._append_html(text if ("<span " in text or "<p " in text) else _fmt_html(text, kind))

    def on_task_list(self, task_descs: list) -> None:
        try:
            self._init_checklist(task_descs)
        except Exception as exc:
            logger.error("on_task_list: %s", exc)

    def on_task_status(self, task_id: str, status: str) -> None:
        if status in (_Status.ERROR, _Status.WARNING):
            self._has_error = True
        if self._task_status.get(task_id) == status:
            return
        self._task_status[task_id] = status
        cfg = _Style.STATUS_CFG.get(status)
        if not cfg:
            return
        colour = current_theme()[cfg[0]]
        for i in range(self._checklist.count()):
            item = self._checklist.item(i)
            if item and item.data(Qt.ItemDataRole.UserRole) == task_id:
                item.setIcon(QIcon.fromTheme(cfg[1]))
                item.setForeground(QColor(colour))
                bg = QColor(colour)
                bg.setAlpha(25)
                item.setBackground(bg)
                self._checklist.scrollToItem(item)
                break

    def mark_done(self, failed_count: int = 0) -> None:
        if self._done:
            return
        if failed_count:
            self._fail_lbl.setText(tr(" ⚠️ Failed authentication attempts: {n}", n=failed_count))
        self._fail_lbl.setVisible(bool(failed_count))
        self._auth_failed = bool(failed_count)
        self._finalize_ui()

    def _finalize_ui(self) -> None:
        self._done = True
        self._ticker.stop()
        self._close_btn.setEnabled(True)
        self._close_btn.setFocus()

    def _save_log(self) -> None:
        default_name = f"system_manager_log_{time.strftime('%Y-%m-%d_%H-%M-%S')}.txt"
        path, _ = QFileDialog.getSaveFileName(self, tr("Save System Manager Log"), default_name, tr("Text Files (*.txt)"))
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(self._text_edit.toPlainText())
        except OSError as exc:
            QMessageBox.warning(self, tr("Save Log Failed"), tr("Could not save log:\n{error}", error=exc))
        else:
            QMessageBox.information(self, tr("Log Saved"), tr("Log successfully saved to:\n{path}", path=path))

    def _init_checklist(self, task_descs: list[tuple[str, str]]) -> None:
        t = current_theme()
        self._checklist.clear()
        self._task_status.clear()
        for task_id, desc in task_descs:
            item = QListWidgetItem(desc.replace("…", "").replace("...", "").strip())
            item.setData(Qt.ItemDataRole.UserRole, task_id)
            item.setIcon(QIcon.fromTheme("dialog-question"))
            item.setForeground(QColor(t["muted"]))
            self._checklist.addItem(item)
            self._task_status[task_id] = _Status.PENDING
        n = self._checklist.count()
        h = sum(max(self._checklist.sizeHintForRow(i), 28) for i in range(n)) + 2 * self._checklist.frameWidth()
        self._checklist.setFixedHeight(max(h, 40) if n else 40)

    def _append_html(self, html: str) -> None:
        if not html:
            return
        try:
            cur = self._text_edit.textCursor()
            cur.movePosition(QTextCursor.MoveOperation.End)
            cur.insertHtml(html)
            self._text_edit.setTextCursor(cur)
            if sb := self._text_edit.verticalScrollBar():
                sb.setValue(sb.maximum())
        except Exception as exc:
            logger.error("_append_html: %s", exc)

    def _show_db_lock_error(self, pm_name: str = "pacman", hint: str = "sudo rm /var/lib/pacman/db.lck") -> None:
        t = current_theme()

        for i in range(self._checklist.count()):
            item = self._checklist.item(i)
            if item:
                task_id = item.data(Qt.ItemDataRole.UserRole)
                if self._task_status.get(task_id) == _Status.IN_PROGRESS:
                    self.on_task_status(task_id, _Status.ERROR)
                    break

        self._append_html(f"<p style='{_Style.style_str('error')}'>{tr('Operation failed!')}</p>")

        ec = QColor(t["error"])
        r, g, b = ec.red(), ec.green(), ec.blue()
        self._append_html(f"<hr style='border:none;margin:10px 20px;border-top:1px dashed rgba({r},{g},{b},0.4);'>"
                          f"<div style='padding:15px;margin:10px;border-radius:10px;border-left:4px solid {t['error']};'>"
                          f"<p style='color:{t['error']};font-size:{font_sz(4)}px;text-align:center;'>"
                          f"<b>⚠️ {tr('System Manager Aborted')}</b><br>"
                          f"<span style='font-size:{font_sz(2)}px;'>{tr('{pm} database lock detected!', pm=pm_name)}</span><br>"
                          f"<span style='color:{t['text']};font-size:{font_sz()}px;'>"
                          f"{tr('(Remove with: <code>{hint}</code>)', hint=hint)}</span></p></div><br>")

        self.mark_done()
        self.cancelRequested.emit()

    def _show_completion(self) -> None:
        if self._done or self._auth_failed:
            return
        t = current_theme()
        err = self._has_error
        colour = t["warning" if err else "success"]
        icon, summary = ("⚠️", tr("Completed with issues")) if err else ("✅", tr("Successfully Completed"))
        co = QColor(colour)
        r, g, b = co.red(), co.green(), co.blue()
        outcome = tr("completed with warnings/errors") if err else tr("successfully completed all operations")
        self._append_html(f"<hr style='border:none;margin:25px 50px;border-top:2px solid {colour};'>"
                          f"<div style='text-align:center;padding:20px;margin:15px 30px;border-radius:15px;"
                          f"border:1px solid rgba({r},{g},{b},0.3);'><p style='color:{colour};font-size:{font_sz(6)}px;"
                          f"font-weight:bold;'>{icon} {summary}</p><p style='color:{colour};font-size:{font_sz(4)}px;"
                          f"'>{tr('System Manager {outcome}', outcome=outcome)}<br></p></div>")
        self._checklist_lbl.setText(f"{icon} {summary}")
        self._checklist_lbl.setStyleSheet(f"color:{colour};font-size:{font_sz(4)}px;font-weight:bold;padding:10px;"
                                          f"background-color:rgba({r},{g},{b},0.15);{_Style.border_style()}")
        self._finalize_ui()

    def _update_elapsed(self) -> None:
        try:
            s = max(0, int(self._timer.elapsed() / 1000))
            h, rem = divmod(s, 3600)
            m, s = divmod(rem, 60)
            self._elapsed_lbl.setText(tr("Elapsed time:\n{t}", t=f"{h:02}h {m:02}m {s:02}s") if h else
                                      tr("Elapsed time:\n{t}", t=f"{m:02}m {s:02}s") if m else tr("Elapsed time:\n{t}", t=f"{s:02}s"))
        except (RuntimeError, AttributeError):
            self._ticker.stop()
        except Exception as exc:
            logger.error("_update_elapsed: %s", exc)

    def keyPressEvent(self, a0: QKeyEvent | None) -> None:
        if a0 is not None and a0.key() == Qt.Key.Key_Tab:
            self.focusNextChild()
        else:
            super().keyPressEvent(a0)

    def on_input_requested(self, prompt: str) -> None:
        t = current_theme()
        QApplication.processEvents()
        self._input_prompt_lbl.setStyleSheet(f"color:{t['warning']};font-size:{font_sz(1)}px;font-weight:bold;"
                                             f"padding:6px 8px;border-left:3px solid {t['warning']};background:{t['bg3']};")
        self._input_prompt_lbl.setText(tr("⚠ Provider selection required:"))
        self._input_edit.clear()
        self._input_edit.setPlaceholderText(prompt)
        self._input_panel.setVisible(True)
        self._input_edit.setFocus()
        if sb := self._text_edit.verticalScrollBar():
            sb.setValue(sb.maximum())

    def _on_input_confirmed(self) -> None:
        answer = self._input_edit.text().strip()
        self._input_panel.setVisible(False)
        self._input_edit.clear()
        self.inputProvided.emit(answer)

    def closeEvent(self, a0: QCloseEvent | None) -> None:
        if self._done or self._auth_failed:
            super().closeEvent(a0)
        else:
            if a0 is not None:
                a0.ignore()


class SystemManagerThread(QThread):
    thread_started    = pyqtSignal(arguments=[])
    outputReceived    = pyqtSignal(str, str, arguments=[])
    taskStatusChanged = pyqtSignal(str, str, arguments=[])
    taskListReady     = pyqtSignal(list, arguments=[])
    passwordFailed    = pyqtSignal(arguments=[])
    passwordSuccess   = pyqtSignal(arguments=[])
    inputRequested    = pyqtSignal(str, arguments=[])

    def __init__(self, sudo_password, distro: LinuxDistroHelper | None = None) -> None:
        super().__init__()
        self._pw = sudo_password if isinstance(sudo_password, SecureString) else SecureString(sudo_password or "")
        self._stop = threading.Event()
        self._enabled_tasks: dict[str, tuple] = {}
        self._task_status: dict[str, str] = {}
        self._input_event: threading.Event = threading.Event()
        self._input_value: str = ""
        self._index_checked: bool = False
        self._env_snapshot: dict = clean_env()
        self._env_snapshot.setdefault("TERM", "dumb")
        self.distro: LinuxDistroHelper | None = distro
        self._pkg_cache: _PackageCache | None = _PackageCache(distro) if distro is not None else None

    @property
    def terminated(self) -> bool:
        return self._stop.is_set()

    @terminated.setter
    def terminated(self, v: bool) -> None:
        if v:
            self._stop.set()
        else:
            self._stop.clear()

    def run(self) -> None:
        _start = time.monotonic()
        try:
            self.thread_started.emit()
            self._prepare_tasks()
            if self.terminated:
                return
            if not self._verify_sudo():
                self.passwordFailed.emit()
                return
            self.passwordSuccess.emit()
            if self._pw:
                SudoSession.instance().attach(self._pw)
            LinuxDistroHelper.set_privileged_reader(self._read_file_sudo)
            LinuxDistroHelper.invalidate_boot_caches()
            if not self.terminated:
                self._run_all_tasks()
        except Exception as exc:
            try:
                self.outputReceived.emit(tr("Critical error: {exc}", exc=exc), "error")
            except RuntimeError:
                logger.error("SystemManagerThread: dialog gone during error emit: %s", exc)
        finally:
            self._cleanup()
            try:
                self._log_run_history(time.monotonic() - _start)
            except Exception as exc:
                logger.debug("_log_run_history failed: %s", exc)
            try:
                self.outputReceived.emit("", "finish")
            except RuntimeError:
                pass

    def _log_run_history(self, elapsed_s: float) -> None:
        if not self._task_status:
            return
        succeeded = sum(1 for s in self._task_status.values() if s == _Status.SUCCESS)
        warned = sum(1 for s in self._task_status.values() if s == _Status.WARNING)
        errored = sum(1 for s in self._task_status.values() if s == _Status.ERROR)
        cancelled = self.terminated
        try:
            from history import append_history
            append_history(operation="System Manager", copied=succeeded, skipped=warned, errors=errored,
                           duration_s=int(elapsed_s), cancelled=cancelled)
        except Exception as exc:
            logger.debug("append_history failed: %s", exc)

    def provide_input(self, answer: str) -> None:
        self._input_value = answer.strip()
        self._input_event.set()

    def _cleanup(self) -> None:
        LinuxDistroHelper.set_privileged_reader(None)
        SudoSession.instance().release()
        self._pw.clear()

    def _prepare_tasks(self) -> None:
        service_tasks = self._service_tasks()
        fstrim_task = service_tasks.pop("enable_fstrim_timer", None)
        all_tasks = {
            **self._base_tasks(),
            **service_tasks,
            "remove_orphaned_packages": (tr("Removing orphaned packages…"), self._remove_orphans),
            "clean_cache": (tr("Cleaning cache…"), self._clean_cache),
            "clean_journal_logs": (tr("Cleaning systemd journal logs…"), self._clean_journal_logs)
        }
        if fstrim_task is not None:
            all_tasks["enable_fstrim_timer"] = fstrim_task
        self._enabled_tasks = {k: v for k, v in all_tasks.items() if k in S.system_manager_ops}
        self.taskListReady.emit([(k, d) for k, (d, _) in self._enabled_tasks.items()])

    def _base_tasks(self) -> dict:
        return {"copy_dotfiles": (tr("Copying Dotfiles…"), self._copy_dotfiles),
                "update_mirrors": (tr("Updating mirrors…"), self._update_mirrors),
                "update_system": (tr("Updating system…"), self._update_system),
                "set_user_shell": (tr("Setting user shell…"), self._set_shell),
                "install_ucode": (tr("Installing CPU microcode…"), self._install_ucode),
                "install_kernels": (tr("Installing kernel(s)…"), self._install_kernels),
                "install_kernel_headers": (tr("Installing headers…"), self._install_kernel_headers),
                "set_default_kernel": (tr("Setting default boot kernel…"), self._set_default_kernel),
                "install_basic_packages": (tr("Installing Basic Packages…"),
                                           lambda: self._batch_install(S.basic_packages, tr("Basic Package"))),

                "install_aur_helper": (tr("Installing {helper}…", helper=S.aur_helper), self._install_aur_helper),
                "install_aur_packages": (tr("Installing AUR Packages with {helper}…", helper=S.aur_helper),
                                         lambda: self._batch_install(S.aur_packages, tr("AUR Package"), use_aur=True)),

                "install_specific_packages": (tr("Installing Specific Packages…"), self._install_specific),
                "enable_flatpak_integration": (tr("Enabling Flatpak integration…"), self._install_flatpak)}

    _PRINTER_OPTIONAL: tuple[str, ...] = ("system-config-printer", "app-admin/system-config-printer", "gutenprint",
                                          "printer-driver-gutenprint", "net-print/gutenprint")

    _OPTIONAL_SVC_PKGS: ClassVar[dict[str, tuple[str, ...]]] = {
        "cups": _PRINTER_OPTIONAL,
        "cupsd": _PRINTER_OPTIONAL,
        "bluetooth": ("bluez-tools",),
        "bluetoothd": ("bluez-tools",),
        "crond": ("cronie-anacron",),
    }

    _SERVICE_TASK_ORDER: tuple[str, ...] = (
        "enable_printer_support", "enable_ssh_service", "enable_samba_network_filesharing",
        "enable_bluetooth_service", "enable_atd_service", "enable_cronie_service", "install_snap",
        "enable_ntp_sync", "enable_firewall", "enable_fstrim_timer")

    def _service_tasks(self) -> dict:
        if not self.distro:
            return {}
        d = self.distro
        printer_svc = d.get_printer_service_name()
        specs: dict[str, tuple[str, str, Callable[[], list]]] = {"enable_printer_support": (tr("Initialising printer support…"), printer_svc, d.get_printer_packages),
                 "enable_ssh_service": (tr("Initialising SSH server…"), d.get_ssh_service_name(), d.get_ssh_packages),
                 "enable_samba_network_filesharing": (tr("Initialising Samba…"), d.get_samba_service_name(),
                                                      d.get_samba_packages),
                 "enable_bluetooth_service": (tr("Initialising Bluetooth…"), d.get_bluetooth_service_name(), d.get_bluetooth_packages),
                 "enable_atd_service": (tr("Initialising atd…"), "atd", d.get_at_packages),
                 "enable_cronie_service": (tr("Initialising {svc}…", svc=d.get_cron_service_name()), d.get_cron_service_name(),
                                           d.get_cron_packages),
                 "enable_ntp_sync": (tr("Initialising {svc}…", svc=d.get_ntp_service_name()), d.get_ntp_service_name(),
                                     d.get_ntp_packages),
                 "enable_fstrim_timer": (tr("Enabling SSD TRIM (fstrim.timer)…"), "fstrim.timer", list)}
        if d.get_snap_packages():
            specs["install_snap"] = (tr("Installing Snap…"), "snapd", d.get_snap_packages)
        if d.firewall_supported() or S.firewall_config.get("backend"):
            fw_backend = S.firewall_config.get("backend") or d.get_firewall_service_name()
            fw_pkgs = d.get_firewall_packages_for(fw_backend)
            specs["enable_firewall"] = (tr("Initialising firewall…"), fw_backend, lambda: fw_pkgs)

        ordered = [k for k in self._SERVICE_TASK_ORDER if k in specs]

        def _make_task(key: str, service: str, packages_fn: Callable[[], list]):
            return lambda: self._run_service_task(key, service, packages_fn())

        return {k: (specs[k][0], _make_task(k, specs[k][1], specs[k][2])) for k in ordered}

    def _run_service_task(self, key: str, service: str, packages: list) -> bool | str:
        if key == "enable_ntp_sync":
            other = self._other_time_sync_active(service)
            if other:
                self.outputReceived.emit(
                    tr("Time synchronisation is already provided by '{unit}' — nothing to do", unit=other), "success")
                return True
        return self._setup_service(service, packages,
                                   optional=self._OPTIONAL_SVC_PKGS.get(service.split(".", 1)[0], ()))

    @staticmethod
    def _other_time_sync_active(service: str) -> str | None:
        if not LinuxDistroHelper.systemd_running():
            return None
        own = service if service.endswith((".service", ".timer", ".socket")) else f"{service}.service"
        for unit in _TIME_SYNC_UNITS:
            if unit == own:
                continue
            try:
                r = subprocess.run(["systemctl", "is-active", "--quiet", unit], stdin=subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10, check=False)
            except (OSError, subprocess.SubprocessError):
                continue
            if r.returncode == 0:
                return unit
        return None

    def _run_all_tasks(self) -> None:
        task_items = list(self._enabled_tasks.items())
        for idx, (task_id, (desc, fn)) in enumerate(task_items):
            if self.terminated:
                for skipped_id, _ in task_items[idx:]:
                    self.taskStatusChanged.emit(skipped_id, _Status.WARNING)
                    self._task_status[skipped_id] = _Status.WARNING
                break
            self.taskStatusChanged.emit(task_id, _Status.IN_PROGRESS)
            self._task_status[task_id] = _Status.IN_PROGRESS
            self.outputReceived.emit(desc, "operation")
            try:
                res = fn()
                status = _Status.ERROR if res is False else _Status.WARNING if res == _Status.WARNING else _Status.SUCCESS
            except Exception as exc:
                self.outputReceived.emit(tr("Task '{task_id}' failed: {exc}", task_id=task_id, exc=exc), "error")
                status = _Status.ERROR
            self.taskStatusChanged.emit(task_id, status)
            self._task_status[task_id] = status
            if status == _Status.ERROR and task_id in _ABORT_ON_FAILURE:
                self.outputReceived.emit(tr("Aborting remaining tasks due to failure in '{task_id}'.", task_id=task_id), "error")
                for remaining_id, _ in task_items[idx + 1:]:
                    self.taskStatusChanged.emit(remaining_id, _Status.WARNING)
                    self._task_status[remaining_id] = _Status.WARNING
                break

    def _inject(self, cmd: list[str]) -> list[str]:
        if cmd and cmd[0] == "sudo" and not (len(cmd) > 1 and cmd[1] in ("-S", "-n")):
            return [*_sudo_prefix(bool(self._pw), _SUDO_PROMPT), *cmd[1:]]
        return cmd

    def _exec(self, cmd: list[str] | str, stream: bool = False, timeout: int | None = _UNSET_TIMEOUT,
              cwd: str | None = None) -> SimpleNamespace:
        stream_deadline = (None if timeout in (None, _UNSET_TIMEOUT) else time.monotonic() + timeout)
        if timeout == _UNSET_TIMEOUT:
            timeout = None if stream else 15

        if self.terminated:
            return SimpleNamespace(returncode=1, stdout="", stderr="")

        if isinstance(cmd, str):
            if any(seq in cmd for seq in ("&&", "||", " |", ">", "<", ";")):
                inner_cmd = cmd.strip()
                if inner_cmd.startswith("sudo "):
                    inner_cmd = inner_cmd[5:]
                inner_cmd = inner_cmd.replace("&& sudo ", "&& ").replace("|| sudo ", "|| ").replace("; sudo ", "; ")
                cmd = [*_sudo_prefix(bool(self._pw), _SUDO_PROMPT), "sh", "-c", inner_cmd]
            else:
                cmd = self._inject(shlex.split(cmd))
        elif isinstance(cmd, list):
            cmd = self._inject(list(cmd))

        pw_to_send = None
        if self._pw and isinstance(cmd, list) and (cmd[:2] == ["sudo", "-S"] or cmd[:1] in (["yay"], ["paru"])):
            pw_to_send = self._pw
            if cmd[:1] in (["yay"], ["paru"]) and not any(a.startswith("--sudoflags=") for a in cmd):
                cmd.append("--sudoflags=-S")

        if not stream:
            input_data = _pw_bytes(pw_to_send) if pw_to_send else None
            try:
                r = subprocess.run(
                    cmd,
                    input=input_data,
                    stdin=None if input_data else subprocess.DEVNULL,
                    capture_output=True,
                    env=self._env_snapshot,
                    timeout=timeout,
                    cwd=cwd,
                    check=False,
                )

                return SimpleNamespace(
                    returncode=r.returncode,
                    stdout=r.stdout.decode("utf-8", "replace"),
                    stderr=r.stderr.decode("utf-8", "replace")
                )

            except subprocess.TimeoutExpired:
                return SimpleNamespace(returncode=124, stdout="", stderr="Timeout")

            except (OSError, subprocess.SubprocessError) as exc:
                return SimpleNamespace(returncode=1, stdout="", stderr=str(exc))

            finally:
                if input_data:
                    _zero(input_data)

        proc: subprocess.Popen | None = None
        master_fd = -1

        try:
            import pty as _pty_mod
            master_fd, slave_fd = _pty_mod.openpty()
            try:
                proc = subprocess.Popen(
                    cmd, stdout=slave_fd, stderr=subprocess.PIPE, stdin=subprocess.PIPE,
                    cwd=cwd, env=self._env_snapshot)
            finally:
                os.close(slave_fd)
            proc.stdout = os.fdopen(master_fd, "rb", buffering=0)
            master_fd = -1
        except (ImportError, OSError, subprocess.SubprocessError) as exc:
            logger.debug("PTY launch failed (%s) — falling back to pipes", exc)
            if master_fd != -1:
                try:
                    os.close(master_fd)
                except OSError:
                    pass
            if proc is not None:
                try:
                    proc.kill()
                    proc.wait(timeout=5)
                except (OSError, subprocess.SubprocessError):
                    pass
            try:
                proc = subprocess.Popen(
                    cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.PIPE,
                    cwd=cwd, env=self._env_snapshot)
            except (OSError, subprocess.SubprocessError) as exc2:
                self.outputReceived.emit(tr("Command launch error: {exc}", exc=exc2), "error")
                return SimpleNamespace(returncode=1, stdout="", stderr=str(exc2))

        if proc is None:
            self.outputReceived.emit(tr("Command launch error: {exc}", exc="no process"), "error")
            return SimpleNamespace(returncode=1, stdout="", stderr="")

        out_q: queue.Queue = queue.Queue()

        def _make_pipe_reader(pipe, _is_err: bool, proc_ref):
            def _reader() -> None:
                buf = b""
                try:
                    if pipe is None or not hasattr(pipe, 'fileno'):
                        out_q.put(None)
                        return
                    _fd = pipe.fileno()
                except (AttributeError, ValueError):
                    out_q.put(None)
                    return

                try:
                    while not self.terminated:
                        try:
                            ready, _, _ = _select.select([_fd], [], [], 0.1)
                        except OSError:
                            break

                        if ready:
                            chunk = os.read(_fd, 4096)
                            if not chunk:
                                break
                            buf += chunk

                        while b"\n" in buf:
                            raw, buf = buf.split(b"\n", 1)
                            line = raw.decode("utf-8", errors="replace").rstrip("\r")
                            clean = _ANSI_RE.sub("", line).strip()
                            if clean:
                                clean_lower = clean.lower()
                                if "enter a number" in clean_lower or "enter a selection" in clean_lower:
                                    out_q.put((_is_err, clean, "select"))
                                elif "[n]one" in clean_lower and "[a]ll" in clean_lower:
                                    out_q.put((_is_err, clean, "auto_none"))
                                else:
                                    out_q.put((_is_err, clean, None))

                        if buf:
                            decoded = buf.decode("utf-8", errors="replace")
                            clean = _ANSI_RE.sub("", decoded)
                            clean_lower = clean.lower()

                            if "[sudo]" in clean_lower and "password" in clean_lower:
                                out_q.put((_is_err, clean, "sudo_pw"))
                                buf = b""

                            elif "enter a number" in clean_lower or "enter a selection" in clean_lower:
                                out_q.put((_is_err, clean, "select"))
                                buf = b""

                            elif "[y/n]" in clean_lower:
                                out_q.put((_is_err, clean, "confirm"))
                                buf = b""

                            elif "[n]one" in clean_lower and "[a]ll" in clean_lower:
                                out_q.put((_is_err, clean, "auto_none"))
                                buf = b""

                        if not ready and proc_ref.poll() is not None:
                            break

                except (OSError, EOFError):
                    pass

                finally:
                    if buf:
                        clean = _ANSI_RE.sub("", buf.decode("utf-8", errors="replace")).strip()
                        if clean:
                            out_q.put((_is_err, clean, None))
                    out_q.put(None)

            return _reader

        t_out = threading.Thread(target=_make_pipe_reader(proc.stdout, False, proc), daemon=True)
        t_err = threading.Thread(target=_make_pipe_reader(proc.stderr, True, proc), daemon=True)
        t_out.start()
        t_err.start()

        sentinels = 0

        while sentinels < 2:
            if stream_deadline is not None and time.monotonic() > stream_deadline:
                self.outputReceived.emit(tr("Command timed out and was stopped"), "error")
                self._stop_proc(proc)
                break
            try:
                item = out_q.get(timeout=0.25)
            except queue.Empty:
                if self.terminated:
                    proc.terminate()
                    break
                continue

            if item is None:
                sentinels += 1
                continue

            is_err, text, tag = item

            if tag == "sudo_pw":
                if pw_to_send and proc.stdin:
                    tmp_pw = _pw_bytes(pw_to_send)
                    try:
                        proc.stdin.write(tmp_pw)
                        proc.stdin.flush()
                    except OSError:
                        pass
                    finally:
                        _zero(tmp_pw)
                continue

            if tag == "confirm":
                try:
                    if proc.stdin and not proc.stdin.closed:
                        proc.stdin.write(b"y\n")
                        proc.stdin.flush()
                except OSError:
                    pass
                continue

            if tag == "auto_none":
                self.outputReceived.emit(text, "subprocess")
                try:
                    if proc.stdin and not proc.stdin.closed:
                        proc.stdin.write(b"\n")
                        proc.stdin.flush()
                except OSError:
                    pass
                continue

            if tag == "select":
                time.sleep(0.3)
                _flush: list = []
                while True:
                    try:
                        _flush.append(out_q.get_nowait())
                    except queue.Empty:
                        break
                for _fi in _flush:
                    if _fi is None:
                        sentinels += 1
                        continue
                    _fe, _ft, _ftag = _fi
                    if _ftag in ("sudo_pw", "confirm", "auto_none", "select"):
                        out_q.put(_fi)
                        continue
                    if not _ft or _PACMAN_PROGRESS_RE.search(_ft):
                        continue
                    if len(_ft) <= 2 and _ft.lower().strip() in ("y", "n"):
                        continue
                    _fkind = "error" if _fe and not _INFO_RE.search(_ft) else "subprocess"
                    self.outputReceived.emit(_ft, _fkind)
                self.outputReceived.emit(text, "subprocess")
                self._input_event.clear()
                self._input_value = ""
                self.inputRequested.emit(text)
                answered = False
                for _ in range(600):
                    if self._input_event.wait(timeout=0.5):
                        answered = True
                        break
                    if self.terminated:
                        break
                answer = self._input_value.strip() if answered and self._input_value.strip() else "1"
                try:
                    if proc.stdin and not proc.stdin.closed:
                        proc.stdin.write((answer + "\n").encode("utf-8"))
                        proc.stdin.flush()
                except OSError:
                    pass
                continue

            if "[sudo]" in text:
                text = re.sub(r"\[sudo].*?:\s*", "", text)

            if _PACMAN_PROGRESS_RE.search(text):
                continue

            if len(text) <= 2 and text.lower().strip() in ("y", "n"):
                continue

            _kind = "error" if is_err and not _INFO_RE.search(text) else "subprocess"

            if re.search(r'\d+\s*(?:MiB|KiB|B)/s|\d+:\d{2}\s+\d+[KM]iB', text):
                _kind = "dimmed"

            self.outputReceived.emit(text, _kind)

        _wait_timeout = (timeout if timeout is not None else 120) if (not self.terminated) else 30

        try:
            rc = proc.wait(timeout=_wait_timeout) if proc.poll() is None else proc.returncode
        except subprocess.TimeoutExpired:
            self._stop_proc(proc)
            try:
                rc = proc.wait(timeout=10)
            except (OSError, subprocess.SubprocessError):
                rc = 1
        except (OSError, subprocess.SubprocessError):
            rc = 1

        try:
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.close()
        except OSError:
            pass

        t_out.join(3)
        t_err.join(3)
        try:
            if proc.stdout:
                proc.stdout.close()
        except OSError:
            pass
        try:
            if proc.stderr and not proc.stderr.closed:
                proc.stderr.close()
        except OSError:
            pass
        return SimpleNamespace(returncode=rc if rc is not None else 1, stdout="", stderr="")

    @staticmethod
    def _stop_proc(proc: "subprocess.Popen") -> None:
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
                proc.wait(timeout=5)
            except (OSError, subprocess.SubprocessError):
                pass
        except OSError:
            pass

    def _emit_result(self, ok: bool, msg_ok: str, msg_err: str) -> None:
        self.outputReceived.emit(msg_ok if ok else msg_err, "success" if ok else "error")

    def _verify_sudo(self) -> bool:
        self.outputReceived.emit(tr("Verifying sudo access…"), "operation")

        if priv_tool() is None:
            self.outputReceived.emit(
                tr("Neither 'sudo' nor 'doas' is installed — administrator rights cannot be obtained."), "error")
            return False

        ok = SudoSession.verify(self._pw)
        try:
            if not ok and priv_tool() == "doas":
                self.outputReceived.emit(
                    tr("'doas' cannot take a password from this application — add 'permit nopass {user}' to "
                       "/etc/doas.conf or install 'sudo'.", user=_USER), "error")
            else:
                self.outputReceived.emit(tr("Sudo access successfully verified") if ok else tr("Authentication failed: Invalid Password"),
                                         "success" if ok else "error")
        except RuntimeError:
            pass
        return ok

    def _install_pkg(self, name: str, label: str | None = None) -> bool:
        if label is None:
            label = tr("Package")
        if not self.distro or not self._pkg_cache:
            return False
        self.outputReceived.emit(tr("Installing {label}: {name}", label=label, name=name), "info")
        if self._pkg_cache.is_installed(name):
            self.outputReceived.emit(tr("{name} already installed", name=name), "success")
            return True
        if not self.distro.pkg_mgmt_supported():
            self._exec(self.distro.get_pkg_install_cmd(name), stream=True)
            self.outputReceived.emit(
                tr("Cannot install {name}: package management is not supported for {pm} — see message above.",
                   name=name, pm=self.distro.pkg_manager_name()), "error")
            return False
        self._ensure_index_fresh()
        ok = (self._exec(self.distro.get_pkg_install_cmd(name), stream=True).returncode == 0)
        if not ok and self.distro.has_aur and not self.terminated:
            aur_helper = self._effective_aur_helper()
            if aur_helper:
                self.outputReceived.emit(
                    tr("'{name}' could not be installed from the official repositories — trying {helper}…",
                       name=name, helper=aur_helper), "info")
                ok = (self._exec([aur_helper, "-S", "--needed", "--noconfirm", name], stream=True).returncode == 0)
        if ok:
            self._pkg_cache.mark_installed(name)
            self._invalidate_pkg_cache()
        self._emit_result(ok, tr("{name} successfully installed", name=name), tr("failed to install {name}", name=name))
        return ok

    def _invalidate_pkg_cache(self) -> None:
        if self.distro is not None:
            self.distro.invalidate_installed_cache()

    def _ensure_index_fresh(self) -> None:
        if self._index_checked:
            return
        self._index_checked = True
        if not self.distro or self.distro.family() != "debian" or self.terminated:
            return
        newest = 0.0
        for path in ("/var/lib/apt/periodic/update-success-stamp", "/var/lib/apt/lists"):
            try:
                newest = max(newest, os.stat(path).st_mtime)
            except OSError:
                continue
        if time.time() - newest < 86400:
            return
        self.outputReceived.emit(tr("Refreshing package lists…"), "info")
        self._exec(["sudo", "env", "DEBIAN_FRONTEND=noninteractive", "apt-get", "update", "-o", "Acquire::Retries=3"],
                   stream=True, timeout=600)

    def _install_with_retry(self, pkgs: list[str], bulk_fn, single_fn) -> list[str]:
        if not self.distro:
            return pkgs
        bulk_fn(pkgs)
        if self.terminated:
            return pkgs
        still_missing = self.distro.filter_not_installed(pkgs, refresh=True)
        for p in pkgs:
            if p not in still_missing and self._pkg_cache:
                self._pkg_cache.mark_installed(p)
        failed = []
        if still_missing:
            self.outputReceived.emit(tr("Some packages were not installed — trying them individually…"), "warning")
            for i, pkg in enumerate(still_missing):
                if self.terminated:
                    failed.extend(still_missing[i:])
                    break
                single_fn(pkg)
                if self.distro.package_is_installed(pkg, allow_bulk=False):
                    if self._pkg_cache:
                        self._pkg_cache.mark_installed(pkg)
                else:
                    failed.append(pkg)
            self._invalidate_pkg_cache()
        return failed

    def _batch_install(self, pkg_list, label: str, *, use_aur: bool = False) -> str | bool:
        if not self.distro:
            self.outputReceived.emit(tr("Cannot install {label}s: no distro helper", label=label), "error")
            return False
        all_names = active_pkg_names(pkg_list)
        items = []
        for n in all_names:
            if self.distro.valid(n):
                items.append(n)
            else:
                logger.warning("_batch_install: skipping invalid package name %r", n)

        if not items:
            self.outputReceived.emit(tr("No active {label}s configured", label=label), "info")
            return _Status.SUCCESS

        if not use_aur and not self.distro.pkg_mgmt_supported():
            self._exec(self.distro.get_pkg_install_cmd(items[0]), stream=True)
            self.outputReceived.emit(
                tr("Cannot install {label}s: package management is not supported for {pm} — see message above.",
                   label=label, pm=self.distro.pkg_manager_name()), "error")
            return False

        to_install = self.distro.filter_not_installed(items)
        if not to_install:
            self.outputReceived.emit(tr("All {label}s already installed", label=label), "success")
            return _Status.SUCCESS
        if not use_aur:
            self._ensure_index_fresh()

        failed = []
        if use_aur:
            if not self.distro.has_aur:
                self.outputReceived.emit(tr("AUR is not supported on this distribution — skipping {label}s", label=label), "warning")
                return _Status.WARNING
            if os.geteuid() == 0:
                self.outputReceived.emit(
                    tr("AUR packages cannot be built as root — start the application as a normal user."), "warning")
                return _Status.WARNING
            helper = self._effective_aur_helper() or S.aur_helper
            if not (_which(helper) or (self._pkg_cache and self._pkg_cache.is_installed(helper))):
                self.outputReceived.emit(
                    tr("AUR helper '{helper}' is not installed — cannot install {label}s. "
                    "Enable 'Install AUR helper' first.", helper=helper, label=label), "error")
                return False

            def bulk(b):
                return self._exec([helper, "-S", "--needed", "--noconfirm", *b], stream=True)

            def single(_p):
                return self._exec([helper, "-S", "--needed", "--noconfirm", _p], stream=True)
        else:
            _distro = self.distro

            def bulk(b):
                return self._exec(_distro.get_batch_install_cmd(b), stream=True)

            def single(p_):
                return self._exec(_distro.get_pkg_install_cmd(p_), stream=True)

        for i in range(0, len(to_install), 20):
            if self.terminated:
                failed.extend(to_install[i:])
                break
            batch = to_install[i:i + 20]
            self.outputReceived.emit(tr("Installing: {names}", names=", ".join(batch)), "info")
            failed.extend(self._install_with_retry(batch, bulk, single))

        self._emit_result(not failed, tr("All {label}s successfully installed", label=label), tr("Failed {label}(s): {names}", label=label, names=", ".join(failed)))
        return _Status.SUCCESS if not failed else _Status.WARNING

    def _copy_dotfiles(self) -> bool:
        files = active_dotfiles()
        if not files:
            self.outputReceived.emit(tr("No dotfiles configured"), "warning")
            return True

        from drive_utils import check_drives_to_mount, mount_drive
        for drive in check_drives_to_mount(
                [os.path.expandvars(os.path.expanduser(p))
                 for f in files
                 for p in (first_path(f.get("source", "")), first_path(f.get("destination", "")))
                 if p]):
            name = drive.get("drive_name", "?")
            self.outputReceived.emit(tr("Mounting drive: '{name}'…", name=name), "info")
            ok, err = mount_drive(drive)
            if not ok:
                self.outputReceived.emit(tr("Failed to mount '{name}': {err}", name=name, err=err), "error")
                return False
            self.outputReceived.emit(tr("Mounted '{name}'", name=name), "success")

        overall = True
        for f in files:
            src = os.path.expandvars(os.path.expanduser(first_path(f.get("source", "")).strip()))
            dst = os.path.expandvars(os.path.expanduser(first_path(f.get("destination", "")).strip()))
            if not Path(src).exists():
                self.outputReceived.emit(tr("Source not found: {src}", src=src), "error")
                overall = False
                continue

            dst_dir = Path(dst).parent
            src_is_dir = Path(src).is_dir()
            copied = False
            try:
                dst_dir.mkdir(parents=True, exist_ok=True)
                if src_is_dir:
                    shutil.copytree(src, dst, symlinks=True, dirs_exist_ok=True)
                else:
                    shutil.copy2(src, dst)
                copied = True
            except (OSError, shutil.Error) as exc:
                if not (isinstance(exc, PermissionError)
                        or (isinstance(exc, shutil.Error) and "Permission denied" in str(exc))):
                    logger.error("_copy_dotfiles %s → %s: %s", src, dst, exc)
                    self.outputReceived.emit(tr("Copy error: {exc}", exc=exc), "error")
                else:
                    if not dst_dir.exists() and self._exec(["sudo", "mkdir", "-p", "-m", "755", str(dst_dir)]).returncode != 0:
                        self.outputReceived.emit(tr("Cannot create directory: {dst_dir}", dst_dir=dst_dir), "error")
                        overall = False
                        continue
                    if src_is_dir:
                        copied = (self._exec(["sudo", "mkdir", "-p", dst]).returncode == 0
                                  and self._exec(["sudo", "cp", "-RPp", src.rstrip("/") + "/.", dst],
                                                 stream=True).returncode == 0)
                    else:
                        copied = self._exec(["sudo", "cp", "-p", src, dst], stream=True).returncode == 0
            if copied:
                self.outputReceived.emit(tr("Copied successfully:\n'{src}' 󰧂 '{dst}'", src=src, dst=dst), "success")
            else:
                self.outputReceived.emit(tr("Error copying: {src}", src=src), "error")
                overall = False
        return overall

    @staticmethod
    def ssl_context() -> "ssl.SSLContext":
        ctx = ssl.create_default_context()
        if ctx.cert_store_stats().get("x509_ca", 0) == 0:
            for bundle in ("/etc/ssl/certs/ca-certificates.crt", "/etc/pki/tls/certs/ca-bundle.crt",
                           "/etc/ssl/ca-bundle.pem", "/etc/pki/tls/cacert.pem", "/etc/ssl/cert.pem",
                           "/var/lib/ca-certificates/ca-bundle.pem"):
                if os.path.isfile(bundle):
                    try:
                        return ssl.create_default_context(cafile=bundle)
                    except (ssl.SSLError, OSError):
                        continue
        return ctx

    @staticmethod
    def _detect_country() -> str:
        for url in ("https://ipinfo.io/country", "https://ifconfig.co/country-iso"):
            try:
                with urllib.request.urlopen(url, timeout=5, context=SystemManagerThread.ssl_context()) as r:
                    if r.status == 200:
                        code = r.read().decode().strip().upper()
                        if len(code) == 2 and code.isalpha():
                            return code
            except (urllib.error.URLError, TimeoutError, OSError, ssl.SSLError):
                continue
        return ""

    def _update_mirrors(self) -> bool | str:
        if not self.distro:
            return False
        if self.distro.family() != "arch":
            self.outputReceived.emit(tr("Mirror update is only supported on Arch Linux"), "info")
            return True

        distro_id = (self.distro.distro_id_raw or "").lower()
        if distro_id.startswith("manjaro"):
            if not _which("pacman-mirrors"):
                self.outputReceived.emit(tr("'pacman-mirrors' not found — skipping mirror update"), "warning")
                return _Status.WARNING
            self.outputReceived.emit(tr("Manjaro detected — using 'pacman-mirrors' instead of reflector"), "info")
            if self._exec(["sudo", "pacman-mirrors", "--geoip"], stream=True).returncode == 0:
                return True
            self.outputReceived.emit(tr("Mirror update failed — the existing mirror list was kept."), "warning")
            return _Status.WARNING
        if distro_id not in _REFLECTOR_SAFE_IDS:
            self.outputReceived.emit(
                tr("Mirror update with reflector is skipped on '{distro}': its mirror list is not the Arch Linux "
                   "one and would be overwritten with unsuitable servers.", distro=distro_id or "unknown"),
                "warning")
            return _Status.WARNING

        country = self._detect_country()
        self.outputReceived.emit(tr("Detected country: {country}", country=country) if country else tr("No country detected — using worldwide mirrors"),
                                 "info" if country else "warning")

        if _which("reflector"):
            self.outputReceived.emit(tr("Package reflector already installed"), "info")
        elif self._exec(self.distro.get_pkg_install_cmd("reflector"), stream=True).returncode != 0:
            self.outputReceived.emit(tr("Failed to install reflector"), "error")
            self.outputReceived.emit(tr("Mirror update failed — the existing mirror list was kept."), "warning")
            return _Status.WARNING

        if os.path.isfile("/etc/pacman.d/mirrorlist"):
            self._exec(["sudo", "cp", "-p", "/etc/pacman.d/mirrorlist", "/etc/pacman.d/mirrorlist.bak-backup-helper"])
        cmd = ["sudo", "reflector", "--verbose", "--latest", "10",
               "--protocol", "https", "--sort", "rate", "--save", "/etc/pacman.d/mirrorlist"]
        if country:
            cmd += ["--country", country]
        self.outputReceived.emit(tr("Running: {cmd}", cmd=' '.join(cmd)), "info")
        if self._exec(cmd, stream=True).returncode == 0:
            return True
        self.outputReceived.emit(tr("Mirror update failed — the existing mirror list was kept."), "warning")
        return _Status.WARNING

    def _effective_aur_helper(self) -> str | None:
        if not self._pkg_cache or os.geteuid() == 0:
            return None
        if self._pkg_cache.is_installed(S.aur_helper):
            return S.aur_helper
        fallback = "paru" if S.aur_helper == "yay" else "yay"
        return fallback if self._pkg_cache.is_installed(fallback) else None

    def _update_flatpak_apps(self) -> None:
        if _which("flatpak"):
            self.outputReceived.emit(tr("Updating Flatpak apps…"), "info")
            self._exec(["flatpak", "update", "--user", "-y", "--noninteractive"], stream=True)
            if not self.terminated:
                self._exec(["sudo", "flatpak", "update", "--system", "-y", "--noninteractive"], stream=True)
        if _which("snap") and LinuxDistroHelper.systemd_running() and not self.terminated:
            self.outputReceived.emit(tr("Updating Snap apps…"), "info")
            self._exec(["sudo", "snap", "refresh"], stream=True, timeout=1800)

    def _update_system(self) -> bool | str:
        if not self.distro:
            return False
        if not self.distro.pkg_mgmt_supported():
            self._exec(self.distro.get_update_system_cmd(), stream=True, timeout=None)
            self.outputReceived.emit(
                tr("Cannot update system: package management is not supported for {pm} — see message above.",
                   pm=self.distro.pkg_manager_name()), "error")
            return False
        if self.distro.has_aur:
            eff_helper = self._effective_aur_helper()
            if eff_helper:
                sys_ok = (self._exec([eff_helper, "-Syu", "--noconfirm"], stream=True, timeout=None).returncode == 0)
                self._invalidate_pkg_cache()
                self._update_flatpak_apps()
                self._emit_result(sys_ok, tr("System successfully updated"), tr("System update failed"))
                return sys_ok

        sys_ok = True
        refresh_failed = False
        for cmd_str, tolerant in self.distro.get_update_steps():
            if self.terminated:
                return False
            step_ok = (self._exec(cmd_str, stream=True, timeout=None).returncode == 0)
            if step_ok:
                self._index_checked = True
                continue
            if tolerant:
                refresh_failed = True
                self.outputReceived.emit(
                    tr("Refreshing the package lists reported errors (e.g. a broken third-party repository) — "
                       "continuing with the lists that could be loaded."), "warning")
                continue
            sys_ok = False
            break
        self._invalidate_pkg_cache()
        self._update_flatpak_apps()
        self._emit_result(sys_ok, tr("System successfully updated"), tr("System update failed"))
        if sys_ok and refresh_failed:
            return _Status.WARNING
        return sys_ok

    def _set_shell(self) -> bool | str:
        if not self.distro:
            return False
        if self.distro.family() == "nixos":
            self.outputReceived.emit(
                tr("NixOS manages user shells declaratively — please set 'users.users.{user}.shell' in your "
                   "configuration.nix.", user=_USER), "warning")
            return _Status.WARNING
        target = S.effective_shell
        pkg = self.distro.get_shell_package_name(target)
        binary = self.distro.get_shell_binary_name(target)

        def _locate_shell(_binary: str) -> str:
            for base in ("/usr/bin", "/bin", "/usr/local/bin", "/run/current-system/sw/bin"):
                candidate = f"{base}/{_binary}"
                if os.path.exists(candidate):
                    return candidate
            found = _which(_binary)
            if found and not found.startswith(str(_HOME) + os.sep):
                return found
            return f"/usr/bin/{_binary}"

        shell = _locate_shell(binary)

        try:
            current = pwd.getpwnam(_USER).pw_shell
            self.outputReceived.emit(tr("User: '{_USER}'  current shell: {current}", _USER=_USER, current=current), "info")
        except KeyError as exc:
            self.outputReceived.emit(tr("Cannot determine current shell: {exc}", exc=exc), "error")
            return False

        if os.path.realpath(current) == os.path.realpath(shell):
            self.outputReceived.emit(tr("Shell is already '{target}' ({shell})", target=target, shell=shell), "success")
            return True

        if not self.distro.package_is_installed(pkg):
            self.outputReceived.emit(tr("Installing shell package: {pkg}", pkg=pkg), "info")
            if not self._install_pkg(pkg, tr("Shell Package")):
                self.outputReceived.emit(
                    tr("The shell package '{pkg}' is not available on this system — shell not changed.", pkg=pkg),
                    "warning")
                return _Status.WARNING
            shell = _locate_shell(binary)

        if not Path(shell).exists():
            self.outputReceived.emit(tr("Shell binary '{shell}' not found.", shell=shell), "error")
            return False

        try:
            shells_path = Path("/etc/shells")
            if shells_path.exists() and shell not in [
                    s.strip() for s in shells_path.read_text(encoding="utf-8", errors="replace").splitlines()]:
                self.outputReceived.emit(tr("Adding '{shell}' to /etc/shells…", shell=shell), "info")
                self._exec(["sudo", "sh", "-c", f"echo {shlex.quote(shell)} >> /etc/shells"])
        except OSError as exc:
            self.outputReceived.emit(tr("Could not verify /etc/shells: {exc}", exc=exc), "warning")

        ok = _which("chsh") is not None and \
            self._exec(["sudo", "chsh", "-s", shell, _USER], stream=True).returncode == 0
        if not ok and _which("usermod"):
            ok = (self._exec(["sudo", "usermod", "-s", shell, _USER], stream=True).returncode == 0)
        if not ok and not _which("chsh") and not _which("usermod") and self.distro.family() == "alpine":
            self.outputReceived.emit(tr("Installing shell package: {pkg}", pkg="shadow"), "info")
            if self._install_pkg("shadow", tr("Shell Package")):
                ok = (self._exec(["sudo", "usermod", "-s", shell, _USER], stream=True).returncode == 0)
        self._emit_result(ok, tr("Shell for '{user}' set to '{shell}'", user=_USER, shell=shell), tr("Shell for '{user}' failed to change to '{shell}'", user=_USER, shell=shell))
        return ok

    def _install_ucode(self) -> bool | str:
        if not self.distro:
            return False
        pkg = self.distro.get_ucode_package()
        if not pkg:
            vendor = self.distro.detect_cpu_vendor() or "unknown"
            self.outputReceived.emit(tr("No microcode package available for {vendor} CPU on {pm} — skipping", vendor=vendor, pm=self.distro.pkg_manager_name()), "warning")
            return _Status.WARNING
        if self._pkg_cache and self._pkg_cache.is_installed(pkg):
            self.outputReceived.emit(tr("Microcode already installed ({pkg})", pkg=pkg), "success")
            return True
        if not self._install_pkg(pkg, tr("CPU Microcode")):
            self.outputReceived.emit(
                tr("The microcode package could not be installed (it may live in a repository that is not "
                   "enabled on this system) — continuing."), "warning")
            return _Status.WARNING
        if self.distro.family() == "arch":
            self._ensure_ucode_in_boot_entries(pkg)
        return True

    def _ensure_ucode_in_boot_entries(self, ucode_pkg: str) -> None:
        image = f"{ucode_pkg}.img"
        bootloader = LinuxDistroHelper.detect_bootloader()
        if bootloader == "grub":
            self._regenerate_grub_cfg()
            return
        if bootloader != "systemd-boot":
            self.outputReceived.emit(
                tr("Bootloader '{bl}': please make sure '{image}' is loaded as the first initrd.",
                   bl=bootloader, image=image), "warning")
            return
        esp = LinuxDistroHelper.detect_esp()
        if LinuxDistroHelper.detect_uki_mode(esp):
            return
        if self._exec(["sudo", "test", "-f", str(esp / image)], stream=False).returncode != 0:
            self.outputReceived.emit(
                tr("'{image}' was not found in {esp} — please add it to your boot entries manually.",
                   image=image, esp=esp), "warning")
            return
        entries_dir = esp / "loader" / "entries"
        have_line = re.compile(r"^[ \t]*initrd[ \t]+/" + re.escape(image) + r"[ \t]*$", re.MULTILINE)
        first_initrd = re.compile(r"^[ \t]*initrd[ \t]", re.MULTILINE)
        linux_line = re.compile(r"^[ \t]*linux[ \t].*$", re.MULTILINE)
        for fpath in self._list_entry_files(entries_dir):
            content = self._read_file_sudo(fpath)
            if not content or have_line.search(content):
                continue
            new_line = f"initrd /{image}"
            m = first_initrd.search(content)
            if m:
                new_content = content[:m.start()] + new_line + "\n" + content[m.start():]
            else:
                m = linux_line.search(content)
                if not m:
                    continue
                new_content = content[:m.end()] + "\n" + new_line + content[m.end():]
            if self._write_priv_file(fpath, new_content):
                self.outputReceived.emit(tr("Added '{image}' to {entry}", image=image, entry=fpath.name), "success")
            else:
                self.outputReceived.emit(tr("Failed to update {path}", path=fpath), "warning")

    def _install_kernels(self) -> bool | str:
        if not self.distro:
            return False
        if not self.distro.arch_kernel_names():
            self.outputReceived.emit(
                tr("Kernel variant management is only supported on Arch Linux "
                "(detected: {family})", family=self.distro.distro_pretty_name), "warning")
            return _Status.WARNING
        targets = S.effective_kernels
        bootloader = LinuxDistroHelper.detect_bootloader()
        esp = LinuxDistroHelper.detect_esp() if bootloader == "systemd-boot" else None
        uki_mode = LinuxDistroHelper.detect_uki_mode(esp) if esp is not None else False
        overall = True
        newly_installed = False
        for variant in targets:
            pkgs = ARCH_KERNEL_VARIANTS.get(variant)

            if not pkgs:
                self.outputReceived.emit(tr("Unknown kernel variant: {variant!r} — skipping", variant=variant), "warning")
                continue

            if self._pkg_cache and self._pkg_cache.is_installed(pkgs[0]):
                self.outputReceived.emit(tr("{variant} already installed — skipping", variant=variant), "success")
                continue

            kernel_pkg = pkgs[0]
            if not self._install_pkg(kernel_pkg, tr("Kernel Package")):
                overall = False
                continue

            newly_installed = True
            if esp is not None:
                if uki_mode:
                    self.outputReceived.emit(
                        tr("UKI mode detected — systemd-boot will auto-discover '{variant}'; "
                        "no .conf entry needed.", variant=variant), "info"
                    )
                else:
                    entries_dir = esp / "loader" / "entries"
                    self._exec(["sudo", "mkdir", "-p", str(entries_dir)], stream=False)
                    if not self._create_systemd_boot_entry(kernel_pkg, entries_dir, esp):
                        self.outputReceived.emit(
                            tr("Kernel '{variant}' installed, but failed to create systemd-boot entry — "
                            "please create it manually.", variant=variant), "warning"
                        )
                    else:
                        self.outputReceived.emit(tr("systemd-boot entry created for {variant}", variant=variant), "success")

        if newly_installed and bootloader == "grub":
            if not self._regenerate_grub_cfg():
                overall = False
        elif newly_installed and bootloader in _MANUAL_ENTRY_BOOTLOADERS:
            self.outputReceived.emit(
                tr("Bootloader '{bl}': boot entries for new kernels are not created automatically — "
                   "please add them manually.", bl=bootloader), "warning")

        self._emit_result(overall, tr("Kernel(s) successfully installed"), tr("One or more kernels failed to install"))
        return overall

    def _install_kernel_headers(self) -> bool | str:
        if not self.distro:
            return False
        if self.distro.arch_kernel_names():
            installed_variants = self.distro.detect_installed_kernel_variants()
            if not installed_variants:
                return self._install_pkg(self.distro.get_kernel_headers_pkg(), tr("Headers Package"))
            overall = True
            for variant in sorted(installed_variants):
                pkgs = ARCH_KERNEL_VARIANTS.get(variant)
                if not pkgs or len(pkgs) < 2:
                    continue
                header_pkg = pkgs[1]
                if self._pkg_cache and self._pkg_cache.is_installed(header_pkg):
                    self.outputReceived.emit(tr("{header_pkg} already installed — skipping", header_pkg=header_pkg), "success")
                    continue
                if not self._install_pkg(header_pkg, tr("Headers Package")):
                    overall = False
            return overall
        if not self.distro.kernel_headers_supported():
            self.outputReceived.emit(
                tr("Kernel headers are not managed through {pm} on this distribution — skipping",
                   pm=self.distro.pkg_manager_name()), "warning")
            return _Status.WARNING
        if self._install_pkg(self.distro.get_kernel_headers_pkg(), tr("Headers Package")):
            return True
        for fallback in self.distro.get_kernel_headers_fallbacks():
            if self.terminated:
                break
            self.outputReceived.emit(
                tr("Exact headers package not available — trying '{pkg}' instead…", pkg=fallback), "info")
            if self._install_pkg(fallback, tr("Headers Package")):
                return True
        self.outputReceived.emit(
            tr("Headers for the running kernel are not available — update the system, reboot into the new "
               "kernel and run this operation again."), "warning")
        return _Status.WARNING

    def _set_default_kernel(self) -> bool | str:
        target = (S.default_kernel or "").strip()
        if not target:
            self.outputReceived.emit(tr("No default kernel configured — skipping"), "warning")
            return _Status.WARNING

        if self.distro and not self.distro.arch_kernel_names():
            self.outputReceived.emit(
                tr("Default kernel selection is only supported "
                "on Arch Linux (detected: {family})", family=self.distro.distro_pretty_name), "warning")
            return _Status.WARNING

        pkgs = ARCH_KERNEL_VARIANTS.get(target)
        if not pkgs:
            self.outputReceived.emit(tr("Unknown kernel variant: {target!r}", target=target), "error")
            return False

        kernel_pkg = pkgs[0]
        self.outputReceived.emit(tr("Setting default kernel to: {kernel_pkg}", kernel_pkg=kernel_pkg), "info")

        LinuxDistroHelper.invalidate_boot_caches()
        bootloader = LinuxDistroHelper.detect_bootloader()
        current_default_variant = LinuxDistroHelper.detect_system_default_kernel(bootloader)
        if current_default_variant is None:
            self.outputReceived.emit(tr("Current boot default could not be determined — applying the "
                                        "selection anyway."), "info")
        elif current_default_variant == target:
            self.outputReceived.emit(tr("{kernel_pkg} is already default", kernel_pkg=kernel_pkg), "success")
            return True

        if bootloader == "grub":
            result = self._set_grub_default(kernel_pkg)
        elif bootloader == "systemd-boot":
            result = self._set_systemd_boot_default(kernel_pkg, LinuxDistroHelper.detect_esp())
        elif bootloader in _OTHER_BOOTLOADERS:
            result = self._set_default_other(bootloader, kernel_pkg)
        else:
            self.outputReceived.emit(tr("Bootloader '{bl}' is not supported for automatic default-kernel "
                                        "selection. Please set the default kernel manually.", bl=bootloader),
                                     "warning")
            return _Status.WARNING

        LinuxDistroHelper.invalidate_boot_caches()
        return result

    def _write_priv_file(self, path: Path, text: str, *, backup: bool = True) -> bool:
        if backup and LinuxDistroHelper.path_exists_priv(path):
            self._exec(["sudo", "cp", "-p", str(path), f"{path}.bak-backup-helper"])
        tmp_path = ""
        try:
            fd, tmp_path = tempfile.mkstemp(prefix="backup-helper-write-")
            with os.fdopen(fd, "wb") as fh:
                fh.write(text.encode("utf-8"))
            os.chmod(tmp_path, 0o644)
            r = self._exec(["sudo", "sh", "-c", _ATOMIC_WRITE_SCRIPT, "sh", tmp_path, str(path)],
                           stream=False, timeout=15)
            return r.returncode == 0
        except OSError as exc:
            logger.error("_write_priv_file %s: %s", path, exc)
            return False
        finally:
            if tmp_path:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def _patch_boot_config(self, name: str, candidates: "list[Path]", kernel_pkg: str, transform,
                           post=None) -> "bool | str":
        cfg = next((c for c in candidates if LinuxDistroHelper.path_exists_priv(c)), None)
        if cfg is None:
            self.outputReceived.emit(tr("{name} configuration file not found — please set the default kernel "
                                        "manually.", name=name), "warning")
            return _Status.WARNING
        text = LinuxDistroHelper.read_text_priv(cfg)
        if text is None:
            self.outputReceived.emit(tr("Cannot read {grub_env}", grub_env=cfg), "error")
            return False
        new_text = transform(text, kernel_pkg)
        if new_text is None:
            self.outputReceived.emit(tr("No top-level {name} entry for '{kernel_pkg}' found in {cfg} — please set "
                                        "the default kernel manually.", name=name, kernel_pkg=kernel_pkg, cfg=cfg),
                                     "warning")
            return _Status.WARNING
        if new_text != text:
            self.outputReceived.emit(tr("Updating {cfg}…", cfg=cfg), "info")
            if not self._write_priv_file(cfg, new_text):
                self.outputReceived.emit(tr("Failed to update {path}", path=cfg), "error")
                return False
        if post is not None and not post():
            return False
        self.outputReceived.emit(tr("{name} default set to '{pkg}'", name=name, pkg=kernel_pkg), "success")
        return True

    def _set_default_other(self, bootloader: str, kernel_pkg: str) -> "bool | str":
        roots = LinuxDistroHelper.esp_roots()
        if bootloader == "refind":
            cands = [r / "EFI" / "refind" / "refind.conf" for r in roots] + [Path("/boot/refind.conf")]
            return self._patch_boot_config("rEFInd", cands, kernel_pkg, _refind_set_default)

        if bootloader == "limine":
            names = ("limine.conf", "limine.cfg")
            cands = [r / sub / n for r in roots for sub in ("", "EFI/limine", "limine", "EFI/BOOT", "boot")
                     for n in names]
            cands += [Path("/boot/limine") / n for n in names]
            return self._patch_boot_config("Limine", cands, kernel_pkg, _limine_set_default)

        if bootloader == "syslinux":
            cands = [Path("/boot/syslinux/syslinux.cfg"), Path("/boot/syslinux/extlinux.conf"),
                     Path("/boot/extlinux/extlinux.conf"), Path("/boot/extlinux/syslinux.cfg")]
            return self._patch_boot_config("Syslinux", cands, kernel_pkg, _syslinux_set_default)

        if bootloader == "lilo":
            def _run_lilo() -> bool:
                lilo = _which("lilo") or ("/sbin/lilo" if os.path.exists("/sbin/lilo") else None)
                if not lilo:
                    self.outputReceived.emit(tr("'lilo' not found — please run it manually to apply the change."),
                                             "warning")
                    return False
                _ok = self._exec(["sudo", lilo], stream=True, timeout=120).returncode == 0
                if not _ok:
                    self.outputReceived.emit(tr("{tool} failed", tool="lilo"), "error")
                return _ok
            return self._patch_boot_config("LILO", [Path("/etc/lilo.conf")], kernel_pkg,
                                           _lilo_set_default, post=_run_lilo)

        if bootloader == "rpi":
            for base in (Path("/boot/firmware"), Path("/boot")):
                cfg = base / "config.txt"
                if not LinuxDistroHelper.path_exists_priv(cfg):
                    continue
                img = next((n for n in (f"vmlinuz-{kernel_pkg}", f"kernel-{kernel_pkg}.img",
                                        f"kernel8-{kernel_pkg}.img")
                            if LinuxDistroHelper.path_exists_priv(base / n)), None)
                if img is None:
                    self.outputReceived.emit(tr("Kernel image not found: {img}", img=f"vmlinuz-{kernel_pkg}"),
                                             "warning")
                    return _Status.WARNING
                return self._patch_boot_config("Raspberry Pi firmware", [cfg], kernel_pkg,
                                               lambda t, _p, _i=img: _rpi_set_kernel(t, _i))
            self.outputReceived.emit(tr("{name} configuration file not found — please set the default kernel "
                                        "manually.", name="Raspberry Pi firmware"), "warning")
            return _Status.WARNING

        r = self._exec(["sudo", "efibootmgr", "-v"], stream=False, timeout=15)
        if r.returncode != 0:
            self.outputReceived.emit(tr("'efibootmgr' failed — please set the default kernel manually."), "warning")
            return _Status.WARNING
        new_order, num = _efibootmgr_new_order(r.stdout, kernel_pkg)
        if new_order is None:
            self.outputReceived.emit(tr("No firmware boot entry for '{kernel_pkg}' found — please set the default "
                                        "kernel manually.", kernel_pkg=kernel_pkg), "warning")
            return _Status.WARNING
        ok = self._exec(["sudo", "efibootmgr", "-o", new_order], stream=True, timeout=15).returncode == 0
        self._emit_result(ok, tr("{name} default set to '{pkg}'", name=f"EFISTUB (Boot{num})", pkg=kernel_pkg),
                          tr("{tool} failed", tool="efibootmgr"))
        return ok

    @staticmethod
    def _grub_cfg_path() -> Path:
        return LinuxDistroHelper.detect_grub_cfg() or Path("/boot/grub/grub.cfg")

    def _regenerate_grub_cfg(self) -> bool:
        mkconfig = LinuxDistroHelper.grub_tool("grub-mkconfig")
        cfg = self._grub_cfg_path()
        if not mkconfig:
            self.outputReceived.emit(tr("Neither 'grub-mkconfig' nor 'grub2-mkconfig' was found — "
                                        "please regenerate {cfg} manually.", cfg=cfg), "warning")
            return False
        self.outputReceived.emit(tr("Regenerating {cfg}…", cfg=cfg), "info")
        if self._exec(["sudo", mkconfig, "-o", str(cfg)], stream=True, timeout=300).returncode == 0:
            return True
        self.outputReceived.emit(tr("{tool} failed — the GRUB menu may be outdated.", tool=mkconfig), "warning")
        return False

    def _set_grub_default(self, kernel_pkg: str) -> bool | str:
        grub_env = Path("/etc/default/grub")
        set_default = LinuxDistroHelper.grub_tool("grub-set-default")
        if not set_default:
            self.outputReceived.emit(tr("Neither 'grub-set-default' nor 'grub2-set-default' was found — "
                                        "please set the default entry manually."), "warning")
            return _Status.WARNING

        text = LinuxDistroHelper.read_text_priv(grub_env)
        if text is None:
            self.outputReceived.emit(tr("Cannot read {grub_env}", grub_env=grub_env), "error")
            return False

        if not re.search(r"""^GRUB_DEFAULT=["']?saved["']?\s*$""", text, re.MULTILINE):
            self.outputReceived.emit(tr("Patching /etc/default/grub: setting GRUB_DEFAULT=saved…"), "info")
            new_text = re.sub(r"^GRUB_DEFAULT=.*$", "GRUB_DEFAULT=saved", text, flags=re.MULTILINE)
            if not re.search(r"^GRUB_DEFAULT=", text, re.MULTILINE):
                new_text = "GRUB_DEFAULT=saved\n" + new_text
            if not self._write_priv_file(grub_env, new_text):
                self.outputReceived.emit(tr("Failed to patch /etc/default/grub"), "error")
                return False

        if not self._regenerate_grub_cfg():
            self.outputReceived.emit(tr("Aborting default-kernel set"), "error")
            return False

        entry_id = self._find_grub_entry(kernel_pkg)
        if entry_id is None:
            self.outputReceived.emit(tr("Could not locate a GRUB menu entry for '{kernel_pkg}' in grub.cfg.\n"
                                     "The kernel packages were installed — please set the boot default manually via GRUB.", kernel_pkg=kernel_pkg), "warning")
            return _Status.WARNING

        self.outputReceived.emit(tr("Found GRUB entry: {entry_id!r}", entry_id=entry_id), "info")
        ok = self._exec(["sudo", set_default, entry_id], stream=True).returncode == 0
        self._emit_result(ok, tr("GRUB default set to '{pkg}'", pkg=kernel_pkg),
                          tr("{tool} failed", tool=set_default))
        return ok

    def _find_grub_entry(self, kernel_pkg: str) -> str | None:
        text = LinuxDistroHelper.read_text_priv(self._grub_cfg_path())
        if not text:
            return None
        lines = text.splitlines()

        _title_re = re.compile(r"""menuentry\s+['"]([^'"]+)['"]""")
        _sub_re = re.compile(r"""submenu\s+['"]([^'"]+)['"]""")

        _exact_re = re.compile(r"\bLinux\s+" + re.escape(kernel_pkg) + r"(?![\w-])", re.IGNORECASE)

        top_idx = 0

        block_stack: list[str] = []
        sub_stack: list[str] = []

        for line in lines:
            stripped = line.strip()

            m_sub = _sub_re.match(stripped)
            if m_sub:
                if not block_stack:
                    top_idx += 1
                block_stack.append("submenu")
                sub_stack.append(m_sub.group(1))
                continue

            m_entry = _title_re.match(stripped)
            if m_entry:
                title = m_entry.group(1)
                current_sub = sub_stack[-1] if sub_stack else None
                if _exact_re.search(title):
                    if current_sub:
                        return f"{current_sub}>{title}"
                    return str(top_idx)
                if not block_stack:
                    top_idx += 1
                block_stack.append("menuentry")
                continue

            if stripped == "}" and block_stack and block_stack.pop() == "submenu" and sub_stack:
                sub_stack.pop()

        return None

    def _set_systemd_boot_default(self, kernel_pkg: str, esp: Path) -> bool | str:
        entries_dir = esp / "loader" / "entries"
        entry_paths = self._list_entry_files(entries_dir)
        _kern_exact = re.compile(r"vmlinuz-" + re.escape(kernel_pkg) + r"(?:[^\w-]|$)")
        canonical = entries_dir / f"{kernel_pkg}.conf"

        canonical_exists = self._exec(["sudo", "test", "-f", str(canonical)], stream=False).returncode == 0

        target_conf: str | None = None
        if canonical_exists or any(p.stem == kernel_pkg for p in entry_paths):
            target_conf = f"{kernel_pkg}.conf"
        else:
            for fpath in entry_paths:
                content = self._read_file_sudo(fpath)
                if content and _kern_exact.search(content):
                    target_conf = f"{fpath.stem}.conf"
                    break

        if target_conf is None:
            if LinuxDistroHelper.detect_uki_mode(esp):
                uki_entry = self._find_uki_entry(kernel_pkg, esp)
                if uki_entry:
                    return self._apply_systemd_boot_default(uki_entry, esp)
                self.outputReceived.emit(
                    tr("UKI mode detected but no matching .efi found for '{kernel_pkg}'. "
                    "Please run 'bootctl set-default' manually.", kernel_pkg=kernel_pkg), "warning")
                return _Status.WARNING
            created = self._create_systemd_boot_entry(kernel_pkg, entries_dir, esp)
            if not created:
                return _Status.WARNING
            return self._apply_systemd_boot_default(created, esp)

        return self._apply_systemd_boot_default(target_conf, esp)

    def _list_dir(self, directory: Path, suffix: str) -> list[str]:
        names = LinuxDistroHelper.list_dir_priv(directory, suffix)
        if names:
            return names
        r = self._exec(["sudo", "ls", "-1", str(directory)], stream=False)
        if r.returncode != 0:
            return []
        return sorted(n.strip() for n in r.stdout.splitlines() if n.strip().lower().endswith(suffix.lower()))

    def _find_uki_entry(self, kernel_pkg: str, esp: Path) -> str | None:
        kernel_pkg = kernel_pkg.lower()
        for name in self._list_dir(esp / "EFI" / "Linux", ".efi"):
            stem = re.sub(r"\+\d+(?:-\d+)?$", "", name.lower().removesuffix(".efi"))
            if stem == kernel_pkg or stem.endswith((f"-{kernel_pkg}", f"_{kernel_pkg}")):
                return name
        return None

    def _list_entry_files(self, entries_dir: Path) -> list[Path]:
        return [entries_dir / n for n in self._list_dir(entries_dir, ".conf")]

    @staticmethod
    def _retarget_boot_entry(template_content: str, running_kern_pkg: str, kernel_pkg: str) -> str:
        _title_kernel_re = re.compile(r"(?<![\w-])" + re.escape(running_kern_pkg) + r"(?![\w.-])")

        out_lines = []
        for line in template_content.splitlines():
            stripped = line.strip()
            lower = stripped.lower()

            if lower.startswith(("linux ", "linux\t")):
                new_line = re.sub(
                    r"(vmlinuz-)" + re.escape(running_kern_pkg) + r"(?![\w-])",
                    r"\g<1>" + kernel_pkg, line)
                out_lines.append(new_line)
                continue

            if lower.startswith(("initrd ", "initrd\t")):
                new_line = re.sub(
                    r"(initramfs-)" + re.escape(running_kern_pkg) + r"((?:-fallback)?\.img\b)",
                    r"\g<1>" + kernel_pkg + r"\g<2>", line)
                out_lines.append(new_line)
                continue

            if lower.startswith("title "):
                new_line = _title_kernel_re.sub(kernel_pkg, line)
                out_lines.append(new_line)
                continue

            out_lines.append(line)

        return "\n".join(out_lines) + ("\n" if template_content.endswith("\n") else "")

    def _locate_boot_image(self, filename: str, esp: Path) -> Path | None:
        for base in (Path("/boot"), esp, esp / "EFI" / "Linux"):
            candidate = base / filename
            if self._exec(["sudo", "test", "-f", str(candidate)], stream=False).returncode == 0:
                return candidate
        return None

    def _create_systemd_boot_entry(self, kernel_pkg: str, entries_dir: Path, esp: Path) -> str | None:
        for filename in (f"vmlinuz-{kernel_pkg}", f"initramfs-{kernel_pkg}.img"):
            if self._locate_boot_image(filename, esp) is None:
                self.outputReceived.emit(tr("Kernel image not found: {img}", img=filename), "warning")
                return None

        running_variant = LinuxDistroHelper.detect_running_kernel_variant()
        running_kern_pkg = ARCH_KERNEL_VARIANTS.get(running_variant, ("linux", "linux-headers"))[0]
        _running_exact_re = re.compile(r"vmlinuz-" + re.escape(running_kern_pkg) + r"(?:[^\w-]|$)")

        template_content: str | None = None
        entry_files = self._list_entry_files(entries_dir)

        for fpath in entry_files:
            content = self._read_file_sudo(fpath)
            if content and _running_exact_re.search(content):
                template_content = content
                break

        if not template_content and entry_files:
            template_content = self._read_file_sudo(entry_files[0])

        if not template_content:
            self.outputReceived.emit(tr("No template found in {entries_dir}", entries_dir=entries_dir), "error")
            return None

        new_content = self._retarget_boot_entry(template_content, running_kern_pkg, kernel_pkg)
        dest_path = entries_dir / f"{kernel_pkg}.conf"

        try:
            if self._write_priv_file(dest_path, new_content, backup=False):
                self._update_sort_keys(f"{kernel_pkg}.conf", entries_dir, esp)
                self._exec(["sync"], stream=False)
                self.outputReceived.emit(tr("Created boot entry: {dest_path}", dest_path=dest_path), "success")
                return f"{kernel_pkg}.conf"
            self.outputReceived.emit(tr("Failed to write boot entry"), "error")
            return None
        except Exception as exc:
            self.outputReceived.emit(tr("Error creating boot entry: {exc}", exc=exc), "error")
            return None

    def _apply_systemd_boot_default(self, entry_conf: str, esp: Path) -> bool | str:
        ok = self._exec(["sudo", "bootctl", "set-default", entry_conf], stream=False, timeout=15).returncode == 0
        if not ok:
            loader_conf = esp / "loader" / "loader.conf"
            self.outputReceived.emit(tr("Writing default to loader.conf: {entry_conf}", entry_conf=entry_conf), "info")
            conf_text = self._read_file_sudo(loader_conf) or ""
            if re.search(r"^default\s+", conf_text, re.MULTILINE):
                new_conf = _sub_literal(r"^default\s+\S+", f"default {entry_conf}", conf_text)
            else:
                new_conf = f"default {entry_conf}\n" + conf_text
            if not self._write_priv_file(loader_conf, new_conf):
                self._emit_result(False, "", tr("Failed to update {path}", path=loader_conf))
                return False

        self._emit_result(True, tr("systemd-boot default set to '{path}'", path=entry_conf), "")
        self._update_sort_keys(entry_conf, esp / "loader" / "entries", esp)
        return True

    def _update_sort_keys(self, new_kernel_conf: str, entries_dir: Path, esp: Path) -> None:
        kernel_entries = self._list_entry_files(entries_dir)
        if not kernel_entries:
            return

        loader_conf_text = self._read_file_sudo(esp / "loader" / "loader.conf") or ""
        loader_default_match = re.search(r"^default\s+(\S+)", loader_conf_text, re.MULTILINE)
        if loader_default_match:
            default_filename = Path(loader_default_match.group(1)).name
        else:
            default_filename = Path(new_kernel_conf).name

        default_path = entries_dir / default_filename
        default_content = self._read_file_sudo(default_path)

        options_line = ""
        if default_content:
            for line in default_content.splitlines():
                if line.strip().startswith("options "):
                    options_line = line.strip()
                    break

        def _entry_sort_key(p):
            stem = p.stem.lower()
            base, _, suffix = stem.partition("-")
            return 0 if p.name == default_filename else 1, base, suffix

        kernel_entries.sort(key=_entry_sort_key)

        distro_pretty = self.distro.distro_pretty_name if self.distro else "Linux"
        new_kernel_filename = Path(new_kernel_conf).name

        for idx, fpath in enumerate(kernel_entries, start=1):
            sort_val = f"{idx:02d}"
            content = self._read_file_sudo(fpath)
            if not content:
                continue

            variant = fpath.stem
            target_title = f"{distro_pretty} ({variant})"
            new_content = content

            if re.search(r"^sort-key\s+", new_content, re.MULTILINE):
                new_content = _sub_literal(r"^sort-key\s+\S+", f"sort-key {sort_val}", new_content)
            else:
                new_content = new_content.rstrip() + f"\nsort-key {sort_val}\n"

            if fpath.name == new_kernel_filename:
                current_title = ""
                for line in content.splitlines():
                    if line.strip().startswith("title "):
                        current_title = line.strip()[6:].strip()
                        break

                if f"({variant})" not in current_title:
                    if re.search(r"^title\s+", new_content, re.MULTILINE):
                        new_content = _sub_literal(r"^title\s+.*$", f"title {target_title}", new_content)
                    else:
                        new_content = f"title {target_title}\n" + new_content

                if options_line and fpath.name != default_filename:
                    if re.search(r"^options\s+", new_content, re.MULTILINE):
                        new_content = _sub_literal(r"^options\s+.*$", options_line, new_content)
                    else:
                        new_content = new_content.rstrip() + f"\n{options_line}\n"

            if new_content != content:
                self._write_priv_file(fpath, new_content, backup=False)

    def _read_file_sudo(self, path: Path) -> str | None:
        r = self._exec(["sudo", "cat", str(path)], stream=False)
        return r.stdout if r.returncode == 0 else None

    def _install_aur_helper(self) -> bool | str:
        helper = S.aur_helper
        if not self.distro or not self.distro.has_aur:
            self.outputReceived.emit(tr("{helper} is not supported on this distribution", helper=helper), "warning")
            return True
        if self._pkg_cache and self._pkg_cache.is_installed(helper):
            self.outputReceived.emit(tr("{helper} already installed", helper=helper), "success")
            return True
        if os.geteuid() == 0:
            self.outputReceived.emit(
                tr("AUR packages cannot be built as root — start the application as a normal user."), "warning")
            return _Status.WARNING
        if self._repo_has_package(helper):
            self.outputReceived.emit(
                tr("'{helper}' is available in the configured repositories — installing it from there.",
                   helper=helper), "info")
            if self._install_pkg(helper, tr("AUR Helper")):
                return True
            if self.terminated:
                return False

        lang_dep = "rust" if helper == "paru" else "go"
        repo_url = f"https://aur.archlinux.org/{helper}.git"

        probed_deps = ["git", lang_dep]
        missing_deps = [p for p in probed_deps if not self.distro.package_is_installed(p, allow_bulk=False)]
        freshly_added = set(missing_deps)

        install_deps = ["base-devel", *missing_deps]
        if self._exec(self.distro.get_batch_install_cmd(install_deps), stream=True).returncode != 0:
            return False
        self._invalidate_pkg_cache()

        build_root = _HOME / ".cache" / "backup-helper-aur"
        target_dir = build_root / helper
        try:
            build_root.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self.outputReceived.emit(tr("Cannot create build directory {dir}: {exc}", dir=build_root, exc=exc), "error")
            return False
        shutil.rmtree(target_dir, ignore_errors=True)
        _go_dirs = (_HOME / ".config" / "go", _HOME / "go")
        _rust_dirs = (_HOME / ".cargo" / "registry", _HOME / ".cargo" / "git")
        _preexisting = {str(d) for d in (*_go_dirs, *_rust_dirs) if d.exists()}
        for msg, cmd, step_cwd in [(tr("Cloning {helper}…", helper=helper), ["git", "clone", repo_url], str(build_root)),
                                   (tr("Building {helper}…", helper=helper), ["makepkg", "-c", "--noconfirm"], str(target_dir))]:
            self.outputReceived.emit(msg, "subprocess")
            if self._exec(cmd, stream=True, cwd=step_cwd).returncode != 0:
                shutil.rmtree(target_dir, ignore_errors=True)
                return False

        to_remove = []
        if helper == "yay" and "go" in freshly_added and self.distro.package_is_installed("go"):
            to_remove.append("go")
            self._exec(["go", "clean", "-modcache"], timeout=30)
            for d in _go_dirs:
                if str(d) not in _preexisting:
                    shutil.rmtree(d, ignore_errors=True)
        elif helper == "paru" and "rust" in freshly_added and self.distro.package_is_installed("rust"):
            to_remove.append("rust")
            for d in _rust_dirs:
                if str(d) not in _preexisting:
                    shutil.rmtree(d, ignore_errors=True)

        if self.distro.package_is_installed(f"{helper}-debug"):
            to_remove.append(f"{helper}-debug")
        if to_remove and self._exec(["sudo", "pacman", "-R", "--noconfirm", *to_remove], stream=True).returncode != 0:
            logger.warning("_install_aur_helper: cleanup of %s failed", to_remove)

        def _pkg_key(f):
            try:
                mtime = -f.stat().st_mtime
            except OSError:
                mtime = 0
            return 0 if "-debug-" not in f.name else 1, mtime

        _SUFFIXES = (".pkg.tar.zst", ".pkg.tar.xz", ".pkg.tar.gz", ".pkg.tar.lz4", ".pkg.tar")
        try:
            pkgs = sorted((f for f in target_dir.iterdir() if f.name.endswith(_SUFFIXES)), key=_pkg_key)
        except OSError as exc:
            self.outputReceived.emit(tr("Cannot read build directory {dir}: {exc}", dir=target_dir, exc=exc), "error")
            return False

        if not pkgs:
            self.outputReceived.emit(tr("No {helper} package file found after build", helper=helper), "error")
            return False

        ok = (self._exec(["sudo", "pacman", "-U", "--noconfirm", str(pkgs[0])], stream=True).returncode == 0)
        shutil.rmtree(target_dir, ignore_errors=True)
        self._invalidate_pkg_cache()
        if ok and self._pkg_cache:
            self._pkg_cache.mark_installed(helper)
        self._emit_result(ok, tr("{helper} successfully installed", helper=helper), tr("{helper} installation failed", helper=helper))
        return ok

    def _install_specific(self) -> str | bool:
        if not self.distro:
            return False
        if not (session := self.distro.detect_session()):
            self.outputReceived.emit(tr("Cannot determine desktop session — skipping specific packages"), "warning")
            return _Status.SUCCESS
        self.outputReceived.emit(tr("Detected session: {session}", session=session), "success")
        if not self.distro.pkg_mgmt_supported():
            self.outputReceived.emit(
                tr("Cannot install Specific Packages: package management is not supported for {pm}.",
                   pm=self.distro.pkg_manager_name()), "error")
            return False

        session_pkgs = [p for p in (S.specific_packages or [])
                        if isinstance(p, dict) and p.get("session") == session]
        pkgs = [n for n in active_pkg_names(session_pkgs, is_specific=True) if self.distro.valid(n)]
        to_install = self.distro.filter_not_installed(pkgs) if pkgs else []
        if not to_install:
            self.outputReceived.emit(tr("All Specific Packages for {session} already installed", session=session), "success")
            return _Status.SUCCESS

        self._ensure_index_fresh()
        self.outputReceived.emit(tr("Installing: {names}", names=", ".join(to_install)), "info")
        _distro = self.distro
        failed = self._install_with_retry(to_install, lambda batch: self._exec(_distro.get_batch_install_cmd(batch), stream=True),
                                          lambda pkg: self._exec(_distro.get_pkg_install_cmd(pkg), stream=True))

        self._emit_result(not failed, tr("All Specific Packages successfully installed"), tr("Failed to install: {names}", names=", ".join(failed)))
        return _Status.SUCCESS if not failed else _Status.WARNING

    def _install_flatpak(self) -> bool:
        if not self.distro:
            return False
        results = [self._install_pkg(p, tr("Flatpak")) for p in self.distro.get_flatpak_packages()]
        if not all(results):
            return False
        if self.distro.family() == "debian" and results:
            store_plugins: dict[str, str] = {"GNOME": "gnome-software-plugin-flatpak",
                                             "KDE": "plasma-discover-backend-flatpak"}
            store_plugin = store_plugins.get(str(self.distro.detect_session() or ""))
            if store_plugin and not self._install_pkg(store_plugin, tr("Flatpak")):
                self.outputReceived.emit(
                    tr("Optional package '{p}' could not be installed — continuing", p=store_plugin), "warning")
        self.outputReceived.emit(tr("Adding Flathub remote…"), "info")
        try:
            cmd = self.distro.flatpak_add_flathub()
            self.outputReceived.emit(tr("Running: {cmd}", cmd=cmd), "info")
            ok = (self._exec(cmd, stream=True).returncode == 0)
            self._emit_result(ok, tr("Flathub remote successfully added"), tr("Failed to add Flathub remote"))
            return ok
        except Exception as exc:
            self.outputReceived.emit(tr("Flathub setup error: {exc}", exc=exc), "error")
            return False

    @staticmethod
    def _service_available(service: str) -> bool:
        base = service.split(".", 1)[0]
        if _which(base):
            return True
        unit = service if service.endswith((".service", ".timer")) else f"{service}.service"
        if LinuxDistroHelper.systemd_unit_exists(unit):
            return True
        if os.path.isfile(f"/etc/init.d/{base}") or os.path.isdir(f"/etc/sv/{base}") \
                or os.path.isdir(f"/etc/runit/sv/{base}") or os.path.isfile(f"/etc/dinit.d/{base}"):
            return True
        return os.path.isfile(f"/etc/rc.d/rc.{base}")

    @staticmethod
    def _service_definition_exists(service: str, init: str) -> bool:
        if init == "openrc":
            return os.path.isfile(f"/etc/init.d/{service}")
        if init == "runit":
            return os.path.isdir(f"/etc/sv/{service}") or os.path.isdir(f"/etc/runit/sv/{service}")
        if init == "dinit":
            return any(os.path.isfile(f"{d}/{service}") for d in ("/etc/dinit.d", "/usr/lib/dinit.d",
                                                                  "/usr/local/lib/dinit.d"))
        return True

    def _repo_has_package(self, name: str) -> bool:
        fam = self.distro.family() if self.distro else ""
        if fam == "alpine":
            r = self._exec(["apk", "search", "-e", name], stream=False, timeout=60)
            return r.returncode == 0 and bool(r.stdout.strip())
        if fam == "arch":
            return self._exec(["pacman", "-Si", name], stream=False, timeout=60).returncode == 0
        return False

    _INIT_SCRIPT_EXTRA: ClassVar[dict[str, tuple[str, ...]]] = {
        "openssh": ("openssh-server-common-openrc",),
    }

    def _ensure_init_scripts(self, service: str, packages: list) -> None:
        d = self.distro
        if not d:
            return
        init = LinuxDistroHelper.init_system()
        if init not in ("openrc", "runit", "dinit") or self._service_definition_exists(service, init):
            return
        if d.family() == "alpine" and init == "openrc":
            suffix = "openrc"
        elif (d.distro_id_raw or "").lower() == "artix":
            suffix = init
        else:
            return
        candidates: list[str] = []
        for pkg in packages:
            base = pkg.rsplit("/", 1)[-1]
            candidates.append(f"{base}-{suffix}")
            candidates.extend(self._INIT_SCRIPT_EXTRA.get(base, ()) if suffix == "openrc" else ())
        for cand in dict.fromkeys(candidates):
            if self.terminated or self._service_definition_exists(service, init):
                break
            if self._repo_has_package(cand):
                self.outputReceived.emit(
                    tr("Installing init scripts for '{service}': {pkg}", service=service, pkg=cand), "info")
                self._install_pkg(cand, tr("Service Package"))

    def _setup_service(self, service: str, packages: list, *, optional: tuple[str, ...] = ()) -> bool | str:
        if self.distro and self.distro.family() == "nixos":
            self.outputReceived.emit(
                tr("NixOS manages services declaratively — please enable '{service}' in your configuration.nix.",
                   service=service), "warning")
            return _Status.WARNING
        if packages:
            for p in packages:
                ok = self._install_pkg(p, tr("Service Package"))
                if not ok and p not in optional:
                    return False
                if not ok:
                    self.outputReceived.emit(tr("Optional package '{p}' could not be installed — continuing", p=p), "warning")
            self._ensure_init_scripts(service, packages)
        elif service == "fstrim.timer":
            if LinuxDistroHelper.systemd_running() and not LinuxDistroHelper.systemd_unit_exists(service):
                self.outputReceived.emit(
                    tr("{service} is not available on this system — skipping", service=service), "warning")
                return _Status.WARNING
        elif not self._service_available(service):
            self.outputReceived.emit(
                tr("No package known for '{service}' on {pm} — skipping",
                   service=service,
                   pm=self.distro.pkg_manager_name() if self.distro else "unknown"), "warning")
            return _Status.WARNING
        result = self._enable_service(service)
        if service == "snapd" and result is not False:
            self._ensure_snap_symlink()
        return result

    def _ensure_snap_symlink(self) -> None:
        if os.path.lexists("/snap") or not os.path.isdir("/var/lib/snapd"):
            return
        self.outputReceived.emit(tr("Creating /snap symlink for classic snaps…"), "info")
        self._exec(["sudo", "ln", "-s", "/var/lib/snapd/snap", "/snap"], stream=False)

    @staticmethod
    def _ssh_access_needed() -> bool:
        if os.environ.get("SSH_CONNECTION") or os.environ.get("SSH_CLIENT"):
            return True
        if "enable_ssh_service" in S.system_manager_ops:
            return True
        return _process_running("sshd")

    def _apply_firewall_rules(self, service: str) -> bool:
        rules = S.firewall_config.get("rules", [])
        ensure_ssh = self._ssh_access_needed()
        if service == "ufw":
            cmds = build_ufw_commands(rules, ensure_ssh_allowed=ensure_ssh)
        elif service == "firewalld":
            cmds = build_firewalld_commands(rules, ensure_ssh_allowed=ensure_ssh)
        else:
            return True
        for c in cmds:
            if self._exec(c, stream=True).returncode != 0:
                self.outputReceived.emit(tr("Firewall command failed: {cmd}", cmd=" ".join(c[1:])), "error")
                return False
        return True

    def _runit_start(self, service: str) -> bool:
        for _attempt in range(6):
            if self.terminated:
                return False
            if self._exec(["sudo", "sv", "up", service], stream=False, timeout=15).returncode == 0:
                return True
            time.sleep(1.5)
        return self._exec(["sudo", "sv", "up", service], stream=True).returncode == 0

    def _enable_service(self, service: str) -> bool | str:
        systemd_active = LinuxDistroHelper.systemd_running()
        if service.endswith(".timer") and not systemd_active:
            self.outputReceived.emit(
                tr("{service} is a systemd timer with no equivalent on this init system — skipping", service=service), "warning")
            return True
        if systemd_active:
            svc = service if service.endswith((".service", ".timer", ".socket")) else f"{service}.service"
            self.outputReceived.emit(tr("Checking {svc} (systemd)", svc=svc), "info")

            is_enabled = self._exec(["systemctl", "is-enabled", "--quiet", svc]).returncode == 0
            is_active = self._exec(["systemctl", "is-active", "--quiet", svc]).returncode == 0

            if is_enabled and is_active:
                self.outputReceived.emit(tr("{svc} already enabled and active — nothing to do", svc=svc), "success")
                return self._apply_firewall_rules(service)
            if is_enabled and not is_active:
                self.outputReceived.emit(tr("{svc} already enabled, starting it now", svc=svc), "info")
                ok = (self._exec(["sudo", "systemctl", "start", svc], stream=True).returncode == 0)
            else:
                self.outputReceived.emit(tr("Enabling {svc} (systemd)", svc=svc), "info")
                ok = (self._exec(["sudo", "systemctl", "enable", "--now", svc], stream=True).returncode == 0)

        elif _which("rc-update") and _which("rc-service"):
            if not os.path.isfile(f"/etc/init.d/{service}"):
                self.outputReceived.emit(
                    tr("No OpenRC init script found for '{service}' (/etc/init.d/{service}) — skipping",
                       service=service), "warning")
                return _Status.WARNING
            self.outputReceived.emit(tr("Checking {service} (OpenRC)", service=service), "info")
            _rc_show = self._exec(["rc-update", "show", "default"], stream=False).stdout
            already_enabled = service in _rc_show.split()
            already_active = self._exec(["rc-service", service, "status"]).returncode == 0
            if already_enabled and already_active:
                self.outputReceived.emit(tr("{service} already enabled and active", service=service), "success")
                return self._apply_firewall_rules(service)
            if not already_enabled:
                self.outputReceived.emit(tr("Enabling {service} (OpenRC)", service=service), "info")
                self._exec(["sudo", "rc-update", "add", service, "default"], stream=True)
            ok = already_active or (self._exec(["sudo", "rc-service", service, "start"],
                                                stream=True).returncode == 0)

        elif _which("dinitctl"):
            if not self._service_definition_exists(service, "dinit"):
                self.outputReceived.emit(
                    tr("No dinit service definition found for '{service}' — skipping", service=service), "warning")
                return _Status.WARNING
            self.outputReceived.emit(tr("Enabling {service} (dinit)", service=service), "info")
            ok = (self._exec(["sudo", "dinitctl", "enable", service], stream=True).returncode == 0)
            if ok:
                ok = (self._exec(["sudo", "dinitctl", "start", service], stream=True).returncode == 0)

        elif _which("sv") and (_run_dir := next((d for d in ("/var/service", "/etc/runit/runsvdir/default",
                                                                    "/etc/service", "/run/runit/service")
                                                       if os.path.isdir(d)), None)):
            self.outputReceived.emit(tr("Enabling {service} (runit)", service=service), "info")
            if os.path.exists(f"{_run_dir}/{service}"):
                self.outputReceived.emit(tr("{service} already enabled", service=service), "success")
                return self._apply_firewall_rules(service)
            _sv_def = next((d for d in (f"/etc/sv/{service}", f"/etc/runit/sv/{service}") if os.path.isdir(d)), None)
            if _sv_def:
                ok = (self._exec(["sudo", "ln", "-s", _sv_def, f"{_run_dir}/"],
                                 stream=True).returncode == 0)
                if ok:
                    ok = self._runit_start(service)
            else:
                self.outputReceived.emit(
                    tr("No runit service definition found for {service} (looked in /etc/sv and /etc/runit/sv)",
                       service=service), "warning")
                return _Status.WARNING

        elif os.path.isfile(f"/etc/init.d/{service}") and not os.path.isfile(f"/etc/rc.d/rc.{service}"):
            self.outputReceived.emit(tr("Enabling {service} (SysV init)", service=service), "info")
            init_script = f"/etc/init.d/{service}"
            ok = True
            if _which("update-rc.d"):
                ok = (self._exec(["sudo", "update-rc.d", service, "defaults"], stream=True).returncode == 0)
                if ok:
                    self._exec(["sudo", "update-rc.d", service, "enable"], stream=True)
            elif _which("chkconfig"):
                ok = (self._exec(["sudo", "chkconfig", service, "on"], stream=True).returncode == 0)
            if ok and self._exec(["sudo", init_script, "status"], stream=False).returncode != 0:
                ok = (self._exec(["sudo", init_script, "start"], stream=True).returncode == 0)

        elif os.path.isfile(f"/etc/rc.d/rc.{service}"):
            self.outputReceived.emit(tr("Enabling {service} (BSD-style rc.d)", service=service), "info")
            rc_script = f"/etc/rc.d/rc.{service}"
            if not os.access(rc_script, os.X_OK):
                ok = (self._exec(["sudo", "chmod", "+x", rc_script], stream=True).returncode == 0)
                if not ok:
                    self.outputReceived.emit(tr("Failed to make {rc_script} executable", rc_script=rc_script), "error")
            else:
                ok = True
            if ok:
                start_ok = (self._exec(["sudo", rc_script, "start"], stream=True).returncode == 0)
                if not start_ok:
                    self.outputReceived.emit(tr("{rc_script} start returned non-zero — checking if already running", rc_script=rc_script), "warning")
                    status_ok = (self._exec(["sudo", rc_script, "status"], stream=False).returncode == 0)
                    if not status_ok:
                        self.outputReceived.emit(tr("{rc_script} does not appear to be running", rc_script=rc_script), "error")
                        ok = False

        else:
            self.outputReceived.emit(tr("Unsupported init system. Please enable '{service}' manually.", service=service), "warning")
            fw_ok = self._apply_firewall_rules(service)
            if not fw_ok:
                return False
            return _Status.WARNING if service not in ("ufw", "firewalld") else True

        if ok:
            self.outputReceived.emit(tr("{service} successfully enabled", service=service), "success")
            return self._apply_firewall_rules(service)

        self.outputReceived.emit(tr("Failed to enable {service}", service=service), "error")
        return ok

    def _remove_orphans(self) -> bool:
        if not self.distro:
            return False
        ok = True
        direct_cmd = self.distro.get_direct_orphan_removal_cmd()
        cmd = self.distro.get_find_orphans_cmd()
        if direct_cmd:
            self.outputReceived.emit(tr("Removing orphaned packages…"), "info")
            ok = (self._exec(direct_cmd, stream=True).returncode == 0)
            self._invalidate_pkg_cache()
            self._emit_result(ok, tr("Orphaned system packages successfully removed"),
                              tr("Could not remove orphaned system packages"))
        elif cmd:
            raw = self._exec(cmd, stream=False, timeout=60).stdout.strip()
            pkgs = self.distro.parse_orphan_output(raw) if raw else []
            if not pkgs:
                self.outputReceived.emit(tr("No orphaned system packages found"), "success")
            else:
                self.outputReceived.emit(tr("Found orphaned packages: {names}", names=", ".join(pkgs)), "info")
                rem_cmd = self.distro.get_batch_remove_cmd(pkgs)
                if rem_cmd:
                    ok = (self._exec(rem_cmd, stream=True).returncode == 0)
                    self._invalidate_pkg_cache()
                    self._emit_result(ok, tr("Orphaned system packages successfully removed"),
                                      tr("Could not remove orphaned system packages"))
        else:
            self.outputReceived.emit(tr("System orphan removal not supported on this distribution"), "info")

        if _which("flatpak"):
            self.outputReceived.emit(tr("Removing unused Flatpak runtimes…"), "info")
            fp_ok = (self._exec(["flatpak", "uninstall", "--user", "--unused", "-y", "--noninteractive"],
                                stream=True).returncode == 0)
            if not self.terminated:
                fp_ok = (self._exec(["sudo", "flatpak", "uninstall", "--system", "--unused", "-y", "--noninteractive"],
                                    stream=True).returncode == 0) and fp_ok
            if not fp_ok:
                self.outputReceived.emit(tr("Failed to remove unused Flatpak runtimes"), "warning")

        return ok

    def _clean_cache(self) -> bool | str:
        if not self.distro:
            return False
        pm = self.distro.pkg_manager_name()
        if not self.distro.pkg_mgmt_supported():
            self._exec(self.distro.get_clean_cache_cmd(), stream=True)
            self.outputReceived.emit(
                tr("Cache cleaning is not applicable for {pm} — see message above.", pm=pm), "info")
            return True
        self.outputReceived.emit(tr("Cleaning {pm} cache", pm=pm), "info")
        ok = (self._exec(self.distro.get_clean_cache_cmd(), stream=True).returncode == 0)
        self._emit_result(ok, tr("{pm} cache successfully cleaned", pm=pm), tr("{pm} cache cleaning failed", pm=pm))
        if not ok:
            return _Status.WARNING

        if self.distro.has_aur:
            for _helper in ("paru", "yay"):
                if _which(_helper) or self.distro.package_is_installed(_helper):
                    self.outputReceived.emit(tr("Cleaning {_helper} cache", _helper=_helper), "info")
                    helper_ok = (self._exec([_helper, "-Sc", "--noconfirm"], stream=True).returncode == 0)
                    self._emit_result(helper_ok, tr("{helper} cache successfully cleaned", helper=_helper),
                                      tr("{helper} cache cleaning failed", helper=_helper))
                    if not helper_ok:
                        logger.warning("_clean_cache: %s cache cleaning failed (non-critical)", _helper)
        return ok

    def _clean_journal_logs(self) -> bool | str:
        if not _which("journalctl"):
            self.outputReceived.emit(tr("journalctl not found on this system — skipping"), "info")
            return True
        if not LinuxDistroHelper.systemd_running():
            self.outputReceived.emit(
                tr("{service} is not available on this system — skipping", service="systemd-journald"), "info")
            return True

        self.outputReceived.emit(tr("Cleaning systemd journal logs to max 100M…"), "info")
        ok = (self._exec(["sudo", "journalctl", "--vacuum-size=100M"], stream=True).returncode == 0)
        self._emit_result(ok, tr("Systemd journal logs successfully cleaned"), tr("Failed to clean systemd journal logs"))
        return True if ok else _Status.WARNING
