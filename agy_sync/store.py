"""Core Antigravity local store: project discovery, workspace move, bundle export/import, diff."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import socket
import sqlite3
import tempfile
import uuid
import zipfile
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath
from typing import Any, Iterable

from . import __version__
from .paths import (
    AntigravityPaths,
    detect_antigravity_version,
    folder_basename,
    normalize_windows_path_key,
    uri_to_windows_path,
    windows_path_to_uris,
)
from .proto_wire import (
    ProtoWireError,
    decode_fields,
    extract_raw_summary_created_time,
    extract_raw_summary_fork_parent,
    extract_subagent_role,
    extract_trajectory_workspace_info,
    rewrite_raw_summary,
    rewrite_trajectory_metadata,
    upsert_agyhub_summaries,
)
from .safety import (
    SafetyError,
    assert_antigravity_closed,
    create_snapshot,
    restore_snapshot,
    validate_conversation_db_schema,
    validate_summaries_schema,
)


BUNDLE_FORMAT_VERSION = 1
SIDE_QUESTION_TRAJECTORY_TYPE = 22
_HASH_CACHE: dict[tuple[str, int, int], str] = {}
_FP_CACHE: dict[tuple[str, int, int], str] = {}
_SIDE_Q_CACHE: dict[tuple[str, int, int], dict[str, Any] | None] = {}
_ROLE_CACHE: dict[tuple[str, int, int], dict[str, str]] = {}
_ANNOT_TITLE_RE = re.compile(r'title\s*:\s*"((?:\\.|[^"\\])*)"')
_USER_REQ_PREVIEW_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)


class StoreError(RuntimeError):
    """Raised on logical errors in local store or bundle operations."""


@dataclass
class ProjectInfo:
    id: str
    name: str
    folder_uri: str
    local_path: str
    path_key: str
    folder_name: str
    exists_on_disk: bool
    folder_uris: list[str] = None  # type: ignore[assignment]
    local_paths: list[str] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.folder_uris is None:
            self.folder_uris = [self.folder_uri] if self.folder_uri else []
        if self.local_paths is None:
            self.local_paths = [self.local_path] if self.local_path else []

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _target_uris_for_project(target: ProjectInfo) -> tuple[str, str, list[str], list[str]]:
    """Return (primary_plain, primary_encoded, extra_plains, all_encoded_uris) for a project."""
    raw_paths = target.local_paths or [target.local_path]
    plains: list[str] = []
    encodeds: list[str] = []
    for lp in raw_paths:
        p_uri, e_uri = windows_path_to_uris(lp)
        if e_uri not in encodeds:
            plains.append(p_uri)
            encodeds.append(e_uri)
    return plains[0], encodeds[0], plains[1:], encodeds


def _sha256_file(path: Path) -> str:
    if not path.exists():
        return ""
    st = path.stat()
    cache_key = (str(path), st.st_mtime_ns, st.st_size)
    cached = _HASH_CACHE.get(cache_key)
    if cached:
        return cached
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(262144), b""):
            h.update(chunk)
    digest = h.hexdigest()
    _HASH_CACHE[cache_key] = digest
    return digest


def _logical_content_fingerprint(db_path: Path) -> str:
    """Compute a project_id-independent fingerprint from trajectory_meta and steps table.

    Remains identical across devices even after project_id is remapped in trajectory_metadata_blob.
    """
    if not db_path.exists():
        return ""
    st = db_path.stat()
    cache_key = (str(db_path), st.st_mtime_ns, st.st_size)
    cached = _FP_CACHE.get(cache_key)
    if cached:
        return cached
    try:
        con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
        try:
            h = hashlib.sha256()
            tmeta = con.execute("SELECT trajectory_id, cascade_id FROM trajectory_meta ORDER BY trajectory_id").fetchall()
            h.update(json.dumps(tmeta).encode("utf-8"))
            cnt, max_idx = con.execute("SELECT COUNT(*), COALESCE(MAX(idx), -1) FROM steps").fetchone()
            h.update(f"|steps:{cnt}:{max_idx}|".encode("utf-8"))
            if max_idx >= 0:
                last_row = con.execute("SELECT step_payload FROM steps WHERE idx = ?", (max_idx,)).fetchone()
                if last_row and isinstance(last_row[0], bytes):
                    h.update(last_row[0])
            fp = h.hexdigest()[:32]
        finally:
            con.close()
    except Exception:
        fp = ""
    _FP_CACHE[cache_key] = fp
    return fp


def _dir_size(path: Path) -> int:
    if not path.exists():
        return 0
    total = 0
    for root, _, files in os.walk(path):
        for fname in files:
            try:
                total += os.path.getsize(os.path.join(root, fname))
            except OSError:
                pass
    return total


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex[:8]}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, target)


def _encode_cell(val: Any) -> Any:
    if isinstance(val, bytes):
        return {"__b64__": base64.b64encode(val).decode("ascii")}
    return val


def _decode_cell(val: Any) -> Any:
    if isinstance(val, dict) and set(val.keys()) == {"__b64__"}:
        return base64.b64decode(val["__b64__"])
    return val


def _parse_annotation_flags(path: Path) -> dict[str, Any]:
    flags = {"archived": False, "pinned": False, "starred": False, "custom_title": ""}
    if not path.exists():
        return flags
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return flags
    m = _ANNOT_TITLE_RE.search(text)
    if m:
        try:
            flags["custom_title"] = json.loads(f'"{m.group(1)}"')
        except Exception:
            flags["custom_title"] = m.group(1)
    if re.search(r"\barchived\s*:\s*true\b", text):
        flags["archived"] = True
    if re.search(r"\bpinned\s*:\s*true\b", text):
        flags["pinned"] = True
    if re.search(r"\bstarred\s*:\s*true\b", text):
        flags["starred"] = True
    return flags


def list_projects(paths: AntigravityPaths) -> list[ProjectInfo]:
    """Load all non-sidecar workspace projects from config/projects/*.json."""
    if not paths.projects_dir.exists():
        return []
    projects: list[ProjectInfo] = []
    for pfile in sorted(paths.projects_dir.glob("*.json")):
        try:
            data = json.loads(pfile.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(data, dict) or data.get("sidecar"):
            continue
        resources = (data.get("projectResources") or {}).get("resources") or []
        all_uris: list[str] = []
        all_paths: list[str] = []
        for r in resources:
            if isinstance(r, dict) and r.get("folderUri"):
                u = str(r["folderUri"])
                try:
                    lp = uri_to_windows_path(u)
                except ValueError:
                    continue
                if u not in all_uris:
                    all_uris.append(u)
                    all_paths.append(lp)
        if not all_uris:
            continue
        folder_uri = all_uris[0]
        local_path = all_paths[0]
        path_key = normalize_windows_path_key(local_path)
        projects.append(
            ProjectInfo(
                id=str(data.get("id") or pfile.stem),
                name=str(data.get("name") or folder_basename(local_path)),
                folder_uri=folder_uri,
                local_path=local_path,
                path_key=path_key,
                folder_name=folder_basename(local_path),
                exists_on_disk=Path(local_path).exists(),
                folder_uris=all_uris,
                local_paths=all_paths,
            )
        )
    projects.sort(key=lambda p: (p.name.lower(), p.local_path.lower()))
    return projects


def register_project(
    paths: AntigravityPaths,
    local_path: str,
    name: str | None = None,
) -> tuple[ProjectInfo, Path]:
    """Register a Windows directory as an Antigravity project in config/projects/."""
    _, uri_encoded = windows_path_to_uris(local_path)
    clean_path = uri_to_windows_path(uri_encoded)
    path_key = normalize_windows_path_key(clean_path)

    for existing in list_projects(paths):
        if existing.path_key == path_key:
            return existing, paths.projects_dir / f"{existing.id}.json"

    proj_id = str(uuid.uuid4())
    proj_name = (name or folder_basename(clean_path)).strip() or folder_basename(clean_path)
    payload = {
        "id": proj_id,
        "name": proj_name,
        "projectResources": {"resources": [{"folderUri": uri_encoded}]},
        "permissionGrants": {"v2Migrated": True},
        "settings": {},
        "isWorkspaceOnly": False,
    }
    paths.projects_dir.mkdir(parents=True, exist_ok=True)
    proj_file = paths.projects_dir / f"{proj_id}.json"
    _atomic_write_bytes(
        proj_file,
        (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
    )
    info = ProjectInfo(
        id=proj_id,
        name=proj_name,
        folder_uri=uri_encoded,
        local_path=clean_path,
        path_key=path_key,
        folder_name=folder_basename(clean_path),
        exists_on_disk=Path(clean_path).exists(),
    )
    return info, proj_file


def _read_subagent_role_cached(db_path: Path) -> dict[str, str]:
    if not db_path.exists():
        return {"agent_type": "", "role_name": ""}
    st = db_path.stat()
    key = (str(db_path), st.st_mtime_ns, st.st_size)
    cached = _ROLE_CACHE.get(key)
    if cached is not None:
        return cached
    info = {"agent_type": "", "role_name": ""}
    try:
        con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
        try:
            row = con.execute("SELECT data FROM trajectory_metadata_blob WHERE id='main'").fetchone()
            if row and row[0]:
                info = extract_subagent_role(row[0])
        finally:
            con.close()
    except Exception:
        pass
    _ROLE_CACHE[key] = info
    return info


def _extract_side_question_preview(paths: AntigravityPaths, cid: str) -> tuple[str, str, int]:
    """Read first user prompt preview, latest timestamp, and line count from a side-question transcript."""
    logs_dir = paths.brain_conv_dir(cid) / ".system_generated" / "logs"
    tp = logs_dir / "transcript_full.jsonl"
    if not tp.exists():
        tp = logs_dir / "transcript.jsonl"
    if not tp.exists():
        return "", "", 0
    preview = ""
    last_ts = ""
    turn_cnt = 0
    try:
        with tp.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if obj.get("created_at"):
                    last_ts = str(obj["created_at"])
                if obj.get("type") == "USER_INPUT":
                    turn_cnt += 1
                    if not preview:
                        raw = str(obj.get("content") or "")
                        m = _USER_REQ_PREVIEW_RE.search(raw)
                        text = m.group(1) if m else raw
                        text = re.sub(r"\s+", " ", text).strip()
                        preview = text[:60] + ("…" if len(text) > 60 else "")
    except OSError:
        pass
    return preview, last_ts, turn_cnt


def scan_side_questions(
    paths: AntigravityPaths,
    known_summary_ids: set[str] | None = None,
    include_hashes: bool = False,
) -> list[dict[str, Any]]:
    """Scan conversations/*.db not in conversation_summaries.db for /btw side-questions (trajectory_type=22)."""
    if not paths.conversations_dir.exists():
        return []
    if known_summary_ids is None:
        known_summary_ids = set()
        if paths.summaries_db.exists():
            scon = sqlite3.connect(f"file:{paths.summaries_db.as_posix()}?mode=ro", uri=True)
            try:
                known_summary_ids = {
                    r[0] for r in scon.execute("SELECT conversation_id FROM conversation_summaries").fetchall()
                }
            finally:
                scon.close()

    results: list[dict[str, Any]] = []
    for db_path in sorted(paths.conversations_dir.glob("*.db")):
        cid = db_path.stem
        if cid in known_summary_ids:
            continue
        try:
            st = db_path.stat()
        except OSError:
            continue
        cache_key = (str(db_path), st.st_mtime_ns, st.st_size)
        if cache_key in _SIDE_Q_CACHE:
            cached = _SIDE_Q_CACHE[cache_key]
            if cached is not None:
                item = dict(cached)
                if include_hashes:
                    item["db_sha256"] = _sha256_file(db_path)
                    item["content_fingerprint"] = _logical_content_fingerprint(db_path)
                results.append(item)
            continue

        entry: dict[str, Any] | None = None
        try:
            con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
            try:
                tm = con.execute(
                    "SELECT trajectory_type FROM trajectory_meta LIMIT 1"
                ).fetchone()
                if tm and int(tm[0] or 0) == SIDE_QUESTION_TRAJECTORY_TYPE:
                    # Find immediate parent conversation from parent_references (last field 6 != cid)
                    parent_id = ""
                    preferred_parent = ""
                    for (pdata,) in con.execute("SELECT data FROM parent_references ORDER BY idx ASC").fetchall():
                        if not pdata:
                            continue
                        for f in decode_fields(pdata):
                            if f.field_number == 6 and f.wire_type == 2:
                                ref_cid = f.payload.decode("utf-8", errors="ignore").strip()
                                if ref_cid and ref_cid != cid:
                                    parent_id = ref_cid
                                    if ref_cid in known_summary_ids:
                                        preferred_parent = ref_cid
                    resolved_parent = preferred_parent or parent_id

                    step_cnt = int(con.execute("SELECT COUNT(*) FROM steps").fetchone()[0] or 0)
                    mb = con.execute("SELECT data FROM trajectory_metadata_blob WHERE id='main'").fetchone()
                    ws_info = extract_trajectory_workspace_info(mb[0]) if (mb and mb[0]) else {}
                    uri_enc = ws_info.get("uri_encoded", "")
                    local_path = ""
                    if uri_enc:
                        try:
                            local_path = uri_to_windows_path(uri_enc)
                        except ValueError:
                            local_path = uri_enc

                    preview, last_ts, turn_cnt = _extract_side_question_preview(paths, cid)
                    if not last_ts:
                        last_ts = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat()
                    bdir = paths.brain_conv_dir(cid)
                    entry = {
                        "conversation_id": cid,
                        "parent_conversation_id": resolved_parent,
                        "child_type": "side_question",
                        "title": preview or f"侧边提问 ({cid[:8]})",
                        "agent_name": "btw",
                        "role_name": "侧边提问 (/btw)",
                        "step_count": step_cnt,
                        "turn_count": turn_cnt,
                        "last_modified_time": last_ts,
                        "project_id": ws_info.get("project_id", ""),
                        "folder_uri": uri_enc,
                        "local_path": local_path,
                        "path_key": normalize_windows_path_key(local_path) if local_path else "",
                        "db_size": st.st_size,
                        "brain_size": _dir_size(bdir) if bdir.exists() else 0,
                        "has_db": True,
                        "has_brain": bdir.exists(),
                        "db_sha256": "",
                        "content_fingerprint": "",
                    }
            finally:
                con.close()
        except Exception:
            entry = None

        _SIDE_Q_CACHE[cache_key] = entry
        if entry is not None:
            item = dict(entry)
            if include_hashes:
                item["db_sha256"] = _sha256_file(db_path)
                item["content_fingerprint"] = _logical_content_fingerprint(db_path)
            results.append(item)

    results.sort(key=lambda x: x.get("last_modified_time") or "", reverse=True)
    return results


def list_conversations(paths: AntigravityPaths, include_hashes: bool = True) -> list[dict[str, Any]]:
    """Read-only scan of all Antigravity conversations, including Fork parents, SubAgents & /btw side-questions."""
    if not paths.summaries_db.exists():
        return []

    projects = list_projects(paths)
    proj_by_id = {p.id: p for p in projects}

    con = sqlite3.connect(f"file:{paths.summaries_db.as_posix()}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute(
            """
            SELECT conversation_id, title, preview, step_count, last_modified_time,
                   workspace_uris, status, project_id, agent_name, parent_conversation_id,
                   nesting_depth, group_id, raw_summary
            FROM conversation_summaries
            ORDER BY last_modified_time DESC
            """
        ).fetchall()
    finally:
        con.close()

    summary_ids = {r["conversation_id"] for r in rows}
    side_questions = scan_side_questions(
        paths, known_summary_ids=summary_ids, include_hashes=include_hashes
    )

    subagent_children_map: dict[str, list[dict[str, Any]]] = {}
    side_q_children_map: dict[str, list[dict[str, Any]]] = {}
    for sq in side_questions:
        pid = sq.get("parent_conversation_id") or ""
        if pid:
            side_q_children_map.setdefault(pid, []).append(
                {
                    "conversation_id": sq["conversation_id"],
                    "child_type": "side_question",
                    "title": sq["title"],
                    "agent_name": "btw",
                    "role_name": "侧边提问 (/btw)",
                    "step_count": sq["step_count"],
                    "turn_count": sq["turn_count"],
                    "last_modified_time": sq["last_modified_time"],
                    "db_size": sq["db_size"],
                    "brain_size": sq["brain_size"],
                    "db_sha256": sq.get("db_sha256", ""),
                    "content_fingerprint": sq.get("content_fingerprint", ""),
                }
            )

    # First pass: collect SubAgent metadata for children attachment
    subagent_meta_by_id: dict[str, dict[str, Any]] = {}
    for r in rows:
        cid = r["conversation_id"]
        parent = r["parent_conversation_id"] or ""
        is_sub = bool(parent or int(r["nesting_depth"] or 0) > 0)
        if is_sub:
            cdb = paths.conversation_db(cid)
            bdir = paths.brain_conv_dir(cid)
            role_info = _read_subagent_role_cached(cdb)
            agent_name = r["agent_name"] or role_info["agent_type"] or "subagent"
            role_name = role_info["role_name"]
            display_title = (
                r["title"]
                or (f"{agent_name} · {role_name}" if role_name else f"SubAgent ({agent_name})")
            )
            child_entry = {
                "conversation_id": cid,
                "child_type": "subagent",
                "title": display_title,
                "agent_name": agent_name,
                "role_name": role_name,
                "step_count": int(r["step_count"] or 0),
                "turn_count": 0,
                "last_modified_time": str(r["last_modified_time"] or ""),
                "db_size": cdb.stat().st_size if cdb.exists() else 0,
                "brain_size": _dir_size(bdir) if bdir.exists() else 0,
                "db_sha256": _sha256_file(cdb) if (include_hashes and cdb.exists()) else "",
                "content_fingerprint": _logical_content_fingerprint(cdb) if (include_hashes and cdb.exists()) else "",
            }
            subagent_meta_by_id[cid] = child_entry
            if parent:
                subagent_children_map.setdefault(parent, []).append(child_entry)

    result: list[dict[str, Any]] = []
    for r in rows:
        cid = r["conversation_id"]
        try:
            uris = json.loads(r["workspace_uris"] or "[]")
            if not isinstance(uris, list):
                uris = []
        except Exception:
            uris = []
        primary_uri = uris[0] if uris else ""
        local_path = ""
        path_key = ""
        if primary_uri:
            try:
                local_path = uri_to_windows_path(primary_uri)
                path_key = normalize_windows_path_key(local_path)
            except ValueError:
                local_path = primary_uri

        proj = proj_by_id.get(r["project_id"] or "")
        if not local_path and proj:
            local_path = proj.local_path
            path_key = proj.path_key

        cdb = paths.conversation_db(cid)
        bdir = paths.brain_conv_dir(cid)
        afile = paths.annotation_file(cid)
        flags = _parse_annotation_flags(afile)

        db_size = cdb.stat().st_size if cdb.exists() else 0
        brain_size = _dir_size(bdir) if bdir.exists() else 0

        is_sub = cid in subagent_meta_by_id
        sub_info = subagent_meta_by_id.get(cid)
        sub_children = subagent_children_map.get(cid, [])
        sq_children = side_q_children_map.get(cid, [])
        all_children = sorted(
            [*sub_children, *sq_children],
            key=lambda x: x.get("last_modified_time") or "",
            reverse=True,
        )

        title = (
            flags["custom_title"]
            or r["title"]
            or r["preview"]
            or (sub_info["title"] if sub_info else "(无标题对话)")
        )

        last_mod_str = str(r["last_modified_time"] or "")
        created_str = extract_raw_summary_created_time(r["raw_summary"]) or last_mod_str

        result.append(
            {
                "conversation_id": cid,
                "title": title,
                "preview": r["preview"] or "",
                "step_count": int(r["step_count"] or 0),
                "last_modified_time": last_mod_str,
                "created_time": created_str,
                "workspace_uris": uris,
                "folder_uri": primary_uri or (proj.folder_uri if proj else ""),
                "local_path": local_path,
                "path_key": path_key,
                "project_id": r["project_id"] or "",
                "project_name": proj.name if proj else (folder_basename(local_path) if local_path else "未绑定项目"),
                "agent_name": r["agent_name"] or (sub_info["agent_name"] if sub_info else ""),
                "parent_conversation_id": r["parent_conversation_id"] or "",
                "nesting_depth": int(r["nesting_depth"] or 0),
                "is_subagent": is_sub,
                "fork_parent_id": extract_raw_summary_fork_parent(r["raw_summary"]),
                "children": all_children,
                "child_ids": [c["conversation_id"] for c in all_children],
                "subagent_ids": [c["conversation_id"] for c in sub_children],
                "side_question_ids": [c["conversation_id"] for c in sq_children],
                "subagent_count": len(sub_children),
                "side_question_count": len(sq_children),
                "status": r["status"] or "",
                "archived": flags["archived"],
                "pinned": flags["pinned"],
                "starred": flags["starred"],
                "has_db": cdb.exists(),
                "has_brain": bdir.exists(),
                "has_annotation": afile.exists(),
                "db_size": db_size,
                "brain_size": brain_size,
                "db_sha256": _sha256_file(cdb) if (include_hashes and cdb.exists()) else "",
                "content_fingerprint": _logical_content_fingerprint(cdb) if (include_hashes and cdb.exists()) else "",
            }
        )
    return result


def expand_with_children(
    paths: AntigravityPaths,
    conversation_ids: Iterable[str],
    include_children: bool = True,
) -> list[str]:
    """Expand requested conversation IDs to include descendant subagent conversations."""
    ordered = list(dict.fromkeys(conversation_ids))
    if not include_children or not paths.summaries_db.exists():
        return ordered

    con = sqlite3.connect(f"file:{paths.summaries_db.as_posix()}?mode=ro", uri=True)
    try:
        rows = con.execute(
            "SELECT conversation_id, parent_conversation_id FROM conversation_summaries WHERE parent_conversation_id != ''"
        ).fetchall()
    finally:
        con.close()

    by_parent: dict[str, list[str]] = {}
    for cid, pid in rows:
        by_parent.setdefault(pid, []).append(cid)

    seen = set(ordered)
    queue = list(ordered)
    while queue:
        cur = queue.pop(0)
        for child in by_parent.get(cur, []):
            if child not in seen:
                seen.add(child)
                ordered.append(child)
                queue.append(child)
    return ordered


def _precompute_conv_db_blob(
    db_path: Path,
    uri_plain: str,
    uri_encoded: str,
    project_id: str,
    *,
    extra_plain_uris: Iterable[str] = (),
) -> bytes:
    """Read-only validate and pre-compute rewritten trajectory_metadata_blob without touching disk."""
    validate_conversation_db_schema(db_path)
    con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    try:
        row = con.execute(
            "SELECT data FROM trajectory_metadata_blob WHERE id='main'"
        ).fetchone()
        if not row or not row[0]:
            raise StoreError(f"{db_path.name} 缺少 trajectory_metadata_blob(id='main')")
        return rewrite_trajectory_metadata(
            row[0],
            uri_plain,
            uri_encoded,
            project_id,
            extra_plain_uris=extra_plain_uris,
            strict_fingerprint=True,
        )
    finally:
        con.close()


def _write_conv_db_blob(db_path: Path, new_blob: bytes) -> None:
    con = sqlite3.connect(str(db_path))
    try:
        con.execute(
            "UPDATE trajectory_metadata_blob SET data = ? WHERE id = 'main'",
            (new_blob,),
        )
        con.commit()
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        con.close()


def _remove_wal_sidecars(db_path: Path) -> None:
    for suffix in ("-wal", "-shm"):
        side = db_path.with_name(db_path.name + suffix)
        if side.exists():
            try:
                side.unlink()
            except OSError:
                pass


def move_conversations(
    paths: AntigravityPaths,
    conversation_ids: list[str],
    target_project_id: str,
    *,
    include_children: bool = True,
    skip_process_check: bool = False,
) -> dict[str, Any]:
    """Move selected local conversations to another registered local workspace/project.

    Uses a two-phase commit pattern:
      Phase 1 (read-only): pre-computes and fingerprint-validates ALL DB blobs, raw_summary blobs,
                           and agyhub_summaries_proto.pb in memory before modifying any file.
      Phase 2 (write):     creates a snapshot and writes all three stores; any failure triggers
                           automatic snapshot rollback so no partial inconsistent state remains.
    """
    if not conversation_ids:
        raise StoreError("请至少选择一条对话。")

    assert_antigravity_closed(skip_process_check=skip_process_check)
    validate_summaries_schema(paths)

    projects = {p.id: p for p in list_projects(paths)}
    target = projects.get(target_project_id)
    if not target:
        raise StoreError(f"目标工作区不存在: {target_project_id}")

    uri_plain, uri_encoded, extra_plains, all_encoded_uris = _target_uris_for_project(target)
    expanded_ids = expand_with_children(paths, conversation_ids, include_children=include_children)

    # Phase 1: Pure read-only pre-computation & validation (zero writes!)
    target_uris_json = json.dumps(all_encoded_uris)
    con_ro = sqlite3.connect(f"file:{paths.summaries_db.as_posix()}?mode=ro", uri=True)
    con_ro.row_factory = sqlite3.Row
    try:
        current_rows = {
            r["conversation_id"]: r
            for r in con_ro.execute(
                "SELECT conversation_id, project_id, workspace_uris, raw_summary FROM conversation_summaries"
            ).fetchall()
        }
    finally:
        con_ro.close()

    target_ids: list[str] = []
    skipped_ids: list[str] = []
    for cid in expanded_ids:
        crow = current_rows.get(cid)
        if crow and (crow["project_id"] or "") == target.id and (crow["workspace_uris"] or "") == target_uris_json:
            skipped_ids.append(cid)
        else:
            target_ids.append(cid)

    if not target_ids:
        raise StoreError(f"所选对话均已在目标工作区「{target.name}」中，无需迁移。")

    # Also collect any /btw side-questions (trajectory_type=22) attached to target_ids
    side_q_ids: list[str] = []
    if include_children:
        target_set = set(target_ids)
        for sq in scan_side_questions(paths, known_summary_ids=set(current_rows.keys())):
            if sq.get("parent_conversation_id") in target_set:
                side_q_ids.append(sq["conversation_id"])

    prepared_db_blobs: dict[str, bytes] = {}
    prepared_raw_summaries: dict[str, bytes | None] = {}
    hub_updates: dict[str, bytes] = {}

    for cid in target_ids:
        prepared_db_blobs[cid] = _precompute_conv_db_blob(
            paths.conversation_db(cid),
            uri_plain,
            uri_encoded,
            target.id,
            extra_plain_uris=extra_plains,
        )
        crow = current_rows.get(cid)
        if not crow:
            raise StoreError(f"conversation_summaries.db 中未找到对话 {cid}")
        raw_blob = crow["raw_summary"]
        if raw_blob:
            new_raw = rewrite_raw_summary(
                raw_blob,
                uri_plain,
                uri_encoded,
                target.id,
                extra_plain_uris=extra_plains,
                strict_fingerprint=True,
            )
            prepared_raw_summaries[cid] = new_raw
            hub_updates[cid] = new_raw
        else:
            prepared_raw_summaries[cid] = raw_blob

    prepared_side_q_blobs: dict[str, bytes] = {}
    for sq_id in side_q_ids:
        prepared_side_q_blobs[sq_id] = _precompute_conv_db_blob(
            paths.conversation_db(sq_id),
            uri_plain,
            uri_encoded,
            target.id,
            extra_plain_uris=extra_plains,
        )

    prepared_hub_bytes: bytes | None = None
    if hub_updates:
        old_pb = paths.hub_summaries_pb.read_bytes() if paths.hub_summaries_pb.exists() else b""
        prepared_hub_bytes = upsert_agyhub_summaries(old_pb, hub_updates)

    # Phase 2: Create disambiguated snapshot and write atomically with auto-rollback on error
    short_proj_name = "".join(c if c.isalnum() or c in "-_" else "_" for c in target.name)[:32]
    side_q_extra_files: list[Path] = []
    for sq_id in side_q_ids:
        sq_db = paths.conversation_db(sq_id)
        side_q_extra_files.extend(
            [
                sq_db,
                sq_db.with_name(sq_db.name + "-wal"),
                sq_db.with_name(sq_db.name + "-shm"),
            ]
        )
    snapshot = create_snapshot(
        paths,
        action=f"move_to_{short_proj_name}_{target.id[:8]}",
        conversation_ids=target_ids,
        extra_files=side_q_extra_files,
        include_brain=False,
        details=f"目标工作区: {target.name} ({target.id[:8]}) — {target.local_path}",
    )

    try:
        # 1. Write pre-computed trajectory blobs into each conversation's .db (plus side-questions)
        for cid in target_ids:
            _write_conv_db_blob(paths.conversation_db(cid), prepared_db_blobs[cid])
        for sq_id, sq_blob in prepared_side_q_blobs.items():
            _write_conv_db_blob(paths.conversation_db(sq_id), sq_blob)

        # 2. Update conversation_summaries.db (summaries table + FTS5 metadata row) in a single transaction
        con = sqlite3.connect(str(paths.summaries_db))
        con.row_factory = sqlite3.Row
        try:
            fts_cols = [r[1] for r in con.execute("PRAGMA table_info(conversations_fts)").fetchall()]
            with con:
                for cid in target_ids:
                    con.execute(
                        """
                        UPDATE conversation_summaries
                        SET workspace_uris = ?, project_id = ?, raw_summary = ?
                        WHERE conversation_id = ?
                        """,
                        (target_uris_json, target.id, prepared_raw_summaries[cid], cid),
                    )

                    meta_fts = con.execute(
                        "SELECT * FROM conversations_fts WHERE conversation_id = ? AND chunk_index = -1",
                        (cid,),
                    ).fetchall()
                    if meta_fts:
                        updated_rows = []
                        for frow in meta_fts:
                            row_dict = dict(frow)
                            row_dict["workspace"] = target.folder_name
                            row_dict["project"] = target.name
                            updated_rows.append(row_dict)
                        con.execute(
                            "DELETE FROM conversations_fts WHERE conversation_id = ? AND chunk_index = -1",
                            (cid,),
                        )
                        col_sql = ", ".join(f'"{c}"' for c in fts_cols)
                        placeholders = ", ".join("?" for _ in fts_cols)
                        for rd in updated_rows:
                            con.execute(
                                f"INSERT INTO conversations_fts ({col_sql}) VALUES ({placeholders})",
                                [rd.get(c, "") for c in fts_cols],
                            )
            con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            con.close()

        # 3. Write pre-computed agyhub_summaries_proto.pb atomically
        if prepared_hub_bytes is not None:
            _atomic_write_bytes(paths.hub_summaries_pb, prepared_hub_bytes)
    except Exception as exc:
        try:
            restore_snapshot(
                paths,
                snapshot["snapshot_id"],
                mode="full",
                create_safety_backup=False,
                skip_process_check=True,
            )
        except Exception as rb_exc:
            raise StoreError(
                f"迁移写入失败（{exc}），且自动回滚失败（{rb_exc}）。请手动使用快照 {snapshot['snapshot_id']} 恢复。"
            ) from exc
        raise StoreError(
            f"迁移写入中途失败，已自动回滚至操作前状态（快照 {snapshot['snapshot_id']}）: {exc}"
        ) from exc

    return {
        "moved_ids": target_ids,
        "moved_side_question_ids": side_q_ids,
        "skipped_ids": skipped_ids,
        "target_project": target.to_dict(),
        "snapshot_id": snapshot["snapshot_id"],
    }


def _copy_sqlite_clean(src_db: Path, dst_db: Path) -> None:
    """Create a clean, self-contained SQLite copy with WAL merged via backup API."""
    src_con = sqlite3.connect(f"file:{src_db.as_posix()}?mode=ro", uri=True)
    dst_con = sqlite3.connect(str(dst_db))
    try:
        src_con.backup(dst_con)
    finally:
        dst_con.close()
        src_con.close()


def export_bundle(
    paths: AntigravityPaths,
    conversation_ids: list[str],
    output_zip: Path,
    *,
    include_children: bool = True,
    include_side_questions: bool = True,
    side_question_ids: list[str] | None = None,
    device_name: str | None = None,
    skip_process_check: bool = False,
) -> dict[str, Any]:
    """Export selected conversations (and/or explicit /btw side-questions) into an .agysync.zip archive."""
    explicit_sq_ids = list(dict.fromkeys(side_question_ids)) if side_question_ids is not None else None
    if not conversation_ids and not explicit_sq_ids:
        raise StoreError("请至少选择一条要导出的对话。")

    assert_antigravity_closed(skip_process_check=skip_process_check)
    validate_summaries_schema(paths)

    target_ids = (
        expand_with_children(paths, conversation_ids, include_children=include_children)
        if conversation_ids
        else []
    )
    projects = {p.id: p for p in list_projects(paths)}

    side_q_entries: list[dict[str, Any]] = []
    if explicit_sq_ids is not None:
        if explicit_sq_ids:
            all_sqs = {sq["conversation_id"]: sq for sq in scan_side_questions(paths)}
            for sid in explicit_sq_ids:
                if sid not in all_sqs:
                    raise StoreError(f"未找到指定的侧边提问对话: {sid}")
                side_q_entries.append(all_sqs[sid])
    elif include_children and include_side_questions and target_ids:
        target_set = set(target_ids)
        for sq in scan_side_questions(paths):
            if sq.get("parent_conversation_id") in target_set:
                side_q_entries.append(sq)

    con = sqlite3.connect(f"file:{paths.summaries_db.as_posix()}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        summary_cols = [r[1] for r in con.execute("PRAGMA table_info(conversation_summaries)").fetchall()]
        fts_cols = [r[1] for r in con.execute("PRAGMA table_info(conversations_fts)").fetchall()]

        manifest_convs: list[dict[str, Any]] = []
        with tempfile.TemporaryDirectory(prefix="agysync_exp_") as tmpdir:
            tmp_root = Path(tmpdir)
            output_zip.parent.mkdir(parents=True, exist_ok=True)
            tmp_zip = output_zip.with_name(f".{output_zip.name}.{uuid.uuid4().hex[:8]}.tmp")

            with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
                for cid in target_ids:
                    cdb = paths.conversation_db(cid)
                    validate_conversation_db_schema(cdb)

                    srow = con.execute(
                        "SELECT * FROM conversation_summaries WHERE conversation_id = ?",
                        (cid,),
                    ).fetchone()
                    if not srow:
                        raise StoreError(f"conversation_summaries.db 缺少对话 {cid}")

                    sdict = {c: _encode_cell(srow[c]) for c in summary_cols}
                    fts_rows = [
                        {c: _encode_cell(fr[c]) for c in fts_cols}
                        for fr in con.execute(
                            "SELECT * FROM conversations_fts WHERE conversation_id = ?",
                            (cid,),
                        ).fetchall()
                    ]
                    parent_rows = [
                        {"conversation_id": pr[0], "parent_id": pr[1]}
                        for pr in con.execute(
                            "SELECT conversation_id, parent_id FROM conversation_parents WHERE conversation_id = ?",
                            (cid,),
                        ).fetchall()
                    ]

                    # Clean SQLite backup for this conversation
                    clean_db = tmp_root / f"{cid}.db"
                    _copy_sqlite_clean(cdb, clean_db)
                    db_sha = _sha256_file(clean_db)
                    content_fp = _logical_content_fingerprint(clean_db)
                    zf.write(clean_db, arcname=f"conversations/{cid}.db")

                    # Annotation
                    afile = paths.annotation_file(cid)
                    has_ann = afile.exists()
                    if has_ann:
                        zf.write(afile, arcname=f"annotations/{cid}.pbtxt")

                    # Brain directory
                    bdir = paths.brain_conv_dir(cid)
                    brain_count = 0
                    if bdir.exists():
                        for root, _, files in os.walk(bdir):
                            for fname in files:
                                full = Path(root) / fname
                                rel = full.relative_to(bdir).as_posix()
                                zf.write(full, arcname=f"brain/{cid}/{rel}")
                                brain_count += 1

                    # Resolve source workspace info
                    try:
                        uris = json.loads(srow["workspace_uris"] or "[]")
                    except Exception:
                        uris = []
                    src_proj = projects.get(srow["project_id"] or "")
                    src_uris = uris if uris else (src_proj.folder_uris if src_proj else [])
                    src_uri = src_uris[0] if src_uris else ""
                    src_local_paths: list[str] = []
                    for u in src_uris:
                        try:
                            src_local_paths.append(uri_to_windows_path(u))
                        except ValueError:
                            pass
                    src_local_path = src_local_paths[0] if src_local_paths else src_uri
                    src_path_key = normalize_windows_path_key(src_local_path) if src_local_paths else ""

                    flags = _parse_annotation_flags(afile)
                    manifest_convs.append(
                        {
                            "conversation_id": cid,
                            "title": flags["custom_title"] or srow["title"] or srow["preview"] or "(无标题对话)",
                            "step_count": int(srow["step_count"] or 0),
                            "last_modified_time": str(srow["last_modified_time"] or ""),
                            "db_sha256": db_sha,
                            "content_fingerprint": content_fp,
                            "source_project_id": srow["project_id"] or "",
                            "source_project_name": src_proj.name if src_proj else folder_basename(src_local_path),
                            "source_folder_uri": src_uri,
                            "source_folder_uris": src_uris,
                            "source_local_path": src_local_path,
                            "source_local_paths": src_local_paths,
                            "source_path_key": src_path_key,
                            "has_annotation": has_ann,
                            "brain_file_count": brain_count,
                            "summary_row": sdict,
                            "fts_rows": fts_rows,
                            "parent_rows": parent_rows,
                        }
                    )

                manifest_side_qs: list[dict[str, Any]] = []
                for sq in side_q_entries:
                    sq_id = sq["conversation_id"]
                    sq_db = paths.conversation_db(sq_id)
                    if not sq_db.exists():
                        continue
                    validate_conversation_db_schema(sq_db)
                    clean_sq_db = tmp_root / f"{sq_id}.db"
                    _copy_sqlite_clean(sq_db, clean_sq_db)
                    zf.write(clean_sq_db, arcname=f"conversations/{sq_id}.db")
                    sq_bdir = paths.brain_conv_dir(sq_id)
                    sq_bcount = 0
                    if sq_bdir.exists():
                        for root, _, files in os.walk(sq_bdir):
                            for fname in files:
                                full = Path(root) / fname
                                rel = full.relative_to(sq_bdir).as_posix()
                                zf.write(full, arcname=f"brain/{sq_id}/{rel}")
                                sq_bcount += 1
                    sq_parent_rows = [
                        {"conversation_id": pr[0], "parent_id": pr[1]}
                        for pr in con.execute(
                            "SELECT conversation_id, parent_id FROM conversation_parents WHERE conversation_id = ?",
                            (sq_id,),
                        ).fetchall()
                    ]
                    if not sq_parent_rows and sq.get("parent_conversation_id"):
                        sq_parent_rows = [
                            {
                                "conversation_id": sq_id,
                                "parent_id": sq["parent_conversation_id"],
                            }
                        ]
                    manifest_side_qs.append(
                        {
                            "conversation_id": sq_id,
                            "parent_conversation_id": sq.get("parent_conversation_id", ""),
                            "title": sq.get("title", ""),
                            "step_count": sq.get("step_count", 0),
                            "brain_file_count": sq_bcount,
                            "parent_rows": sq_parent_rows,
                        }
                    )

                agy_ver = detect_antigravity_version()
                manifest = {
                    "format_version": BUNDLE_FORMAT_VERSION,
                    "exported_at": datetime.now(timezone.utc).isoformat(),
                    "source_device": device_name or socket.gethostname(),
                    "source_antigravity_version": agy_ver.get("version", ""),
                    "source_agy_sync_version": __version__,
                    "conversations": manifest_convs,
                    "side_questions": manifest_side_qs,
                }
                zf.writestr(
                    "manifest.json",
                    json.dumps(manifest, ensure_ascii=False, indent=2),
                )

            os.replace(tmp_zip, output_zip)
    finally:
        con.close()

    return {
        "output_path": str(output_zip),
        "size_bytes": output_zip.stat().st_size,
        "conversation_ids": target_ids,
        "side_question_ids": [sq["conversation_id"] for sq in side_q_entries],
        "side_question_count": len(side_q_entries),
        "count": len(target_ids),
    }


def _validate_zip_safety(zf: zipfile.ZipFile) -> None:
    for info in zf.infolist():
        name = info.filename
        if (
            not name
            or name.startswith("/")
            or name.startswith("\\")
            or "\x00" in name
            or ":" in name
            or bool(PureWindowsPath(name).drive)
            or ".." in Path(name).parts
            or ".." in PureWindowsPath(name).parts
        ):
            raise StoreError(f"压缩包包含非法路径（已拦截路径穿越/盘符前缀）: {name!r}")


def inspect_bundle(paths: AntigravityPaths, bundle_path: Path) -> dict[str, Any]:
    """Read manifest from an .agysync.zip bundle and preview target project mapping."""
    if not bundle_path.exists():
        raise StoreError(f"导入包不存在: {bundle_path}")

    local_projects = list_projects(paths)
    by_path_key = {p.path_key: p for p in local_projects}
    local_convs = {c["conversation_id"]: c for c in list_conversations(paths, include_hashes=True)}

    with zipfile.ZipFile(bundle_path, "r") as zf:
        _validate_zip_safety(zf)
        if "manifest.json" not in zf.namelist():
            raise StoreError("无效的 .agysync.zip 文件：缺少 manifest.json")
        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))

    if manifest.get("format_version") != BUNDLE_FORMAT_VERSION:
        raise StoreError(f"不支持的导出包版本: {manifest.get('format_version')}")

    items: list[dict[str, Any]] = []
    for entry in manifest.get("conversations", []):
        cid = entry["conversation_id"]
        matched_proj = by_path_key.get(entry.get("source_path_key", ""))
        local_existing = local_convs.get(cid)
        diff_status = _classify_pair(local_existing, entry)
        items.append(
            {
                "conversation_id": cid,
                "title": entry.get("title", ""),
                "step_count": entry.get("step_count", 0),
                "last_modified_time": entry.get("last_modified_time", ""),
                "source_local_path": entry.get("source_local_path", ""),
                "source_project_name": entry.get("source_project_name", ""),
                "matched_local_project": matched_proj.to_dict() if matched_proj else None,
                "path_exists_locally": bool(
                    entry.get("source_local_path") and Path(entry["source_local_path"]).exists()
                ),
                "diff_status": diff_status,
                "local_step_count": local_existing["step_count"] if local_existing else None,
                "local_last_modified_time": local_existing["last_modified_time"] if local_existing else None,
            }
        )

    return {
        "format_version": manifest["format_version"],
        "exported_at": manifest.get("exported_at", ""),
        "source_device": manifest.get("source_device", ""),
        "source_antigravity_version": manifest.get("source_antigravity_version", ""),
        "source_agy_sync_version": manifest.get("source_agy_sync_version", ""),
        "side_question_count": len(manifest.get("side_questions") or []),
        "conversations": items,
    }


def import_bundle(
    paths: AntigravityPaths,
    bundle_path: Path,
    *,
    selected_ids: list[str] | None = None,
    project_overrides: dict[str, str] | None = None,
    auto_create_projects: bool = True,
    skip_process_check: bool = False,
) -> dict[str, Any]:
    """Import conversations from an .agysync.zip bundle, auto-remapping project_id per workspace path."""
    assert_antigravity_closed(skip_process_check=skip_process_check)
    validate_summaries_schema(paths)

    if not bundle_path.exists():
        raise StoreError(f"导入包不存在: {bundle_path}")

    overrides = project_overrides or {}

    with zipfile.ZipFile(bundle_path, "r") as zf:
        _validate_zip_safety(zf)
        if "manifest.json" not in zf.namelist():
            raise StoreError("无效的 .agysync.zip 文件：缺少 manifest.json")
        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        if manifest.get("format_version") != BUNDLE_FORMAT_VERSION:
            raise StoreError(f"不支持的导出包版本: {manifest.get('format_version')}")

        all_entries = manifest.get("conversations", [])
        all_side_qs = manifest.get("side_questions") or []
        if selected_ids is not None:
            wanted = set(selected_ids)
            entries = [e for e in all_entries if e["conversation_id"] in wanted]
            selected_entry_ids = {e["conversation_id"] for e in entries}
            side_q_manifest_raw = [
                sq
                for sq in all_side_qs
                if sq["conversation_id"] in wanted
                or sq.get("parent_conversation_id") in selected_entry_ids
            ]
        else:
            entries = list(all_entries)
            side_q_manifest_raw = list(all_side_qs)

        if not entries and not side_q_manifest_raw:
            raise StoreError("没有选中任何可导入的对话。")

        # Read existing local conversation summaries so we can enforce child-parent preconditions
        # and resolve target workspace when importing standalone child conversations.
        existing_local_parents: dict[str, tuple[str, str]] = {}
        rcon = sqlite3.connect(f"file:{paths.summaries_db.as_posix()}?mode=ro", uri=True)
        try:
            for r_cid, r_pid, r_uris in rcon.execute(
                "SELECT conversation_id, project_id, workspace_uris FROM conversation_summaries"
            ).fetchall():
                existing_local_parents[str(r_cid)] = (str(r_pid or ""), str(r_uris or "[]"))
        finally:
            rcon.close()

        selected_cid_set = {e["conversation_id"] for e in entries}
        for entry in entries:
            srow_raw = entry.get("summary_row") or {}
            parent_cid = str(_decode_cell(srow_raw.get("parent_conversation_id")) or "")
            if (
                parent_cid
                and parent_cid not in selected_cid_set
                and parent_cid not in existing_local_parents
            ):
                raise StoreError(
                    f"无法导入子对话 {entry['conversation_id'][:8]}："
                    f"目标端不存在其主对话 {parent_cid[:8]}，请先同步主对话。"
                )

        for sq in side_q_manifest_raw:
            parent_cid = str(sq.get("parent_conversation_id") or "")
            if (
                not parent_cid
                or (
                    parent_cid not in selected_cid_set
                    and parent_cid not in existing_local_parents
                )
            ):
                raise StoreError(
                    f"无法导入侧边提问 {sq['conversation_id'][:8]}："
                    f"目标端不存在其主对话 {parent_cid[:8] or '未知'}，请先同步主对话。"
                )

        # Resolve target projects for every selected conversation before writing anything
        local_projects = list_projects(paths)
        by_id = {p.id: p for p in local_projects}
        by_path_key = {p.path_key: p for p in local_projects}

        resolved_targets: dict[str, ProjectInfo] = {}
        pending_creations: dict[str, tuple[str, str]] = {}  # path_key -> (local_path, project_name)
        unmapped: list[str] = []

        for entry in entries:
            cid = entry["conversation_id"]
            if cid in overrides and overrides[cid]:
                override_proj = by_id.get(overrides[cid])
                if not override_proj:
                    raise StoreError(f"对话 {cid} 指定的目标项目不存在: {overrides[cid]}")
                resolved_targets[cid] = override_proj
                continue

            pkey = entry.get("source_path_key") or ""
            if pkey and pkey in by_path_key:
                resolved_targets[cid] = by_path_key[pkey]
                continue

            src_path = entry.get("source_local_path") or ""
            src_paths = entry.get("source_local_paths") or ([src_path] if src_path else [])
            if auto_create_projects and src_path:
                pending_creations[pkey] = (
                    src_paths,
                    entry.get("source_project_name") or folder_basename(src_path),
                )
            else:
                unmapped.append(f"{entry.get('title', cid)} ({src_path or '未知路径'})")

        if unmapped:
            raise StoreError(
                "以下对话在本机找不到对应工作区，请先映射目标工作区或启用自动注册项目：\n"
                + "\n".join(f"- {u}" for u in unmapped)
            )

        # Pre-validate & stage all imported DBs and protobufs inside temp dir BEFORE mutating live files
        with tempfile.TemporaryDirectory(prefix="agysync_imp_") as tmpdir:
            tmp_root = Path(tmpdir)
            staged_dbs: dict[str, Path] = {}
            staged_srows: dict[str, dict[str, Any]] = {}
            hub_updates: dict[str, bytes] = {}

            # Reserve UUIDs for any projects that need auto-registration so we can pre-compute blobs first
            planned_new_projects: dict[str, tuple[ProjectInfo, dict[str, Any], Path]] = {}
            for pkey, (src_paths_list, src_name) in pending_creations.items():
                enc_uris: list[str] = []
                clean_paths: list[str] = []
                for sp in src_paths_list:
                    _, eu = windows_path_to_uris(sp)
                    cp = uri_to_windows_path(eu)
                    if eu not in enc_uris:
                        enc_uris.append(eu)
                        clean_paths.append(cp)
                clean_p = clean_paths[0]
                enc_uri = enc_uris[0]
                new_id = str(uuid.uuid4())
                proj_name = (src_name or folder_basename(clean_p)).strip() or folder_basename(clean_p)
                proj_payload = {
                    "id": new_id,
                    "name": proj_name,
                    "projectResources": {"resources": [{"folderUri": u} for u in enc_uris]},
                    "permissionGrants": {"v2Migrated": True},
                    "settings": {},
                    "isWorkspaceOnly": False,
                }
                pinfo = ProjectInfo(
                    id=new_id,
                    name=proj_name,
                    folder_uri=enc_uri,
                    local_path=clean_p,
                    path_key=normalize_windows_path_key(clean_p),
                    folder_name=folder_basename(clean_p),
                    exists_on_disk=Path(clean_p).exists(),
                    folder_uris=enc_uris,
                    local_paths=clean_paths,
                )
                pfile = paths.projects_dir / f"{new_id}.json"
                planned_new_projects[pkey] = (pinfo, proj_payload, pfile)
                by_path_key[pinfo.path_key] = pinfo

            for entry in entries:
                cid = entry["conversation_id"]
                if cid not in resolved_targets:
                    resolved_targets[cid] = by_path_key[entry["source_path_key"]]

            # Phase 1: Extract & rewrite every DB and summary in temp dir (zero live disk writes!)
            for entry in entries:
                cid = entry["conversation_id"]
                target = resolved_targets[cid]
                uri_plain, uri_encoded, extra_plains, all_encoded_uris = _target_uris_for_project(target)

                db_member = f"conversations/{cid}.db"
                if db_member not in zf.namelist():
                    raise StoreError(f"导入包缺少文件: {db_member}")
                tmp_db = tmp_root / f"{cid}.db"
                tmp_db.write_bytes(zf.read(db_member))
                new_blob = _precompute_conv_db_blob(
                    tmp_db, uri_plain, uri_encoded, target.id, extra_plain_uris=extra_plains
                )
                _write_conv_db_blob(tmp_db, new_blob)
                staged_dbs[cid] = tmp_db

                srow = {k: _decode_cell(v) for k, v in entry["summary_row"].items()}
                srow["workspace_uris"] = json.dumps(all_encoded_uris)
                srow["project_id"] = target.id
                if srow.get("raw_summary"):
                    new_raw = rewrite_raw_summary(
                        srow["raw_summary"],
                        uri_plain,
                        uri_encoded,
                        target.id,
                        extra_plain_uris=extra_plains,
                        strict_fingerprint=True,
                    )
                    srow["raw_summary"] = new_raw
                    hub_updates[cid] = new_raw
                staged_srows[cid] = srow

            # Stage any bundled /btw side-questions (parent is either in this batch or already on target)
            staged_side_q_dbs: dict[str, Path] = {}
            staged_side_q_entries: list[dict[str, Any]] = []
            for sq in side_q_manifest_raw:
                sq_id = sq["conversation_id"]
                pid = str(sq.get("parent_conversation_id") or "")
                parent_target = resolved_targets.get(pid)
                if parent_target is None and pid in existing_local_parents:
                    loc_pid, loc_uris_json = existing_local_parents[pid]
                    parent_target = by_id.get(loc_pid)
                    if parent_target is None:
                        try:
                            loc_uris = json.loads(loc_uris_json or "[]")
                        except Exception:
                            loc_uris = []
                        for lu in loc_uris:
                            try:
                                lp = uri_to_windows_path(lu)
                                pk = normalize_windows_path_key(lp)
                                if pk in by_path_key:
                                    parent_target = by_path_key[pk]
                                    break
                            except ValueError:
                                continue
                if not parent_target:
                    raise StoreError(
                        f"无法解析侧边提问 {sq_id[:8]} 的主对话工作区（主对话 {pid[:8]} 未绑定本地工作区）。"
                    )
                db_member = f"conversations/{sq_id}.db"
                if db_member not in zf.namelist():
                    raise StoreError(f"导入包缺少侧边提问数据库文件: {db_member}")
                uri_plain, uri_encoded, extra_plains, _ = _target_uris_for_project(parent_target)
                tmp_sq = tmp_root / f"{sq_id}.db"
                tmp_sq.write_bytes(zf.read(db_member))
                new_blob = _precompute_conv_db_blob(
                    tmp_sq, uri_plain, uri_encoded, parent_target.id, extra_plain_uris=extra_plains
                )
                _write_conv_db_blob(tmp_sq, new_blob)
                staged_side_q_dbs[sq_id] = tmp_sq
                staged_side_q_entries.append(sq)

            prepared_hub_bytes: bytes | None = None
            if hub_updates:
                old_pb = paths.hub_summaries_pb.read_bytes() if paths.hub_summaries_pb.exists() else b""
                prepared_hub_bytes = upsert_agyhub_summaries(old_pb, hub_updates)

            # Phase 2: Create snapshot (including planned new project files & side-questions) and commit
            conv_ids = [e["conversation_id"] for e in entries]
            sq_ids_list = list(staged_side_q_dbs.keys())
            planned_proj_files = [pfile for (_, _, pfile) in planned_new_projects.values()]
            extra_snap_files: list[Path] = list(planned_proj_files)
            for sq_id in sq_ids_list:
                sq_db = paths.conversation_db(sq_id)
                extra_snap_files.extend(
                    [
                        sq_db,
                        sq_db.with_name(sq_db.name + "-wal"),
                        sq_db.with_name(sq_db.name + "-shm"),
                        paths.brain_conv_dir(sq_id),
                    ]
                )
            src_dev = manifest.get("source_device") or "bundle"
            snap_count = len(conv_ids) or len(sq_ids_list)
            snapshot = create_snapshot(
                paths,
                action=f"import_{snap_count}_from_{src_dev}",
                conversation_ids=conv_ids,
                side_question_ids=sq_ids_list,
                extra_files=extra_snap_files,
                include_brain=True,
                details=f"来源: {src_dev} · 导入 {len(conv_ids)} 条对话"
                + (f"（含 {len(sq_ids_list)} 条侧边提问）" if sq_ids_list else ""),
            )

            created_projects: list[dict[str, Any]] = []
            remapped_report: list[dict[str, str]] = []

            try:
                for pinfo, proj_payload, pfile in planned_new_projects.values():
                    paths.projects_dir.mkdir(parents=True, exist_ok=True)
                    _atomic_write_bytes(
                        pfile,
                        (json.dumps(proj_payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
                    )
                    created_projects.append(pinfo.to_dict())

                con = sqlite3.connect(str(paths.summaries_db))
                try:
                    local_sum_cols = [
                        r[1] for r in con.execute("PRAGMA table_info(conversation_summaries)").fetchall()
                    ]
                    local_fts_cols = [
                        r[1] for r in con.execute("PRAGMA table_info(conversations_fts)").fetchall()
                    ]

                    with con:
                        for entry in entries:
                            cid = entry["conversation_id"]
                            target = resolved_targets[cid]

                            # 1. Live conversation DB
                            dst_db = paths.conversation_db(cid)
                            dst_db.parent.mkdir(parents=True, exist_ok=True)
                            _remove_wal_sidecars(dst_db)
                            shutil.copy2(staged_dbs[cid], dst_db)

                            # 2. Annotation
                            ann_member = f"annotations/{cid}.pbtxt"
                            if ann_member in zf.namelist():
                                _atomic_write_bytes(paths.annotation_file(cid), zf.read(ann_member))

                            # 3. Brain directory
                            brain_prefix = f"brain/{cid}/"
                            brain_members = [
                                m for m in zf.namelist() if m.startswith(brain_prefix) and not m.endswith("/")
                            ]
                            dst_brain = paths.brain_conv_dir(cid)
                            if brain_members:
                                tmp_brain = tmp_root / f"brain_{cid}"
                                tmp_brain.mkdir(parents=True, exist_ok=True)
                                tmp_brain_resolved = tmp_brain.resolve()
                                for m in brain_members:
                                    rel = m[len(brain_prefix) :]
                                    out_file = (tmp_brain / rel).resolve()
                                    if not out_file.is_relative_to(tmp_brain_resolved):
                                        raise StoreError(f"压缩包成员越出目标目录: {m!r}")
                                    out_file.parent.mkdir(parents=True, exist_ok=True)
                                    out_file.write_bytes(zf.read(m))
                                if dst_brain.exists():
                                    shutil.rmtree(dst_brain)
                                dst_brain.parent.mkdir(parents=True, exist_ok=True)
                                shutil.copytree(tmp_brain, dst_brain)

                            # 4. conversation_summaries row
                            srow = staged_srows[cid]
                            insert_cols = [c for c in local_sum_cols if c in srow]
                            col_sql = ", ".join(f'"{c}"' for c in insert_cols)
                            ph_sql = ", ".join("?" for _ in insert_cols)
                            con.execute(
                                f"INSERT OR REPLACE INTO conversation_summaries ({col_sql}) VALUES ({ph_sql})",
                                [srow[c] for c in insert_cols],
                            )

                            # 5. conversations_fts rows
                            con.execute("DELETE FROM conversations_fts WHERE conversation_id = ?", (cid,))
                            fts_entries = entry.get("fts_rows") or []
                            if fts_entries:
                                f_col_sql = ", ".join(f'"{c}"' for c in local_fts_cols)
                                f_ph_sql = ", ".join("?" for _ in local_fts_cols)
                                for fraw in fts_entries:
                                    fd = {k: _decode_cell(v) for k, v in fraw.items()}
                                    if int(fd.get("chunk_index", 0)) == -1:
                                        fd["workspace"] = target.folder_name
                                        fd["project"] = target.name
                                    con.execute(
                                        f"INSERT INTO conversations_fts ({f_col_sql}) VALUES ({f_ph_sql})",
                                        [fd.get(c, "") for c in local_fts_cols],
                                    )

                            # 6. conversation_parents
                            for pr in entry.get("parent_rows") or []:
                                con.execute(
                                    "INSERT OR REPLACE INTO conversation_parents (conversation_id, parent_id) VALUES (?, ?)",
                                    (pr["conversation_id"], pr["parent_id"]),
                                )

                            remapped_report.append(
                                {
                                    "conversation_id": cid,
                                    "title": entry.get("title", ""),
                                    "source_project_id": entry.get("source_project_id", ""),
                                    "target_project_id": target.id,
                                    "target_project_name": target.name,
                                    "target_local_path": target.local_path,
                                }
                            )

                        # 6b. Register /btw side-questions in conversation_parents table so Antigravity
                        # natively discovers and displays side-question links on the parent conversation.
                        for sq in staged_side_q_entries:
                            sq_id = sq["conversation_id"]
                            p_rows = sq.get("parent_rows") or (
                                [
                                    {
                                        "conversation_id": sq_id,
                                        "parent_id": sq["parent_conversation_id"],
                                    }
                                ]
                                if sq.get("parent_conversation_id")
                                else []
                            )
                            for pr in p_rows:
                                con.execute(
                                    "INSERT OR REPLACE INTO conversation_parents (conversation_id, parent_id) VALUES (?, ?)",
                                    (pr["conversation_id"], pr["parent_id"]),
                                )
                    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                finally:
                    con.close()

                # 7. Write any bundled /btw side-questions (.db + brain/, not in conversation_summaries.db)
                for sq_id, staged_sq in staged_side_q_dbs.items():
                    dst_sq_db = paths.conversation_db(sq_id)
                    dst_sq_db.parent.mkdir(parents=True, exist_ok=True)
                    _remove_wal_sidecars(dst_sq_db)
                    shutil.copy2(staged_sq, dst_sq_db)

                    sq_prefix = f"brain/{sq_id}/"
                    sq_members = [
                        m for m in zf.namelist() if m.startswith(sq_prefix) and not m.endswith("/")
                    ]
                    if sq_members:
                        tmp_sq_brain = tmp_root / f"brain_{sq_id}"
                        tmp_sq_brain.mkdir(parents=True, exist_ok=True)
                        tmp_sq_resolved = tmp_sq_brain.resolve()
                        for m in sq_members:
                            rel = m[len(sq_prefix) :]
                            out_f = (tmp_sq_brain / rel).resolve()
                            if not out_f.is_relative_to(tmp_sq_resolved):
                                raise StoreError(f"压缩包成员越出目标目录: {m!r}")
                            out_f.parent.mkdir(parents=True, exist_ok=True)
                            out_f.write_bytes(zf.read(m))
                        dst_sq_brain = paths.brain_conv_dir(sq_id)
                        if dst_sq_brain.exists():
                            shutil.rmtree(dst_sq_brain)
                        dst_sq_brain.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copytree(tmp_sq_brain, dst_sq_brain)

                # 8. agyhub_summaries_proto.pb
                if prepared_hub_bytes is not None:
                    _atomic_write_bytes(paths.hub_summaries_pb, prepared_hub_bytes)
            except Exception as exc:
                try:
                    restore_snapshot(
                        paths,
                        snapshot["snapshot_id"],
                        mode="full",
                        create_safety_backup=False,
                        skip_process_check=True,
                    )
                except Exception as rb_exc:
                    raise StoreError(
                        f"导入写入失败（{exc}），且自动回滚失败（{rb_exc}）。请手动使用快照 {snapshot['snapshot_id']} 恢复。"
                    ) from exc
                raise StoreError(
                    f"导入写入中途失败，已自动回滚至操作前状态（快照 {snapshot['snapshot_id']}）: {exc}"
                ) from exc

    return {
        "imported_ids": conv_ids,
        "imported_side_question_ids": list(staged_side_q_dbs.keys()),
        "side_question_count": len(staged_side_q_dbs),
        "count": len(conv_ids),
        "created_projects": created_projects,
        "remapped": remapped_report,
        "snapshot_id": snapshot["snapshot_id"],
    }


def _classify_pair(local_item: dict[str, Any] | None, remote_item: dict[str, Any] | None) -> str:
    if local_item and not remote_item:
        return "only_local"
    if remote_item and not local_item:
        return "only_remote"
    assert local_item and remote_item

    l_steps = int(local_item.get("step_count") or 0)
    r_steps = int(remote_item.get("step_count") or 0)
    l_fp = local_item.get("content_fingerprint") or ""
    r_fp = remote_item.get("content_fingerprint") or ""
    if l_fp and r_fp and l_fp == r_fp and l_steps == r_steps:
        return "synced"

    l_hash = local_item.get("db_sha256") or ""
    r_hash = remote_item.get("db_sha256") or ""
    if l_hash and r_hash and l_hash == r_hash:
        return "synced"

    l_time = str(local_item.get("last_modified_time") or "")
    r_time = str(remote_item.get("last_modified_time") or "")

    if l_steps == r_steps and l_time == r_time and l_time:
        return "synced"
    if l_steps >= r_steps and l_time > r_time:
        return "local_newer"
    if r_steps >= l_steps and r_time > l_time:
        return "remote_newer"
    return "conflict"


def _is_child_conversation(item: dict[str, Any]) -> bool:
    return bool(
        item.get("is_subagent")
        or item.get("parent_conversation_id")
        or int(item.get("nesting_depth") or 0) > 0
    )


def compare_catalogs(
    local_convs: list[dict[str, Any]],
    remote_convs: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Produce a unified diff table between local and remote top-level conversation catalogs.

    Excludes SubAgent child trajectories (parent_conversation_id != '' or nesting_depth > 0),
    which are synced automatically alongside their parent conversations via expand_with_children.
    """
    l_map = {c["conversation_id"]: c for c in local_convs if not _is_child_conversation(c)}
    r_map = {c["conversation_id"]: c for c in remote_convs if not _is_child_conversation(c)}
    all_ids = set(l_map.keys()) | set(r_map.keys())

    rows: list[dict[str, Any]] = []
    for cid in all_ids:
        l_item = l_map.get(cid)
        r_item = r_map.get(cid)
        status = _classify_pair(l_item, r_item)
        primary = l_item or r_item
        assert primary is not None
        sort_time = max(
            str((l_item or {}).get("last_modified_time") or ""),
            str((r_item or {}).get("last_modified_time") or ""),
        )
        created_time = str(
            (l_item or {}).get("created_time")
            or (r_item or {}).get("created_time")
            or sort_time
        )
        archived = (
            bool(l_item.get("archived") and r_item.get("archived"))
            if (l_item and r_item)
            else bool(primary.get("archived"))
        )

        # Pair and diff all children (both SubAgents and /btw side-questions) under this parent
        l_children = {
            ch["conversation_id"]: ch for ch in ((l_item or {}).get("children") or [])
        }
        r_children = {
            ch["conversation_id"]: ch for ch in ((r_item or {}).get("children") or [])
        }
        children_diff: list[dict[str, Any]] = []
        for ch_id in set(l_children.keys()) | set(r_children.keys()):
            l_ch = l_children.get(ch_id)
            r_ch = r_children.get(ch_id)
            ch_status = _classify_pair(l_ch, r_ch)
            ch_primary = l_ch or r_ch
            assert ch_primary is not None
            ch_sort_time = max(
                str((l_ch or {}).get("last_modified_time") or ""),
                str((r_ch or {}).get("last_modified_time") or ""),
            )
            children_diff.append(
                {
                    "conversation_id": ch_id,
                    "parent_conversation_id": cid,
                    "child_type": ch_primary.get("child_type", "subagent"),
                    "title": (
                        (r_ch or l_ch)["title"]
                        if ch_status == "remote_newer"
                        else ch_primary.get("title", "")
                    ),
                    "status": ch_status,
                    "sort_time": ch_sort_time,
                    "local": l_ch,
                    "remote": r_ch,
                }
            )
        children_diff.sort(key=lambda x: x["sort_time"], reverse=True)
        children_diff_count = sum(1 for x in children_diff if x["status"] != "synced")

        rows.append(
            {
                "conversation_id": cid,
                "title": (r_item or l_item)["title"] if status == "remote_newer" else primary["title"],
                "status": status,
                "local_path": (l_item or r_item).get("local_path", ""),
                "path_key": (l_item or r_item).get("path_key", ""),
                "project_name": (l_item or r_item).get("project_name", ""),
                "fork_parent_id": (l_item or r_item).get("fork_parent_id", ""),
                "sort_time": sort_time,
                "created_time": created_time,
                "archived": archived,
                "children_diff": children_diff,
                "children_diff_count": children_diff_count,
                "children_has_diff": children_diff_count > 0,
                "local": l_item,
                "remote": r_item,
            }
        )
    rows.sort(key=lambda x: x["sort_time"], reverse=True)
    return rows
