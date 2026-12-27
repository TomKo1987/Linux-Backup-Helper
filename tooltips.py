import html as _html
import threading
from collections import defaultdict
from pathlib import Path

from linux_distro_helper import LinuxDistroHelper
from state import S, apply_replacements, logger, register_invalidate_hook, active_pkg_names, active_dotfiles
from themes import current_theme, font_sz
from translations import tr

_cache: tuple[dict, dict, dict | None] | None = None
_cache_lock = threading.Lock()

_session_lock = threading.Lock()
_cached_session: str = ""
_session_detected: bool = False


def _reset_cache() -> None:
    global _cache
    with _cache_lock:
        _cache = None


register_invalidate_hook(_reset_cache)


def backup_tooltips() -> dict | None:
    return generate_tooltip()[0]


def restore_tooltips() -> dict | None:
    return generate_tooltip()[1]


def sm_tooltips() -> dict | None:
    return generate_tooltip()[2]


def _entry_tooltip_html(title: str, src_lines: list, dst_lines: list, bg: str, bg2: str, bg3: str, c_title: str,
                        c_data: str, font_sz_fn) -> str:

    s_html, d_html = ("<br/>".join(_html.escape(apply_replacements(str(p))) for p in lines) for lines in (src_lines, dst_lines))
    safe_title = _html.escape(title).replace("&lt;br&gt;", "<br/>")
    label_style = f"color:{c_title}; font-weight: bold; border: 5px solid {c_title}; margin-bottom: 5px;"
    cell_padding = "padding:6px;"
    return (f"<table style='width: 100%; font-family: monospace; white-space: nowrap; border: 5px solid {bg};'>"
            f"<tr style='background-color: {bg};'>"
            f"<td colspan='2' style='font-size: {font_sz_fn(-2)}px; color: {c_title}; text-align: center'>"
            f"<b>{safe_title}</b></td></tr><tr>"
            f"<td style='background-color: {bg2}; font-size: {font_sz_fn(-3)}px; color: {c_data}; line-height: 1.4; "
            f"{cell_padding} vertical-align: top; white-space: nowrap'>"
            f"<span style='{label_style};'>{tr('Source:')}</span><br>{s_html}</td>"
            f"<td style='background-color: {bg3}; font-size: {font_sz_fn(-3)}px; color: {c_data}; line-height: 1.4; "
            f"{cell_padding} vertical-align: top; white-space: nowrap'>"
            f"<span style='{label_style}'>{tr('Destination:')}</span><br>{d_html}</td>"
            f"</tr></table>")


def _dotfiles_tooltip_html(sys_files: list, t: dict, font_sz_fn) -> str:
    cols = 2 if len(sys_files) > 8 else 1
    header = (f"<tr><td colspan='{cols}' style='padding:4px 5px 2px;font-size:{font_sz_fn(-1)}px;"
              f"font-weight:bold;white-space:nowrap;color:{t['accent2']};border-bottom:1px solid {t['header_sep']}'>"
              f"{tr('Dotfiles')} ({len(sys_files)})</td></tr>")
    cells = []
    for sf in sys_files:
        src = sf.get("source", "")
        if isinstance(src, list):
            src = src[0] if src else ""
        dst = sf.get("destination", "")
        if isinstance(dst, list):
            dst = dst[0] if dst else ""

        cells.append(
            f"<td style='padding:4px 6px;border:1px solid {t['header_sep']};white-space:nowrap;vertical-align:top;'>"
            f"<span style='color:{t['accent2']};font-weight:bold;'>{_html.escape(Path(src).name)}</span><br>"
            f"<span style='font-size:{font_sz_fn(-3)}px;color:{t['success']};'>"
            f"{_html.escape(apply_replacements(str(src)))}<br>⤵<br>"
            f"{_html.escape(apply_replacements(str(dst)))}</span></td>")

    rows = [f"<tr style='background-color:{t['bg2'] if (i // cols) % 2 == 0 else t['bg3']};'>"
            f"{''.join(cells[i:i + cols])}</tr>" for i in range(0, len(cells), cols)]

    return (f"<table style='white-space:nowrap; font-family:monospace;font-size:{font_sz_fn(-2)}px;'>"
            f"{header}{''.join(rows)}</table>")


def _packages_tooltip_html(label: str, pkg_names: list, t: dict, font_sz_fn) -> str:
    cols = 8 if len(pkg_names) > 25 else 5
    header = (f"<tr><td colspan='{cols}' style="
              f"'padding:4px 5px 2px;font-size:{font_sz_fn(-1)}px;font-weight:bold;color:{t['accent2']};"
              f"border-bottom:1px solid {t['header_sep']};'>{label} ({len(pkg_names)})</td></tr>")
    rows = []
    for i in range(0, len(pkg_names), cols):
        cells = "".join(
            f"<td style='padding:5px;border:1px solid {t['header_sep']};color:{t['success']};white-space:nowrap'>{p}</td>"
            for p in pkg_names[i : i + cols])
        rows.append(f"<tr style='background-color:{t['bg2'] if (i // cols) % 2 == 0 else t['bg3']};'>{cells}</tr>")
    return (f"<table style='white-space:nowrap; font-family:monospace;font-size:{font_sz_fn(-2)}px;'>"
            f"{header}{''.join(rows)}</table>")


def _specific_pkgs_tooltip_html(sp_active: list, session: str | None, t: dict, font_sz_fn) -> str:
    sp_groups: dict[str, list[str]] = defaultdict(list)
    for p in sp_active:
        sp_groups[p.get("session", "?")].append(_html.escape(p.get("package", "")))

    rows, cols, show_sess_hdr = [], 5, len(sp_groups) > 1
    for i, sess in enumerate(sorted(sp_groups)):
        if show_sess_hdr:
            rows.append(f"<tr style='background-color:{t['bg'] if i % 2 == 0 else t['bg2']};'>"
                        f"<td colspan='{cols}' style="
                        f"'padding:3px 5px;font-size:{font_sz_fn(-2)}px;font-weight:bold;color:{t['accent2']};"
                        f"white-space:nowrap;border-bottom:1px solid {t['header_sep']};'>"
                        f"{_html.escape(sess)}</td></tr>")
        for j in range(0, len(sp_groups[sess]), cols):
            cells = "".join(f"<td style='padding:5px;border:1px solid {t['header_sep']};color:{t['success']};'>{p}</td>"
                            for p in sp_groups[sess][j : j + cols])
            rows.append(f"<tr style='background-color:{t['bg2'] if (j // cols) % 2 == 0 else t['bg3']};'>{cells}</tr>")

    header = (f"<tr><td colspan='{cols}' style='padding:4px 5px 2px;font-size:{font_sz_fn(-1)}px;font-weight:bold;"
              f"color:{t['accent2']};border-bottom:1px solid {t['header_sep']};'>{tr('Specific Packages')} "
              f"{tr('for {session}', session=_html.escape(session or tr('current session')))} ({len(sp_active)})</td></tr>")
    if not session:
        no_session = _html.escape(tr("The desktop session could not be detected — specific packages will be skipped."))
        rows.insert(0, f"<tr><td colspan='{cols}' style='padding:4px 5px;font-size:{font_sz_fn(-2)}px;"
                       f"color:{t['warning']};border-bottom:1px solid {t['header_sep']};'>"
                       f"{no_session}</td></tr>")
    return (f"<table style='font-family:monospace;font-size:{font_sz_fn(-2)}px; white-space:nowrap'>"
            f"{header}{''.join(rows)}</table>")


def generate_tooltip() -> tuple[dict, dict, dict | None]:
    global _cache, _cached_session, _session_detected

    with _cache_lock:
        if _cache is not None:
            return _cache

    local_session = ""
    with _session_lock:
        already_detected = _session_detected
    if not already_detected:
        try:
            local_session = LinuxDistroHelper.detect_session() or ""
        except (OSError, ValueError) as e:
            logger.warning("Session detect failed: %s", e)

    with _session_lock:
        if not _session_detected:
            _cached_session = local_session
            _session_detected = True
        session = _cached_session if _cached_session else None

    t = current_theme()
    backup_tips = {e["title"]: _entry_tooltip_html(e["title"], e.get("source", []), e.get("destination", []),
                                                   t["bg"], t["bg2"], t["bg3"], t["accent2"], t["success"], font_sz)
                   for e in S.entries}
    restore_tips = {e["title"]: _entry_tooltip_html(e["title"], e.get("destination", []), e.get("source", []),
                                                    t["bg"], t["bg2"], t["bg3"], t["accent2"], t["success"], font_sz)
                    for e in S.entries}
    sm_tips: dict = {}

    active_sys_files = active_dotfiles()
    if active_sys_files:
        sm_tips["copy_dotfiles"] = _dotfiles_tooltip_html(active_sys_files, t, font_sz)

    for key, pkgs, label in [("install_basic_packages", S.basic_packages, tr("Basic Packages")), ("install_aur_packages", S.aur_packages, tr("AUR Packages"))]:
        active_names = [_html.escape(n) for n in active_pkg_names(pkgs)]
        if active_names:
            sm_tips[key] = _packages_tooltip_html(label, active_names, t, font_sz)

    sp_active = [p for p in S.specific_packages if not p.get("disabled") and (not session or p.get("session") == session)]
    if sp_active:
        sm_tips["install_specific_packages"] = _specific_pkgs_tooltip_html(sp_active, session, t, font_sz)

    try:
        import pwd as _pwd
        from state import _USER
        _system_shell = Path(_pwd.getpwnam(_USER).pw_shell).name
    except (KeyError, ImportError, OSError):
        _system_shell = ""
    if _system_shell:
        sm_tips["set_user_shell"] = (f"<table style='white-space:nowrap; font-family:monospace;'>"
                                     f"<tr><td style='padding:4px 5px 2px;font-size:{font_sz(-1)}px;font-weight:bold;"
                                     f"color:{t['accent2']};border-bottom:1px solid {t['header_sep']};'>{tr('Current User Shell')}</td></tr>"
                                     f"<tr style='background-color:{t['bg2']};'><td style='padding:8px 6px;border:1px solid "
                                     f"{t['header_sep']};color:{t['success']};'>{_html.escape(_system_shell)}</td></tr></table>")

    result = (backup_tips, restore_tips, sm_tips)
    with _cache_lock:
        if _cache is None:
            _cache = result
    return result


def copy_logic_tooltip() -> str:
    t = current_theme()
    return (
        tr(
            "<b>Copy &amp; Skip Logic</b><br><br>"
            "<b>Local File Logic:</b><br>"
            "- A file is <b>copied</b> if the destination is missing, the <b>size differs</b>, or its modification time differs from the source by more than the timestamp precision of the file systems involved (in <b>either</b> direction). The comparison is exact on modern file systems such as ext4, btrfs or XFS; coarser ones (e.g. FAT with 2 seconds) get a matching tolerance.<br>"
            "- A file is <b>skipped</b> only if the size matches <b>and</b> the modification time is within that tolerance. If only the permissions (or, when running as root, the owner) differ, the content is not copied again — the metadata is updated in place and the file is counted as <b>copied</b>.<br>"
            "- <b>Symlinks</b> are <b>preserved as symlinks</b> (same behavior as <code>rsync</code>/<code>cp -a</code>): the link itself is recreated at the destination, its target is <b>not</b> followed or copied as file content. Broken (dangling) links are replicated as-is rather than causing an error.<br>"
            "- <b>Hardlinks</b> between files copied in the same run into the same destination are recreated as hardlinks.<br>"
            "- <b>Sparse files</b> stay sparse; <b>extended attributes</b> and <b>ACLs</b> of files and folders are copied along.<br><br>"
        )
        +
        tr(
            "<b>Samba (SMB) Logic:</b><br>"
            "- A file is <b>copied</b> if it's missing on the target or its <b>size differs</b>. If the sizes match and the remote timestamp can be read, the modification time decides as well.<br>"
            "- <b>Upload</b> (local → SMB): the file is <b>skipped</b> if the remote copy is not more than 2 seconds older than the source — a newer remote file is left untouched. Otherwise it is copied again. Same size alone is <b>not</b> enough — a same-size in-place edit is still detected and re-copied.<br>"
            "- <b>Download</b> (SMB → local): the file is only <b>skipped</b> if the size matches <b>and</b> the modification times are within 2 seconds of each other (in <b>either</b> direction).<br>"
            "- If the remote timestamp can't be read for some reason, the check safely falls back to size-only.<br>"
            "- SMB shares cannot store symlinks, so when uploading to SMB, symlinked files are <b>dereferenced</b> (their content is uploaded); symlinked directories are followed with loop protection to prevent infinite recursion on self-referencing links.<br>"
            "- Remote paths <b>must</b> follow the pattern: <code>'smb://host-or-ip/share/path'</code> (<code>cifs://</code> is accepted too; a port in the URL is ignored).<br>"
            "- <b>Local requirement:</b> <code>smbclient</code> must be installed on <b>this machine</b>.<br>"
            "- <b>Remote requirement:</b> Samba must be configured on the <b>target system</b>; the default SMB port (445) must be reachable.<br>"
            "- <b>Broken links</b> are listed as skipped, unreadable entries as errors. Names containing a double quote, backslash or line break, and paths that are too long, cannot be transferred and are reported.<br><br>"
        )
        +
        tr(
            "<b>SSH (rsync) Logic:</b><br>"
            "- Transfers use <code>rsync -azHAXS8</code>; rsync's own quick-check (size + modification time) decides what needs copying — files that already match are skipped without re-reading their content.<br>"
            "- Remote paths accept both <code>'user@host:/path'</code> and the bare rsync form <code>'host:/path'</code> (no explicit user). <code>'ssh://user@host/path'</code> works too.<br>"
            "- Connections run non-interactively (<code>BatchMode</code>), so key-based authentication must already be set up.<br>"
            "- New SSH host keys are trusted automatically on first connection (<code>StrictHostKeyChecking=accept-new</code>, if the installed OpenSSH supports it); if a host's key later <b>changes</b>, the connection is refused rather than silently accepted.<br>"
            "- Mirror mode uses rsync's <code>--delete</code> flag; with confirmation enabled, deletions are always previewed first via a harmless <code>--dry-run</code> pass.<br>"
            "- ACLs and extended attributes are transferred as well; if the destination does not support them, the transfer is retried without them.<br>"
            "- Mirror mode never deletes mounted file systems that exist only in the destination. If mounts cannot be checked (for example on a server without shell access), files are copied <b>without</b> deleting and an error is reported.<br><br>"
        )
        +
        tr(
            "<b>Junk / Cache Skip-List</b> — applied consistently across <b>Local, SMB, and SSH</b> transfers alike. Entries are matched by name, as files or folders at any depth:<br>"
            "- <b>Locks &amp; Handles:</b> <code>.lock</code>, <code>lockfile</code>, <code>.lck</code>, <code>.parentlock</code>, <code>SingletonLock</code>, <code>SingletonCookie</code>, <code>SingletonSocket</code><br>"
            "- <b>Browser Caches:</b> <code>Network Cache</code>, <code>startupCache</code>, <code>jumpListCache</code>, <code>GPUCache</code>, <code>ShaderCache</code><br>"
            "- <b>Active DB states:</b> <code>*.sqlite-shm</code>, <code>*.db-shm</code> (<code>-wal</code> and <code>-journal</code> files are copied together with their database)<br>"
            "- <b>System &amp; Temp:</b> <code>Thumbs.db</code>, <code>.DS_Store</code>, <code>*.tmp</code>, <code>*.baklz4</code>, <code>recovery.jsonlz4</code>, <code>sessionstore-backups</code><br>"
            "- <b>Hidden system markers:</b> <code>.quota</code>, <code>.user64</code>, <code>.healthcheck</code>, <code>.active-update</code>, <code>.backup-helper-incomplete</code><br>"
            "<i>Note: The matching is case-insensitive for Local, SMB and SSH alike (‘THUMBS.DB’ is skipped just like ‘Thumbs.db’).</i><br><br>"
        )
        +
        tr(
            "<b>Status Colors:</b><br>"
            "- <span style='color:{success};'>Copied</span>, <span style='color:{warning};'>Skipped</span>, <span style='color:{deleted};'>Deleted</span>, <span style='color:{error};'>Error</span> — each status is shown in its own theme color.<br><br><br>",
            success=t['success'], warning=t['warning'], deleted=t['deleted'], error=t['error']
        )
        +
        tr(
            "<b>Samba Credentials &amp; Keyring</b><br><br>"
            "- Passwords are <b>never stored in plain text</b>. The system uses a priority chain:<br>"
            "  1. <b>KDE KWallet:</b> Uses the first entry whose name starts with <code>'smb-'</code> in the wallet <code>'kdewallet'</code> (via <code>kwallet-query</code>).<br>"
            "  2. <b>System Keyring:</b> Fallback via <code>secret-tool</code> / <code>libsecret</code> (service: <code>'backup-helper-samba'</code>).<br>"
            "  3. <b>Guest:</b> If no credentials exist, an anonymous connection is attempted.<br><br><br>"
        )
        +
        tr(
            "<b>Execution Security (Hardened)</b><br><br>"
            "- <b>Zero Visibility:</b> Passwords are <b>never</b> passed via command-line arguments to prevent exposure in process lists.<br>"
            "- <b>RAM-Only Storage:</b> Credentials are stored in a private directory on a RAM-backed file system (<code>$XDG_RUNTIME_DIR</code>, <code>/run/user/&lt;uid&gt;</code> or <code>/dev/shm</code> — whichever is available first). If none is available, no credential file is created and the connection is <b>aborted</b> — it never silently falls back to an anonymous session.<br>"
            "- <b>Race-Condition Protection:</b> Every <code>smbclient</code> call gets its own private credential file (mode <code>0600</code>), which exists only while that single call runs and is deleted immediately after the process ends.<br>"
            "- <b>Secure Erasure:</b> Before deletion, the credential file is <b>overwritten with zeros</b> (Wipe) before it is deleted.<br>"
            "- <b>Guest Only Without Credentials:</b> An anonymous connection is used only if no password is stored (a user name without a password also falls back to guest, with a warning in the log). If a password exists but cannot be handled securely, the connection is aborted instead.<br>"
            "- <b>Memory Safety:</b> The core password buffer (<code>SecureString</code>) is a mutable <code>bytearray</code> that is <b>manually zeroed</b> after use. During the credential-file write step the <code>bytearray</code> is written to the credential file directly through a <code>memoryview</code> — no additional immutable <code>bytes</code> copy is created — and the working copy is <b>zeroed byte-by-byte</b> immediately afterwards in a <code>finally</code> block, before the file itself is wiped and deleted. <i>Note:</i> When a password is typed in or read from KWallet or the keyring, the toolkit and the storage backend inevitably hand it over as a short-lived <code>str</code> that Python cannot overwrite."
        )
    )


def sudo_checkbox_tooltip() -> str:
    return tr("<b>How your sudo password is used — and why it is safe:</b><br><br>"
            "Your password is held <b>only in memory</b> as a mutable <code>bytearray</code> "
            "(via <code>SecureString</code>) — it is <b>never written to any file</b>, "
            "not even to a RAM-backed <code>tmpfs</code> such as <code>/dev/shm</code>.<br><br>"
            "<b>Non-streaming operations</b> (most privileged steps such as package installs, "
            "service activation, file copies) use <code>subprocess.run(input=pw_bytearray, …)</code>. "
            "The <code>bytearray</code> is passed directly as a bytes-like object — "
            "<b>no Python-level <code>bytes</code> copy is created</b>. "
            "After the call returns the buffer is <b>zeroed byte-by-byte</b> in a "
            "<code>finally</code> block. "
            "The password never touches a file, an environment variable, or a command-line argument.<br><br>"
            "<b>Streaming operations</b> (long-running commands such as <code>yay</code>) use "
            "<code>subprocess.Popen</code> with stdin kept open. When sudo requests a password, "
            "the <code>bytearray</code> is written <b>directly</b> to the kernel pipe buffer "
            "and then <b>zeroed byte-by-byte</b> in a <code>finally</code> block immediately "
            "after the write.<br><br>"
            "<b>Residual memory caveat:</b> Python's memory allocator and CPython's subprocess "
            "internals may retain transient copies of credential data in freed heap pages that "
            "cannot be actively overwritten from Python. This is a fundamental limitation of "
            "managed-memory runtimes and applies equally to all Python-based security tools.<br><br>"
            "The original <code>SecureString</code> buffer is zeroed in the <code>finally</code> "
            "block of the worker thread once all tasks are complete.<br><br>"
            "<b>Credential cache:</b><br>"
            "After the single successful authentication <code>sudo</code> stores a credential "
            "timestamp (in <code>/run/sudo/ts/</code>). A background keepalive thread calls "
            "<code>sudo -v</code> every 4 min so the cache never expires during a long session — "
            "no further password input or file I/O is ever required.<br><br>"
            "<b>Cleanup:</b><br>"
            "When System Manager finishes — and likewise right after a Dotfiles deploy or a boot-loader "
            "check that asked for the password, and when the application quits — "
            "<code>sudo -k</code> is called to <b>immediately "
            "invalidate</b> the credential cache, and the <code>SecureString</code> buffer "
            "is zeroed.<br><br>"
            "<i>Your password is never logged, never sent over the network, "
            "never written to any file, and never kept after the operation or the application ends.</i>")
