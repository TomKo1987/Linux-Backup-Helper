import re
import shlex
import threading

from typing import Any, cast
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QAbstractItemView, QDialog, QHBoxLayout, QInputDialog,
    QLabel, QListWidget, QListWidgetItem, QMessageBox,
    QPushButton, QVBoxLayout, QWidget,
)

from state import S, logger, save_profile
from themes import current_theme, font_sz
from translations import tr
from ui_utils import ask_yes_no, _StandardKeysMixin, hdr_label, sep, size_to_screen

__all__ = ["HooksDialog", "run_hooks"]

_MAX_HOOKS = 20
_HOOK_TIMEOUT = 3600


_SHELL_OPS_RE = re.compile(r"^[();<>|&]+$")
_SINGLE_QUOTED_RE = re.compile(r"'[^']*'")
_QUOTED_RE = re.compile(r"'[^']*'|\"[^\"]*\"")
_ELEVATORS = ("sudo", "doas")
_POST_HINT = "Post-hooks also run after a failed pre-hook, so cleanup (e.g. unmount) always happens."
_SHELL_HINT = ("Commands run directly. If they contain shell syntax (&amp;&amp;, |, ;, &gt;, $VAR, *) they run "
               "via <tt>sh -c</tt>. For sudo with shell syntax use <tt>sudo sh -c '…'</tt>.")


def _needs_shell(cmd: str) -> bool:
    """True, wenn der Hook echte Shell-Syntax enthaelt (&&, |, ;, >, $VAR, `..`, ~, Globs).

    Kommandos mit fuehrendem sudo/doas loesen die Shell nur durch Operatoren aus; so bleibt der
    sudo-Passwortmechanismus von run_user_command fuer einfache Aufrufe erhalten.
    """
    try:
        lex = shlex.shlex(cmd, posix=False, punctuation_chars=True)
        tokens = list(lex)
    except ValueError:
        return False
    if any(_SHELL_OPS_RE.match(t) for t in tokens):
        return True
    if not tokens or tokens[0] in _ELEVATORS:
        return False
    for t in tokens:
        expandable = _SINGLE_QUOTED_RE.sub("", t)
        if "$" in expandable or "`" in expandable:
            return True
        bare = _QUOTED_RE.sub("", t)
        if bare.startswith("~") or any(c in bare for c in "*?["):
            return True
    return False


def run_hooks(hooks: list[str], *, abort_on_error: bool = True, label: str = "",
              cancel: "threading.Event | None" = None) -> tuple[bool, list[str]]:
    from privileged import run_user_command

    errors: list[str] = []

    def _fail(_msg: str) -> bool:
        logger.error("run_hooks: %s", _msg)
        errors.append(_msg)
        return abort_on_error

    for raw_cmd in hooks:
        if cancel is not None and cancel.is_set():
            return False, errors
        cmd = raw_cmd.strip()
        if not cmd or cmd.startswith("#"):
            continue
        if _needs_shell(cmd):
            tokens = ["sh", "-c", cmd]
            if cmd.split(None, 1)[0] in _ELEVATORS:
                logger.warning("run_hooks: [%s] sudo/doas inside a shell command cannot use the stored password "
                               "— use: sudo sh -c '...'", label or "hook")
        else:
            try:
                tokens = shlex.split(cmd)
            except ValueError as exc:
                if _fail(f"Hook parse error ({label!r}): {exc} — command: {cmd!r}"):
                    return False, errors
                continue

        logger.info("run_hooks: [%s] %s", label or "hook", cmd)
        try:
            result = run_user_command(tokens, timeout=_HOOK_TIMEOUT, user_env=True, cancel=cancel)
            if result.returncode != 0:
                stderr = (result.stderr or result.stdout or "").strip()
                msg = (
                    f"Hook failed (exit {result.returncode})"
                    f"{' — ' + label if label else ''}: {cmd!r}"
                    + (f"\n  → {stderr}" if stderr else "")
                )
                if _fail(msg):
                    return False, errors
        except Exception as exc:
            if _fail(f"Hook exception ({label}): {exc} — {cmd!r}"):
                return False, errors

    return len(errors) == 0, errors


class _HookList(QWidget):
    def __init__(self, title: str, hooks: list[str], parent: Any = None) -> None:
        super().__init__(cast(QWidget, parent))
        self._hooks = list(hooks)
        t = current_theme()
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)

        hdr = QLabel(title)
        hdr.setStyleSheet(
            f"font-size:{font_sz(1)}px;font-weight:bold;"
            f"color:{t['accent']};background:transparent;border:none;"
        )
        lay.addWidget(hdr)

        self._lw = QListWidget()
        self._lw.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        self._lw.setAlternatingRowColors(True)
        self._lw.setMinimumHeight(120)
        self._lw.setStyleSheet(
            f"QListWidget{{background:{t['bg3']};border:1px solid {t['bg2']};"
            f"color:{t['text']};font-family:monospace;font-size:{font_sz(-1)}px;}}"
            f"QListWidget::item:selected{{background:{t['highlight']};color:{t['bg']};}}"
        )
        lay.addWidget(self._lw, 1)

        btn_row = QHBoxLayout()
        for label, slot in [
            (tr("➕ Add"),    self._add),
            (tr("✏ Edit"),   self._edit),
            (tr("🗑 Remove"), self._remove),
            ("▲",        self._move_up),
            ("▼",        self._move_down),
        ]:
            b = QPushButton(label)
            b.setFixedHeight(28)
            b.clicked.connect(slot)
            btn_row.addWidget(b)
        btn_row.addStretch()
        lay.addLayout(btn_row)

        self._populate()

    def _populate(self) -> None:
        self._lw.clear()
        for cmd in self._hooks:
            it = QListWidgetItem(cmd)
            it.setFlags(it.flags() | Qt.ItemFlag.ItemIsEditable)
            self._lw.addItem(it)

    def _sync_from_widget(self) -> None:
        self._hooks = self.get_hooks()

    def _add(self) -> None:
        self._sync_from_widget()
        if len(self._hooks) >= _MAX_HOOKS:
            QMessageBox.warning(self, tr("Limit Reached"), tr("Maximum {max} hooks per phase.", max=_MAX_HOOKS))
            return
        cmd, ok = QInputDialog.getText(
            self, tr("New Hook"), tr("Shell command:"),
            text="",
        )
        if ok and cmd.strip():
            self._hooks.append(cmd.strip())
            self._populate()

    def _edit(self) -> None:
        self._sync_from_widget()
        row = self._lw.currentRow()
        if row < 0:
            return
        cmd, ok = QInputDialog.getText(
            self, tr("Edit Hook"), tr("Shell command:"),
            text=self._hooks[row],
        )
        if ok and cmd.strip():
            self._hooks[row] = cmd.strip()
            self._populate()

    def _remove(self) -> None:
        self._sync_from_widget()
        row = self._lw.currentRow()
        if row < 0:
            return
        ans = ask_yes_no(
            self, tr("Remove Hook"),
            tr("Remove hook:\n{cmd}", cmd=self._hooks[row]),
        )
        if ans == QMessageBox.StandardButton.Yes:
            self._hooks.pop(row)
            self._populate()

    def _move_up(self) -> None:
        self._sync_from_widget()
        row = self._lw.currentRow()
        if row > 0:
            self._hooks[row - 1], self._hooks[row] = self._hooks[row], self._hooks[row - 1]
            self._populate()
            self._lw.setCurrentRow(row - 1)

    def _move_down(self) -> None:
        self._sync_from_widget()
        row = self._lw.currentRow()
        if 0 <= row < len(self._hooks) - 1:
            self._hooks[row], self._hooks[row + 1] = self._hooks[row + 1], self._hooks[row]
            self._populate()
            self._lw.setCurrentRow(row + 1)

    def get_hooks(self) -> list[str]:
        result: list[str] = []
        for i in range(self._lw.count()):
            it = self._lw.item(i)
            if it is not None:
                result.append(it.text())
        return result


class HooksDialog(_StandardKeysMixin, QDialog):
    def __init__(self, parent, entry: dict, *, persist_target: dict | None = None) -> None:
        super().__init__(parent)
        self._entry = entry
        self._persist_target = persist_target
        self.setWindowTitle(tr("Hooks — {title}", title=entry.get('title', '?')))
        size_to_screen(self, 1500, 1000)
        self._build()

    def _build(self) -> None:
        t   = current_theme()
        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 16, 16, 16)
        lay.setSpacing(14)

        lay.addWidget(hdr_label(tr("🪝  Hooks for: {title}", title=self._entry.get('title', '?'))))

        info = QLabel(
            tr("Pre-hooks run <b>before</b> the backup/restore copy starts.<br>"
            "Post-hooks run <b>after</b> the copy finishes (even on cancel).<br>"
            "A failing pre-hook will abort the operation for this entry. "
            "Post-hook failures are logged but do not affect the result.")
            + "<br>" + tr(_SHELL_HINT) + "<br>" + tr(_POST_HINT)
        )
        info.setTextFormat(Qt.TextFormat.RichText)
        info.setWordWrap(True)
        info.setStyleSheet(
            f"color:{t['text_dim']};font-size:{font_sz(-1)}px;"
            f"background:transparent;border:none;"
        )
        lay.addWidget(info)
        lay.addWidget(sep())

        details = self._entry.setdefault("details", {})
        self._pre  = _HookList(tr("⚡ Pre-hooks  (run before copy)"),
                               details.get("pre_hooks", []))
        self._post = _HookList(tr("🏁 Post-hooks  (run after copy)"),
                               details.get("post_hooks", []))

        lay.addWidget(self._pre,  1)
        lay.addWidget(sep())
        lay.addWidget(self._post, 1)
        lay.addWidget(sep())

        bot = QHBoxLayout()
        bot.addStretch()
        cancel_btn = QPushButton(tr("Cancel"))
        cancel_btn.setFixedHeight(34)
        cancel_btn.clicked.connect(self.reject)
        save_btn = QPushButton(tr("💾 Save"))
        save_btn.setFixedHeight(34)
        save_btn.setDefault(True)
        save_btn.clicked.connect(self._save)
        bot.addWidget(cancel_btn)
        bot.addWidget(save_btn)
        lay.addLayout(bot)

    def _save(self) -> None:
        details = self._entry.setdefault("details", {})
        details["pre_hooks"]  = self._pre.get_hooks()
        details["post_hooks"] = self._post.get_hooks()

        target = self._persist_target
        if isinstance(target, dict):
            idx = next((i for i, e in enumerate(S.entries) if e is target), None)
            if idx is not None:
                target_details = dict(S.entries[idx].get("details", {}))
                target_details["pre_hooks"]  = details["pre_hooks"]
                target_details["post_hooks"] = details["post_hooks"]
                S.entries[idx]["details"] = target_details
                if not save_profile():
                    QMessageBox.warning(
                        self, tr("Save Failed"),
                        tr("The hooks could not be saved to the profile. "
                        "Please check the log for details."))

        self.accept()
