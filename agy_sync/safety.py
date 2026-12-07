"""Safety gates: Antigravity process detection, schema validation, and snapshot/rollback."""

from __future__ import annotations

import csv
import io
import json
import os
import shutil
import sqlite3
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from .paths import AntigravityPaths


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
    """Detect running Antigravity or language_server processes on Windows via tasklist."""
    if os.name != "nt":
        return []
    try:
        output = subprocess.check_output(
            ["tasklist", "/FO", "CSV", "/NH"],
            text=True,
            encoding="utf-8",
            errors="ignore",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception:
        return []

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


def create_snapshot(
    paths: AntigravityPaths,
    action: str,
    conversation_ids: Iterable[str],
    extra_files: Iterable[Path] = (),
    include_brain: bool = False,
) -> dict:
    """Create a restorable pre-write snapshot of all files that may be touched."""
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
    safe_action = "".join(c if c.isalnum() or c in "-_" else "_" for c in action)[:40]
    snap_id = f"{ts}_{safe_action}"
    snap_dir = paths.backup_root / snap_id
    files_dir = snap_dir / "files"
    files_dir.mkdir(parents=True, exist_ok=True)

    conv_list = list(dict.fromkeys(conversation_ids))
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

    meta = {
        "snapshot_id": snap_id,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "action": action,
        "conversation_ids": conv_list,
        "entries": entries,
    }
    (snap_dir / "meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
    )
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
                        "conversation_ids": meta.get("conversation_ids", []),
                        "file_count": len(meta.get("entries", [])),
                    }
                )
            except Exception:
                continue
    return snaps


def restore_snapshot(
    paths: AntigravityPaths,
    snapshot_id: str,
    *,
    skip_process_check: bool = False,
) -> dict:
    """Restore files from a previously created snapshot."""
    assert_antigravity_closed(skip_process_check=skip_process_check)

    snap_dir = paths.backup_root / snapshot_id
    meta_file = snap_dir / "meta.json"
    if not meta_file.exists():
        raise SafetyError(f"快照不存在: {snapshot_id}")

    meta = json.loads(meta_file.read_text(encoding="utf-8"))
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
            # File did not exist before the operation; remove it on rollback
            if orig.exists():
                if orig.is_dir():
                    shutil.rmtree(orig)
                else:
                    orig.unlink()
                removed += 1

    return {
        "snapshot_id": snapshot_id,
        "restored_count": restored,
        "removed_count": removed,
    }
