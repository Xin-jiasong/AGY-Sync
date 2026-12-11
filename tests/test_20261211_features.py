"""Unit and integration tests for the 2026-12-11 feature update:
1. raw_summary.field 7 created_time extraction for multi-mode sorting
2. compare_catalogs per-child diffing (SubAgents + /btw side-questions) and archived flag
3. Explicit selective child sync (include_children=False + side_question_ids)
4. Parent-exists precondition enforcement for standalone SubAgent & /btw sync
5. conversation_parents table sync for /btw side-questions + surgical rollback cleanup
6. End-to-end LAN HTTP selective child pull & push
"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

from agy_sync.proto_wire import (
    WireField,
    encode_fields,
    encode_varint,
    extract_raw_summary_created_time,
    extract_trajectory_workspace_info,
    make_tag,
)
from agy_sync.safety import preview_rollback, restore_snapshot
from agy_sync.server import AgySyncApp, create_http_server
from agy_sync.store import (
    StoreError,
    compare_catalogs,
    export_bundle,
    import_bundle,
    list_conversations,
)
from tests.test_20261210_features import _seed_side_question, _seed_subagent
from tests.test_store_and_safety import create_mock_antigravity, seed_conversation


def _encode_timestamp_field7(epoch_seconds: int) -> bytes:
    ts_sub = encode_fields(
        [WireField(1, 0, make_tag(1, 0), encode_varint(epoch_seconds))]
    )
    return encode_fields([WireField(7, 2, make_tag(7, 2), ts_sub)])


class Test20261211Features(unittest.TestCase):
    def test_created_time_extracted_from_raw_summary_field7(self) -> None:
        proj_a = "11111111-1111-4111-8111-111111111111"
        cid = "22222222-2222-4222-8222-222222222222"
        with tempfile.TemporaryDirectory() as td:
            paths = create_mock_antigravity(Path(td), [(proj_a, "Alpha", r"D:\Work\Alpha")])
            seed_conversation(
                paths,
                conv_id=cid,
                title="Created Time Test",
                proj_id=proj_a,
                proj_name="Alpha",
                local_path=r"D:\Work\Alpha",
                last_modified="2026-12-11 02:00:00+00:00",
            )
            # Append protobuf field 7 Timestamp = 2026-12-01T00:00:00Z (1796083200)
            epoch = 1796083200
            con = sqlite3.connect(str(paths.summaries_db))
            raw = con.execute(
                "SELECT raw_summary FROM conversation_summaries WHERE conversation_id = ?", (cid,)
            ).fetchone()[0]
            new_raw = bytes(raw) + _encode_timestamp_field7(epoch)
            con.execute(
                "UPDATE conversation_summaries SET raw_summary = ? WHERE conversation_id = ?",
                (new_raw, cid),
            )
            con.commit()
            con.close()

            self.assertEqual(
                extract_raw_summary_created_time(new_raw),
                "2026-12-01T00:00:00+00:00",
            )
            convs = list_conversations(paths, include_hashes=False)
            self.assertEqual(convs[0]["created_time"], "2026-12-01T00:00:00+00:00")

    def test_compare_catalogs_children_diff_and_archived_flag(self) -> None:
        proj_a = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
        proj_b = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
        main_id = "10000000-0000-4000-8000-000000000010"
        sub_shared = "20000000-0000-4000-8000-000000000011"
        sub_only_a = "20000000-0000-4000-8000-000000000012"
        sq_only_a = "30000000-0000-4000-8000-000000000013"
        sq_only_b = "30000000-0000-4000-8000-000000000014"

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            dev_a = create_mock_antigravity(root / "a", [(proj_a, "Proj", r"D:\Work\Proj")])
            dev_b = create_mock_antigravity(root / "b", [(proj_b, "Proj", r"D:\Work\Proj")])

            seed_conversation(
                dev_a,
                conv_id=main_id,
                title="Shared Main",
                proj_id=proj_a,
                proj_name="Proj",
                local_path=r"D:\Work\Proj",
            )
            _seed_subagent(
                dev_a, sub_id=sub_shared, parent_id=main_id, proj_id=proj_a, local_path=r"D:\Work\Proj"
            )
            _seed_subagent(
                dev_a, sub_id=sub_only_a, parent_id=main_id, proj_id=proj_a, local_path=r"D:\Work\Proj"
            )
            _seed_side_question(
                dev_a, sq_id=sq_only_a, parent_id=main_id, proj_id=proj_a, local_path=r"D:\Work\Proj"
            )
            # Mark main archived on A
            dev_a.annotation_file(main_id).write_text('title:"Shared Main"\narchived: true\n', encoding="utf-8")

            # Sync main + sub_shared to B, then add sq_only_b on B
            zip_init = root / "init.agysync.zip"
            export_bundle(
                dev_a,
                [main_id, sub_shared],
                zip_init,
                include_children=False,
                side_question_ids=[],
                skip_process_check=True,
            )
            import_bundle(dev_b, zip_init, skip_process_check=True)
            _seed_side_question(
                dev_b,
                sq_id=sq_only_b,
                parent_id=main_id,
                proj_id=proj_b,
                local_path=r"D:\Work\Proj",
                question="对端新增的侧边提问？",
            )

            diff = compare_catalogs(
                list_conversations(dev_a, include_hashes=True),
                list_conversations(dev_b, include_hashes=True),
            )
            self.assertEqual(len(diff), 1)
            row = diff[0]
            self.assertEqual(row["status"], "synced")
            self.assertTrue(row["archived"])
            self.assertTrue(row["children_has_diff"])
            self.assertEqual(row["children_diff_count"], 3)

            ch_by_id = {ch["conversation_id"]: ch for ch in row["children_diff"]}
            self.assertEqual(ch_by_id[sub_shared]["status"], "synced")
            self.assertEqual(ch_by_id[sub_only_a]["status"], "only_local")
            self.assertEqual(ch_by_id[sq_only_a]["status"], "only_local")
            self.assertEqual(ch_by_id[sq_only_b]["status"], "only_remote")

    def test_selective_child_sync_precondition_conversation_parents_and_surgical_rollback(self) -> None:
        proj_a = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
        proj_b = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"
        main_id = "10000000-0000-4000-8000-000000000020"
        sub1 = "20000000-0000-4000-8000-000000000021"
        sub2 = "20000000-0000-4000-8000-000000000022"
        sq1 = "30000000-0000-4000-8000-000000000023"
        sq2 = "30000000-0000-4000-8000-000000000024"

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            dev_a = create_mock_antigravity(root / "a", [(proj_a, "Proj", r"D:\Work\Proj")])
            dev_b = create_mock_antigravity(root / "b", [(proj_b, "Proj", r"D:\Work\Proj")])

            seed_conversation(
                dev_a,
                conv_id=main_id,
                title="Parent Conv",
                proj_id=proj_a,
                proj_name="Proj",
                local_path=r"D:\Work\Proj",
            )
            _seed_subagent(dev_a, sub_id=sub1, parent_id=main_id, proj_id=proj_a, local_path=r"D:\Work\Proj")
            _seed_subagent(dev_a, sub_id=sub2, parent_id=main_id, proj_id=proj_a, local_path=r"D:\Work\Proj")
            _seed_side_question(dev_a, sq_id=sq1, parent_id=main_id, proj_id=proj_a, local_path=r"D:\Work\Proj", question="Q1?")
            _seed_side_question(dev_a, sq_id=sq2, parent_id=main_id, proj_id=proj_a, local_path=r"D:\Work\Proj", question="Q2?")

            # 1. Precondition check: importing standalone /btw or SubAgent when parent is missing on target MUST fail
            zip_orphan_sq = root / "orphan_sq.agysync.zip"
            export_bundle(
                dev_a, [], zip_orphan_sq, include_children=False, side_question_ids=[sq1], skip_process_check=True
            )
            with self.assertRaises(StoreError):
                import_bundle(dev_b, zip_orphan_sq, skip_process_check=True)

            zip_orphan_sub = root / "orphan_sub.agysync.zip"
            export_bundle(
                dev_a, [sub1], zip_orphan_sub, include_children=False, side_question_ids=[], skip_process_check=True
            )
            with self.assertRaises(StoreError):
                import_bundle(dev_b, zip_orphan_sub, skip_process_check=True)

            # 2. Selective batch: sync main + sub1 + sq1 (excluding sub2 & sq2)
            zip_part1 = root / "part1.agysync.zip"
            export_bundle(
                dev_a,
                [main_id, sub1],
                zip_part1,
                include_children=False,
                side_question_ids=[sq1],
                skip_process_check=True,
            )
            imp1 = import_bundle(dev_b, zip_part1, skip_process_check=True)
            self.assertEqual(set(imp1["imported_ids"]), {main_id, sub1})
            self.assertEqual(imp1["imported_side_question_ids"], [sq1])
            self.assertFalse(dev_b.conversation_db(sub2).exists())
            self.assertFalse(dev_b.conversation_db(sq2).exists())

            # Verify conversation_parents row was written for sq1 on dev_b!
            bcon = sqlite3.connect(str(dev_b.summaries_db))
            prows = dict(bcon.execute("SELECT conversation_id, parent_id FROM conversation_parents").fetchall())
            bcon.close()
            self.assertEqual(prows.get(sq1), main_id)

            # 3. Standalone child sync: now that main_id exists on dev_b, sync ONLY sq2!
            zip_sq2 = root / "only_sq2.agysync.zip"
            export_bundle(
                dev_a,
                [],
                zip_sq2,
                include_children=False,
                side_question_ids=[sq2],
                skip_process_check=True,
            )
            imp2 = import_bundle(dev_b, zip_sq2, skip_process_check=True)
            self.assertEqual(imp2["imported_ids"], [])
            self.assertEqual(imp2["imported_side_question_ids"], [sq2])
            self.assertTrue(dev_b.conversation_db(sq2).exists())

            # Verify sq2 project_id was remapped to proj_b AND registered in conversation_parents
            sq2_con = sqlite3.connect(str(dev_b.conversation_db(sq2)))
            sq2_blob = sq2_con.execute("SELECT data FROM trajectory_metadata_blob WHERE id='main'").fetchone()[0]
            sq2_con.close()
            self.assertEqual(extract_trajectory_workspace_info(sq2_blob)["project_id"], proj_b)

            bcon = sqlite3.connect(str(dev_b.summaries_db))
            prows2 = dict(bcon.execute("SELECT conversation_id, parent_id FROM conversation_parents").fetchall())
            bcon.close()
            self.assertEqual(prows2.get(sq1), main_id)
            self.assertEqual(prows2.get(sq2), main_id)

            # 4. Surgical rollback of imp2 MUST remove sq2.db AND delete (sq2, main_id) from conversation_parents
            prev = preview_rollback(dev_b, imp2["snapshot_id"])
            self.assertTrue(prev["can_surgical"])
            self.assertEqual(prev["target_side_question_ids"], [sq2])

            restore_snapshot(dev_b, imp2["snapshot_id"], mode="surgical", skip_process_check=True)
            self.assertFalse(dev_b.conversation_db(sq2).exists())
            bcon = sqlite3.connect(str(dev_b.summaries_db))
            prows_after = dict(bcon.execute("SELECT conversation_id, parent_id FROM conversation_parents").fetchall())
            bcon.close()
            self.assertEqual(prows_after.get(sq1), main_id)
            self.assertNotIn(sq2, prows_after)

    def test_lan_http_selective_child_pull_and_push(self) -> None:
        pa = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee"
        pb = "ffffffff-ffff-4fff-8fff-ffffffffffff"
        main_id = "10000000-0000-4000-8000-000000000030"
        sq1 = "30000000-0000-4000-8000-000000000031"
        sq2 = "30000000-0000-4000-8000-000000000032"

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            paths_a = create_mock_antigravity(root / "a", [(pa, "Proj", r"D:\Work\Proj")])
            paths_b = create_mock_antigravity(root / "b", [(pb, "Proj", r"D:\Work\Proj")])
            seed_conversation(
                paths_a,
                conv_id=main_id,
                title="LAN Selective Parent",
                proj_id=pa,
                proj_name="Proj",
                local_path=r"D:\Work\Proj",
            )
            _seed_side_question(paths_a, sq_id=sq1, parent_id=main_id, proj_id=pa, local_path=r"D:\Work\Proj", question="First Q")
            _seed_side_question(paths_a, sq_id=sq2, parent_id=main_id, proj_id=pa, local_path=r"D:\Work\Proj", question="Second Q")

            app_a = AgySyncApp(
                paths=paths_a,
                http_port=0,
                initial_pin="112233",
                enable_discovery=False,
                device_name="Dev-A",
                skip_process_check=True,
            )
            app_b = AgySyncApp(
                paths=paths_b,
                http_port=0,
                initial_pin="445566",
                enable_discovery=False,
                device_name="Dev-B",
                skip_process_check=True,
            )
            srv_a = create_http_server(app_a, bind_host="127.0.0.1")
            srv_b = create_http_server(app_b, bind_host="127.0.0.1")
            threading.Thread(target=srv_a.serve_forever, daemon=True).start()
            threading.Thread(target=srv_b.serve_forever, daemon=True).start()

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
                conn = post_local(
                    app_b,
                    "/api/lan/connect",
                    {"host": "127.0.0.1", "port": app_a.http_port, "pin": "112233"},
                )
                self.assertEqual(len(conn["diff"]), 1)
                self.assertEqual(len(conn["diff"][0]["children_diff"]), 2)

                # Pull main + sq1 ONLY (omit sq2)
                pull1 = post_local(
                    app_b,
                    "/api/lan/pull",
                    {
                        "host": "127.0.0.1",
                        "port": app_a.http_port,
                        "conversation_ids": [main_id],
                        "side_question_ids": [sq1],
                        "include_children": False,
                    },
                )
                self.assertEqual(pull1["side_question_count"], 1)
                self.assertTrue(paths_b.conversation_db(sq1).exists())
                self.assertFalse(paths_b.conversation_db(sq2).exists())

                # Re-connect: main & sq1 synced, sq2 only_remote
                conn2 = post_local(
                    app_b,
                    "/api/lan/connect",
                    {"host": "127.0.0.1", "port": app_a.http_port},
                )
                row2 = conn2["diff"][0]
                self.assertEqual(row2["status"], "synced")
                self.assertTrue(row2["children_has_diff"])
                self.assertEqual(row2["children_diff_count"], 1)

                # Now pull ONLY sq2 (conversation_ids=[])
                pull2 = post_local(
                    app_b,
                    "/api/lan/pull",
                    {
                        "host": "127.0.0.1",
                        "port": app_a.http_port,
                        "conversation_ids": [],
                        "side_question_ids": [sq2],
                        "include_children": False,
                    },
                )
                self.assertEqual(pull2["side_question_count"], 1)
                self.assertTrue(paths_b.conversation_db(sq2).exists())
            finally:
                srv_a.shutdown()
                srv_b.shutdown()
                srv_a.server_close()
                srv_b.server_close()


if __name__ == "__main__":
    unittest.main()
