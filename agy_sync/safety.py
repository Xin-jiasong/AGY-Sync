"""Safety gates: fail-closed process detection, schema validation, rollback preview & surgical rollback."""

from __future__ import annotations

import csv
import io
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath
from typing import Any, Iterable

from . import __version__
from .paths import AntigravityPaths, detect_antigravity_version
from .proto_wire import (
    extract_agyhub_entries,
    remove_agyhub_summaries,
    upsert_agyhub_summaries,
)
from .settings import load_settings


BLOCKING_PROCESS_NAMES = {"antigravity.exe", "language_server.exe"}

REQUIRED_SUMMARY_COLUMNS = {
    "conversation_id",
    "title",
    "workspace_uris",
    "project_id",
    "raw_summary",
    "last_modified_time",
    "step_count",
    "parent_conversation_id",
}

REQUIRED_FTS_COLUMNS = {
    "conversation_id",
    "chunk_index",
    "title",
    "workspace",
    "project",
}


class SafetyError(RuntimeError):
    """Raised when a safety precondition (process closed, schema match, etc.) fails."""


@dataclass
class RunningProcess:
    name: str
    pid: int


def detect_running_antigravity_processes() -> list[RunningProcess]:
    """Detect running Antigravity or language_server processes on Windows via tasklist.

    Fail-closed: raises SafetyError if process enumeration fails so writes are never
    permitted blindly when Antigravity's status is unknown.
    """
    if os.name != "nt":
        return []
    try:
        output = subprocess.check_output(
            ["tasklist", "/FO", "CSV", "/NH"],
            text=True,
            encoding="utf-8",
            errors="ignore",
            timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception as exc:
        raise SafetyError(
            f"无法检测 Antigravity 运行状态（tasklist 执行失败: {exc}），为防止数据库损坏已拒绝写入。"
        ) from exc

    running: list[RunningProcess] = []
    reader = csv.reader(io.StringIO(output))
    for row in reader:
        if len(row) < 2:
            continue
        name = row[0].strip()
        if name.lower() in BLOCKING_PROCESS_NAMES:
            try:
                pid = int(row[1].strip())
            except ValueError:
                pid = -1
            running.append(RunningProcess(name=name, pid=pid))
    return running


def assert_antigravity_closed(skip_process_check: bool = False) -> None:
    """Block write operations if Antigravity or its language server is still running."""
    if skip_process_check:
        return
    running = detect_running_antigravity_processes()
    if running:
        names = sorted({f"{p.name} (PID {p.pid})" for p in running})
        raise SafetyError(
            "检测到 Antigravity 仍在运行，已中止写入操作以防止 SQLite 数据库损坏。"
            f"请彻底退出 Antigravity（含系统托盘后台进程）后重试。当前进程: {', '.join(names[:6])}"
        )


def validate_summaries_schema(paths: AntigravityPaths) -> None:
    """Verify conversation_summaries.db schema matches expected Antigravity 2.0 layout."""
    if not paths.summaries_db.exists():
        raise SafetyError(f"未找到 Antigravity 索引数据库: {paths.summaries_db}")

    con = sqlite3.connect(f"file:{paths.summaries_db.as_posix()}?mode=ro", uri=True)
    try:
        tables = {
            r[0]
            for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        for req in ("conversation_summaries", "conversations_fts", "conversation_parents"):
            if req not in tables:
                raise SafetyError(
                    f"Schema 指纹校验失败：conversation_summaries.db 缺少关键表 `{req}`，"
                    "可能因 Antigravity 版本升级导致结构变化，已中止操作。"
                )

        summary_cols = {
            r[1] for r in con.execute("PRAGMA table_info(conversation_summaries)").fetchall()
        }
        missing_sum = REQUIRED_SUMMARY_COLUMNS - summary_cols
        if missing_sum:
            raise SafetyError(
                f"Schema 指纹校验失败：conversation_summaries 缺少字段 {sorted(missing_sum)}"
            )

        fts_cols = {
            r[1] for r in con.execute("PRAGMA table_info(conversations_fts)").fetchall()
        }
        missing_fts = REQUIRED_FTS_COLUMNS - fts_cols
        if missing_fts:
            raise SafetyError(
                f"Schema 指纹校验失败：conversations_fts 缺少字段 {sorted(missing_fts)}"
            )
    finally:
        con.close()


def validate_conversation_db_schema(db_path: Path) -> None:
    """Verify single conversation DB contains trajectory_metadata_blob(id='main')."""
    if not db_path.exists():
        raise SafetyError(f"未找到对话数据库文件: {db_path}")
    con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    try:
        row = con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='trajectory_metadata_blob'"
        ).fetchone()
        if not row:
            raise SafetyError(f"对话库 {db_path.name} 缺少 trajectory_metadata_blob 表")
        main_row = con.execute(
            "SELECT data FROM trajectory_metadata_blob WHERE id='main'"
        ).fetchone()
        if not main_row or not main_row[0]:
            raise SafetyError(f"对话库 {db_path.name} 缺少 trajectory_metadata_blob(id='main') 记录")
    finally:
        con.close()


def _read_summaries_index(db_path: Path) -> dict[str, dict[str, Any]]:
    if not db_path.exists():
        return {}
    con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    try:
        rows = con.execute(
            """
            SELECT conversation_id, title, step_count, last_modified_time, project_id, workspace_uris
            FROM conversation_summaries
            """
        ).fetchall()
    finally:
        con.close()
    return {
        r[0]: {
            "conversation_id": r[0],
            "title": r[1] or "(无标题对话)",
            "step_count": int(r[2] or 0),
            "last_modified_time": str(r[3] or ""),
            "project_id": r[4] or "",
            "workspace_uris": r[5] or "",
        }
        for r in rows
    }


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex[:8]}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, target)


def _remove_wal_sidecars(db_path: Path) -> None:
    for suffix in ("-wal", "-shm"):
        side = db_path.with_name(db_path.name + suffix)
        if side.exists():
            try:
                side.unlink()
            except OSError:
                pass


def _resolve_snapshot_dir(paths: AntigravityPaths, snapshot_id: str) -> Path:
    """Strictly validate snapshot_id as a single directory name inside backup_root."""
    sid = (snapshot_id or "").strip()
    if (
        not sid
        or sid in (".", "..")
        or "/" in sid
        or "\\" in sid
        or ":" in sid
        or "\x00" in sid
        or ".." in Path(sid).parts
        or Path(sid).is_absolute()
        or bool(PureWindowsPath(sid).drive)
    ):
        raise SafetyError(f"非法的快照 ID（拒绝路径穿越）: {snapshot_id!r}")

    backup_root = paths.backup_root.resolve()
    snap_dir = (backup_root / sid).resolve()
    if snap_dir.parent != backup_root:
        raise SafetyError(f"非法的快照路径（越出备份目录）: {snapshot_id!r}")
    return snap_dir


def _dir_size_bytes(root: Path) -> int:
    total = 0
    try:
        for p in root.rglob("*"):
            if p.is_file():
                try:
                    total += p.stat().st_size
                except OSError:
                    pass
    except OSError:
        pass
    return total


def _is_rollback_guard_meta(meta: dict[str, Any]) -> bool:
    return bool(
        meta.get("is_rollback_guard")
        or str(meta.get("action", "")).startswith("pre_rollback_")
    )


def prune_snapshots(
    paths: AntigravityPaths,
    max_snapshots: int,
    *,
    keep_ids: Iterable[str] = (),
) -> list[str]:
    """Delete oldest snapshots so at most `max_snapshots` remain (0 = unlimited)."""
    if max_snapshots <= 0 or not paths.backup_root.exists():
        return []

    keep_set = {str(k) for k in keep_ids if k}
    valid_dirs: list[Path] = []
    for child in sorted(paths.backup_root.iterdir(), reverse=True):
        if child.is_dir() and (child / "meta.json").exists():
            valid_dirs.append(child)

    if len(valid_dirs) <= max_snapshots:
        return []

    # Keep the newest `max_snapshots` entries (plus any explicitly protected IDs)
    # Remove from the oldest end until remaining <= max_snapshots
    pruned: list[str] = []
    remaining = len(valid_dirs)
    for child in reversed(valid_dirs):
        if remaining <= max_snapshots:
            break
        if child.name in keep_set:
            continue
        snap_dir = _resolve_snapshot_dir(paths, child.name)
        shutil.rmtree(snap_dir, ignore_errors=False)
        pruned.append(child.name)
        remaining -= 1
    return pruned


def delete_snapshot(paths: AntigravityPaths, snapshot_id: str) -> dict[str, Any]:
    """Manually delete a single snapshot directory after strict path validation."""
    snap_dir = _resolve_snapshot_dir(paths, snapshot_id)
    if not snap_dir.exists() or not (snap_dir / "meta.json").exists():
        raise SafetyError(f"快照不存在: {snapshot_id}")
    freed = _dir_size_bytes(snap_dir)
    shutil.rmtree(snap_dir)
    return {
        "snapshot_id": snapshot_id,
        "freed_bytes": freed,
    }


def _cleanup_old_rollback_guards(
    paths: AntigravityPaths, *, keep_ids: Iterable[str] = ()
) -> list[str]:
    """Remove older rollback-guard snapshots so pre_rollback snapshots never accumulate."""
    if not paths.backup_root.exists():
        return []
    keep_set = {str(k) for k in keep_ids if k}
    removed: list[str] = []
    for child in sorted(paths.backup_root.iterdir(), reverse=True):
        if not child.is_dir() or child.name in keep_set:
            continue
        meta_file = child / "meta.json"
        if not meta_file.exists():
            continue
        try:
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
        except Exception:
            continue
        if _is_rollback_guard_meta(meta):
            snap_dir = _resolve_snapshot_dir(paths, child.name)
            shutil.rmtree(snap_dir, ignore_errors=True)
            removed.append(child.name)
    return removed


def create_snapshot(
    paths: AntigravityPaths,
    action: str,
    conversation_ids: Iterable[str],
    extra_files: Iterable[Path] = (),
    include_brain: bool = False,
    details: str = "",
    recommended_mode: str = "",
    is_rollback_guard: bool = False,
    auto_prune: bool = True,
    side_question_ids: Iterable[str] = (),
) -> dict:
    """Create a restorable pre-write snapshot of all files that may be touched."""
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
    safe_action = "".join(c if c.isalnum() or c in "-_" else "_" for c in action)[:56]
    snap_id = f"{ts}_{safe_action}"
    snap_dir = paths.backup_root / snap_id
    files_dir = snap_dir / "files"
    files_dir.mkdir(parents=True, exist_ok=True)

    conv_list = list(dict.fromkeys(conversation_ids))
    side_q_list = list(dict.fromkeys(side_question_ids))
    targets: list[Path] = [
        paths.summaries_db,
        paths.summaries_db.with_name(paths.summaries_db.name + "-wal"),
        paths.summaries_db.with_name(paths.summaries_db.name + "-shm"),
        paths.hub_summaries_pb,
    ]
    for cid in conv_list:
        cdb = paths.conversation_db(cid)
        targets.extend(
            [
                cdb,
                cdb.with_name(cdb.name + "-wal"),
                cdb.with_name(cdb.name + "-shm"),
                paths.annotation_file(cid),
            ]
        )
        if include_brain:
            targets.append(paths.brain_conv_dir(cid))
    targets.extend(extra_files)

    # Deduplicate targets
    unique_targets: list[Path] = []
    seen: set[str] = set()
    for t in targets:
        key = str(t.resolve()) if t.exists() else str(t)
        if key not in seen:
            seen.add(key)
            unique_targets.append(t)

    entries: list[dict] = []
    for idx, target in enumerate(unique_targets):
        existed = target.exists()
        is_dir = target.is_dir() if existed else False
        rel_store = f"{idx:03d}_{target.name}"
        if existed:
            dst = files_dir / rel_store
            if is_dir:
                shutil.copytree(target, dst)
            else:
                shutil.copy2(target, dst)
        entries.append(
            {
                "original_path": str(target),
                "existed": existed,
                "is_dir": is_dir,
                "backup_rel": rel_store if existed else "",
            }
        )

    index_snapshot: dict[str, dict[str, Any]] = {}
    try:
        index_snapshot = _read_summaries_index(paths.summaries_db)
    except Exception:
        pass

    ver_info = detect_antigravity_version()
    guard_flag = bool(is_rollback_guard or str(action).startswith("pre_rollback_"))
    meta = {
        "snapshot_id": snap_id,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "action": action,
        "details": details,
        "recommended_mode": recommended_mode,
        "is_rollback_guard": guard_flag,
        "antigravity_version": ver_info.get("version") or "",
        "antigravity_version_source": ver_info.get("source") or "",
        "agy_sync_version": __version__,
        "conversation_ids": conv_list,
        "side_question_ids": side_q_list,
        "total_conversations_at_snapshot": len(index_snapshot),
        "index_snapshot": index_snapshot,
        "entries": entries,
    }
    (snap_dir / "meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    pruned_ids: list[str] = []
    if auto_prune:
        try:
            max_snaps = int(load_settings(paths).get("max_snapshots", 20))
            if max_snaps > 0:
                pruned_ids = prune_snapshots(paths, max_snaps, keep_ids=(snap_id,))
        except Exception:
            pruned_ids = []
    meta["pruned_snapshot_ids"] = pruned_ids
    return meta


def list_snapshots(paths: AntigravityPaths) -> list[dict]:
    """List available snapshots sorted newest first."""
    if not paths.backup_root.exists():
        return []
    snaps: list[dict] = []
    for child in sorted(paths.backup_root.iterdir(), reverse=True):
        meta_file = child / "meta.json"
        if child.is_dir() and meta_file.exists():
            try:
                meta = json.loads(meta_file.read_text(encoding="utf-8"))
                snaps.append(
                    {
                        "snapshot_id": meta.get("snapshot_id", child.name),
                        "created_at": meta.get("created_at", ""),
                        "action": meta.get("action", ""),
                        "details": meta.get("details", ""),
                        "conversation_ids": meta.get("conversation_ids", []),
                        "total_conversations_at_snapshot": meta.get("total_conversations_at_snapshot"),
                        "file_count": len(meta.get("entries", [])),
                        "is_rollback_guard": _is_rollback_guard_meta(meta),
                        "antigravity_version": str(meta.get("antigravity_version") or ""),
                        "agy_sync_version": str(meta.get("agy_sync_version") or ""),
                        "size_bytes": _dir_size_bytes(child),
                    }
                )
            except Exception:
                continue
    return snaps


def _find_snapshot_entry_path(snap_dir: Path, meta: dict, filename_suffix: str) -> Path | None:
    files_dir = snap_dir / "files"
    for entry in meta.get("entries", []):
        orig_name = Path(entry["original_path"]).name
        if orig_name == filename_suffix and entry.get("existed") and entry.get("backup_rel"):
            p = files_dir / entry["backup_rel"]
            if p.exists():
                return p
    return None


def _materialize_snapshot_summaries_db(snap_dir: Path, meta: dict, tmp_dir: Path) -> Path | None:
    """Copy snapshot's summaries DB (plus its backed-up WAL/SHM if any) into tmp_dir for clean read."""
    db_src = _find_snapshot_entry_path(snap_dir, meta, "conversation_summaries.db")
    if not db_src:
        return None
    dst = tmp_dir / "conversation_summaries.db"
    shutil.copy2(db_src, dst)
    for side_name in ("conversation_summaries.db-wal", "conversation_summaries.db-shm"):
        side_src = _find_snapshot_entry_path(snap_dir, meta, side_name)
        if side_src:
            shutil.copy2(side_src, tmp_dir / side_name)
    return dst


def preview_rollback(paths: AntigravityPaths, snapshot_id: str) -> dict[str, Any]:
    """Compare current Antigravity state against a snapshot to warn about potential data loss."""
    snap_dir = _resolve_snapshot_dir(paths, snapshot_id)
    meta_file = snap_dir / "meta.json"
    if not meta_file.exists():
        raise SafetyError(f"快照不存在: {snapshot_id}")

    meta = json.loads(meta_file.read_text(encoding="utf-8"))
    target_ids = set(meta.get("conversation_ids") or [])
    side_q_ids = set(meta.get("side_question_ids") or [])

    # Prefer recorded index_snapshot; fall back to reading backed-up summaries DB for legacy snapshots
    snap_index = meta.get("index_snapshot")
    if not isinstance(snap_index, dict) or not snap_index:
        with tempfile.TemporaryDirectory(prefix="agysync_prev_") as td:
            snap_db = _materialize_snapshot_summaries_db(snap_dir, meta, Path(td))
            snap_index = _read_summaries_index(snap_db) if snap_db else {}

    cur_index = _read_summaries_index(paths.summaries_db) if paths.summaries_db.exists() else {}

    added_since: list[dict[str, Any]] = []
    modified_other: list[dict[str, Any]] = []
    modified_targets: list[dict[str, Any]] = []

    for cid, cur in cur_index.items():
        old = snap_index.get(cid)
        if old is None:
            added_since.append(
                {
                    "conversation_id": cid,
                    "title": cur["title"],
                    "step_count": cur["step_count"],
                    "last_modified_time": cur["last_modified_time"],
                    "is_target": cid in target_ids,
                }
            )
        else:
            changed = (
                cur["step_count"] != old["step_count"]
                or cur["last_modified_time"] != old["last_modified_time"]
                or cur["project_id"] != old["project_id"]
            )
            if changed:
                item = {
                    "conversation_id": cid,
                    "title": cur["title"],
                    "old_step_count": old["step_count"],
                    "new_step_count": cur["step_count"],
                    "old_time": old["last_modified_time"],
                    "new_time": cur["last_modified_time"],
                }
                if cid in target_ids:
                    modified_targets.append(item)
                else:
                    modified_other.append(item)

    snaps = list_snapshots(paths)
    is_latest = bool(snaps and snaps[0]["snapshot_id"] == snapshot_id)
    can_surgical = (
        bool(target_ids or side_q_ids)
        and _find_snapshot_entry_path(snap_dir, meta, "conversation_summaries.db") is not None
    )
    explicit_rec = str(meta.get("recommended_mode") or "")
    if explicit_rec == "full":
        recommended_mode = "full"
    else:
        recommended_mode = "surgical" if can_surgical else "full"

    ver_info = detect_antigravity_version()
    snap_agy_ver = str(meta.get("antigravity_version") or "")
    cur_agy_ver = str(ver_info.get("version") or "")
    version_mismatch = bool(snap_agy_ver and cur_agy_ver and snap_agy_ver != cur_agy_ver)

    return {
        "snapshot_id": snapshot_id,
        "action": meta.get("action", ""),
        "details": meta.get("details", ""),
        "created_at": meta.get("created_at", ""),
        "is_rollback_guard": _is_rollback_guard_meta(meta),
        "snapshot_antigravity_version": snap_agy_ver,
        "current_antigravity_version": cur_agy_ver,
        "snapshot_agy_sync_version": str(meta.get("agy_sync_version") or ""),
        "current_agy_sync_version": __version__,
        "version_mismatch": version_mismatch,
        "target_conversation_ids": sorted(target_ids),
        "target_side_question_ids": sorted(side_q_ids),
        "snapshot_total_count": len(snap_index),
        "current_total_count": len(cur_index),
        "is_latest_snapshot": is_latest,
        "can_surgical": can_surgical,
        "recommended_mode": recommended_mode,
        "added_since_snapshot": added_since,
        "modified_other_since_snapshot": modified_other,
        "modified_targets_since_snapshot": modified_targets,
    }


def _restore_surgical(
    paths: AntigravityPaths,
    snap_dir: Path,
    meta: dict,
) -> tuple[int, int]:
    """Surgically restore ONLY the conversations and side-questions affected by this snapshot.

    Preserves all conversations added or updated after the snapshot in both
    conversation_summaries.db and agyhub_summaries_proto.pb.
    """
    target_ids = list(dict.fromkeys(meta.get("conversation_ids") or []))
    side_q_ids = list(dict.fromkeys(meta.get("side_question_ids") or []))
    if not target_ids and not side_q_ids:
        raise SafetyError("该快照未记录目标对话列表，仅支持整文件回滚。")

    files_dir = snap_dir / "files"
    global_names = {
        "conversation_summaries.db",
        "conversation_summaries.db-wal",
        "conversation_summaries.db-shm",
        "agyhub_summaries_proto.pb",
    }

    restored = 0
    removed = 0

    # 1. Restore per-conversation files (conversations/<id>.db, annotations, brain, created project JSONs)
    for entry in meta.get("entries", []):
        orig = Path(entry["original_path"])
        if orig.name in global_names:
            continue
        if entry["existed"]:
            src = files_dir / entry["backup_rel"]
            if not src.exists():
                raise SafetyError(f"快照文件损坏，缺少: {src}")
            if entry["is_dir"]:
                if orig.exists():
                    shutil.rmtree(orig)
                orig.parent.mkdir(parents=True, exist_ok=True)
                shutil.copytree(src, orig)
            else:
                orig.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, orig)
            restored += 1
        else:
            if orig.exists():
                if orig.is_dir():
                    shutil.rmtree(orig)
                else:
                    orig.unlink()
                removed += 1

    # Clean stale WAL sidecars on restored conversation DBs if snapshot didn't have them
    for cid in [*target_ids, *side_q_ids]:
        cdb = paths.conversation_db(cid)
        if not cdb.exists():
            _remove_wal_sidecars(cdb)

    # 2. Surgically restore rows for target_ids in conversation_summaries.db
    with tempfile.TemporaryDirectory(prefix="agysync_surg_") as td:
        snap_sum_db = _materialize_snapshot_summaries_db(snap_dir, meta, Path(td))
        if not snap_sum_db:
            raise SafetyError("快照缺少 conversation_summaries.db，无法执行行级回滚。")

        src_con = sqlite3.connect(str(snap_sum_db))
        src_con.row_factory = sqlite3.Row
        dst_con = sqlite3.connect(str(paths.summaries_db))
        try:
            dst_sum_cols = [
                r[1] for r in dst_con.execute("PRAGMA table_info(conversation_summaries)").fetchall()
            ]
            src_sum_cols = {
                r[1] for r in src_con.execute("PRAGMA table_info(conversation_summaries)").fetchall()
            }
            common_sum_cols = [c for c in dst_sum_cols if c in src_sum_cols]

            dst_fts_cols = [
                r[1] for r in dst_con.execute("PRAGMA table_info(conversations_fts)").fetchall()
            ]
            src_fts_cols = {
                r[1] for r in src_con.execute("PRAGMA table_info(conversations_fts)").fetchall()
            }
            common_fts_cols = [c for c in dst_fts_cols if c in src_fts_cols]

            sum_col_sql = ", ".join(f'"{c}"' for c in common_sum_cols)
            sum_ph_sql = ", ".join("?" for _ in common_sum_cols)
            fts_col_sql = ", ".join(f'"{c}"' for c in common_fts_cols)
            fts_ph_sql = ", ".join("?" for _ in common_fts_cols)

            with dst_con:
                for cid in target_ids:
                    # Replace conversation_summaries row
                    dst_con.execute("DELETE FROM conversation_summaries WHERE conversation_id = ?", (cid,))
                    srow = src_con.execute(
                        "SELECT * FROM conversation_summaries WHERE conversation_id = ?", (cid,)
                    ).fetchone()
                    if srow:
                        dst_con.execute(
                            f"INSERT INTO conversation_summaries ({sum_col_sql}) VALUES ({sum_ph_sql})",
                            [srow[c] for c in common_sum_cols],
                        )
                        restored += 1
                    else:
                        removed += 1

                    # Replace conversations_fts rows
                    dst_con.execute("DELETE FROM conversations_fts WHERE conversation_id = ?", (cid,))
                    for frow in src_con.execute(
                        "SELECT * FROM conversations_fts WHERE conversation_id = ?", (cid,)
                    ).fetchall():
                        dst_con.execute(
                            f"INSERT INTO conversations_fts ({fts_col_sql}) VALUES ({fts_ph_sql})",
                            [frow[c] for c in common_fts_cols],
                        )

                    # Replace conversation_parents rows
                    dst_con.execute("DELETE FROM conversation_parents WHERE conversation_id = ?", (cid,))
                    for prow in src_con.execute(
                        "SELECT conversation_id, parent_id FROM conversation_parents WHERE conversation_id = ?",
                        (cid,),
                    ).fetchall():
                        dst_con.execute(
                            "INSERT INTO conversation_parents (conversation_id, parent_id) VALUES (?, ?)",
                            (prow[0], prow[1]),
                        )

                # Also restore/remove conversation_parents rows for /btw side-questions
                for sq_id in side_q_ids:
                    dst_con.execute("DELETE FROM conversation_parents WHERE conversation_id = ?", (sq_id,))
                    for prow in src_con.execute(
                        "SELECT conversation_id, parent_id FROM conversation_parents WHERE conversation_id = ?",
                        (sq_id,),
                    ).fetchall():
                        dst_con.execute(
                            "INSERT INTO conversation_parents (conversation_id, parent_id) VALUES (?, ?)",
                            (prow[0], prow[1]),
                        )
            dst_con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            src_con.close()
            dst_con.close()

    # 3. Surgically restore target_ids in agyhub_summaries_proto.pb
    # Even if hub.pb did not exist at snapshot time (snap_hub is None), remove newly imported entries.
    snap_hub = _find_snapshot_entry_path(snap_dir, meta, "agyhub_summaries_proto.pb")
    if target_ids and paths.hub_summaries_pb.exists():
        snap_entries = extract_agyhub_entries(snap_hub.read_bytes()) if snap_hub else {}
        cur_pb = paths.hub_summaries_pb.read_bytes()
        to_upsert = {cid: snap_entries[cid] for cid in target_ids if cid in snap_entries}
        to_remove = [cid for cid in target_ids if cid not in snap_entries]
        new_pb = cur_pb
        if to_remove:
            new_pb = remove_agyhub_summaries(new_pb, to_remove)
        if to_upsert:
            new_pb = upsert_agyhub_summaries(new_pb, to_upsert)
        _atomic_write_bytes(paths.hub_summaries_pb, new_pb)

    return restored, removed


def restore_snapshot(
    paths: AntigravityPaths,
    snapshot_id: str,
    *,
    mode: str = "surgical",
    create_safety_backup: bool = True,
    skip_process_check: bool = False,
) -> dict:
    """Restore files from a previously created snapshot.

    Args:
        mode:
          - "surgical" (default): restore only the conversations listed in this snapshot,
            preserving any other conversations created or updated after the snapshot.
          - "full": restore all snapshotted files wholesale (including entire summaries DB).
        create_safety_backup: if True, create a pre_rollback snapshot first so rollback is reversible.
    """
    assert_antigravity_closed(skip_process_check=skip_process_check)

    if mode not in ("surgical", "full"):
        raise SafetyError(f"不支持的回滚模式: {mode}")

    snap_dir = _resolve_snapshot_dir(paths, snapshot_id)
    meta_file = snap_dir / "meta.json"
    if not meta_file.exists():
        raise SafetyError(f"快照不存在: {snapshot_id}")

    meta = json.loads(meta_file.read_text(encoding="utf-8"))
    target_ids = meta.get("conversation_ids") or []
    side_q_ids = meta.get("side_question_ids") or []
    is_guard = _is_rollback_guard_meta(meta)

    # Anti-nested rollback: restoring a rollback-guard snapshot undoes a previous rollback
    # directly without spawning another nested pre_rollback snapshot.
    effective_safety_backup = bool(create_safety_backup and not is_guard)

    safety_snap_id = ""
    if effective_safety_backup:
        # Include any extra non-global files tracked by the snapshot being restored (e.g. auto-created project JSONs)
        global_names = {
            "conversation_summaries.db",
            "conversation_summaries.db-wal",
            "conversation_summaries.db-shm",
            "agyhub_summaries_proto.pb",
        }
        extra_paths = [
            Path(e["original_path"])
            for e in meta.get("entries", [])
            if Path(e["original_path"]).name not in global_names
        ]
        safety_snap = create_snapshot(
            paths,
            action=f"pre_rollback_{mode}",
            conversation_ids=target_ids,
            side_question_ids=side_q_ids,
            extra_files=extra_paths,
            include_brain=True,
            details=f"回滚 {snapshot_id} ({mode}) 前自动保护快照",
            recommended_mode="full" if mode == "full" else "surgical",
            is_rollback_guard=True,
            auto_prune=False,
        )
        safety_snap_id = safety_snap["snapshot_id"]
        # Keep at most 1 rollback-guard snapshot (the newly created one)
        _cleanup_old_rollback_guards(paths, keep_ids=(safety_snap_id, snapshot_id))
        try:
            max_snaps = int(load_settings(paths).get("max_snapshots", 20))
            if max_snaps > 0:
                prune_snapshots(paths, max_snaps, keep_ids=(safety_snap_id, snapshot_id))
        except Exception:
            pass

    if mode == "surgical":
        restored, removed = _restore_surgical(paths, snap_dir, meta)
        return {
            "snapshot_id": snapshot_id,
            "mode": "surgical",
            "restored_count": restored,
            "removed_count": removed,
            "safety_snapshot_id": safety_snap_id,
            "skipped_safety_backup": is_guard,
        }

    files_dir = snap_dir / "files"
    restored = 0
    removed = 0

    for entry in meta.get("entries", []):
        orig = Path(entry["original_path"])
        if entry["existed"]:
            src = files_dir / entry["backup_rel"]
            if not src.exists():
                raise SafetyError(f"快照文件损坏，缺少: {src}")
            if entry["is_dir"]:
                if orig.exists():
                    shutil.rmtree(orig)
                orig.parent.mkdir(parents=True, exist_ok=True)
                shutil.copytree(src, orig)
            else:
                orig.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, orig)
            restored += 1
        else:
            if orig.exists():
                if orig.is_dir():
                    shutil.rmtree(orig)
                else:
                    orig.unlink()
                removed += 1

    return {
        "snapshot_id": snapshot_id,
        "mode": "full",
        "restored_count": restored,
        "removed_count": removed,
        "safety_snapshot_id": safety_snap_id,
        "skipped_safety_backup": is_guard,
    }
