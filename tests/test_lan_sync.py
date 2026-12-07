"""End-to-end LAN sync tests with two live AGY-Sync HTTP servers."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from agy_sync.server import AgySyncApp, create_http_server
from agy_sync.store import list_conversations
from tests.test_store_and_safety import create_mock_antigravity, seed_conversation


def _post_json(url: str, body: dict, csrf_token: str = "") -> tuple[int, dict]:
    headers = {"Content-Type": "application/json"}
    if csrf_token:
        headers["X-AGY-CSRF"] = csrf_token
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


class TestLanSyncEndToEnd(unittest.TestCase):
    def test_two_devices_pin_pair_diff_pull_and_push(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            p_a = "11111111-1111-1111-1111-aaaaaaaaaaaa"
            p_b = "22222222-2222-2222-2222-bbbbbbbbbbbb"

            paths_a = create_mock_antigravity(root / "A", [(p_a, "Work", r"D:\Work\Shared")])
            paths_b = create_mock_antigravity(root / "B", [(p_b, "Work", r"D:\Work\Shared")])

            c_only_a = "aaaaaaaa-0000-0000-0000-000000000001"
            c_only_b = "bbbbbbbb-0000-0000-0000-000000000002"
            c_shared = "cccccccc-0000-0000-0000-000000000003"

            seed_conversation(
                paths_a,
                conv_id=c_only_a,
                title="Only On A",
                proj_id=p_a,
                proj_name="Work",
                local_path=r"D:\Work\Shared",
                step_count=10,
                last_modified="2026-12-07 10:00:00+00:00",
            )
            seed_conversation(
                paths_b,
                conv_id=c_only_b,
                title="Only On B",
                proj_id=p_b,
                proj_name="Work",
                local_path=r"D:\Work\Shared",
                step_count=20,
                last_modified="2026-12-07 11:00:00+00:00",
            )
            seed_conversation(
                paths_a,
                conv_id=c_shared,
                title="Shared Chat",
                proj_id=p_a,
                proj_name="Work",
                local_path=r"D:\Work\Shared",
                step_count=5,
                last_modified="2026-12-07 09:00:00+00:00",
            )
            seed_conversation(
                paths_b,
                conv_id=c_shared,
                title="Shared Chat",
                proj_id=p_b,
                proj_name="Work",
                local_path=r"D:\Work\Shared",
                step_count=15,
                last_modified="2026-12-07 12:00:00+00:00",
            )

            app_a = AgySyncApp(
                paths_a, http_port=0, initial_pin="111222", enable_discovery=False,
                device_name="Device-A", skip_process_check=True,
            )
            app_b = AgySyncApp(
                paths_b, http_port=0, initial_pin="654321", enable_discovery=False,
                device_name="Device-B", skip_process_check=True,
            )
            srv_a = create_http_server(app_a, bind_host="127.0.0.1")
            srv_b = create_http_server(app_b, bind_host="127.0.0.1")

            ta = threading.Thread(target=srv_a.serve_forever, daemon=True)
            tb = threading.Thread(target=srv_b.serve_forever, daemon=True)
            ta.start()
            tb.start()
            try:
                base_a = f"http://127.0.0.1:{app_a.http_port}"
                base_b = f"http://127.0.0.1:{app_b.http_port}"

                # 1. Unauthorized direct LAN catalog fails
                try:
                    urllib.request.urlopen(f"{base_b}/lan/catalog", timeout=5)
                    self.fail("Expected 401")
                except urllib.error.HTTPError as exc:
                    self.assertEqual(exc.code, 401)

                # 2. Wrong PIN rejected
                code, _ = _post_json(
                    f"{base_a}/api/lan/connect",
                    {"host": "127.0.0.1", "port": app_b.http_port, "pin": "000000"},
                    csrf_token=app_a.local_csrf_token,
                )
                self.assertEqual(code, 502)

                # 3. Right PIN connects and computes diff
                code, res = _post_json(
                    f"{base_a}/api/lan/connect",
                    {"host": "127.0.0.1", "port": app_b.http_port, "pin": "654321"},
                    csrf_token=app_a.local_csrf_token,
                )
                self.assertEqual(code, 200)
                diff_by_id = {d["conversation_id"]: d["status"] for d in res["diff"]}
                self.assertEqual(diff_by_id[c_only_a], "only_local")
                self.assertEqual(diff_by_id[c_only_b], "only_remote")
                self.assertEqual(diff_by_id[c_shared], "remote_newer")

                # 4. Pull c_only_b and c_shared from B -> A
                code, pull_res = _post_json(
                    f"{base_a}/api/lan/pull",
                    {
                        "host": "127.0.0.1",
                        "port": app_b.http_port,
                        "conversation_ids": [c_only_b, c_shared],
                    },
                    csrf_token=app_a.local_csrf_token,
                )
                self.assertEqual(code, 200)
                self.assertEqual(pull_res["count"], 2)

                # Verify A remapped project_id to p_a
                convs_a = {c["conversation_id"]: c for c in list_conversations(paths_a)}
                self.assertEqual(convs_a[c_only_b]["project_id"], p_a)
                self.assertEqual(convs_a[c_shared]["step_count"], 15)

                # 5. Push c_only_a from A -> B
                code, push_res = _post_json(
                    f"{base_a}/api/lan/push",
                    {
                        "host": "127.0.0.1",
                        "port": app_b.http_port,
                        "conversation_ids": [c_only_a],
                    },
                    csrf_token=app_a.local_csrf_token,
                )
                self.assertEqual(code, 200)
                self.assertEqual(push_res["count"], 1)

                convs_b = {c["conversation_id"]: c for c in list_conversations(paths_b)}
                self.assertEqual(convs_b[c_only_a]["project_id"], p_b)

                # 6. Re-compare: all 3 conversations must now be "synced"
                code, res2 = _post_json(
                    f"{base_a}/api/lan/connect",
                    {"host": "127.0.0.1", "port": app_b.http_port, "pin": ""},
                    csrf_token=app_a.local_csrf_token,
                )
                self.assertEqual(code, 200)
                for item in res2["diff"]:
                    self.assertEqual(item["status"], "synced", f"{item['conversation_id']} not synced")
            finally:
                srv_a.shutdown()
                srv_b.shutdown()
                srv_a.server_close()
                srv_b.server_close()


if __name__ == "__main__":
    unittest.main()
