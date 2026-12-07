"""Read-only Antigravity conversation transcript reader, artifact viewer, FTS search & Markdown exporter."""

from __future__ import annotations

import base64
import json
import mimetypes
import re
import sqlite3
from pathlib import Path
from typing import Any

from .paths import AntigravityPaths
from .store import StoreError, list_conversations


_USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)
_STRIP_BLOCKS_RE = re.compile(
    r"<(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE)>.*?</(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE)>",
    re.DOTALL,
)
_SYS_MSG_WRAP_RE = re.compile(r"<SYSTEM_MESSAGE>\s*(.*?)\s*</SYSTEM_MESSAGE>", re.DOTALL)
_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg"}
_MAX_TOOL_OUTPUT_CHARS = 3000


def _clean_user_input(raw: str) -> tuple[str, str]:
    """Extract clean user prompt text and optional embedded system notice."""
    if not raw:
        return "", ""
    sys_match = _SYS_MSG_WRAP_RE.search(raw)
    sys_note = sys_match.group(1).strip() if sys_match else ""

    req_match = _USER_REQ_RE.search(raw)
    if req_match:
        return req_match.group(1).strip(), sys_note

    cleaned = _STRIP_BLOCKS_RE.sub("", raw)
    cleaned = _SYS_MSG_WRAP_RE.sub("", cleaned)
    return cleaned.strip(), sys_note


def _format_tool_args(args: Any) -> dict[str, str]:
    if not isinstance(args, dict):
        return {}
    out: dict[str, str] = {}
    for k, v in args.items():
        if isinstance(v, str):
            # Transcript often double-JSON-encodes string args like '"C:\\foo"'
            s = v
            if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
                try:
                    decoded = json.loads(s)
                    if isinstance(decoded, str):
                        s = decoded
                except Exception:
                    pass
            if len(s) > 400:
                s = s[:400] + f"... ({len(s)} 字符)"
            out[str(k)] = s
        else:
            s = json.dumps(v, ensure_ascii=False)
            if len(s) > 400:
                s = s[:400] + "..."
            out[str(k)] = s
    return out


def list_conversation_artifacts(paths: AntigravityPaths, conversation_id: str) -> list[dict[str, Any]]:
    """List user-facing artifact files in brain/<conversation_id>/."""
    bdir = paths.brain_conv_dir(conversation_id)
    if not bdir.exists():
        return []
    artifacts: list[dict[str, Any]] = []
    for child in sorted(bdir.iterdir(), key=lambda p: p.name.lower()):
        if child.is_dir() or child.name.startswith(".") or child.name.endswith(".metadata.json"):
            continue
        meta_path = bdir / f"{child.name}.metadata.json"
        meta: dict[str, Any] = {}
        if meta_path.exists():
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except Exception:
                meta = {}
        ext = child.suffix.lower()
        artifacts.append(
            {
                "name": child.name,
                "size": child.stat().st_size,
                "is_image": ext in _IMAGE_EXTS,
                "is_markdown": ext in {".md", ".markdown"},
                "summary": str(meta.get("summary") or ""),
                "updated_at": str(meta.get("updatedAt") or ""),
                "user_facing": bool(meta.get("userFacing", True)),
            }
        )
    return artifacts


def read_artifact_content(
    paths: AntigravityPaths, conversation_id: str, filename: str
) -> dict[str, Any]:
    """Safely read an artifact file from brain/<conversation_id>/."""
    if not filename or "/" in filename or "\\" in filename or ".." in filename:
        raise StoreError("非法的文件名。")
    target = paths.brain_conv_dir(conversation_id) / filename
    if not target.exists() or not target.is_file():
        raise StoreError(f"找不到 Artifact 文件: {filename}")

    ext = target.suffix.lower()
    if ext in _IMAGE_EXTS:
        ctype, _ = mimetypes.guess_type(str(target))
        ctype = ctype or "application/octet-stream"
        b64 = base64.b64encode(target.read_bytes()).decode("ascii")
        return {
            "name": filename,
            "kind": "image",
            "mime": ctype,
            "data_uri": f"data:{ctype};base64,{b64}",
            "size": target.stat().st_size,
        }

    raw_bytes = target.read_bytes()
    truncated = False
    max_bytes = 512 * 1024
    if len(raw_bytes) > max_bytes:
        raw_bytes = raw_bytes[:max_bytes]
        truncated = True
    text = raw_bytes.decode("utf-8", errors="replace")
    return {
        "name": filename,
        "kind": "markdown" if ext in {".md", ".markdown"} else "text",
        "content": text,
        "truncated": truncated,
        "size": target.stat().st_size,
    }


def _parse_transcript_file(jsonl_path: Path) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    messages: list[dict[str, Any]] = []
    models: set[str] = set()
    user_turns = 0
    assistant_turns = 0
    tool_calls_count = 0
    total_in = 0
    total_out = 0
    total_cache = 0

    with jsonl_path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue

            rec_type = obj.get("type") or ""
            step_idx = int(obj.get("step_index") or 0)
            created_at = str(obj.get("created_at") or "")

            if rec_type == "USER_INPUT":
                user_text, sys_note = _clean_user_input(str(obj.get("content") or ""))
                if sys_note:
                    messages.append(
                        {
                            "step_index": step_idx,
                            "role": "system",
                            "created_at": created_at,
                            "content": sys_note,
                            "thinking": "",
                            "tool_calls": [],
                            "model": "",
                        }
                    )
                if user_text:
                    user_turns += 1
                    messages.append(
                        {
                            "step_index": step_idx,
                            "role": "user",
                            "created_at": created_at,
                            "content": user_text,
                            "thinking": "",
                            "tool_calls": [],
                            "model": "",
                        }
                    )
            elif rec_type == "PLANNER_RESPONSE":
                content = str(obj.get("content") or "").strip()
                thinking = str(obj.get("thinking") or "").strip()
                raw_calls = obj.get("tool_calls") or []
                calls = [
                    {
                        "name": str(tc.get("name") or "tool"),
                        "args": _format_tool_args(tc.get("args")),
                    }
                    for tc in raw_calls
                    if isinstance(tc, dict)
                ]
                model = str(obj.get("model") or "")
                if model:
                    models.add(model)
                in_tok = int(obj.get("input_tokens") or 0)
                out_tok = int(obj.get("output_tokens") or 0)
                cache_tok = int(obj.get("cache_read_tokens") or 0)
                total_in += in_tok
                total_out += out_tok
                total_cache += cache_tok
                tool_calls_count += len(calls)
                if content:
                    assistant_turns += 1
                if content or thinking or calls:
                    messages.append(
                        {
                            "step_index": step_idx,
                            "role": "assistant",
                            "created_at": created_at,
                            "content": content,
                            "thinking": thinking,
                            "tool_calls": calls,
                            "model": model,
                            "input_tokens": in_tok,
                            "output_tokens": out_tok,
                            "cache_read_tokens": cache_tok,
                        }
                    )
            elif rec_type == "GENERIC":
                raw_out = str(obj.get("content") or "").strip()
                if not raw_out:
                    continue
                truncated = len(raw_out) > _MAX_TOOL_OUTPUT_CHARS
                preview = raw_out[:_MAX_TOOL_OUTPUT_CHARS] if truncated else raw_out
                messages.append(
                    {
                        "step_index": step_idx,
                        "role": "tool",
                        "created_at": created_at,
                        "content": preview,
                        "truncated": truncated,
                        "thinking": "",
                        "tool_calls": [],
                        "model": "",
                    }
                )
            elif rec_type == "SYSTEM_MESSAGE":
                raw_sys = str(obj.get("content") or "").strip()
                m = _SYS_MSG_WRAP_RE.search(raw_sys)
                text = m.group(1).strip() if m else raw_sys
                if text:
                    messages.append(
                        {
                            "step_index": step_idx,
                            "role": "system",
                            "created_at": created_at,
                            "content": text,
                            "thinking": "",
                            "tool_calls": [],
                            "model": "",
                        }
                    )

    stats = {
        "user_turns": user_turns,
        "assistant_turns": assistant_turns,
        "tool_calls_count": tool_calls_count,
        "total_input_tokens": total_in,
        "total_output_tokens": total_out,
        "total_cache_read_tokens": total_cache,
        "models": sorted(models),
    }
    return messages, stats


def _fallback_from_fts(paths: AntigravityPaths, conversation_id: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    messages: list[dict[str, Any]] = []
    if not paths.summaries_db.exists():
        return messages, {
            "user_turns": 0,
            "assistant_turns": 0,
            "tool_calls_count": 0,
            "total_input_tokens": 0,
            "total_output_tokens": 0,
            "total_cache_read_tokens": 0,
            "models": [],
        }

    con = sqlite3.connect(f"file:{paths.summaries_db.as_posix()}?mode=ro", uri=True)
    try:
        rows = con.execute(
            """
            SELECT chunk_index, chunk_first_step, user_body, agent_body
            FROM conversations_fts
            WHERE conversation_id = ? AND chunk_index >= 0
            ORDER BY chunk_index ASC
            """,
            (conversation_id,),
        ).fetchall()
    finally:
        con.close()

    u_cnt = 0
    a_cnt = 0
    for chunk_idx, first_step, u_body, a_body in rows:
        if u_body and str(u_body).strip():
            u_cnt += 1
            messages.append(
                {
                    "step_index": int(first_step or chunk_idx),
                    "role": "user",
                    "created_at": "",
                    "content": str(u_body).strip(),
                    "thinking": "",
                    "tool_calls": [],
                    "model": "",
                }
            )
        if a_body and str(a_body).strip():
            a_cnt += 1
            messages.append(
                {
                    "step_index": int(first_step or chunk_idx) + 1,
                    "role": "assistant",
                    "created_at": "",
                    "content": str(a_body).strip(),
                    "thinking": "",
                    "tool_calls": [],
                    "model": "",
                }
            )
    return messages, {
        "user_turns": u_cnt,
        "assistant_turns": a_cnt,
        "tool_calls_count": 0,
        "total_input_tokens": 0,
        "total_output_tokens": 0,
        "total_cache_read_tokens": 0,
        "models": [],
    }


def read_conversation_detail(paths: AntigravityPaths, conversation_id: str) -> dict[str, Any]:
    """Read full structured conversation history and artifacts for the session browser."""
    convs = list_conversations(paths, include_hashes=False)
    conv_info = next((c for c in convs if c["conversation_id"] == conversation_id), None)
    if not conv_info:
        raise StoreError(f"未找到对话: {conversation_id}")

    logs_dir = paths.brain_conv_dir(conversation_id) / ".system_generated" / "logs"
    full_path = logs_dir / "transcript_full.jsonl"
    compact_path = logs_dir / "transcript.jsonl"

    if full_path.exists():
        messages, stats = _parse_transcript_file(full_path)
        source = "transcript_full"
    elif compact_path.exists():
        messages, stats = _parse_transcript_file(compact_path)
        source = "transcript"
    else:
        messages, stats = _fallback_from_fts(paths, conversation_id)
        source = "fts_fallback"

    stats["source"] = source
    artifacts = list_conversation_artifacts(paths, conversation_id)

    return {
        "conversation": conv_info,
        "stats": stats,
        "artifacts": artifacts,
        "messages": messages,
    }


def render_conversation_markdown(detail: dict[str, Any], include_tools: bool = False) -> str:
    """Render a conversation detail payload into a clean readable Markdown document."""
    c = detail["conversation"]
    st = detail["stats"]
    lines = [
        f"# {c.get('title') or '(无标题对话)'}",
        "",
        f"- **Conversation ID**: `{c.get('conversation_id')}`",
        f"- **工作区**: `{c.get('project_name')}` (`{c.get('local_path')}`)",
        f"- **最后修改**: {c.get('last_modified_time')}",
        f"- **步骤数**: {c.get('step_count')} · **模型**: {', '.join(st.get('models') or []) or '-'}",
        "",
        "---",
        "",
    ]

    for msg in detail.get("messages", []):
        role = msg.get("role")
        if role == "user":
            lines.append(f"## 用户 ({msg.get('created_at', '')})")
            lines.append("")
            lines.append(msg.get("content", ""))
            lines.append("")
        elif role == "assistant":
            has_content = bool(msg.get("content"))
            has_tools = bool(msg.get("tool_calls"))
            if not has_content and not include_tools:
                continue
            lines.append(f"## 助手 ({msg.get('created_at', '')})")
            lines.append("")
            if include_tools and msg.get("thinking"):
                lines.append("<details><summary>思考过程</summary>\n")
                lines.append(msg["thinking"])
                lines.append("\n</details>\n")
            if include_tools and has_tools:
                lines.append("<details><summary>工具调用</summary>\n")
                for tc in msg["tool_calls"]:
                    lines.append(f"- `{tc['name']}`: `{json.dumps(tc.get('args', {}), ensure_ascii=False)}`")
                lines.append("\n</details>\n")
            if has_content:
                lines.append(msg["content"])
                lines.append("")
        elif role == "tool" and include_tools:
            lines.append("<details><summary>工具输出</summary>\n\n```text")
            lines.append(msg.get("content", ""))
            lines.append("```\n</details>\n")

    return "\n".join(lines).strip() + "\n"


def search_conversations_fts(paths: AntigravityPaths, query: str) -> list[dict[str, Any]]:
    """Full-text search conversations via SQLite FTS5 (read-only) with safe fallback."""
    q = query.strip()
    if not q or not paths.summaries_db.exists():
        return []

    con = sqlite3.connect(f"file:{paths.summaries_db.as_posix()}?mode=ro", uri=True)
    try:
        # Quote tokens safely for FTS5 phrase/prefix matching
        tokens = [t.replace('"', '""') for t in re.split(r"\s+", q) if t]
        fts_expr = " ".join(f'"{t}"*' for t in tokens)
        matched: dict[str, str] = {}
        try:
            rows = con.execute(
                """
                SELECT conversation_id,
                       snippet(conversations_fts, -1, '【', '】', '…', 24) AS snip
                FROM conversations_fts
                WHERE conversations_fts MATCH ?
                LIMIT 200
                """,
                (fts_expr,),
            ).fetchall()
            for cid, snip in rows:
                if cid not in matched:
                    matched[cid] = str(snip or "").strip()
        except sqlite3.OperationalError:
            # Fallback to LIKE if special FTS characters caused an error
            like = f"%{q}%"
            rows = con.execute(
                """
                SELECT DISTINCT conversation_id
                FROM conversations_fts
                WHERE title LIKE ? OR workspace LIKE ? OR project LIKE ? OR user_body LIKE ? OR agent_body LIKE ?
                LIMIT 200
                """,
                (like, like, like, like, like),
            ).fetchall()
            for (cid,) in rows:
                matched[cid] = ""
        return [{"conversation_id": cid, "snippet": snip} for cid, snip in matched.items()]
    finally:
        con.close()
