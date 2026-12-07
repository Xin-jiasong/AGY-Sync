"""Tests for lossless Protobuf wire-format parsing, rewriting, and real-data round-trip."""

from __future__ import annotations

import os
import sqlite3
import unittest
from pathlib import Path

from agy_sync.paths import (
    AntigravityPaths,
    normalize_windows_path_key,
    uri_to_windows_path,
    windows_path_to_uris,
)
from agy_sync.proto_wire import (
    ProtoWireError,
    WireField,
    decode_fields,
    encode_fields,
    encode_varint,
    extract_trajectory_workspace_info,
    make_tag,
    rewrite_raw_summary,
    rewrite_trajectory_metadata,
    upsert_agyhub_summaries,
)


def _str_f(num: int, s: str) -> WireField:
    return WireField(num, 2, make_tag(num, 2), s.encode("utf-8"))


def _msg_f(num: int, sub: list[WireField]) -> WireField:
    return WireField(num, 2, make_tag(num, 2), encode_fields(sub))


def _varint_f(num: int, val: int) -> WireField:
    return WireField(num, 0, make_tag(num, 0), encode_varint(val))


def build_sample_trajectory_blob(
    conv_id: str, uri_plain: str, uri_encoded: str, proj_id: str
) -> bytes:
    return encode_fields(
        [
            _msg_f(1, [_str_f(1, uri_plain), _str_f(3, "")]),
            _msg_f(2, [_varint_f(1, 1796615463), _varint_f(2, 706348900)]),
            _str_f(3, "64ef218b-4170-46d4-bbe4-c5ccefa5ca01"),
            _str_f(6, conv_id),
            _str_f(7, uri_encoded),
            WireField(15, 2, make_tag(15, 2), b"\xde\xad\xbe\xef\x00\x01\x02\x03"),
            _str_f(18, proj_id),
            _varint_f(25, 1),
        ]
    )


def build_sample_raw_summary(
    conv_id: str, title: str, uri_plain: str, uri_encoded: str, proj_id: str
) -> bytes:
    traj = build_sample_trajectory_blob(conv_id, uri_plain, uri_encoded, proj_id)
    return encode_fields(
        [
            _str_f(1, title),
            _varint_f(2, 42),
            _msg_f(9, [_str_f(1, uri_plain), _str_f(3, "")]),
            WireField(17, 2, make_tag(17, 2), traj),
            _varint_f(28, 4),
        ]
    )


class TestPathsAndProtoWire(unittest.TestCase):
    def test_windows_uri_roundtrip(self) -> None:
        plain, encoded = windows_path_to_uris(r"D:\data\Code\vsCode\My Project")
        self.assertEqual(plain, "file:///d:/data/Code/vsCode/My%20Project")
        self.assertEqual(encoded, "file:///d%3A/data/Code/vsCode/My%20Project")
        self.assertEqual(uri_to_windows_path(plain), r"D:\data\Code\vsCode\My Project")
        self.assertEqual(uri_to_windows_path(encoded), r"D:\data\Code\vsCode\My Project")
        self.assertEqual(
            normalize_windows_path_key(encoded),
            normalize_windows_path_key(r"d:\Data\code\vscode\My Project\ "),
        )

    def test_rewrite_trajectory_preserves_unknown_bytes(self) -> None:
        cid = "11111111-2222-3333-4444-555555555555"
        old_proj = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        new_proj = "99999999-8888-7777-6666-555555555555"
        blob = build_sample_trajectory_blob(
            cid,
            "file:///d:/short",
            "file:///d%3A/short",
            old_proj,
        )
        # Round-trip untouched
        self.assertEqual(encode_fields(decode_fields(blob)), blob)

        new_plain, new_enc = windows_path_to_uris(r"E:\very\long\workspace\path with spaces\中文目录")
        rewritten = rewrite_trajectory_metadata(blob, new_plain, new_enc, new_proj)
        info = extract_trajectory_workspace_info(rewritten)
        self.assertEqual(info["uri_plain"], new_plain)
        self.assertEqual(info["uri_encoded"], new_enc)
        self.assertEqual(info["project_id"], new_proj)
        self.assertEqual(info["conversation_id"], cid)

        # Ensure opaque binary field 15 survived byte-for-byte
        f15 = [f for f in decode_fields(rewritten) if f.field_number == 15]
        self.assertEqual(len(f15), 1)
        self.assertEqual(f15[0].payload, b"\xde\xad\xbe\xef\x00\x01\x02\x03")

    def test_rewrite_raw_summary_and_hub_upsert(self) -> None:
        c1 = "11111111-1111-1111-1111-111111111111"
        c2 = "22222222-2222-2222-2222-222222222222"
        p1 = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
        p2 = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"

        s1 = build_sample_raw_summary(c1, "Chat One", "file:///d:/a", "file:///d%3A/a", p1)
        s2 = build_sample_raw_summary(c2, "Chat Two", "file:///d:/b", "file:///d%3A/b", p1)

        hub = upsert_agyhub_summaries(b"", {c1: s1})
        s1_new = rewrite_raw_summary(s1, "file:///d:/target", "file:///d%3A/target", p2)
        hub2 = upsert_agyhub_summaries(hub, {c1: s1_new, c2: s2})

        entries = decode_fields(hub2)
        self.assertEqual(len(entries), 2)
        parsed = {}
        for e in entries:
            sub = decode_fields(e.payload)
            k = [x.payload.decode("utf-8") for x in sub if x.field_number == 1][0]
            v = [x.payload for x in sub if x.field_number == 2][0]
            parsed[k] = v
        self.assertEqual(parsed[c1], s1_new)
        self.assertEqual(parsed[c2], s2)

    def test_fingerprint_rejects_corrupt_blob(self) -> None:
        bad = encode_fields([_str_f(7, "not-a-uri"), _str_f(18, "not-a-uuid")])
        with self.assertRaises(ProtoWireError):
            rewrite_trajectory_metadata(
                bad, "file:///d:/x", "file:///d%3A/x", "11111111-1111-1111-1111-111111111111"
            )

    def test_readonly_roundtrip_on_real_local_blobs_if_present(self) -> None:
        """Read-only verification that our wire codec is byte-identical on real Antigravity files."""
        paths = AntigravityPaths.default()
        if paths.hub_summaries_pb.exists():
            raw = paths.hub_summaries_pb.read_bytes()
            self.assertEqual(encode_fields(decode_fields(raw)), raw)

        if paths.summaries_db.exists():
            con = sqlite3.connect(f"file:{paths.summaries_db.as_posix()}?mode=ro", uri=True)
            try:
                rows = con.execute(
                    "SELECT conversation_id, raw_summary FROM conversation_summaries WHERE raw_summary IS NOT NULL LIMIT 3"
                ).fetchall()
            finally:
                con.close()
            for cid, blob in rows:
                self.assertEqual(encode_fields(decode_fields(blob)), blob)
                rewritten = rewrite_raw_summary(
                    blob,
                    "file:///d:/data/Code/vsCode/TestTarget",
                    "file:///d%3A/data/Code/vsCode/TestTarget",
                    "12345678-1234-1234-1234-1234567890ab",
                )
                # Ensure rewritten blob is valid protobuf and field 17 has new project_id
                f17 = [f for f in decode_fields(rewritten) if f.field_number == 17][0]
                info = extract_trajectory_workspace_info(f17.payload)
                self.assertEqual(info["project_id"], "12345678-1234-1234-1234-1234567890ab")
                self.assertEqual(info["uri_encoded"], "file:///d%3A/data/Code/vsCode/TestTarget")


if __name__ == "__main__":
    unittest.main()
