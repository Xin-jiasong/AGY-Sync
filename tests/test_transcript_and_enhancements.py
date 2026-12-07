"""Tests for transcript viewer, artifact preview, FTS search, Markdown export, and smart move skip."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

from agy_sync.safety import list_snapshots
from agy_sync.server import AgySyncApp, create_http_server
from agy_sync.store import StoreError, move_conversations
from agy_sync.transcript import (
    read_artifact_content,
    read_conversation_detail,
    render_conversation_markdown,
    search_conversations_fts,
)
from tests.test_store_and_safety import create_mock_antigravity, seed_conversation


class TestTranscriptAndMoveGuard(unittest.TestCase):
    def test_move_skips_same_workspace_and_blocks_all_same(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            p_a = "11111111-1111-1111-1111-111111111111"
            p_b = "22222222-2222-2222-2222-222222222222"
            c_a = "aaaa1111-1111-1111-1111-111111111111"
            c_b = "bbbb2222-2222-2222-2222-222222222222"

            paths = create_mock_antigravity(root, [(p_a, "Alpha", r"D:\W\Alpha"), (p_b, "Beta", r"D:\W\Beta")])
            seed_conversation(paths, conv_id=c_a, title="In Alpha", proj_id=p_a, proj_name="Alpha", local_path=r"D:\W\Alpha")
            seed_conversation(paths, conv_id=c_b, title="In Beta", proj_id=p_b, proj_name="Beta", local_path=r"D:\W\Beta")

            # Moving c_a to Alpha should raise StoreError and create NO snapshot
            with self.assertRaises(StoreError):
                move_conversations(paths, [c_a], p_a, skip_process_check=True)
            self.assertEqual(len(list_snapshots(paths)), 0)

            # Moving [c_a, c_b] to Beta should move c_a and skip c_b
            res = move_conversations(paths, [c_a, c_b], p_b, skip_process_check=True)
            self.assertEqual(res["moved_ids"], [c_a])
            self.assertEqual(res["skipped_ids"], [c_b])

    def test_transcript_reader_artifacts_fts_and_http_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            p_a = "11111111-1111-1111-1111-111111111111"
            cid = "cccc3333-3333-3333-3333-333333333333"
            paths = create_mock_antigravity(root, [(p_a, "Alpha", r"D:\W\Alpha")])
            seed_conversation(
                paths,
                conv_id=cid,
                title="Modbus Protocol Debug",
                proj_id=p_a,
                proj_name="Alpha",
                local_path=r"D:\W\Alpha",
                user_text="排查 Modbus CRC16 校验错误",
                artifact_text="# CRC Report\nChecked polynomial 0xA001.",
            )

            # Seed matching step indices 0..3 in mock conversation db
            cdb_con = sqlite3.connect(str(paths.conversation_db(cid)))
            for idx in range(1, 4):
                cdb_con.execute("INSERT OR REPLACE INTO steps VALUES (?, ?)", (idx, b"ok"))
            cdb_con.commit()
            cdb_con.close()

            # Write realistic transcript_full.jsonl
            logs_dir = paths.brain_conv_dir(cid) / ".system_generated" / "logs"
            records = [
                {
                    "step_index": 0,
                    "type": "USER_INPUT",
                    "created_at": "2026-12-07T04:00:00Z",
                    "content": "<USER_REQUEST>\n帮我排查 Modbus CRC16 校验错误\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\ntime\n</ADDITIONAL_METADATA>",
                },
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-12-07T04:00:02Z",
                    "model": "gemini-4-neon-high",
                    "input_tokens": 2000,
                    "output_tokens": 400,
                    "thinking": "Need to inspect CRC table.",
                    "tool_calls": [{"name": "read_file", "args": {"Path": '"D:\\W\\Alpha\\crc.c"'}}],
                },
                {
                    "step_index": 2,
                    "type": "GENERIC",
                    "created_at": "2026-12-07T04:00:03Z",
                    "content": "uint16_t crc16(const uint8_t *buf) { ... }",
                },
                {
                    "step_index": 3,
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-12-07T04:00:05Z",
                    "model": "gemini-4-neon-high",
                    "input_tokens": 2400,
                    "output_tokens": 300,
                    "content": "问题出在字节序反转，已定位修复方案。",
                },
            ]
            (logs_dir / "transcript_full.jsonl").write_text(
                "\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n",
                encoding="utf-8",
            )

            # 1. Direct detail read
            detail = read_conversation_detail(paths, cid)
            self.assertEqual(detail["stats"]["source"], "transcript_full")
            self.assertEqual(detail["stats"]["user_turns"], 1)
            self.assertEqual(detail["stats"]["assistant_turns"], 1)
            self.assertEqual(detail["stats"]["tool_calls_count"], 1)
            self.assertEqual(detail["messages"][0]["content"], "帮我排查 Modbus CRC16 校验错误")
            self.assertEqual(len(detail["artifacts"]), 1)
            self.assertEqual(detail["artifacts"][0]["name"], "plan.md")

            # 2. Artifact read + path traversal block
            art = read_artifact_content(paths, cid, "plan.md")
            self.assertEqual(art["kind"], "markdown")
            self.assertIn("0xA001", art["content"])
            with self.assertRaises(StoreError):
                read_artifact_content(paths, cid, "../secret.txt")

            # 3. Markdown export
            md_clean = render_conversation_markdown(detail, include_tools=False)
            self.assertIn("问题出在字节序反转", md_clean)
            self.assertNotIn("工具调用", md_clean)
            md_full = render_conversation_markdown(detail, include_tools=True)
            self.assertIn("工具调用", md_full)

            # 4. FTS5 search
            matches = search_conversations_fts(paths, "Modbus")
            self.assertEqual([m["conversation_id"] for m in matches], [cid])

            # 5. Live HTTP endpoints
            app = AgySyncApp(paths, http_port=0, enable_discovery=False, skip_process_check=True)
            srv = create_http_server(app, bind_host="127.0.0.1")
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                base = f"http://127.0.0.1:{app.http_port}"
                d_json = json.loads(urllib.request.urlopen(f"{base}/api/conversations/detail?id={cid}").read())
                self.assertEqual(d_json["stats"]["user_turns"], 1)
                s_json = json.loads(urllib.request.urlopen(f"{base}/api/conversations/search?q=Modbus").read())
                self.assertEqual(len(s_json["matches"]), 1)
                a_json = json.loads(
                    urllib.request.urlopen(f"{base}/api/conversations/artifact?id={cid}&name=plan.md").read()
                )
                self.assertIn("CRC Report", a_json["content"])
                md_bytes = urllib.request.urlopen(f"{base}/api/conversations/markdown?id={cid}").read()
                self.assertIn("Modbus Protocol Debug", md_bytes.decode("utf-8"))
            finally:
                srv.shutdown()
                srv.server_close()

    def test_retracted_messages_detected_and_excluded_from_markdown(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            p_a = "11111111-1111-1111-1111-111111111111"
            cid = "dddd4444-4444-4444-4444-444444444444"
            paths = create_mock_antigravity(root, [(p_a, "Alpha", r"D:\W\Alpha")])
            seed_conversation(
                paths,
                conv_id=cid,
                title="Retract Test",
                proj_id=p_a,
                proj_name="Alpha",
                local_path=r"D:\W\Alpha",
            )
            # Mock db has active steps 0..2
            cdb_con = sqlite3.connect(str(paths.conversation_db(cid)))
            for idx in range(1, 3):
                cdb_con.execute("INSERT OR REPLACE INTO steps VALUES (?, ?)", (idx, b"ok"))
            cdb_con.commit()
            cdb_con.close()

            logs_dir = paths.brain_conv_dir(cid) / ".system_generated" / "logs"
            records = [
                {
                    "step_index": 0,
                    "type": "USER_INPUT",
                    "status": "DONE",
                    "created_at": "2026-12-07T04:00:00Z",
                    "content": "<USER_REQUEST>\n打错了的提问\n</USER_REQUEST>",
                },
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "status": "CANCELED",
                    "created_at": "2026-12-07T04:00:01Z",
                    "content": "中断的回复",
                },
                {
                    "step_index": 0,
                    "type": "USER_INPUT",
                    "status": "DONE",
                    "created_at": "2026-12-07T04:00:10Z",
                    "content": "<USER_REQUEST>\n正确的提问\n</USER_REQUEST>",
                },
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "created_at": "2026-12-07T04:00:12Z",
                    "content": "正确的回复",
                },
                {
                    "step_index": 5,
                    "type": "USER_INPUT",
                    "status": "DONE",
                    "created_at": "2026-12-07T04:00:20Z",
                    "content": "<USER_REQUEST>\n尾部撤回未重发的提问\n</USER_REQUEST>",
                },
            ]
            (logs_dir / "transcript_full.jsonl").write_text(
                "\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n",
                encoding="utf-8",
            )

            detail = read_conversation_detail(paths, cid)
            self.assertEqual(detail["stats"]["user_turns"], 1)
            self.assertEqual(detail["stats"]["retracted_user_turns"], 2)
            self.assertEqual(detail["stats"]["retracted_count"], 3)

            active_users = [m["content"] for m in detail["messages"] if m["role"] == "user" and not m["retracted"]]
            retracted_users = [m["content"] for m in detail["messages"] if m["role"] == "user" and m["retracted"]]
            self.assertEqual(active_users, ["正确的提问"])
            self.assertEqual(retracted_users, ["打错了的提问", "尾部撤回未重发的提问"])

            md_default = render_conversation_markdown(detail)
            self.assertIn("正确的提问", md_default)
            self.assertNotIn("打错了的提问", md_default)
            self.assertNotIn("尾部撤回未重发的提问", md_default)

            md_with_retracted = render_conversation_markdown(detail, include_retracted=True)
            self.assertIn("打错了的提问", md_with_retracted)


if __name__ == "__main__":
    unittest.main()
