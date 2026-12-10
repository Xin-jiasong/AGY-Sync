"""Windows path and Antigravity file URI utilities."""

from __future__ import annotations

import ctypes
import os
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, unquote


_DRIVE_URI_RE = re.compile(r"^file:///([a-zA-Z])(?::|%3[aA])(/.*)?$")
_LOG_LS_VER_RE = re.compile(r"Language server version:\s*([0-9]+\.[0-9]+\.[0-9A-Za-z._-]+)")
_LOG_MAIN_VER_RE = re.compile(r"Starting app \(v([0-9]+\.[0-9]+\.[0-9A-Za-z._-]+)\)")


@dataclass(frozen=True)
class AntigravityPaths:
    """Resolved local paths for an Antigravity installation and AGY-Sync state."""

    gemini_root: Path
    backup_root: Path

    @classmethod
    def default(cls) -> "AntigravityPaths":
        home = Path(os.environ.get("USERPROFILE") or str(Path.home()))
        return cls(
            gemini_root=home / ".gemini",
            backup_root=home / ".agy-sync" / "backups",
        )

    @property
    def agy_sync_home(self) -> Path:
        return self.backup_root.parent

    @property
    def settings_file(self) -> Path:
        return self.agy_sync_home / "settings.json"

    @property
    def antigravity_dir(self) -> Path:
        return self.gemini_root / "antigravity"

    @property
    def config_dir(self) -> Path:
        return self.gemini_root / "config"

    @property
    def projects_dir(self) -> Path:
        return self.config_dir / "projects"

    @property
    def conversations_dir(self) -> Path:
        return self.antigravity_dir / "conversations"

    @property
    def annotations_dir(self) -> Path:
        return self.antigravity_dir / "annotations"

    @property
    def brain_dir(self) -> Path:
        return self.antigravity_dir / "brain"

    @property
    def summaries_db(self) -> Path:
        return self.antigravity_dir / "conversation_summaries.db"

    @property
    def hub_summaries_pb(self) -> Path:
        return self.antigravity_dir / "agyhub_summaries_proto.pb"

    def conversation_db(self, conversation_id: str) -> Path:
        return self.conversations_dir / f"{conversation_id}.db"

    def annotation_file(self, conversation_id: str) -> Path:
        return self.annotations_dir / f"{conversation_id}.pbtxt"

    def brain_conv_dir(self, conversation_id: str) -> Path:
        return self.brain_dir / conversation_id


def windows_path_to_uris(local_path: str | Path) -> tuple[str, str]:
    """Convert a Windows directory path to Antigravity's two URI forms.

    Returns:
        (uri_plain, uri_encoded)
        - uri_plain:   file:///d:/data/Code/vsCode/Antigravity
        - uri_encoded: file:///d%3A/data/Code/vsCode/Antigravity
    """
    raw = str(local_path).strip().rstrip("\\/")
    # Normalize slashes
    raw = raw.replace("\\", "/")
    if len(raw) >= 2 and raw[1] == ":" and raw[0].isalpha():
        drive = raw[0].lower()
        rest = raw[2:]
        if not rest.startswith("/"):
            rest = "/" + rest
        # Encode path segments (keep '/')
        encoded_rest = quote(rest, safe="/")
        return f"file:///{drive}:{encoded_rest}", f"file:///{drive}%3A{encoded_rest}"
    raise ValueError(f"Unsupported Windows path (expected drive letter, e.g. D:\\...): {local_path!r}")


def uri_to_windows_path(uri: str) -> str:
    """Convert either Antigravity file URI form back to a clean Windows path."""
    m = _DRIVE_URI_RE.match(uri.strip())
    if not m:
        raise ValueError(f"Unsupported Windows file URI: {uri!r}")
    drive = m.group(1).upper()
    rest = unquote(m.group(2) or "")
    rest = rest.rstrip("/")
    win_rest = rest.replace("/", "\\")
    return f"{drive}:{win_rest}" if win_rest else f"{drive}:\\"


def normalize_windows_path_key(path_or_uri: str) -> str:
    """Return a canonical lowercase key for cross-device Windows path matching."""
    text = path_or_uri.strip()
    if text.lower().startswith("file:///"):
        text = uri_to_windows_path(text)
    normalized = text.replace("\\", "/").rstrip("/").lower()
    return normalized


def folder_basename(path_or_uri: str) -> str:
    """Extract the workspace folder name (used in FTS workspace column)."""
    text = path_or_uri.strip()
    if text.lower().startswith("file:///"):
        text = uri_to_windows_path(text)
    cleaned = text.rstrip("\\/")
    if not cleaned:
        return ""
    parts = re.split(r"[\\/]", cleaned)
    return parts[-1] if parts else cleaned


def _read_pe_file_version(exe_path: Path) -> str:
    """Read FileVersion / ProductVersion from a Windows PE executable using ctypes."""
    if os.name != "nt" or not exe_path.exists():
        return ""
    try:
        ver_dll = ctypes.windll.version
        size = ver_dll.GetFileVersionInfoSizeW(str(exe_path), None)
        if not size:
            return ""
        buf = ctypes.create_string_buffer(size)
        if not ver_dll.GetFileVersionInfoW(str(exe_path), 0, size, buf):
            return ""
        for sub in (
            r"\StringFileInfo\040904b0\FileVersion",
            r"\StringFileInfo\040904e4\FileVersion",
            r"\StringFileInfo\040904b0\ProductVersion",
        ):
            ptr = ctypes.c_void_p()
            ln = ctypes.c_uint()
            if ver_dll.VerQueryValueW(buf, sub, ctypes.byref(ptr), ctypes.byref(ln)) and ln.value > 1:
                val = ctypes.wstring_at(ptr.value, ln.value - 1).strip()
                if val:
                    # Normalize 4-part "2.39.0.0" to "2.39.0" if trailing .0
                    parts = val.split(".")
                    if len(parts) == 4 and parts[3] == "0":
                        val = ".".join(parts[:3])
                    return val
    except Exception:
        return ""
    return ""


def detect_antigravity_version() -> dict[str, str]:
    """Detect installed Antigravity client version on Windows (PE header -> logs fallback)."""
    local_app = os.environ.get("LOCALAPPDATA") or ""
    if local_app:
        exe = Path(local_app) / "Programs" / "antigravity" / "Antigravity.exe"
        ver = _read_pe_file_version(exe)
        if ver:
            return {"version": ver, "source": "exe_pe"}

    roaming_app = os.environ.get("APPDATA") or ""
    if roaming_app:
        logs_dir = Path(roaming_app) / "Antigravity" / "logs"
        for fname, regex in (
            ("language_server.log", _LOG_LS_VER_RE),
            ("main.log", _LOG_MAIN_VER_RE),
        ):
            lp = logs_dir / fname
            if lp.exists():
                try:
                    # Read tail 128 KB for speed
                    size = lp.stat().st_size
                    with lp.open("rb") as fh:
                        if size > 131072:
                            fh.seek(size - 131072)
                        tail = fh.read().decode("utf-8", errors="ignore")
                    matches = regex.findall(tail)
                    if matches:
                        return {"version": matches[-1], "source": f"log:{fname}"}
                except OSError:
                    continue

    return {"version": "", "source": "unknown"}
