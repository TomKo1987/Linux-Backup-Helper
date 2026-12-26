import os

from PyQt6.QtCore import QThread, pyqtSignal
from PyQt6.QtWidgets import (
    QCheckBox, QDialog, QFrame, QHBoxLayout, QLabel, QProgressBar,
    QPushButton, QVBoxLayout,
)

from state import S
from themes import current_theme, font_sz
from translations import tr
from ui_utils import _StandardKeysMixin, build_dialog_shell, clear_layout, size_to_screen, stop_thread
from drive_utils import is_local
from advanced_copy import abs_excludes, previous_version_target, norm_path
from backup_compare import CompareResult, compare_pair

__all__ = ["IntegrityCheckerDialog"]


_NAME_PREVIEW = 5


def _preview(names: list[str]) -> str:
    text = ", ".join(sorted(names)[:_NAME_PREVIEW])
    return f"{text}, …" if len(names) > _NAME_PREVIEW else text


class _CheckWorker(QThread):
    result_ready = pyqtSignal(dict, arguments=[])
    all_done     = pyqtSignal(arguments=[])

    def __init__(self, entries: list[dict], *, verify_content: bool = False) -> None:
        super().__init__()
        self._entries = entries
        self._verify_content = verify_content

    def run(self) -> None:
        for entry in self._entries:
            if self.isInterruptionRequested():
                return
            self.result_ready.emit(self._check(entry))
        self.all_done.emit()

    def _check(self, entry: dict) -> dict:
        details = entry.get("details", {})
        sources = entry.get("source", [])
        dests = entry.get("destination", [])
        if isinstance(sources, str):
            sources = [sources]
        if isinstance(dests, str):
            dests = [dests]

        issues: list[str] = []
        infos: list[str] = []
        found = CompareResult()

        if len(sources) != len(dests):
            issues.append(
                tr("Source/destination count mismatch ({n_src} source(s) vs "
                   "{n_dst} destination(s)) — extra entries were not checked",
                   n_src=len(sources), n_dst=len(dests))
            )

        for src_raw, dst_raw in zip(sources, dests, strict=False):
            if not is_local(src_raw) or not is_local(dst_raw):
                remote = src_raw if not is_local(src_raw) else dst_raw
                infos.append(
                    tr("Remote (SMB/SSH) path — not checked by Integrity Checker "
                       "(local-filesystem check only; this is not a failure): {remote}", remote=remote)
                )
                continue

            src = norm_path(src_raw)
            dst = norm_path(dst_raw)
            if details.get("versioned_archive"):
                dst = previous_version_target(src, dst) or dst
            if not os.path.exists(src):
                issues.append(tr("Source missing: {path}", path=src_raw))
                continue
            if not os.path.exists(dst):
                issues.append(tr("Destination missing: {path}", path=dst_raw))
                continue
            excluded = abs_excludes(details.get("exclude_paths", {}), src, src_raw)
            compare_pair(src, dst, excluded, found, self.isInterruptionRequested,
                         verify_content=self._verify_content)

        if found.new:
            issues.append(tr("{n:,} item(s) missing in destination: {names}",
                             n=len(found.new), names=_preview(found.new)))
        if found.modified:
            issues.append(tr("{n:,} item(s) differ from the source: {names}",
                             n=len(found.modified), names=_preview(found.modified)))
        if found.corrupt:
            issues.append(tr("{n:,} file(s) have different content despite matching size and time: {names}",
                             n=len(found.corrupt), names=_preview(found.corrupt)))
        if found.errors:
            issues.append(tr("{n:,} item(s) could not be read: {names}",
                             n=len(found.errors), names=_preview([name for name, _ in found.errors])))

        return {
            "title":  entry.get("title", "?"),
            "header": entry.get("header", ""),
            "ok":     not issues,
            "issues": issues,
            "infos":  infos,
        }


class _ResultRow(QFrame):
    def __init__(self, result: dict, parent=None) -> None:
        super().__init__(parent)
        t = current_theme()
        ok = result["ok"]
        color = t["success"] if ok else t["error"]
        icon  = "✅" if ok else "⚠️"

        self.setStyleSheet(
            f"background:{t['bg2']};border-radius:6px;"
            f"border-left:4px solid {color};"
            f"border-top:1px solid {t['bg3']};"
            f"border-right:1px solid {t['bg3']};"
            f"border-bottom:1px solid {t['bg3']};"
        )
        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 8, 12, 8)
        lay.setSpacing(4)

        top = QHBoxLayout()
        title_lbl = QLabel(f"{icon}  {result['title']}")
        title_lbl.setStyleSheet(
            f"font-size:{font_sz(1)}px;font-weight:bold;"
            f"color:{t['text']};background:transparent;border:none;"
        )
        hdr_lbl = QLabel(result.get("header", ""))
        hdr_lbl.setStyleSheet(
            f"font-size:{font_sz(-2)}px;color:{t['text_dim']};"
            f"background:transparent;border:none;"
        )
        top.addWidget(title_lbl)
        top.addWidget(hdr_lbl)
        top.addStretch()
        if ok:
            ok_lbl = QLabel(tr("All checks passed"))
            ok_lbl.setStyleSheet(
                f"color:{t['success']};font-size:{font_sz(-1)}px;"
                f"background:transparent;border:none;"
            )
            top.addWidget(ok_lbl)
        lay.addLayout(top)

        for issue in result.get("issues", []):
            issue_lbl = QLabel(f"  • {issue}")
            issue_lbl.setWordWrap(True)
            issue_lbl.setStyleSheet(
                f"color:{t['warning']};font-size:{font_sz(-1)}px;"
                f"background:transparent;border:none;"
            )
            lay.addWidget(issue_lbl)

        for info in result.get("infos", []):
            info_lbl = QLabel(f"  • {info}")
            info_lbl.setWordWrap(True)
            info_lbl.setStyleSheet(
                f"color:{t['text_dim']};font-size:{font_sz(-1)}px;"
                f"background:transparent;border:none;"
            )
            lay.addWidget(info_lbl)


class IntegrityCheckerDialog(_StandardKeysMixin, QDialog):
    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle(tr("Backup Integrity Check"))
        size_to_screen(self, 1500, 1000)
        self._worker: _CheckWorker | None = None
        self._results: list[dict] = []
        self._build()

    def done(self, a0: int) -> None:
        stop_thread(self._worker, 10000)
        super().done(a0)

    def _build(self) -> None:
        t = current_theme()

        self._run_btn = QPushButton(f"▶  {tr('Run Check')}")
        self._run_btn.setFixedHeight(34)
        self._run_btn.clicked.connect(self._start)

        self._verify_box = QCheckBox(tr("Verify file contents (slow)"))

        self._status_lbl = QLabel("")
        self._status_lbl.setStyleSheet(
            f"color:{t['text_dim']};font-size:{font_sz(-1)}px;"
            f"background:transparent;border:none;"
        )

        lay, self._body_lay, _ = build_dialog_shell(
            self, t, font_sz, tr("Backup Integrity Check"), "🔬",
            header_extra=[self._verify_box, self._run_btn],
            footer_extra=[self._status_lbl],
        )

        self._progress = QProgressBar()
        self._progress.setRange(0, 0)
        self._progress.setFixedHeight(4)
        self._progress.setTextVisible(False)
        self._progress.hide()
        self._progress.setStyleSheet(
            f"QProgressBar{{background:{t['pb_bg']};border:none;}}"
            f"QProgressBar::chunk{{background:{t['pb_chunk']};}}"
        )
        lay.insertWidget(1, self._progress)

        hint = QLabel(
            tr("Compares every file of each backup entry with its destination:\n"
               "  • Source & destination exist\n"
               "  • No files are missing\n"
               "  • Size, modification time and permissions match\n\n"
               "Click ▶ Run Check to begin.")
        )
        hint.setStyleSheet(
            f"color:{t['text_dim']};font-size:{font_sz()}px;"
            f"background:transparent;border:none;"
        )
        self._body_lay.addWidget(hint)
        self._body_lay.addStretch()

    def _start(self) -> None:
        entries = [e for e in S.entries if not e.get("details", {}).get("no_backup")]
        if not entries:
            self._status_lbl.setText(tr("No active entries found."))
            return

        clear_layout(self._body_lay)
        self._run_btn.setEnabled(False)
        self._verify_box.setEnabled(False)
        self._progress.show()
        self._status_lbl.setText(tr("Checking {n} entries…", n=len(entries)))
        self._results = []

        worker = _CheckWorker(entries, verify_content=self._verify_box.isChecked())
        worker.result_ready.connect(self._on_result)
        worker.all_done.connect(self._on_done)
        self._worker = worker
        worker.start()

    def _on_result(self, result: dict) -> None:
        self._results.append(result)
        row = _ResultRow(result)
        self._body_lay.addWidget(row)

    def _on_done(self) -> None:
        self._progress.hide()
        self._run_btn.setEnabled(True)
        self._verify_box.setEnabled(True)
        total   = len(self._results)
        n_ok    = sum(1 for r in self._results if r["ok"])
        n_warn  = total - n_ok
        t = current_theme()
        color = t["success"] if n_warn == 0 else t["warning"]
        self._status_lbl.setStyleSheet(
            f"color:{color};font-size:{font_sz(-1)}px;"
            f"background:transparent;border:none;"
        )
        self._status_lbl.setText(
            tr("Done — {n_ok}/{total} OK", n_ok=n_ok, total=total)
            + (tr(", {n_warn} with warnings", n_warn=n_warn) if n_warn else "")
        )
        self._body_lay.addStretch()
