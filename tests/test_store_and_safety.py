"""Tests for local store, workspace move, offline .agysync.zip export/import, safety & rollback."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agy_sync.paths import AntigravityPaths, windows_path_to_uris
from agy_sync.proto_wire import decode_fields, extract_trajectory_workspace_info, upsert_agyhub_summaries
from agy_sync.safety import RunningProcess, SafetyError, list_snapshots, restore_snapshot
from agy_sync.store import (
    export_bundle,
    import_bundle,
    inspect_bundle,
    list_conversations,
    list_projects,
    move_conversations,
)
from tests.test_proto_wire import build_sample_raw_summary, build_sample_trajectory_blob


def create_mock_antigravity(root: Path, projects: list[tuple[str, str, str]]) -> AntigravityPaths:
    """Create a realistic mock Antigravity 2.0 directory tree under `root`."""
    paths = AntigravityPaths(gemini_root=root / ".gemini", backup_root=root / ".agy-sync" / "backups")
    paths.projects_dir.mkdir(parents=True, exist_ok=True)
    paths.conversations_dir.mkdir(parents=True, exist_ok=True)
    paths.annotations_dir.mkdir(parents=True, exist_ok=True)
    paths.brain_dir.mkdir(parents=True, exist_ok=True)

    # Register normal projects
    for pid, name, local_path in projects:
        _, enc = windows_path_to_uris(local_path)
        (paths.projects_dir / f"{pid}.json").write_text(
            json.dumps(
                {
                    "id": pid,
                    "name": name,
                    "projectResources": {"resources": [{"folderUri": enc}]},
                    "permissionGrants": {"v2Migrated": True},
                    "settings": {},
                    "isWorkspaceOnly": False,
                },
                indent=2,
            ),
            encoding="utf-8",
        )

    # Also add a sidecar project that MUST be ignored
    (paths.projects_dir / "sidecar-0000.json").write_text(
        json.dumps(
            {
                "id": "sidecar-0000",
                "name": "swarm/swarm_board",
                "projectResources": {},
                "sidecar": {"sidecarId": "swarm/swarm_board"},
            }
        ),
        encoding="utf-8",
    )

    # Create conversation_summaries.db with exact real schema
    con = sqlite3.connect(str(paths.summaries_db))
    con.executescript(
        """
        CREATE TABLE `conversation_summaries` (
            `conversation_id` text PRIMARY KEY,
            `title` text NOT NULL DEFAULT "",
            `preview` text NOT NULL DEFAULT "",
            `step_count` integer NOT NULL DEFAULT 0,
            `last_modified_time` datetime NOT NULL,
            `workspace_uris` text NOT NULL,
            `status` text NOT NULL DEFAULT "",
            `source` text NOT NULL DEFAULT "",
            `project_id` text NOT NULL DEFAULT "",
            `agent_name` text NOT NULL DEFAULT "",
            `parent_conversation_id` text NOT NULL DEFAULT "",
            `nesting_depth` integer NOT NULL DEFAULT 0,
            `battle_id` text NOT NULL DEFAULT "",
            `winning_conversation_id` text NOT NULL DEFAULT "",
            `not_fully_idle` numeric NOT NULL DEFAULT false,
            `killed` numeric NOT NULL DEFAULT false,
            `last_user_input_time` datetime NOT NULL,
            `last_user_input_step_index` integer NOT NULL DEFAULT -1,
            `app_data_dir` text NOT NULL DEFAULT "",
            `raw_summary` blob,
            `group_id` text NOT NULL DEFAULT ""
        );
        CREATE VIRTUAL TABLE conversations_fts USING fts5(
            conversation_id UNINDEXED,
            chunk_index UNINDEXED,
            chunk_first_step UNINDEXED,
            chunk_last_step UNINDEXED,
            last_modified_time UNINDEXED,
            step_count UNINDEXED,
            last_step_created_at UNINDEXED,
            archived UNINDEXED,
            user_step_byte_offsets UNINDEXED,
            agent_step_byte_offsets UNINDEXED,
            title,
            workspace,
            project,
            user_body,
            agent_body,
            tokenize = 'unicode61 remove_diacritics 2',
            prefix = '1 2 3'
        );
        CREATE TABLE conversation_parents (
            conversation_id TEXT PRIMARY KEY,
            parent_id TEXT NOT NULL
        ) WITHOUT ROWID;
        """
    )
    con.commit()
    con.close()
    paths.hub_summaries_pb.write_bytes(b"")
    return paths


def seed_conversation(
    paths: AntigravityPaths,
    *,
    conv_id: str,
    title: str,
    proj_id: str,
    proj_name: str,
    local_path: str,
    step_count: int = 12,
    last_modified: str = "2026-12-07 10:00:00+00:00",
    user_text: str = "hello world",
    artifact_text: str = "# Plan\nAll good.",
) -> None:
    uri_plain, uri_enc = windows_path_to_uris(local_path)
    traj_blob = build_sample_trajectory_blob(conv_id, uri_plain, uri_enc, proj_id)
    raw_sum = build_sample_raw_summary(conv_id, title, uri_plain, uri_enc, proj_id)

    # Single conversation DB
    cdb = paths.conversation_db(conv_id)
    con = sqlite3.connect(str(cdb))
    con.executescript(
        """
        CREATE TABLE trajectory_meta (trajectory_id text PRIMARY KEY, cascade_id text, trajectory_type integer, source integer);
        CREATE TABLE steps (idx integer PRIMARY KEY, step_payload blob);
        CREATE TABLE trajectory_metadata_blob (id text PRIMARY KEY, data blob);
        """
    )
    con.execute("INSERT INTO trajectory_meta VALUES (?, ?, 4, 1)", ("traj-" + conv_id[:8], conv_id))
    con.execute("INSERT INTO steps VALUES (0, ?)", (user_text.encode("utf-8"),))
    con.execute("INSERT INTO trajectory_metadata_blob VALUES ('main', ?)", (traj_blob,))
    con.commit()
    con.close()

    # Summaries DB + FTS5
    scon = sqlite3.connect(str(paths.summaries_db))
    scon.execute(
        """
        INSERT INTO conversation_summaries (
            conversation_id, title, preview, step_count, last_modified_time,
            workspace_uris, status, project_id, last_user_input_time, app_data_dir, raw_summary
        ) VALUES (?, ?, ?, ?, ?, ?, 'CASCADE_RUN_STATUS_IDLE', ?, ?, 'antigravity', ?)
        """,
        (conv_id, title, title, step_count, last_modified, json.dumps([uri_enc]), proj_id, last_modified, raw_sum),
    )
    folder_name = Path(local_path).name
    scon.execute(
        """
        INSERT INTO conversations_fts (
            conversation_id, chunk_index, chunk_first_step, chunk_last_step,
            last_modified_time, step_count, last_step_created_at, archived,
            user_step_byte_offsets, agent_step_byte_offsets,
            title, workspace, project, user_body, agent_body
        ) VALUES (?, -1, 0, 0, 1000, ?, 1000, 0, '', '', ?, ?, ?, '', '')
        """,
        (conv_id, step_count, title, folder_name, proj_name),
    )
    scon.execute(
        """
        INSERT INTO conversations_fts (
            conversation_id, chunk_index, chunk_first_step, chunk_last_step,
            last_modified_time, step_count, last_step_created_at, archived,
            user_step_byte_offsets, agent_step_byte_offsets,
            title, workspace, project, user_body, agent_body
        ) VALUES (?, 0, 0, ?, 0, 0, 0, 0, '[]', '[]', '', '', '', ?, 'agent reply')
        """,
        (conv_id, step_count, user_text),
    )
    scon.commit()
    scon.close()

    # Hub protobuf
    old_hub = paths.hub_summaries_pb.read_bytes() if paths.hub_summaries_pb.exists() else b""
    paths.hub_summaries_pb.write_bytes(upsert_agyhub_summaries(old_hub, {conv_id: raw_sum}))

    # Annotation & brain
    paths.annotation_file(conv_id).write_text(f'title:"{title}"  pinned:true\n', encoding="utf-8")
    bdir = paths.brain_conv_dir(conv_id)
    (bdir / ".system_generated" / "logs").mkdir(parents=True, exist_ok=True)
    (bdir / "plan.md").write_text(artifact_text, encoding="utf-8")
    (bdir / ".system_generated" / "logs" / "transcript.jsonl").write_text('{"ok":true}\n', encoding="utf-8")


class TestStoreAndSafety(unittest.TestCase):
    def test_move_conversation_and_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            p_alpha = "11111111-1111-1111-1111-111111111111"
            p_beta = "22222222-2222-2222-2222-222222222222"
            cid = "aaaaaaaa-1111-2222-3333-444444444444"
            paths = create_mock_antigravity(
                root,
                [
                    (p_alpha, "Alpha", r"D:\Work\Alpha"),
                    (p_beta, "Beta", r"D:\Work\Beta"),
                ],
            )
            seed_conversation(
                paths,
                conv_id=cid,
                title="Design Review",
                proj_id=p_alpha,
                proj_name="Alpha",
                local_path=r"D:\Work\Alpha",
            )

            # Sidecar filtered out
            projs = list_projects(paths)
            self.assertEqual(len(projs), 2)

            # Move to Beta
            res = move_conversations(paths, [cid], p_beta, skip_process_check=True)
            self.assertEqual(res["moved_ids"], [cid])
            snap_id = res["snapshot_id"]

            # Verify conversation DB trajectory_metadata_blob
            con = sqlite3.connect(str(paths.conversation_db(cid)))
            blob = con.execute("SELECT data FROM trajectory_metadata_blob WHERE id='main'").fetchone()[0]
            con.close()
            info = extract_trajectory_workspace_info(blob)
            self.assertEqual(info["project_id"], p_beta)
            self.assertEqual(info["uri_plain"], "file:///d:/Work/Beta")
            self.assertEqual(info["uri_encoded"], "file:///d%3A/Work/Beta")

            # Verify summaries DB + FTS5 search
            scon = sqlite3.connect(str(paths.summaries_db))
            srow = scon.execute(
                "SELECT project_id, workspace_uris FROM conversation_summaries WHERE conversation_id=?",
                (cid,),
            ).fetchone()
            self.assertEqual(srow[0], p_beta)
            self.assertEqual(json.loads(srow[1]), ["file:///d%3A/Work/Beta"])
            hits_beta = scon.execute(
                "SELECT conversation_id FROM conversations_fts WHERE conversations_fts MATCH 'project:Beta'"
            ).fetchall()
            hits_alpha = scon.execute(
                "SELECT conversation_id FROM conversations_fts WHERE conversations_fts MATCH 'project:Alpha'"
            ).fetchall()
            scon.close()
            self.assertEqual(hits_beta, [(cid,)])
            self.assertEqual(hits_alpha, [])

            # Verify agyhub_summaries_proto.pb updated
            hub_entries = decode_fields(paths.hub_summaries_pb.read_bytes())
            self.assertEqual(len(hub_entries), 1)
            raw_sum = [f.payload for f in decode_fields(hub_entries[0].payload) if f.field_number == 2][0]
            f17 = [f.payload for f in decode_fields(raw_sum) if f.field_number == 17][0]
            self.assertEqual(extract_trajectory_workspace_info(f17)["project_id"], p_beta)

            # Rollback and verify restored to Alpha
            self.assertEqual(len(list_snapshots(paths)), 1)
            restore_snapshot(paths, snap_id, skip_process_check=True)
            convs_after = list_conversations(paths)
            self.assertEqual(convs_after[0]["project_id"], p_alpha)
            self.assertEqual(convs_after[0]["project_name"], "Alpha")

    def test_offline_export_and_import_with_project_remapping_and_auto_create(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            p_a1 = "11111111-aaaa-aaaa-aaaa-111111111111"
            p_a2 = "22222222-aaaa-aaaa-aaaa-222222222222"
            p_b1 = "99999999-bbbb-bbbb-bbbb-999999999999"  # Same path as p_a1, different UUID!

            dev_a = create_mock_antigravity(
                root / "devA",
                [
                    (p_a1, "RPI", r"D:\data\Code\vsCode\RPI"),
                    (p_a2, "NewProj", r"D:\data\Code\vsCode\NewProj"),
                ],
            )
            dev_b = create_mock_antigravity(
                root / "devB",
                [
                    (p_b1, "RPI", r"D:\data\Code\vsCode\RPI"),
                ],
            )

            c1 = "c1111111-1111-1111-1111-111111111111"
            c2 = "c2222222-2222-2222-2222-222222222222"
            seed_conversation(
                dev_a, conv_id=c1, title="RPI Setup", proj_id=p_a1, proj_name="RPI", local_path=r"D:\data\Code\vsCode\RPI"
            )
            seed_conversation(
                dev_a, conv_id=c2, title="NewProj Plan", proj_id=p_a2, proj_name="NewProj", local_path=r"D:\data\Code\vsCode\NewProj"
            )

            zip_path = root / "transfer.agysync.zip"
            exp = export_bundle(dev_a, [c1, c2], zip_path, skip_process_check=True)
            self.assertEqual(exp["count"], 2)
            self.assertTrue(zip_path.exists())

            preview = inspect_bundle(dev_b, zip_path)
            self.assertEqual(len(preview["conversations"]), 2)
            by_id = {x["conversation_id"]: x for x in preview["conversations"]}
            self.assertEqual(by_id[c1]["matched_local_project"]["id"], p_b1)
            self.assertIsNone(by_id[c2]["matched_local_project"])

            imp = import_bundle(dev_b, zip_path, auto_create_projects=True, skip_process_check=True)
            self.assertEqual(imp["count"], 2)
            self.assertEqual(len(imp["created_projects"]), 1)

            convs_b = {c["conversation_id"]: c for c in list_conversations(dev_b)}
            self.assertEqual(convs_b[c1]["project_id"], p_b1)  # Auto-remapped!
            self.assertNotEqual(convs_b[c2]["project_id"], p_a2)  # Newly created local project UUID!
            self.assertTrue((dev_b.brain_conv_dir(c1) / "plan.md").exists())
            self.assertTrue(dev_b.annotation_file(c1).exists())

            # Rollback on Device B should remove newly imported files & newly registered project
            rb = restore_snapshot(dev_b, imp["snapshot_id"], skip_process_check=True)
            self.assertGreater(rb["removed_count"], 0)
            self.assertEqual(len(list_conversations(dev_b)), 0)
            self.assertEqual(len(list_projects(dev_b)), 1)

    def test_running_antigravity_blocks_writes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            p1 = "11111111-1111-1111-1111-111111111111"
            p2 = "22222222-2222-2222-2222-222222222222"
            cid = "aaaaaaaa-1111-2222-3333-444444444444"
            paths = create_mock_antigravity(root, [(p1, "A", r"D:\A"), (p2, "B", r"D:\B")])
            seed_conversation(paths, conv_id=cid, title="T", proj_id=p1, proj_name="A", local_path=r"D:\A")

            fake_procs = [RunningProcess("Antigravity.exe", 1234)]
            with mock.patch("agy_sync.safety.detect_running_antigravity_processes", return_value=fake_procs):
                with self.assertRaises(SafetyError):
                    move_conversations(paths, [cid], p2, skip_process_check=False)
                with self.assertRaises(SafetyError):
                    export_bundle(paths, [cid], root / "x.zip", skip_process_check=False)


if __name__ == "__main__":
    unittest.main()
