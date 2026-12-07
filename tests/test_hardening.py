"""Security & reliability hardening tests covering all 6 audit findings."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from agy_sync.paths import windows_path_to_uris
from agy_sync.proto_wire import (
    ProtoWireError,
    WireField,
    decode_fields,
    encode_fields,
    extract_agyhub_entries,
    extract_trajectory_workspace_info,
    make_tag,
    rewrite_trajectory_metadata,
)
from agy_sync.safety import (
    SafetyError,
    detect_running_antigravity_processes,
    list_snapshots,
    preview_rollback,
    restore_snapshot,
)
from agy_sync.server import AgySyncApp, create_http_server
from agy_sync.store import StoreError, list_conversations, move_conversations
from tests.test_proto_wire import _msg_f, _str_f, build_sample_trajectory_blob
from tests.test_store_and_safety import create_mock_antigravity, seed_conversation


class TestSecurityAndReliabilityHardening(unittest.TestCase):
    def test_precompute_aborts_before_any_disk_write_on_corrupt_raw_summary(self) -> None:
        """Audit #1a: corrupt raw_summary in conv2 must fail BEFORE modifying conv1.db or creating snapshot."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            p_a = "11111111-1111-1111-1111-111111111111"
            p_b = "22222222-2222-2222-2222-222222222222"
            c1 = "aaaa1111-1111-1111-1111-111111111111"
            c2 = "bbbb2222-2222-2222-2222-222222222222"

            paths = create_mock_antigravity(root, [(p_a, "Alpha", r"D:\W\Alpha"), (p_b, "Beta", r"D:\W\Beta")])
            seed_conversation(paths, conv_id=c1, title="Good", proj_id=p_a, proj_name="Alpha", local_path=r"D:\W\Alpha")
            seed_conversation(paths, conv_id=c2, title="Corrupt", proj_id=p_a, proj_name="Alpha", local_path=r"D:\W\Alpha")

            # Corrupt c2's raw_summary in summaries DB (missing field 17 -> fingerprint mismatch)
            scon = sqlite3.connect(str(paths.summaries_db))
            scon.execute("UPDATE conversation_summaries SET raw_summary = ? WHERE conversation_id = ?", (b"\x0a\x03abc", c2))
            scon.commit()
            scon.close()

            with self.assertRaises(ProtoWireError):
                move_conversations(paths, [c1, c2], p_b, skip_process_check=True)

            # Verify c1.db was NEVER touched and NO snapshot was created
            con = sqlite3.connect(str(paths.conversation_db(c1)))
            blob = con.execute("SELECT data FROM trajectory_metadata_blob WHERE id='main'").fetchone()[0]
            con.close()
            self.assertEqual(extract_trajectory_workspace_info(blob)["project_id"], p_a)
            self.assertEqual(len(list_snapshots(paths)), 0)

    def test_mid_write_failure_triggers_automatic_rollback(self) -> None:
        """Audit #1b: failure while writing hub.pb must automatically roll back .db and summaries.db."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            p_a = "11111111-1111-1111-1111-111111111111"
            p_b = "22222222-2222-2222-2222-222222222222"
            c1 = "aaaa1111-1111-1111-1111-111111111111"

            paths = create_mock_antigravity(root, [(p_a, "Alpha", r"D:\W\Alpha"), (p_b, "Beta", r"D:\W\Beta")])
            seed_conversation(paths, conv_id=c1, title="Test", proj_id=p_a, proj_name="Alpha", local_path=r"D:\W\Alpha")

            with mock.patch("agy_sync.store._atomic_write_bytes", side_effect=OSError("disk full")):
                with self.assertRaises(StoreError) as ctx:
                    move_conversations(paths, [c1], p_b, skip_process_check=True)
                self.assertIn("已自动回滚", str(ctx.exception))

            # Verify BOTH c1.db AND conversation_summaries.db were restored back to Alpha!
            con = sqlite3.connect(str(paths.conversation_db(c1)))
            blob = con.execute("SELECT data FROM trajectory_metadata_blob WHERE id='main'").fetchone()[0]
            con.close()
            self.assertEqual(extract_trajectory_workspace_info(blob)["project_id"], p_a)
            self.assertEqual(list_conversations(paths)[0]["project_id"], p_a)

    def test_surgical_rollback_preserves_newer_conversations_and_preview_reports_impact(self) -> None:
        """Audit #2 & #6: surgical rollback restores c1 without losing c2 created after snapshot."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            p_a = "11111111-1111-1111-1111-111111111111"
            p_b = "85ea0b65-2222-2222-2222-222222222222"
            c1 = "aaaa1111-1111-1111-1111-111111111111"
            c2 = "bbbb2222-2222-2222-2222-222222222222"

            paths = create_mock_antigravity(
                root,
                [(p_a, "Antigravity", r"D:\W\vsCode\Antigravity"), (p_b, "Antigravity", r"D:\W\Antigravity")],
            )
            seed_conversation(
                paths, conv_id=c1, title="Moved Chat", proj_id=p_a, proj_name="Antigravity", local_path=r"D:\W\vsCode\Antigravity"
            )

            res = move_conversations(paths, [c1], p_b, skip_process_check=True)
            snap_id = res["snapshot_id"]
            # Audit #6: snapshot name includes project_id prefix
            self.assertIn("85ea0b65", snap_id)
            snaps = list_snapshots(paths)
            self.assertIn(r"D:\W\Antigravity", snaps[0]["details"])

            # Now create a NEW conversation c2 AFTER the snapshot!
            seed_conversation(
                paths, conv_id=c2, title="Brand New Chat", proj_id=p_b, proj_name="Antigravity", local_path=r"D:\W\Antigravity"
            )

            # Preview must warn about c2 added since snapshot
            prev = preview_rollback(paths, snap_id)
            self.assertEqual(prev["recommended_mode"], "surgical")
            self.assertEqual([x["conversation_id"] for x in prev["added_since_snapshot"]], [c2])

            # Surgical rollback restores c1 -> p_a while PRESERVING c2!
            rb = restore_snapshot(paths, snap_id, mode="surgical", create_safety_backup=True, skip_process_check=True)
            self.assertEqual(rb["mode"], "surgical")
            self.assertTrue(rb["safety_snapshot_id"])  # pre_rollback snapshot created

            convs = {c["conversation_id"]: c for c in list_conversations(paths)}
            self.assertIn(c1, convs)
            self.assertIn(c2, convs)  # c2 preserved!
            self.assertEqual(convs[c1]["project_id"], p_a)
            self.assertEqual(convs[c2]["project_id"], p_b)

            # Hub protobuf also has BOTH c1 (restored) and c2 (preserved)
            hub = extract_agyhub_entries(paths.hub_summaries_pb.read_bytes())
            self.assertIn(c1, hub)
            self.assertIn(c2, hub)

    def test_fail_closed_when_tasklist_fails(self) -> None:
        """Audit #3: tasklist failure must raise SafetyError instead of returning []."""
        with mock.patch("agy_sync.safety.os.name", "nt"):
            with mock.patch("agy_sync.safety.subprocess.check_output", side_effect=OSError("tasklist unavailable")):
                with self.assertRaises(SafetyError):
                    detect_running_antigravity_processes()

    def test_local_api_csrf_origin_content_type_and_host_guards(self) -> None:
        """Audit #4: reject DNS rebinding Host, bad Origin, text/plain POST, and missing CSRF token."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            paths = create_mock_antigravity(root, [("11111111-1111-1111-1111-111111111111", "A", r"D:\A")])
            app = AgySyncApp(paths, http_port=0, enable_discovery=False, skip_process_check=True)
            srv = create_http_server(app, bind_host="127.0.0.1")
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                base = f"http://127.0.0.1:{app.http_port}"

                # 1. index.html injects CSRF meta tag
                html = urllib.request.urlopen(f"{base}/").read().decode("utf-8")
                self.assertIn(f'<meta name="agy-csrf" content="{app.local_csrf_token}" />', html)

                # 2. DNS Rebinding Host header blocked (403)
                req_host = urllib.request.Request(
                    f"{base}/api/status", headers={"Host": f"evil.rebind:{app.http_port}"}
                )
                with self.assertRaises(urllib.error.HTTPError) as exc:
                    urllib.request.urlopen(req_host)
                self.assertEqual(exc.exception.code, 403)

                # 3. Cross-origin text/plain POST blocked (415)
                req_plain = urllib.request.Request(
                    f"{base}/api/pin/rotate",
                    data=b"{}",
                    headers={"Content-Type": "text/plain", "X-AGY-CSRF": app.local_csrf_token},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as exc:
                    urllib.request.urlopen(req_plain)
                self.assertEqual(exc.exception.code, 415)

                # 4. Bad Origin blocked (403)
                req_origin = urllib.request.Request(
                    f"{base}/api/pin/rotate",
                    data=b"{}",
                    headers={
                        "Content-Type": "application/json",
                        "Origin": "https://evil.example",
                        "X-AGY-CSRF": app.local_csrf_token,
                    },
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as exc:
                    urllib.request.urlopen(req_origin)
                self.assertEqual(exc.exception.code, 403)

                # 5. Missing CSRF token blocked (403)
                req_nocsrf = urllib.request.Request(
                    f"{base}/api/pin/rotate",
                    data=b"{}",
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as exc:
                    urllib.request.urlopen(req_nocsrf)
                self.assertEqual(exc.exception.code, 403)

                # 6. Valid local request with CSRF token succeeds (200)
                req_ok = urllib.request.Request(
                    f"{base}/api/pin/rotate",
                    data=b"{}",
                    headers={
                        "Content-Type": "application/json",
                        "Origin": base,
                        "X-AGY-CSRF": app.local_csrf_token,
                    },
                    method="POST",
                )
                with urllib.request.urlopen(req_ok) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertIn("pin", json.loads(resp.read().decode("utf-8")))
            finally:
                srv.shutdown()
                srv.server_close()

    def test_multi_root_workspace_and_same_path_git_root_preserved(self) -> None:
        """Audit #5: multi-root project preserves all roots; same-path remap preserves git root (f1.3)."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            p_single = "11111111-1111-1111-1111-111111111111"
            p_multi = "22222222-2222-2222-2222-222222222222"
            cid = "cccc1111-1111-1111-1111-111111111111"

            paths = create_mock_antigravity(root, [(p_single, "Single", r"D:\W\Single")])
            # Manually write a 2-root project JSON
            _, enc1 = windows_path_to_uris(r"D:\W\MultiA")
            _, enc2 = windows_path_to_uris(r"D:\W\MultiB")
            (paths.projects_dir / f"{p_multi}.json").write_text(
                json.dumps(
                    {
                        "id": p_multi,
                        "name": "MultiRoot",
                        "projectResources": {"resources": [{"folderUri": enc1}, {"folderUri": enc2}]},
                        "permissionGrants": {"v2Migrated": True},
                        "settings": {},
                        "isWorkspaceOnly": False,
                    }
                ),
                encoding="utf-8",
            )
            seed_conversation(paths, conv_id=cid, title="MultiTest", proj_id=p_single, proj_name="Single", local_path=r"D:\W\Single")

            move_conversations(paths, [cid], p_multi, skip_process_check=True)

            # Verify both roots exist in workspace_uris AND trajectory_metadata_blob field 1
            con = sqlite3.connect(str(paths.conversation_db(cid)))
            blob = con.execute("SELECT data FROM trajectory_metadata_blob WHERE id='main'").fetchone()[0]
            con.close()
            f1_uris = []
            for f in decode_fields(blob):
                if f.field_number == 1 and f.wire_type == 2:
                    for sf in decode_fields(f.payload):
                        if sf.field_number == 1:
                            f1_uris.append(sf.payload.decode("utf-8"))
            self.assertEqual(f1_uris, ["file:///d:/W/MultiA", "file:///d:/W/MultiB"])
            self.assertEqual(list_conversations(paths)[0]["workspace_uris"], [enc1, enc2])

            # Same-path project_id remap preserves subfield 3 (git root)
            git_blob = encode_fields(
                [
                    _msg_f(1, [_str_f(1, "file:///d:/W/Repo"), _str_f(3, "file:///d:/W/Repo/.git")]),
                    _str_f(6, cid),
                    _str_f(7, "file:///d%3A/W/Repo"),
                    _str_f(18, p_single),
                ]
            )
            remapped = rewrite_trajectory_metadata(git_blob, "file:///d:/W/Repo", "file:///d%3A/W/Repo", p_multi)
            f1 = [f for f in decode_fields(remapped) if f.field_number == 1][0]
            f1_3 = [sf.payload.decode("utf-8") for sf in decode_fields(f1.payload) if sf.field_number == 3][0]
            self.assertEqual(f1_3, "file:///d:/W/Repo/.git")


if __name__ == "__main__":
    unittest.main()
