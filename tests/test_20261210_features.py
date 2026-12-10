"""Unit and integration tests for the 2026-12-10 feature update:
1. Fork branch parent extraction & catalog propagation
2. SubAgent role & /btw side-question discovery, detail viewer, move, and sync toggle
3. LAN sync SubAgent false-positive filtering
4. Anti-nested rollback guard & single-guard retention
5. Snapshot max_snapshots auto-pruning & manual deletion
6. Antigravity client version detection & mismatch warnings (LAN + rollback preview)
"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

from agy_sync.paths import AntigravityPaths, windows_path_to_uris
from agy_sync.proto_wire import (
    WireField,
    encode_fields,
    extract_trajectory_workspace_info,
    make_tag,
    upsert_agyhub_summaries,
)


def _encode_bytes_field(field_number: int, payload: bytes) -> bytes:
    return encode_fields([WireField(field_number, 2, make_tag(field_number, 2), payload)])
from agy_sync.safety import (
    SafetyError,
    create_snapshot,
    delete_snapshot,
    list_snapshots,
    preview_rollback,
    prune_snapshots,
    restore_snapshot,
)
from agy_sync.server import AgySyncApp, create_http_server
from agy_sync.settings import load_settings, save_settings
from agy_sync.store import (
    SIDE_QUESTION_TRAJECTORY_TYPE,
    compare_catalogs,
    export_bundle,
    import_bundle,
    inspect_bundle,
    list_conversations,
    move_conversations,
    scan_side_questions,
)
from agy_sync.transcript import read_conversation_detail
from tests.test_proto_wire import build_sample_raw_summary, build_sample_trajectory_blob
from tests.test_store_and_safety import create_mock_antigravity, seed_conversation


def _seed_fork_conversation(
    paths: AntigravityPaths,
    *,
    conv_id: str,
    fork_parent_id: str,
    title: str,
    proj_id: str,
    proj_name: str,
    local_path: str,
) -> None:
    seed_conversation(
        paths,
        conv_id=conv_id,
        title=title,
        proj_id=proj_id,
        proj_name=proj_name,
        local_path=local_path,
        step_count=15,
        last_modified="2026-12-10 09:00:00+00:00",
    )
    # Append protobuf field 24 (fork_parent_id) to raw_summary in DB & hub.pb
    con = sqlite3.connect(str(paths.summaries_db))
    raw_sum = con.execute(
        "SELECT raw_summary FROM conversation_summaries WHERE conversation_id = ?", (conv_id,)
    ).fetchone()[0]
    new_raw = bytes(raw_sum) + _encode_bytes_field(24, fork_parent_id.encode("utf-8"))
    con.execute(
        "UPDATE conversation_summaries SET raw_summary = ? WHERE conversation_id = ?",
        (new_raw, conv_id),
    )
    con.commit()
    con.close()
    old_hub = paths.hub_summaries_pb.read_bytes()
    paths.hub_summaries_pb.write_bytes(upsert_agyhub_summaries(old_hub, {conv_id: new_raw}))


def _seed_subagent(
    paths: AntigravityPaths,
    *,
    sub_id: str,
    parent_id: str,
    proj_id: str,
    local_path: str,
    agent_type: str = "research",
    role_name: str = "Fix Commit Code Reviewer",
) -> None:
    uri_plain, uri_enc = windows_path_to_uris(local_path)
    base_traj = build_sample_trajectory_blob(sub_id, uri_plain, uri_enc, proj_id)
    role_sub = _encode_bytes_field(1, agent_type.encode("utf-8")) + _encode_bytes_field(
        2, role_name.encode("utf-8")
    )
    traj_blob = base_traj + _encode_bytes_field(8, role_sub)
    raw_sum = build_sample_raw_summary(sub_id, "", uri_plain, uri_enc, proj_id)

    cdb = paths.conversation_db(sub_id)
    con = sqlite3.connect(str(cdb))
    con.executescript(
        """
        CREATE TABLE trajectory_meta (trajectory_id text PRIMARY KEY, cascade_id text, trajectory_type integer, source integer);
        CREATE TABLE steps (idx integer PRIMARY KEY, step_payload blob);
        CREATE TABLE trajectory_metadata_blob (id text PRIMARY KEY, data blob);
        """
    )
    con.execute("INSERT INTO trajectory_meta VALUES (?, ?, 4, 1)", ("traj-" + sub_id[:8], sub_id))
    con.execute("INSERT INTO steps VALUES (0, ?)", (b"subagent-step-0",))
    con.execute("INSERT INTO steps VALUES (1, ?)", (b"subagent-step-1",))
    con.execute("INSERT INTO trajectory_metadata_blob VALUES ('main', ?)", (traj_blob,))
    con.commit()
    con.close()

    scon = sqlite3.connect(str(paths.summaries_db))
    scon.execute(
        """
        INSERT INTO conversation_summaries (
            conversation_id, title, preview, step_count, last_modified_time,
            workspace_uris, status, project_id, agent_name, parent_conversation_id,
            nesting_depth, last_user_input_time, app_data_dir, raw_summary
        ) VALUES (?, '', '', 2, '2026-12-10 08:30:00+00:00', ?, 'CASCADE_RUN_STATUS_IDLE', ?, ?, ?, 1,
                  '2026-12-10 08:30:00+00:00', 'antigravity', ?)
        """,
        (sub_id, json.dumps([uri_enc]), proj_id, agent_type, parent_id, raw_sum),
    )
    scon.commit()
    scon.close()

    logs_dir = paths.brain_conv_dir(sub_id) / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    records = [
        {
            "step_index": 0,
            "type": "SYSTEM_MESSAGE",
            "status": "DONE",
            "created_at": "2026-12-10T08:29:00Z",
            "content": "<SYSTEM_MESSAGE>Review all commits in detail.</SYSTEM_MESSAGE>",
        },
        {
            "step_index": 1,
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": "2026-12-10T08:30:00Z",
            "content": "Code review complete: no blockers found.",
            "model": "gemini-test",
        },
    ]
    (logs_dir / "transcript_full.jsonl").write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n",
        encoding="utf-8",
    )


def _seed_side_question(
    paths: AntigravityPaths,
    *,
    sq_id: str,
    parent_id: str,
    proj_id: str,
    local_path: str,
    question: str = "这里的缓存是如何失效的？",
) -> None:
    uri_plain, uri_enc = windows_path_to_uris(local_path)
    traj_blob = build_sample_trajectory_blob(sq_id, uri_plain, uri_enc, proj_id)
    # parent_references entry: field 6 = parent_id
    parent_ref_blob = _encode_bytes_field(6, parent_id.encode("utf-8"))

    cdb = paths.conversation_db(sq_id)
    con = sqlite3.connect(str(cdb))
    con.executescript(
        """
        CREATE TABLE trajectory_meta (trajectory_id text PRIMARY KEY, cascade_id text, trajectory_type integer, source integer);
        CREATE TABLE steps (idx integer PRIMARY KEY, step_payload blob);
        CREATE TABLE trajectory_metadata_blob (id text PRIMARY KEY, data blob);
        CREATE TABLE parent_references (idx integer PRIMARY KEY, data blob);
        """
    )
    con.execute(
        "INSERT INTO trajectory_meta VALUES (?, ?, ?, 1)",
        ("traj-" + sq_id[:8], sq_id, SIDE_QUESTION_TRAJECTORY_TYPE),
    )
    con.execute("INSERT INTO steps VALUES (0, ?)", (b"copied-parent-step",))
    con.execute("INSERT INTO steps VALUES (1, ?)", (b"btw-user-step",))
    con.execute("INSERT INTO steps VALUES (2, ?)", (b"btw-reply-step",))
    con.execute("INSERT INTO trajectory_metadata_blob VALUES ('main', ?)", (traj_blob,))
    con.execute("INSERT INTO parent_references VALUES (0, ?)", (parent_ref_blob,))
    con.commit()
    con.close()

    logs_dir = paths.brain_conv_dir(sq_id) / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    records = [
        {
            "step_index": 1,
            "type": "USER_INPUT",
            "status": "DONE",
            "created_at": "2026-12-10T09:10:00Z",
            "content": f"<USER_REQUEST>{question}</USER_REQUEST>",
        },
        {
            "step_index": 2,
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": "2026-12-10T09:10:05Z",
            "content": "缓存按 (path, mtime_ns, size) 自动失效。",
            "model": "gemini-test",
        },
    ]
    (logs_dir / "transcript_full.jsonl").write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n",
        encoding="utf-8",
    )


class Test20261210Features(unittest.TestCase):
    def test_fork_parent_extraction_and_catalog(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            paths = create_mock_antigravity(root, [("proj-a", "Alpha", r"D:\Work\Alpha")])
            root_id = "11111111-1111-4111-8111-111111111111"
            fork_id = "22222222-2222-4222-8222-222222222222"
            seed_conversation(
                paths,
                conv_id=root_id,
                title="Root Conversation",
                proj_id="proj-a",
                proj_name="Alpha",
                local_path=r"D:\Work\Alpha",
            )
            _seed_fork_conversation(
                paths,
                conv_id=fork_id,
                fork_parent_id=root_id,
                title="Forked Branch",
                proj_id="proj-a",
                proj_name="Alpha",
                local_path=r"D:\Work\Alpha",
            )

            convs = list_conversations(paths, include_hashes=True)
            by_id = {c["conversation_id"]: c for c in convs}
            self.assertEqual(by_id[root_id]["fork_parent_id"], "")
            self.assertEqual(by_id[fork_id]["fork_parent_id"], root_id)

            detail = read_conversation_detail(paths, fork_id)
            self.assertEqual(detail["conversation"]["fork_parent_id"], root_id)
            self.assertEqual(detail["conversation"]["fork_parent_title"], "Root Conversation")

            diff = compare_catalogs(convs, [])
            diff_by_id = {d["conversation_id"]: d for d in diff}
            self.assertEqual(diff_by_id[fork_id]["fork_parent_id"], root_id)

    def test_subagent_and_side_question_discovery_detail_move_and_sync(self) -> None:
        proj_a = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
        proj_b = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
        proj_b_remote = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
        main_id = "10000000-0000-4000-8000-000000000001"
        sub_id = "20000000-0000-4000-8000-000000000002"
        btw_id = "30000000-0000-4000-8000-000000000003"
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            dev_a = create_mock_antigravity(
                root / "dev_a",
                [
                    (proj_a, "Alpha", r"D:\Work\Alpha"),
                    (proj_b, "Beta", r"D:\Work\Beta"),
                ],
            )
            dev_b = create_mock_antigravity(
                root / "dev_b",
                [(proj_b_remote, "Beta", r"D:\Work\Beta")],
            )

            seed_conversation(
                dev_a,
                conv_id=main_id,
                title="Main Coding Session",
                proj_id=proj_a,
                proj_name="Alpha",
                local_path=r"D:\Work\Alpha",
            )
            _seed_subagent(
                dev_a,
                sub_id=sub_id,
                parent_id=main_id,
                proj_id=proj_a,
                local_path=r"D:\Work\Alpha",
            )
            _seed_side_question(
                dev_a,
                sq_id=btw_id,
                parent_id=main_id,
                proj_id=proj_a,
                local_path=r"D:\Work\Alpha",
            )

            # 1. Discovery & attachment
            convs = list_conversations(dev_a, include_hashes=True)
            by_id = {c["conversation_id"]: c for c in convs}
            main_c = by_id[main_id]
            self.assertEqual(main_c["subagent_count"], 1)
            self.assertEqual(main_c["side_question_count"], 1)
            self.assertEqual(len(main_c["children"]), 2)
            child_types = {ch["conversation_id"]: ch["child_type"] for ch in main_c["children"]}
            self.assertEqual(child_types[sub_id], "subagent")
            self.assertEqual(child_types[btw_id], "side_question")
            self.assertIn("Fix Commit Code Reviewer", by_id[sub_id]["title"])

            # 2. LAN catalog comparison MUST exclude SubAgent rows
            diff = compare_catalogs(convs, [])
            diff_ids = [d["conversation_id"] for d in diff]
            self.assertEqual(diff_ids, [main_id])

            # 3. Detail viewer works for BOTH SubAgent and /btw side-question
            sub_detail = read_conversation_detail(dev_a, sub_id)
            self.assertEqual(sub_detail["conversation"]["child_type"], "subagent")
            self.assertEqual(sub_detail["conversation"]["parent_title"], "Main Coding Session")
            self.assertTrue(any(m.get("is_subagent_prompt") for m in sub_detail["messages"]))

            sq_detail = read_conversation_detail(dev_a, btw_id)
            self.assertEqual(sq_detail["conversation"]["child_type"], "side_question")
            self.assertEqual(sq_detail["conversation"]["parent_title"], "Main Coding Session")
            self.assertEqual(sq_detail["stats"]["user_turns"], 1)
            self.assertIn("缓存", sq_detail["messages"][0]["content"])

            # 4. Moving main conversation rewrites project_id on /btw side-question too!
            move_res = move_conversations(
                dev_a, [main_id], proj_b, skip_process_check=True
            )
            self.assertIn(btw_id, move_res["moved_side_question_ids"])
            sq_con = sqlite3.connect(str(dev_a.conversation_db(btw_id)))
            sq_blob = sq_con.execute(
                "SELECT data FROM trajectory_metadata_blob WHERE id='main'"
            ).fetchone()[0]
            sq_con.close()
            self.assertEqual(extract_trajectory_workspace_info(sq_blob)["project_id"], proj_b)

            # 5. Export with include_side_questions=False omits side-question
            zip_no_sq = root / "no_sq.agysync.zip"
            exp_no_sq = export_bundle(
                dev_a,
                [main_id],
                zip_no_sq,
                include_side_questions=False,
                skip_process_check=True,
            )
            self.assertEqual(exp_no_sq["side_question_count"], 0)

            # 6. Export with include_side_questions=True bundles side-question and imports cleanly
            zip_with_sq = root / "with_sq.agysync.zip"
            exp_with_sq = export_bundle(
                dev_a,
                [main_id],
                zip_with_sq,
                include_side_questions=True,
                skip_process_check=True,
            )
            self.assertEqual(exp_with_sq["side_question_count"], 1)

            insp = inspect_bundle(dev_b, zip_with_sq)
            self.assertEqual(insp["side_question_count"], 1)

            imp_res = import_bundle(dev_b, zip_with_sq, skip_process_check=True)
            self.assertEqual(imp_res["side_question_count"], 1)
            # Side-question DB exists on dev_b with remapped project_id=proj_b_remote
            self.assertTrue(dev_b.conversation_db(btw_id).exists())
            b_sq_con = sqlite3.connect(str(dev_b.conversation_db(btw_id)))
            b_sq_blob = b_sq_con.execute(
                "SELECT data FROM trajectory_metadata_blob WHERE id='main'"
            ).fetchone()[0]
            b_sq_con.close()
            self.assertEqual(
                extract_trajectory_workspace_info(b_sq_blob)["project_id"], proj_b_remote
            )
            # And MUST NOT be inserted into conversation_summaries.db
            b_sum_con = sqlite3.connect(str(dev_b.summaries_db))
            row = b_sum_con.execute(
                "SELECT conversation_id FROM conversation_summaries WHERE conversation_id = ?",
                (btw_id,),
            ).fetchone()
            b_sum_con.close()
            self.assertIsNone(row)
            # Yet list_conversations on dev_b discovers it and attaches it to main_id!
            b_convs = {c["conversation_id"]: c for c in list_conversations(dev_b, include_hashes=False)}
            self.assertEqual(b_convs[main_id]["side_question_count"], 1)

    def test_anti_nested_rollback_and_single_guard_retention(self) -> None:
        proj_a = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"
        proj_b = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee"
        conv_id = "40000000-0000-4000-8000-000000000004"
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            paths = create_mock_antigravity(
                root,
                [(proj_a, "Alpha", r"D:\Work\Alpha"), (proj_b, "Beta", r"D:\Work\Beta")],
            )
            seed_conversation(
                paths,
                conv_id=conv_id,
                title="Rollback Target",
                proj_id=proj_a,
                proj_name="Alpha",
                local_path=r"D:\Work\Alpha",
            )

            move_res = move_conversations(paths, [conv_id], proj_b, skip_process_check=True)
            orig_snap = move_res["snapshot_id"]

            # Rollback #1 on normal snapshot -> creates 1 rollback guard
            rb1 = restore_snapshot(paths, orig_snap, mode="surgical", skip_process_check=True)
            guard1 = rb1["safety_snapshot_id"]
            self.assertTrue(bool(guard1))
            self.assertFalse(rb1["skipped_safety_backup"])

            snaps_after_rb1 = list_snapshots(paths)
            guards = [s for s in snaps_after_rb1 if s["is_rollback_guard"]]
            self.assertEqual(len(guards), 1)
            self.assertEqual(guards[0]["snapshot_id"], guard1)

            # Previewing the rollback guard flags is_rollback_guard=True
            prev_guard = preview_rollback(paths, guard1)
            self.assertTrue(prev_guard["is_rollback_guard"])

            # Rollback #2 on the guard snapshot itself -> MUST NOT create a nested guard!
            rb2 = restore_snapshot(paths, guard1, mode="surgical", skip_process_check=True)
            self.assertEqual(rb2["safety_snapshot_id"], "")
            self.assertTrue(rb2["skipped_safety_backup"])
            snaps_after_rb2 = list_snapshots(paths)
            self.assertEqual(len(snaps_after_rb2), len(snaps_after_rb1))

            # Rollback #3 on orig_snap again -> creates guard2 and replaces guard1 (at most 1 guard!)
            rb3 = restore_snapshot(paths, orig_snap, mode="surgical", skip_process_check=True)
            guard2 = rb3["safety_snapshot_id"]
            self.assertNotEqual(guard2, guard1)
            snaps_after_rb3 = list_snapshots(paths)
            guards_after_rb3 = [s for s in snaps_after_rb3 if s["is_rollback_guard"]]
            self.assertEqual(len(guards_after_rb3), 1)
            self.assertEqual(guards_after_rb3[0]["snapshot_id"], guard2)

    def test_snapshot_auto_prune_settings_and_manual_delete(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            paths = create_mock_antigravity(root, [("proj-a", "Alpha", r"D:\Work\Alpha")])
            seed_conversation(
                paths,
                conv_id="conv-p-1",
                title="Prune Test",
                proj_id="proj-a",
                proj_name="Alpha",
                local_path=r"D:\Work\Alpha",
            )

            # Configure max_snapshots = 3
            saved = save_settings(paths, {"max_snapshots": 3})
            self.assertEqual(saved["max_snapshots"], 3)
            self.assertEqual(load_settings(paths)["max_snapshots"], 3)

            created_ids = []
            for i in range(5):
                meta = create_snapshot(paths, f"action_{i}", ["conv-p-1"])
                created_ids.append(meta["snapshot_id"])

            remaining = [s["snapshot_id"] for s in list_snapshots(paths)]
            self.assertEqual(len(remaining), 3)
            # Newest 3 kept
            self.assertEqual(set(remaining), set(created_ids[-3:]))

            # Manual delete works and rejects traversal
            with self.assertRaises(SafetyError):
                delete_snapshot(paths, "../outside")

            del_res = delete_snapshot(paths, remaining[0])
            self.assertEqual(del_res["snapshot_id"], remaining[0])
            self.assertEqual(len(list_snapshots(paths)), 2)

            # max_snapshots = 0 means unlimited
            save_settings(paths, {"max_snapshots": 0})
            for i in range(4):
                create_snapshot(paths, f"unlimited_{i}", ["conv-p-1"])
            self.assertEqual(len(list_snapshots(paths)), 6)

            # Explicit prune_snapshots trims down cleanly
            pruned = prune_snapshots(paths, 2)
            self.assertEqual(len(pruned), 4)
            self.assertEqual(len(list_snapshots(paths)), 2)

    def test_version_mismatch_in_rollback_preview_and_lan_http_api(self) -> None:
        pa = "55555555-5555-4555-8555-555555555555"
        pb = "66666666-6666-4666-8666-666666666666"
        conv_v = "70000000-0000-4000-8000-000000000007"
        sq_v = "80000000-0000-4000-8000-000000000008"
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            paths_a = create_mock_antigravity(root / "a", [(pa, "Proj", r"D:\Work\Proj")])
            paths_b = create_mock_antigravity(root / "b", [(pb, "Proj", r"D:\Work\Proj")])
            seed_conversation(
                paths_a,
                conv_id=conv_v,
                title="Version Check Session",
                proj_id=pa,
                proj_name="Proj",
                local_path=r"D:\Work\Proj",
            )
            _seed_side_question(
                paths_a,
                sq_id=sq_v,
                parent_id=conv_v,
                proj_id=pa,
                local_path=r"D:\Work\Proj",
            )

            # 1. Rollback preview detects Antigravity version mismatch
            with mock.patch(
                "agy_sync.safety.detect_antigravity_version",
                return_value={"version": "2.39.0", "source": "mock"},
            ):
                snap = create_snapshot(paths_a, "test_ver", [conv_v])

            with mock.patch(
                "agy_sync.safety.detect_antigravity_version",
                return_value={"version": "2.42.0", "source": "mock"},
            ):
                prev = preview_rollback(paths_a, snap["snapshot_id"])
            self.assertTrue(prev["version_mismatch"])
            self.assertEqual(prev["snapshot_antigravity_version"], "2.39.0")
            self.assertEqual(prev["current_antigravity_version"], "2.42.0")

            # 2. End-to-end HTTP server check: /api/settings, /api/lan/connect version_check, /api/lan/pull with /btw
            app_a = AgySyncApp(
                paths=paths_a,
                http_port=0,
                initial_pin="654321",
                enable_discovery=False,
                device_name="Device-A",
                skip_process_check=True,
            )
            app_b = AgySyncApp(
                paths=paths_b,
                http_port=0,
                initial_pin="123456",
                enable_discovery=False,
                device_name="Device-B",
                skip_process_check=True,
            )
            srv_a = create_http_server(app_a, bind_host="127.0.0.1")
            srv_b = create_http_server(app_b, bind_host="127.0.0.1")
            t_a = threading.Thread(target=srv_a.serve_forever, daemon=True)
            t_b = threading.Thread(target=srv_b.serve_forever, daemon=True)
            t_a.start()
            t_b.start()

            def post_local(app_obj: AgySyncApp, path: str, payload: dict) -> dict:
                req = urllib.request.Request(
                    f"http://127.0.0.1:{app_obj.http_port}{path}",
                    data=json.dumps(payload).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "X-AGY-CSRF": app_obj.local_csrf_token,
                    },
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=15) as resp:
                    return json.loads(resp.read().decode("utf-8"))

            try:
                # Patch detect_antigravity_version per call so B sees mismatch against A
                ver_iter = iter(
                    [
                        {"version": "2.39.0", "source": "mock_a"},  # A's /lan/catalog
                        {"version": "2.41.0", "source": "mock_b"},  # B's /api/lan/connect
                    ]
                )
                with mock.patch(
                    "agy_sync.server.detect_antigravity_version",
                    side_effect=lambda: next(ver_iter, {"version": "2.41.0", "source": "mock"}),
                ):
                    conn = post_local(
                        app_b,
                        "/api/lan/connect",
                        {"host": "127.0.0.1", "port": app_a.http_port, "pin": "654321"},
                    )
                self.assertFalse(conn["version_check"]["antigravity_match"])
                self.assertEqual(conn["version_check"]["local_antigravity_version"], "2.41.0")
                self.assertEqual(conn["version_check"]["remote_antigravity_version"], "2.39.0")

                # Pull from A to B with include_side_questions=True
                pull_res = post_local(
                    app_b,
                    "/api/lan/pull",
                    {
                        "host": "127.0.0.1",
                        "port": app_a.http_port,
                        "conversation_ids": [conv_v],
                        "include_side_questions": True,
                    },
                )
                self.assertEqual(pull_res["side_question_count"], 1)
                self.assertTrue(paths_b.conversation_db(sq_v).exists())

                # Update settings & delete snapshot via HTTP API
                set_res = post_local(app_a, "/api/settings", {"max_snapshots": 10})
                self.assertEqual(set_res["settings"]["max_snapshots"], 10)
                del_res = post_local(
                    app_a, "/api/snapshots/delete", {"snapshot_id": snap["snapshot_id"]}
                )
                self.assertEqual(del_res["snapshot_id"], snap["snapshot_id"])
            finally:
                srv_a.shutdown()
                srv_b.shutdown()
                srv_a.server_close()
                srv_b.server_close()


if __name__ == "__main__":
    unittest.main()
