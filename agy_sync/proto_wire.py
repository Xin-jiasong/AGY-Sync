"""Lossless wire-format Protobuf parser and targeted field editor.

Preserves all unknown fields byte-for-byte while cleanly rewriting length-delimited
workspace URI and project_id fields with recalculated varint length prefixes.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterable


_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


class ProtoWireError(ValueError):
    """Raised when a protobuf binary blob fails structural or schema validation."""


@dataclass
class WireField:
    field_number: int
    wire_type: int
    raw_tag: bytes
    payload: bytes  # For wire_type 2, this is the unprefixed value bytes; otherwise raw wire bytes


def encode_varint(value: int) -> bytes:
    if value < 0:
        raise ProtoWireError(f"Negative varint not supported: {value}")
    out = bytearray()
    while True:
        b = value & 0x7F
        value >>= 7
        if value:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def decode_varint(buf: bytes, pos: int) -> tuple[int, int]:
    val = 0
    shift = 0
    n = len(buf)
    while pos < n:
        b = buf[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, pos
        shift += 7
        if shift > 70:
            raise ProtoWireError("Varint overflow")
    raise ProtoWireError("Unexpected EOF while reading varint")


def make_tag(field_number: int, wire_type: int) -> bytes:
    return encode_varint((field_number << 3) | wire_type)


def decode_fields(buf: bytes) -> list[WireField]:
    """Decode a protobuf message into a flat list of lossless WireField items."""
    fields: list[WireField] = []
    pos = 0
    n = len(buf)
    while pos < n:
        tag_start = pos
        tag, pos = decode_varint(buf, pos)
        raw_tag = buf[tag_start:pos]
        field_number = tag >> 3
        wire_type = tag & 0x07
        if field_number == 0:
            raise ProtoWireError("Invalid protobuf field number 0")

        if wire_type == 0:  # varint
            val_start = pos
            _, pos = decode_varint(buf, pos)
            payload = buf[val_start:pos]
        elif wire_type == 1:  # 64-bit
            if pos + 8 > n:
                raise ProtoWireError("Truncated 64-bit field")
            payload = buf[pos : pos + 8]
            pos += 8
        elif wire_type == 2:  # length-delimited
            length, pos = decode_varint(buf, pos)
            if pos + length > n:
                raise ProtoWireError(
                    f"Truncated length-delimited field {field_number}: need {length}, have {n - pos}"
                )
            payload = buf[pos : pos + length]
            pos += length
        elif wire_type == 5:  # 32-bit
            if pos + 4 > n:
                raise ProtoWireError("Truncated 32-bit field")
            payload = buf[pos : pos + 4]
            pos += 4
        else:
            raise ProtoWireError(f"Unsupported protobuf wire type {wire_type} at field {field_number}")

        fields.append(WireField(field_number, wire_type, raw_tag, payload))
    return fields


def encode_fields(fields: Iterable[WireField]) -> bytes:
    """Re-encode WireField list back to protobuf binary bytes."""
    out = bytearray()
    for f in fields:
        out.extend(f.raw_tag)
        if f.wire_type == 2:
            out.extend(encode_varint(len(f.payload)))
        out.extend(f.payload)
    return bytes(out)


def _decode_utf8(payload: bytes, context: str) -> str:
    try:
        return payload.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ProtoWireError(f"Expected UTF-8 string in {context}") from exc


def _make_string_field(field_number: int, text: str) -> WireField:
    return WireField(field_number, 2, make_tag(field_number, 2), text.encode("utf-8"))


def _make_msg_field(field_number: int, subfields: list[WireField]) -> WireField:
    return WireField(field_number, 2, make_tag(field_number, 2), encode_fields(subfields))


def _rewrite_workspace_submessage(payload: bytes, uri_plain: str, context: str) -> bytes:
    """Rewrite a workspace submessage (field 1 = uri_plain; preserve field 3 git root if same path)."""
    sub = decode_fields(payload)
    found_uri = False
    old_uri = ""
    for f in sub:
        if f.field_number == 1 and f.wire_type == 2:
            old_uri = _decode_utf8(f.payload, f"{context}.field1")
            break
    same_workspace = bool(old_uri) and old_uri.rstrip("/").lower() == uri_plain.rstrip("/").lower()

    new_sub: list[WireField] = []
    for f in sub:
        if f.field_number == 1:
            if f.wire_type != 2:
                raise ProtoWireError(f"{context}.field1 expected wire_type 2, got {f.wire_type}")
            old = _decode_utf8(f.payload, f"{context}.field1")
            if old and not old.startswith("file://"):
                raise ProtoWireError(f"{context}.field1 does not look like a file URI: {old!r}")
            new_sub.append(WireField(1, 2, f.raw_tag, uri_plain.encode("utf-8")))
            found_uri = True
        elif f.field_number == 3 and f.wire_type == 2:
            if same_workspace:
                new_sub.append(f)
            else:
                # Clear stale git/repo root URI when moved to a different workspace path
                new_sub.append(WireField(3, 2, f.raw_tag, b""))
        else:
            new_sub.append(f)
    if not found_uri:
        new_sub.insert(0, _make_string_field(1, uri_plain))
    return encode_fields(new_sub)


def _extract_workspace_uri_key(payload: bytes) -> str:
    try:
        for sf in decode_fields(payload):
            if sf.field_number == 1 and sf.wire_type == 2:
                return sf.payload.decode("utf-8").rstrip("/").lower()
    except Exception:
        pass
    return ""


def _build_workspace_fields(
    existing_fields: list[WireField],
    field_number: int,
    all_plain_uris: list[str],
    context: str,
) -> list[WireField]:
    """Build rewritten workspace submessage fields, preserving field 3 for every matching root."""
    by_uri_key: dict[str, WireField] = {}
    for ef in existing_fields:
        k = _extract_workspace_uri_key(ef.payload)
        if k and k not in by_uri_key:
            by_uri_key[k] = ef

    out: list[WireField] = []
    for idx, uri in enumerate(all_plain_uris):
        key = uri.rstrip("/").lower()
        matched = by_uri_key.get(key)
        if matched is not None:
            updated = _rewrite_workspace_submessage(matched.payload, uri, context)
            out.append(WireField(field_number, 2, matched.raw_tag, updated))
        elif idx == 0 and existing_fields:
            updated = _rewrite_workspace_submessage(existing_fields[0].payload, uri, context)
            out.append(WireField(field_number, 2, existing_fields[0].raw_tag, updated))
        else:
            out.append(
                _make_msg_field(field_number, [_make_string_field(1, uri), _make_string_field(3, "")])
            )
    return out


def rewrite_trajectory_metadata(
    blob: bytes,
    uri_plain: str,
    uri_encoded: str,
    project_id: str,
    *,
    extra_plain_uris: Iterable[str] = (),
    strict_fingerprint: bool = True,
) -> bytes:
    """Rewrite workspace URIs and project_id inside trajectory_metadata_blob.data or raw_summary.field17.

    Target fields verified on Antigravity 2.0:
      - field 1 (repeated msg): workspace info -> subfield 1 = uri_plain, subfield 3 = git root
      - field 7 (str): primary workspace URI (URL-encoded colon) -> uri_encoded
      - field 18 (str): project_id UUID -> project_id
    """
    fields = decode_fields(blob)
    all_plain_uris = [uri_plain, *(u for u in extra_plain_uris if u and u != uri_plain)]
    existing_f1 = [f for f in fields if f.field_number == 1]
    for ef in existing_f1:
        if ef.wire_type != 2:
            raise ProtoWireError(f"trajectory_metadata.field1 expected wire_type 2, got {ef.wire_type}")

    new_fields: list[WireField] = []
    saw_f1 = False
    saw_f7 = False
    saw_f18 = False

    for f in fields:
        if f.field_number == 1:
            if not saw_f1:
                new_fields.extend(
                    _build_workspace_fields(existing_f1, 1, all_plain_uris, "trajectory_metadata.field1")
                )
                saw_f1 = True
        elif f.field_number == 7:
            if f.wire_type != 2:
                raise ProtoWireError(f"trajectory_metadata.field7 expected wire_type 2, got {f.wire_type}")
            old = _decode_utf8(f.payload, "trajectory_metadata.field7")
            if strict_fingerprint and old and not old.startswith("file://"):
                raise ProtoWireError(f"trajectory_metadata.field7 unexpected value: {old!r}")
            if not saw_f7:
                new_fields.append(WireField(7, 2, f.raw_tag, uri_encoded.encode("utf-8")))
                saw_f7 = True
        elif f.field_number == 18:
            if f.wire_type != 2:
                raise ProtoWireError(f"trajectory_metadata.field18 expected wire_type 2, got {f.wire_type}")
            old = _decode_utf8(f.payload, "trajectory_metadata.field18")
            if strict_fingerprint and old and not _UUID_RE.match(old):
                raise ProtoWireError(f"trajectory_metadata.field18 unexpected non-UUID value: {old!r}")
            new_fields.append(WireField(18, 2, f.raw_tag, project_id.encode("utf-8")))
            saw_f18 = True
        else:
            new_fields.append(f)

    if strict_fingerprint and not (saw_f1 or saw_f7):
        raise ProtoWireError(
            "Schema fingerprint mismatch: trajectory_metadata_blob has neither field 1 nor field 7"
        )

    if not saw_f1:
        insert_msgs = [
            _make_msg_field(1, [_make_string_field(1, u), _make_string_field(3, "")])
            for u in all_plain_uris
        ]
        new_fields = insert_msgs + new_fields
    if not saw_f7:
        new_fields.append(_make_string_field(7, uri_encoded))
    if not saw_f18:
        new_fields.append(_make_string_field(18, project_id))

    return encode_fields(new_fields)


def rewrite_raw_summary(
    blob: bytes,
    uri_plain: str,
    uri_encoded: str,
    project_id: str,
    *,
    extra_plain_uris: Iterable[str] = (),
    strict_fingerprint: bool = True,
) -> bytes:
    """Rewrite workspace URIs and project_id inside conversation_summaries.raw_summary.

    Target fields verified on Antigravity 2.0:
      - field 9 (repeated msg): workspace info -> subfield 1 = uri_plain
      - field 17 (msg): embedded trajectory metadata -> rewritten via rewrite_trajectory_metadata
    """
    fields = decode_fields(blob)
    all_plain_uris = [uri_plain, *(u for u in extra_plain_uris if u and u != uri_plain)]
    existing_f9 = [f for f in fields if f.field_number == 9]
    for ef in existing_f9:
        if ef.wire_type != 2:
            raise ProtoWireError(f"raw_summary.field9 expected wire_type 2, got {ef.wire_type}")

    new_fields: list[WireField] = []
    saw_f9 = False
    saw_f17 = False

    for f in fields:
        if f.field_number == 9:
            if not saw_f9:
                new_fields.extend(
                    _build_workspace_fields(existing_f9, 9, all_plain_uris, "raw_summary.field9")
                )
                saw_f9 = True
        elif f.field_number == 17:
            if f.wire_type != 2:
                raise ProtoWireError(f"raw_summary.field17 expected wire_type 2, got {f.wire_type}")
            updated = rewrite_trajectory_metadata(
                f.payload,
                uri_plain,
                uri_encoded,
                project_id,
                extra_plain_uris=extra_plain_uris,
                strict_fingerprint=strict_fingerprint,
            )
            new_fields.append(WireField(17, 2, f.raw_tag, updated))
            saw_f17 = True
        else:
            new_fields.append(f)

    if strict_fingerprint and not saw_f17:
        raise ProtoWireError("Schema fingerprint mismatch: raw_summary missing field 17")

    if not saw_f9:
        for u in all_plain_uris:
            new_fields.append(_make_msg_field(9, [_make_string_field(1, u), _make_string_field(3, "")]))

    return encode_fields(new_fields)


def extract_trajectory_workspace_info(blob: bytes) -> dict[str, str]:
    """Read-only inspector for trajectory_metadata_blob to validate fingerprint."""
    info = {"uri_plain": "", "uri_encoded": "", "project_id": "", "conversation_id": ""}
    for f in decode_fields(blob):
        if f.field_number == 1 and f.wire_type == 2 and not info["uri_plain"]:
            for sf in decode_fields(f.payload):
                if sf.field_number == 1 and sf.wire_type == 2:
                    info["uri_plain"] = _decode_utf8(sf.payload, "field1.1")
        elif f.field_number == 6 and f.wire_type == 2:
            info["conversation_id"] = _decode_utf8(f.payload, "field6")
        elif f.field_number == 7 and f.wire_type == 2:
            info["uri_encoded"] = _decode_utf8(f.payload, "field7")
        elif f.field_number == 18 and f.wire_type == 2:
            info["project_id"] = _decode_utf8(f.payload, "field18")
    return info


def extract_raw_summary_fork_parent(blob: bytes | None) -> str:
    """Extract direct fork parent conversation_id (field 24) from raw_summary protobuf."""
    if not blob:
        return ""
    try:
        for f in decode_fields(blob):
            if f.field_number == 24 and f.wire_type == 2:
                val = f.payload.decode("utf-8", errors="ignore").strip()
                if val:
                    return val
    except Exception:
        return ""
    return ""


def extract_raw_summary_created_time(blob: bytes | None) -> str:
    """Extract conversation creation timestamp (field 7 google.protobuf.Timestamp) as ISO-8601 UTC."""
    if not blob:
        return ""
    try:
        for f in decode_fields(blob):
            if f.field_number == 7 and f.wire_type == 2:
                sec: int | None = None
                for sf in decode_fields(f.payload):
                    if sf.field_number == 1 and sf.wire_type == 0:
                        sec, _ = decode_varint(sf.payload, 0)
                        break
                if sec is not None and sec > 0:
                    return datetime.fromtimestamp(sec, tz=timezone.utc).isoformat()
    except Exception:
        return ""
    return ""


def extract_subagent_role(blob: bytes | None) -> dict[str, str]:
    """Extract SubAgent type and role name from trajectory_metadata_blob.field 8."""
    info = {"agent_type": "", "role_name": ""}
    if not blob:
        return info
    try:
        for f in decode_fields(blob):
            if f.field_number == 8 and f.wire_type == 2:
                for sf in decode_fields(f.payload):
                    if sf.field_number == 1 and sf.wire_type == 2 and not info["agent_type"]:
                        info["agent_type"] = sf.payload.decode("utf-8", errors="ignore").strip()
                    elif sf.field_number == 2 and sf.wire_type == 2 and not info["role_name"]:
                        info["role_name"] = sf.payload.decode("utf-8", errors="ignore").strip()
                break
    except Exception:
        return info
    return info


def upsert_agyhub_summaries(pb_bytes: bytes, updates: dict[str, bytes]) -> bytes:
    """Update or append conversation raw_summary entries in agyhub_summaries_proto.pb.

    Top-level structure: repeated field 1 (map entry):
      - field 1 (str): conversation_id
      - field 2 (msg): raw_summary bytes
    """
    fields = decode_fields(pb_bytes) if pb_bytes else []
    remaining = dict(updates)
    new_fields: list[WireField] = []

    for f in fields:
        if f.field_number == 1 and f.wire_type == 2:
            entry_fields = decode_fields(f.payload)
            entry_conv_id = ""
            for ef in entry_fields:
                if ef.field_number == 1 and ef.wire_type == 2:
                    entry_conv_id = _decode_utf8(ef.payload, "agyhub.entry.field1")
                    break
            if entry_conv_id and entry_conv_id in remaining:
                new_summary = remaining.pop(entry_conv_id)
                updated_entry: list[WireField] = []
                replaced = False
                for ef in entry_fields:
                    if ef.field_number == 2 and ef.wire_type == 2:
                        updated_entry.append(WireField(2, 2, ef.raw_tag, new_summary))
                        replaced = True
                    else:
                        updated_entry.append(ef)
                if not replaced:
                    updated_entry.append(WireField(2, 2, make_tag(2, 2), new_summary))
                new_fields.append(WireField(1, 2, f.raw_tag, encode_fields(updated_entry)))
            else:
                new_fields.append(f)
        else:
            new_fields.append(f)

    # Append newly imported conversations
    for conv_id, raw_summary in remaining.items():
        entry_payload = encode_fields(
            [
                _make_string_field(1, conv_id),
                WireField(2, 2, make_tag(2, 2), raw_summary),
            ]
        )
        new_fields.append(WireField(1, 2, make_tag(1, 2), entry_payload))

    return encode_fields(new_fields)


def extract_agyhub_entries(pb_bytes: bytes) -> dict[str, bytes]:
    """Return mapping of conversation_id -> raw_summary bytes from agyhub_summaries_proto.pb."""
    result: dict[str, bytes] = {}
    if not pb_bytes:
        return result
    for f in decode_fields(pb_bytes):
        if f.field_number == 1 and f.wire_type == 2:
            cid = ""
            raw = b""
            for ef in decode_fields(f.payload):
                if ef.field_number == 1 and ef.wire_type == 2:
                    cid = _decode_utf8(ef.payload, "agyhub.entry.field1")
                elif ef.field_number == 2 and ef.wire_type == 2:
                    raw = ef.payload
            if cid:
                result[cid] = raw
    return result


def remove_agyhub_summaries(pb_bytes: bytes, remove_ids: Iterable[str]) -> bytes:
    """Remove specified conversation_id entries from agyhub_summaries_proto.pb, keeping all others intact."""
    to_remove = set(remove_ids)
    if not pb_bytes or not to_remove:
        return pb_bytes
    kept: list[WireField] = []
    for f in decode_fields(pb_bytes):
        if f.field_number == 1 and f.wire_type == 2:
            cid = ""
            for ef in decode_fields(f.payload):
                if ef.field_number == 1 and ef.wire_type == 2:
                    cid = _decode_utf8(ef.payload, "agyhub.entry.field1")
                    break
            if cid in to_remove:
                continue
        kept.append(f)
    return encode_fields(kept)
