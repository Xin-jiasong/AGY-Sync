"""Security & reliability hardening tests covering all 6 audit findings."""

from __future__ import annotations

import json
import socket
import sqlite3
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from unittest import mock

from agy_sync.lan_sync import LanSyncError, PinAuthManager, PinRateLimitError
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
from agy_sync.store import (
    StoreError,
    compare_catalogs,
    export_bundle,
    import_bundle,
    list_conversations,
    list_projects,
    move_conversations,
)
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

            # Audit C4: multi-root same-path remap preserves field 3 on BOTH 1st and 2nd root!
            multi_git_blob = encode_fields(
                [
                    _msg_f(1, [_str_f(1, "file:///d:/W/MultiA"), _str_f(3, "file:///d:/W/MultiA/.git")]),
                    _msg_f(1, [_str_f(1, "file:///d:/W/MultiB"), _str_f(3, "file:///d:/W/MultiB/.git")]),
                    _str_f(6, cid),
                    _str_f(7, enc1),
                    _str_f(18, p_single),
                ]
            )
            remapped_multi = rewrite_trajectory_metadata(
                multi_git_blob,
                "file:///d:/W/MultiA",
                enc1,
                p_multi,
                extra_plain_uris=["file:///d:/W/MultiB"],
            )
            f1_git_roots = []
            for f in decode_fields(remapped_multi):
                if f.field_number == 1:
                    f1_git_roots.append(
                        [sf.payload.decode("utf-8") for sf in decode_fields(f.payload) if sf.field_number == 3][0]
                    )
            self.assertEqual(f1_git_roots, ["file:///d:/W/MultiA/.git", "file:///d:/W/MultiB/.git"])

    def test_snapshot_id_path_traversal_rejected(self) -> None:
        """Audit A: snapshot_id with .., slashes, or absolute paths must be rejected."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            paths = create_mock_antigravity(root, [("11111111-1111-1111-1111-111111111111", "A", r"D:\A")])
            outside = root / "outside_snap"
            outside.mkdir()
            (outside / "meta.json").write_text('{"snapshot_id":"x","entries":[]}', encoding="utf-8")

            for bad_id in ("../../outside_snap", r"..\outside_snap", str(outside), "a/b", "C:foo", ""):
                with self.assertRaises(SafetyError, msg=f"Should reject {bad_id!r}"):
                    preview_rollback(paths, bad_id)
                with self.assertRaises(SafetyError, msg=f"Should reject {bad_id!r}"):
                    restore_snapshot(paths, bad_id, skip_process_check=True)

    def test_pre_rollback_preserves_extra_files_and_full_recommended_mode_and_missing_hub(self) -> None:
        """Audit B & C2 & C3: pre_rollback preserves auto-created project JSON, marks full mode, handles missing hub.pb, keeps id8 in long project name."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            p_a = "11111111-aaaa-aaaa-aaaa-111111111111"
            p_long = "abcdef12-bbbb-bbbb-bbbb-222222222222"
            c1 = "c1111111-1111-1111-1111-111111111111"

            dev_a = create_mock_antigravity(
                root / "A",
                [(p_a, "BrandNewProject", r"D:\W\BrandNewProject")],
            )
            dev_b = create_mock_antigravity(
                root / "B",
                [(p_long, "A_Very_Long_Project_Name_That_Exceeds_Forty_Five_Characters_Easily", r"D:\W\Long")],
            )
            # Remove hub.pb on dev_b BEFORE import to test Audit C2 (snap_hub is None)
            dev_b.hub_summaries_pb.unlink()

            seed_conversation(
                dev_a, conv_id=c1, title="New Chat", proj_id=p_a, proj_name="BrandNewProject", local_path=r"D:\W\BrandNewProject"
            )
            zpath = root / "b.agysync.zip"
            export_bundle(dev_a, [c1], zpath, skip_process_check=True)
            imp = import_bundle(dev_b, zpath, auto_create_projects=True, skip_process_check=True)
            self.assertEqual(len(list_projects(dev_b)), 2)
            self.assertIn(c1, extract_agyhub_entries(dev_b.hub_summaries_pb.read_bytes()))

            # Surgical rollback removes c1 from newly created hub.pb AND removes auto-created project JSON
            rb = restore_snapshot(dev_b, imp["snapshot_id"], mode="surgical", create_safety_backup=True, skip_process_check=True)
            self.assertEqual(len(list_projects(dev_b)), 1)
            self.assertNotIn(c1, extract_agyhub_entries(dev_b.hub_summaries_pb.read_bytes()))

            # Undoing the rollback via pre_rollback_surgical restores BOTH c1 AND the auto-created project JSON!
            restore_snapshot(dev_b, rb["safety_snapshot_id"], mode="surgical", create_safety_backup=False, skip_process_check=True)
            self.assertEqual(len(list_projects(dev_b)), 2)
            self.assertEqual(len(list_conversations(dev_b)), 1)

            # Audit C3: long project name move still preserves 8-char project_id in snapshot_id
            mv = move_conversations(dev_b, [c1], p_long, skip_process_check=True)
            self.assertTrue(mv["snapshot_id"].endswith("_abcdef12"))

            # Audit B2: full rollback's pre_rollback_full snapshot recommends mode="full"
            rb_full = restore_snapshot(dev_b, mv["snapshot_id"], mode="full", create_safety_backup=True, skip_process_check=True)
            prev_safety = preview_rollback(dev_b, rb_full["safety_snapshot_id"])
            self.assertEqual(prev_safety["recommended_mode"], "full")

    def test_pin_rate_limit_ip_binding_expiry_and_rotate_revocation(self) -> None:
        """Audit L2: PIN rate limiting, IP-bound expiring tokens, and rotate_pin token revocation."""
        auth = PinAuthManager(initial_pin="123456", max_failed_attempts=3, lockout_seconds=60.0, token_idle_ttl=0.15)
        # 2 wrong attempts -> LanSyncError, 3rd -> PinRateLimitError
        with self.assertRaises(LanSyncError):
            auth.pair("000000", "Bad", "10.0.0.5")
        with self.assertRaises(LanSyncError):
            auth.pair("000001", "Bad", "10.0.0.5")
        with self.assertRaises(PinRateLimitError):
            auth.pair("000002", "Bad", "10.0.0.5")
        # Locked IP cannot even submit correct PIN during lockout
        with self.assertRaises(PinRateLimitError):
            auth.pair("123456", "Bad", "10.0.0.5")

        # Another IP can still pair normally
        tok = auth.pair("123456", "Good", "10.0.0.6")
        self.assertTrue(auth.verify_token(tok, "10.0.0.6"))
        self.assertFalse(auth.verify_token(tok, "10.0.0.9"))  # IP mismatch rejected

        # rotate_pin revokes existing tokens
        auth.rotate_pin()
        self.assertFalse(auth.verify_token(tok, "10.0.0.6"))

        # Idle timeout expires token
        tok2 = auth.pair(auth.pin, "Good", "10.0.0.6")
        self.assertTrue(auth.verify_token(tok2, "10.0.0.6"))
        time.sleep(0.2)
        self.assertFalse(auth.verify_token(tok2, "10.0.0.6"))

    def test_empty_host_rejected_zip_drive_blocked_and_payload_limit(self) -> None:
        """Audit C1 & L3: empty Host (HTTP/1.0) rejected, ZIP drive-letter path blocked, oversized upload returns 413."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            paths = create_mock_antigravity(root, [("11111111-1111-1111-1111-111111111111", "A", r"D:\A")])

            # 1. ZIP with Windows drive-letter member rejected
            bad_zip = root / "evil.agysync.zip"
            with zipfile.ZipFile(bad_zip, "w") as zf:
                zf.writestr("manifest.json", '{"format_version":1,"conversations":[]}')
                zf.writestr("C:escaped.txt", "boom")
            with self.assertRaises(StoreError):
                import_bundle(paths, bad_zip, skip_process_check=True)

            # 2. HTTP/1.0 without Host header rejected (403) & oversized body rejected (413)
            app = AgySyncApp(paths, http_port=0, enable_discovery=False, skip_process_check=True)
            srv = create_http_server(app, bind_host="127.0.0.1")
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                with socket.create_connection(("127.0.0.1", app.http_port), timeout=5) as sock:
                    sock.sendall(b"GET /api/status HTTP/1.0\r\n\r\n")
                    resp_bytes = sock.recv(4096)
                self.assertIn(b"403", resp_bytes.splitlines()[0])

                # Oversized Content-Length (>512 MB) rejected with 413
                with socket.create_connection(("127.0.0.1", app.http_port), timeout=5) as sock:
                    raw_req = (
                        f"POST /api/import/inspect HTTP/1.1\r\n"
                        f"Host: 127.0.0.1:{app.http_port}\r\n"
                        f"Content-Type: application/zip\r\n"
                        f"X-AGY-CSRF: {app.local_csrf_token}\r\n"
                        f"Content-Length: {600 * 1024 * 1024}\r\n"
                        f"Connection: close\r\n\r\n"
                    ).encode("ascii")
                    sock.sendall(raw_req)
                    resp2 = sock.recv(4096)
                self.assertIn(b"413", resp2.splitlines()[0])
            finally:
                srv.shutdown()
                srv.server_close()

    def test_logical_content_fingerprint_matches_across_remapped_devices(self) -> None:
        """Audit L4: content_fingerprint stays identical after project_id remap even if timestamps format differs."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            p_a = "11111111-1111-1111-1111-aaaaaaaaaaaa"
            p_b = "22222222-2222-2222-2222-bbbbbbbbbbbb"
            cid = "eeee5555-5555-5555-5555-555555555555"

            dev_a = create_mock_antigravity(root / "A", [(p_a, "Shared", r"D:\W\Shared")])
            dev_b = create_mock_antigravity(root / "B", [(p_b, "Shared", r"D:\W\Shared")])
            seed_conversation(dev_a, conv_id=cid, title="FP Test", proj_id=p_a, proj_name="Shared", local_path=r"D:\W\Shared")

            zpath = root / "fp.agysync.zip"
            export_bundle(dev_a, [cid], zpath, skip_process_check=True)
            import_bundle(dev_b, zpath, skip_process_check=True)

            ca = list_conversations(dev_a, include_hashes=True)[0]
            cb = list_conversations(dev_b, include_hashes=True)[0]
            self.assertNotEqual(ca["db_sha256"], cb["db_sha256"])  # project_id changed raw file hash
            self.assertTrue(ca["content_fingerprint"])
            self.assertEqual(ca["content_fingerprint"], cb["content_fingerprint"])  # logical fingerprint matches!

            # Even if timestamp string differs slightly, compare_catalogs still marks it synced!
            cb_skewed = dict(cb, last_modified_time="2026-12-07 10:00:00.000+00:00")
            diff = compare_catalogs([ca], [cb_skewed])
            self.assertEqual(diff[0]["status"], "synced")


if __name__ == "__main__":
    unittest.main()
