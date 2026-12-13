import json
import logging
import os
import pwd
import re
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass, field, fields as _dc_fields
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

from constants import USER_SHELLS, ARCH_KERNEL_VARIANTS, PKG_NAME_RE

_state_lock = threading.Lock()


_FROZEN = bool(getattr(sys, "frozen", False) or hasattr(sys, "_MEIPASS"))


def frozen_safe_env(extra: "dict[str, str] | None" = None) -> "dict[str, str]":
    env = os.environ.copy()
    if _FROZEN:
        for var in ("LD_LIBRARY_PATH", "LD_PRELOAD"):
            orig = env.pop(f"{var}_ORIG", None)
            if orig is not None:
                env[var] = orig
            else:
                env.pop(var, None)
        meipass = getattr(sys, "_MEIPASS", "")
        if meipass:
            for key, value in list(env.items()):
                if meipass not in value:
                    continue
                kept = [p for p in value.split(os.pathsep) if p and not p.startswith(meipass)]
                if kept:
                    env[key] = os.pathsep.join(kept)
                else:
                    del env[key]
    if extra:
        env.update(extra)
    return env


_popen_hardened = threading.Event()


def harden_subprocess() -> None:
    if _popen_hardened.is_set():
        return
    _popen_hardened.set()
    original_init = subprocess.Popen.__init__

    def _init(self, *args, **kwargs):
        if _FROZEN and kwargs.get("env") is None:
            kwargs["env"] = frozen_safe_env()
        text_mode = (kwargs.get("text") or kwargs.get("universal_newlines")
                     or kwargs.get("encoding") or kwargs.get("errors"))
        if text_mode and kwargs.get("errors") is None:
            kwargs["errors"] = "replace"
        original_init(self, *args, **kwargs)

    subprocess.Popen.__init__ = _init


harden_subprocess()


RESTART_DIALOG: int = 2


def _current_user() -> str:
    try:
        return pwd.getpwuid(os.getuid()).pw_name
    except KeyError:
        return os.environ.get("USER") or os.environ.get("LOGNAME") or str(os.getuid())


def _home_dir() -> Path:
    try:
        return Path.home()
    except (RuntimeError, KeyError):
        return Path(os.environ.get("HOME") or tempfile.gettempdir())


_USER = _current_user()
_HOME = _home_dir()
_xdg_config = os.environ.get("XDG_CONFIG_HOME", "")
_CONFIG_BASE  = Path(_xdg_config) if _xdg_config and os.path.isabs(_xdg_config) else _HOME / ".config"
_CONFIG_DIR   = _CONFIG_BASE / "Backup Helper"
_LEGACY_CONFIG_DIR = _HOME / ".config" / "Backup Helper"
if _CONFIG_DIR != _LEGACY_CONFIG_DIR and not _CONFIG_DIR.exists() and _LEGACY_CONFIG_DIR.exists():
    _CONFIG_DIR = _LEGACY_CONFIG_DIR
_PROFILES_DIR = _CONFIG_DIR / "profiles"
_LOG_HIST_DIR = _CONFIG_DIR / "logs_history"
_LOG_FILE     = _LOG_HIST_DIR / "backup_helper.log"
_PROFILE_RE   = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9\-. _]*[a-zA-Z0-9]\Z|^[a-zA-Z0-9]\Z")
_HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}\Z")
_ANSI_RE      = re.compile(r"\x1b(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")


def _make_logger(name: str) -> logging.Logger:
    try:
        _LOG_HIST_DIR.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    log = logging.getLogger(name)
    if log.handlers:
        return log
    log.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s  %(levelname)-8s  %(message)s", "%Y-%m-%d %H:%M:%S")
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    log.addHandler(sh)
    try:
        fh = RotatingFileHandler(_LOG_FILE, maxBytes=2 * 1024 * 1024, backupCount=5, encoding="utf-8",
                                 errors="backslashreplace")
        fh.setFormatter(fmt)
        log.addHandler(fh)
    except (OSError, PermissionError):
        log.warning("Could not create log file at %s", _LOG_FILE)
    log.propagate = False
    return log


logger = _make_logger("backup_helper")


def _build_text_replacements() -> tuple[tuple["re.Pattern[str]", str], ...]:
    repl: list[tuple[re.Pattern[str], str]] = []
    home = _HOME.as_posix().rstrip("/")
    if home:
        repl.append((re.compile(r"(?<!\w)" + re.escape(home) + r"(?![\w.\-])"), "~"))
    repl.append((re.compile(r"(?<!\w)" + re.escape(f"/run/media/{_USER}/")), ""))
    return tuple(repl)


_text_replacements: tuple[tuple["re.Pattern[str]", str], ...] = _build_text_replacements()


def active_dotfiles() -> list[dict]:
    def _nonempty(v) -> bool:
        if isinstance(v, list):
            return bool(v and str(v[0]).strip())
        return bool(str(v).strip()) if v else False

    return [
        f for f in (S.dotfiles or [])
        if isinstance(f, dict)
        and not f.get("disabled")
        and _nonempty(f.get("source"))
        and _nonempty(f.get("destination"))
    ]


def _pkg_name(p: dict | str, *, is_specific: bool = False) -> str:
    if isinstance(p, dict):
        return p.get("package" if is_specific else "name", "") or ""
    return str(p)


def active_pkg_names(pkg_list: list, *, is_specific: bool = False) -> list[str]:
    key = "package" if is_specific else "name"
    return [
        p[key] for p in pkg_list
        if isinstance(p, dict) and not p.get("disabled") and p.get(key)
    ]


def sort_pkg_list(pkg_list: list) -> None:
    pkg_list.sort(key=lambda x: _pkg_name(x).lower())


def sort_specific_pkg_list(pkg_list: list) -> None:
    pkg_list.sort(
        key=lambda x: (x.get("session", ""), x.get("package", "")) if isinstance(x, dict) else ("", "")
    )


def apply_replacements(text: str) -> str:
    for pattern, new in _text_replacements:
        text = pattern.sub(new, text)
    return text


_invalidate_hooks: list = []


def register_invalidate_hook(hook) -> None:
    if hook not in _invalidate_hooks:
        _invalidate_hooks.append(hook)


def invalidate_tooltip_cache() -> None:
    for hook in _invalidate_hooks:
        try:
            hook()
        except Exception as exc:
            logger.warning("Tooltip invalidation hook failed: %s", exc)


@dataclass
class State:
    profile_name:       str             = ""
    entries:            list[dict]      = field(default_factory=list)
    headers:            dict[str, dict] = field(default_factory=dict)
    mount_options:      list[dict]      = field(default_factory=list)
    system_manager_ops: list[str]       = field(default_factory=list)
    dotfiles:           list[dict]      = field(default_factory=list)
    basic_packages:     list[dict]      = field(default_factory=list)
    aur_packages:       list[dict]      = field(default_factory=list)
    specific_packages:  list[dict]      = field(default_factory=list)
    user_shell:         str             = "bash"
    aur_helper:         str             = "yay"
    default_kernel:     str             = ""
    kernels_to_install: list[str]       = field(default_factory=list)
    ui: dict = field(default_factory=lambda: {"theme": "Tokyo Night", "font_family": "", "font_size": 14,
                                              "backup_window_columns": 2, "restore_window_columns": 2,
                                              "settings_window_columns": 2, "disable_tray_icon": False,
                                              "language": "English"})
    notes: str = ""
    firewall_config: dict = field(default_factory=dict)

    def reset_to_fresh(self) -> None:
        fresh = State()
        for f in _dc_fields(fresh):
            setattr(self, f.name, getattr(fresh, f.name))

    @property
    def effective_shell(self) -> str:
        return (self.user_shell or "bash").strip()

    @property
    def effective_kernels(self) -> list[str]:
        return list(dict.fromkeys(k for k in (self.kernels_to_install or []) if k))


S = State()


_KNOWN_UI_KEYS = frozenset(State().ui.keys())


def _read_umask() -> int:
    mask = os.umask(0)
    os.umask(mask)
    return mask


_UMASK: int = _read_umask()


def _current_umask() -> int:
    return _UMASK


def _atomic_write(path: Path, data: dict | list) -> None:
    with _state_lock:
        target = Path(os.path.realpath(path))
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.", suffix=".tmp")
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            try:
                os.chmod(tmp_path, target.stat().st_mode & 0o777)
            except OSError:
                os.chmod(tmp_path, 0o666 & ~_current_umask())
            os.replace(tmp_path, target)
            try:
                dfd = os.open(str(target.parent), os.O_RDONLY)
                try:
                    os.fsync(dfd)
                finally:
                    os.close(dfd)
            except OSError:
                pass
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise


def _is_valid_pkg_name(name) -> bool:
    return isinstance(name, str) and 0 < len(name.strip()) <= 255 and bool(PKG_NAME_RE.match(name.strip()))


def _normalise_pkg_generic(p, key: str, extra_defaults: dict) -> dict | None:
    if isinstance(p, str):
        name: Any = p
    elif isinstance(p, dict):
        name = p.get(key, "")
    else:
        return None
    if not isinstance(name, str) or not _is_valid_pkg_name(name):
        logger.warning("Dropping invalid %s name from profile: %r", key, name)
        return None
    if isinstance(p, str):
        return {key: name.strip(), "disabled": False, **extra_defaults}
    return {**p, key: name.strip(), "disabled": p.get("disabled", False)}


def _normalise_pkg(p) -> dict | None:
    return _normalise_pkg_generic(p, "name", {})


def _norm_pkgs(raw: list) -> list[dict]:
    return sorted((pk for p in raw if (pk := _normalise_pkg(p)) is not None),
                  key=lambda x: x.get("name", x.get("package", "")).lower())


def _normalise_specific_pkg(p) -> dict | None:
    return _normalise_pkg_generic(p, "package", {"session": ""})


def _norm_specific_pkgs(raw: list) -> list[dict]:
    return sorted(
        (pk for p in raw if (pk := _normalise_specific_pkg(p)) is not None),
        key=lambda x: (x.get("session", ""), x.get("package", ""))
    )


def all_profile_pkg_names() -> frozenset[str]:
    return frozenset(
        active_pkg_names(S.basic_packages) +
        active_pkg_names(S.aur_packages) +
        active_pkg_names(S.specific_packages, is_specific=True)
    )


def _norm_paths(raw: Any) -> list[str]:
    if not raw:
        return []
    parts = raw if isinstance(raw, list) else [str(raw)]
    result = []
    for x in parts:
        if not isinstance(x, str):
            continue
        for line in re.split(r'\r\n|\r|\n', x):
            s = line.strip()
            if s:
                result.append(s)
    return result


def _valid_hex_color(value: Any) -> bool: return isinstance(value, str) and bool(_HEX_COLOR_RE.match(value))


def _parse_entry(raw: Any) -> dict | None:
    if not isinstance(raw, dict):
        return None
    header = raw.get("header", "")
    title  = raw.get("title",  "")
    if not isinstance(header, str) or not isinstance(title, str):
        return None
    header = header.strip()
    title  = title.strip()
    source = _norm_paths(raw.get("source"))
    dest   = _norm_paths(raw.get("destination"))
    if not (header and title and source and dest):
        return None
    details = raw.get("details", {})
    return {"header": header, "title": title, "source": source, "destination": dest,
            "details": details if isinstance(details, dict) else {}}


def load_profile(path: Path) -> bool:
    try:
        return _load_profile_from_data(path, json.loads(path.read_text(encoding="utf-8")))
    except Exception as exc:
        logger.error("load_profile failed: %s", exc)
        return False


def _parse_profile_data(path: Path, data: dict) -> tuple[dict, bool]:
    new_name = path.stem

    _needs_migration = False
    if "system_files" in data and "dotfiles" not in data:
        data = {**data, "dotfiles": data["system_files"]}
        _needs_migration = True
        logger.info("Migration: 'system_files' → 'dotfiles' in profile '%s'", path.stem)

    raw_ops = data.get("system_manager_operations", [])
    if isinstance(raw_ops, list):
        migrated_ops = []
        for op in raw_ops:
            if op == "copy_system_files":
                migrated_ops.append("copy_dotfiles")
                _needs_migration = True
                logger.info("Migration: 'copy_system_files' → 'copy_dotfiles' in profile '%s'", path.stem)
            elif op == "install_yay":
                migrated_ops.append("install_aur_helper")
                _needs_migration = True
                logger.info("Migration: 'install_yay' → 'install_aur_helper' in profile '%s'", path.stem)
            else:
                migrated_ops.append(op)
        data = {**data, "system_manager_operations": migrated_ops}

    def _resolve_color(v: dict) -> str:
        raw = v.get("header_color") or v.get("color") or "#ffffff"
        return raw if _valid_hex_color(raw) else "#ffffff"

    raw_headers = data.get("header", {})
    if not isinstance(raw_headers, dict):
        raw_headers = {}
    new_headers = {k: {"inactive": bool(v.get("inactive")), "color": _resolve_color(v)}
                   for k, v in raw_headers.items() if isinstance(v, dict)}

    raw_entries = data.get("entries", [])
    if not isinstance(raw_entries, list):
        raw_entries = []
    new_entries = [e for raw in raw_entries if (e := _parse_entry(raw)) is not None]

    def _as_list(key: str) -> list:
        v = data.get(key)
        return v if isinstance(v, list) else []

    new_mount = [o for o in _as_list("mount_options") if isinstance(o, dict)]
    new_sm_ops = [op for op in _as_list("system_manager_operations") if isinstance(op, str)]
    new_sys_files = _as_list("dotfiles")
    new_basic = _norm_pkgs(_as_list("basic_packages"))
    new_aur = _norm_pkgs(_as_list("aur_packages"))

    new_specific = _norm_specific_pkgs(_as_list("specific_packages"))

    raw_shell = data.get("user_shell", "bash")
    _s = raw_shell.strip() if isinstance(raw_shell, str) else ""
    new_shell = _s if _s in USER_SHELLS else "bash"

    raw_aur_helper = data.get("aur_helper", "yay")
    new_aur_helper = raw_aur_helper if isinstance(raw_aur_helper, str) and raw_aur_helper in ("yay",
                                                                                              "paru") else "yay"

    raw_dk = data.get("default_kernel", "")
    new_dk = raw_dk if isinstance(raw_dk, str) and (not raw_dk or raw_dk in ARCH_KERNEL_VARIANTS) else ""

    raw_kti = data.get("kernels_to_install", [])
    new_kti = [k for k in raw_kti if isinstance(k, str) and k in ARCH_KERNEL_VARIANTS] if isinstance(raw_kti,
                                                                                                     list) else []

    new_ui = dict(S.ui)
    raw_ui = data.get("ui_settings", {})
    if isinstance(raw_ui, dict):
        if "font_size" in raw_ui:
            try:
                raw_ui = {**raw_ui, "font_size": max(8, min(48, int(raw_ui["font_size"])))}
            except (ValueError, TypeError):
                raw_ui = {k: v for k, v in raw_ui.items() if k != "font_size"}
        new_ui.update({k: v for k, v in raw_ui.items() if k in _KNOWN_UI_KEYS})

    new_notes = str(data.get("notes", ""))

    raw_firewall = data.get("firewall_config", {})
    if not isinstance(raw_firewall, dict):
        raw_firewall = {}
    raw_backend = raw_firewall.get("backend", "")
    raw_rules = raw_firewall.get("rules", [])
    new_firewall_config = {
        "backend": raw_backend if raw_backend in ("ufw", "firewalld") else "",
        "rules": [r for r in raw_rules if isinstance(r, dict)] if isinstance(raw_rules, list) else [],
    }

    fields = {
        "profile_name": new_name,
        "headers": new_headers,
        "entries": new_entries,
        "mount_options": new_mount,
        "system_manager_ops": new_sm_ops,
        "dotfiles": new_sys_files,
        "basic_packages": new_basic,
        "aur_packages": new_aur,
        "specific_packages": new_specific,
        "user_shell": new_shell,
        "aur_helper": new_aur_helper,
        "default_kernel": new_dk,
        "kernels_to_install": new_kti,
        "ui": new_ui,
        "notes": new_notes,
        "firewall_config": new_firewall_config,
    }
    return fields, _needs_migration


def _load_profile_from_data(path: Path, data: dict) -> bool:
    try:
        fields, needs_migration = _parse_profile_data(path, data)

        S.profile_name = fields["profile_name"]
        S.headers = fields["headers"]
        S.entries = fields["entries"]
        S.mount_options = fields["mount_options"]
        S.system_manager_ops = fields["system_manager_ops"]
        S.dotfiles = fields["dotfiles"]
        S.basic_packages = fields["basic_packages"]
        S.aur_packages = fields["aur_packages"]
        S.specific_packages = fields["specific_packages"]
        S.user_shell = fields["user_shell"]
        S.aur_helper = fields["aur_helper"]
        S.default_kernel = fields["default_kernel"]
        S.kernels_to_install = fields["kernels_to_install"]
        S.ui = fields["ui"]
        S.notes = fields["notes"]
        S.firewall_config = fields["firewall_config"]

        if needs_migration:
            try:
                save_profile(path)
                logger.info("Migration: profile '%s' auto-saved with updated keys", S.profile_name)
            except Exception as save_exc:
                logger.warning("Migration: could not auto-save profile '%s': %s", S.profile_name, save_exc)

        invalidate_tooltip_cache()
        logger.info("Loaded profile '%s'", S.profile_name)
        return True
    except Exception as exc:
        logger.error("load_profile failed: %s", exc)
        return False


def snapshot_profile(name: str) -> dict | None:
    path = _PROFILES_DIR / f"{name}.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        fields, _ = _parse_profile_data(path, data)
        return fields
    except Exception as exc:
        logger.error("snapshot_profile failed for '%s': %s", name, exc)
        return None


def save_profile(path: Path | None = None) -> bool:
    resolved = path or (_PROFILES_DIR / f"{S.profile_name}.json" if S.profile_name else None)
    if not resolved:
        logger.warning("save_profile: called with no path and no active profile name")
        return False
    is_active = (resolved.stem == S.profile_name)

    if is_active and _PROFILES_DIR.exists():
        for other in _PROFILES_DIR.glob("*.json"):
            if other.resolve() == resolved.resolve():
                continue
            try:
                other_data = json.loads(other.read_text(encoding="utf-8"))
                if isinstance(other_data, dict) and other_data.get("is_default"):
                    other_data.pop("is_default")
                    _atomic_write(other, other_data)
            except (OSError, ValueError):
                pass

    data = {
        **({"is_default": True} if is_active else {}),
        "notes": S.notes,
        "mount_options": S.mount_options,
        "default_kernel": S.default_kernel,
        "kernels_to_install": S.kernels_to_install,
        "header": {k: {"inactive": v.get("inactive", False), "header_color": v.get("color", "#ffffff")}
                   for k, v in S.headers.items()},
        "system_manager_operations": S.system_manager_ops,
        "dotfiles": S.dotfiles,
        "basic_packages": S.basic_packages,
        "aur_packages": S.aur_packages,
        "specific_packages": sorted(
            S.specific_packages, key=lambda x: str(x.get("package", "") if isinstance(x, dict) else x).lower()),
        "ui_settings": S.ui,
        "user_shell": S.user_shell,
        "aur_helper": S.aur_helper,
        "firewall_config": S.firewall_config,
        "entries": sorted(
            S.entries,
            key=lambda e: (e.get("header", "").lower(), e.get("title", "").lower(), str(e.get("source", "")))
        )}
    try:
        _atomic_write(resolved, data)
        invalidate_tooltip_cache()
        return True
    except Exception as exc:
        logger.error("save_profile failed: %s", exc)
        return False


def list_profiles() -> list[str]:
    if not _PROFILES_DIR.exists():
        return []
    return sorted(p.stem for p in _PROFILES_DIR.glob("*.json")
                  if not p.stem.endswith(".history") and _PROFILE_RE.match(p.stem))


def startup_load() -> bool:
    default_path = None
    default_data = None
    other_profiles = []

    for name in list_profiles():
        p = _PROFILES_DIR / f"{name}.json"
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if data.get("is_default"):
                if default_path is None:
                    default_path = p
                    default_data = data
                else:
                    data.pop("is_default", None)
                    try:
                        _atomic_write(p, data)
                        logger.warning("Cleared duplicate is_default flag in '%s'", p.stem)
                    except OSError as exc:
                        logger.error("startup_load: could not clear duplicate in '%s': %s", p.stem, exc)
                    other_profiles.append(p)
            else:
                other_profiles.append(p)
        except Exception as exc:
            logger.error("startup_load: Error reading '%s': %s", p.stem, exc)

    if default_path and isinstance(default_data, dict):
        if _load_profile_from_data(default_path, default_data):
            return True
        logger.warning("startup_load: default profile '%s' failed to load, trying others", default_path.stem)
        try:
            default_data.pop("is_default", None)
            _atomic_write(default_path, default_data)
            logger.info("startup_load: cleared is_default from broken profile '%s'", default_path.stem)
        except OSError as exc:
            logger.error("startup_load: could not clear is_default from '%s': %s", default_path.stem, exc)

    for p in other_profiles:
        if load_profile(p):
            save_profile()
            return True
    return False
