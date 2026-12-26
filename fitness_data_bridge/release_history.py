"""Read-only publication lineage. Only a verified prior record can be replaced."""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

from .calendar_reminders import reminder_at_values
from .errors import ValidationError, WriteGateError
from .io import canonical_sha256, load_json
from .layout import WorkspaceLayout
from .session_bridge import TERMINAL_STATES, _state_scalar, _workspace_file, is_home_core


def same_half(document: dict, release: dict) -> bool:
    return all(document.get(key) == release[key] for key in ("phase_id", "block_id", "release_id"))


def transaction_digest(receipt: dict) -> str:
    """The same projected batch can have different records after an interrupted write."""
    return canonical_sha256({k: receipt.get(k) for k in (
        "phase_id", "block_id", "release_id", "revision", "release_sha256", "projection_sha256",
        "session_ids", "database", "database_identity_map", "backup_operation_id")})


def release_receipts(layout: WorkspaceLayout, release: dict) -> Iterator[tuple[Path, dict]]:
    for path in sorted(layout.receipts_dir.glob("*.json")):
        if not path.resolve().is_relative_to(layout.receipts_dir.resolve()):
            raise WriteGateError("Publication receipt escapes the receipt directory")
        try:
            receipt = load_json(path)
        except (OSError, ValueError) as exc:
            raise WriteGateError(f"Cannot establish publication history from {path.name}") from exc
        if (
            isinstance(receipt, dict)
            and "connector_receipt_schema_version" in receipt
            and same_half(receipt, release)
        ):
            yield path, receipt


def _check_prior_session(old: dict, new: dict) -> None:
    if old["schedule"]["state"] in TERMINAL_STATES and old != new:
        raise WriteGateError(f"Terminal session changed: {old['session_id']}")
    if any(
        old.get(k) != new[k] for k in ("session_id", "sequence", "session_type", "phase_id", "block_id")
    ) or any(old["prescription"].get(k) != new["prescription"].get(k) for k in ("cycle_position", "slot")):
        raise WriteGateError("Release session identity, order or slot changed")
    if new["schedule"]["state"] == "published" and old != new:
        raise WriteGateError("A carried published session must remain unchanged")
    before, after = old["schedule"], new["schedule"]
    prefix = len(before["history"])
    if (
        after["history"][:prefix] != before["history"]
        or after["revision"] - before["revision"] != len(after["history"]) - prefix
    ):
        raise WriteGateError("Release schedule history was rewritten")
    current = before["scheduled_for"]
    for event in after["history"][prefix:]:
        if event["kind"] == "date_moved":
            if event.get("from") != current or event.get("to") == current:
                raise WriteGateError("Date history differs from the previous release")
            current = event.get("to")
    if current != after["scheduled_for"]:
        raise WriteGateError("Missing date_moved history")
    if (before["scheduled_for"] != current or after["state"] in TERMINAL_STATES) and old[
        "prescription_sha256"
    ] != new["prescription_sha256"]:
        raise WriteGateError("Date changes and terminal evidence must preserve the prescription")


def check_previous(previous: dict, release: dict) -> None:
    if (
        not same_half(previous, release)
        or previous["revision"] + 1 != release["revision"]
        or previous["status"] not in {"draft", "confirmed", "published"}
        or len(previous["sessions"]) != len(release["sessions"])
    ):
        raise WriteGateError("Expected the preceding revision of this active half")
    for old, new in zip(previous["sessions"], release["sessions"], strict=True):
        _check_prior_session(old, new)


def check_index(
    layout: WorkspaceLayout, release: dict, previous: dict | None, *, staged: bool = False
) -> None:
    keys = {f"current_{kind}_{field}" for kind in ("phase", "block") for field in ("id", "status", "path")}
    state = {
        line.split(":", 1)[0]: line.split(":", 1)[1].strip().strip("'\"")
        for line in layout.state_file.read_text(encoding="utf-8-sig").splitlines()
        if ":" in line and line.split(":", 1)[0] in keys
    }
    for kind in ("phase", "block"):
        if (
            state.get(f"current_{kind}_id", release[f"{kind}_id"]) != release[f"{kind}_id"]
            or state.get(f"current_{kind}_status", "active") not in {"active", "confirmed"}
            or state.get(f"current_{kind}_path", release["basis"][f"{kind}_path"])
            != release["basis"][f"{kind}_path"]
        ):
            raise WriteGateError(f"Release is outside the active {kind}")
    path = _workspace_file(
        layout.root, _state_scalar(layout.state_file, "session_index_path"), field="session_index_path"
    )
    entries = load_json(path)
    if not isinstance(entries, list):
        raise ValidationError("Session index must be an array")
    targets = {s["session_id"]: s for s in release["sessions"]}
    prior = {s["session_id"]: s for s in previous["sessions"]} if previous else {}
    seen = set()
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("session_id"), str):
            raise ValidationError("Invalid session index entry")
        sid = entry["session_id"]
        if sid in seen:
            raise WriteGateError("Duplicate session in workspace index")
        seen.add(sid)
        if sid in targets:
            if entry != targets[sid] and (staged or entry != prior.get(sid)):
                raise WriteGateError(f"Reconcile the workspace session before publication: {sid}")
        elif (
            entry.get("phase_id") == release["phase_id"]
            and entry.get("block_id") == release["block_id"]
            and entry.get("prescription", {}).get("cycle_position") in release["cycle_positions"]
        ):
            raise WriteGateError("Release omits an indexed session from this half")
    if (staged or previous or state) and not targets.keys() <= seen:
        raise WriteGateError("Release is missing sessions in the workspace index")


def _calendar_settings(event: dict) -> dict:
    """Reconstruct wall-clock alarms from the verified local readback, including overnight."""
    try:
        settings = {
            key: event[key]
            for key in ("calendar", "date", "title", "start_time", "duration_minutes", "notes")
        }
        alarms = event["reminder_at"]
        if (
            not isinstance(alarms, list)
            or not alarms
            or not isinstance(settings["notes"], str)
            or type(settings["duration_minutes"]) is not int
            or settings["duration_minutes"] <= 0
            or not isinstance(settings["calendar"], str)
            or not settings["calendar"].strip()
            or event.get("default_alarm_suppressed") is not True
        ):
            raise ValueError
        if all(value.startswith(event["date"] + " ") for value in alarms):
            settings["reminder_times"] = [value[-5:] for value in alarms]
        elif len(alarms) == 1:
            start = datetime.fromisoformat(event["date"] + " " + event["start_time"])
            minutes = (start - datetime.fromisoformat(alarms[0])).total_seconds() // 60
            settings["reminder_minutes_before"] = int(minutes)
        else:
            raise ValueError
        if reminder_at_values(settings) != sorted(alarms):
            raise ValueError
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, ValidationError) as exc:
        raise WriteGateError("Incomplete or ambiguous previous Calendar readback") from exc
    return settings


def _check_receipt_scope(receipt: dict, ids: list[str]) -> None:
    projected = receipt.get("projected_session_ids")
    hashes = receipt.get("prescription_hashes")
    mapped = receipt.get("database_identity_map")
    if (
        not isinstance(projected, list)
        or not projected
        or projected != [sid for sid in ids if sid in projected]
        or not isinstance(hashes, dict)
        or set(hashes) != set(projected)
        or not isinstance(mapped, list)
        or any(not isinstance(m, dict) for m in mapped)
    ):
        raise WriteGateError("Prior revision receipt has incomplete session evidence")
    database_ids = [m.get("session_id") for m in mapped]
    if database_ids != receipt.get("database_session_ids") or database_ids != [
        sid for sid in projected if sid in database_ids
    ]:
        raise WriteGateError("Prior revision receipt has inconsistent database identities")
    if mapped:
        written = receipt.get("database")
        sync = receipt.get("synfit")
        if not isinstance(written, dict) or not isinstance(sync, dict):
            raise WriteGateError("Prior revision receipt has no database evidence")
        deleted = written.get("soft_deleted_ids")
        if (
            not isinstance(deleted, list)
            or any(type(key) is not int for key in deleted)
            or sync.get("missing_ids") != []
            or sync.get("deleted_ids") != sorted(deleted)
        ):
            raise WriteGateError("Prior revision receipt has unresolved record IDs")


def previous_targets(layout: WorkspaceLayout, previous: dict, release: dict) -> dict[str, dict[str, Any]]:
    """Follow per-session receipts, since a prior revision may carry earlier publications."""
    receipts = {}
    references = {}
    unresolved = set()
    succeeded = set()
    ids = [s["session_id"] for s in previous["sessions"]]
    for path, receipt in release_receipts(layout, release):
        revision = receipt.get("revision")
        if type(revision) is not int or revision < 1:
            raise WriteGateError("Invalid publication receipt revision")
        if receipt.get("status") == "failed" and "database" not in receipt:
            continue
        if revision > previous["revision"] and revision >= release["revision"]:
            if previous["revision"] == release["revision"]:
                raise WriteGateError("A newer publication already exists")
            continue
        if revision > previous["revision"] or previous["status"] != "published":
            raise WriteGateError("Reconcile the previous publication before creating a revision")
        identity = (revision, receipt.get("release_sha256"), receipt.get("projection_sha256"))
        if not all(isinstance(value, str) and value for value in identity[1:]):
            raise WriteGateError("Incomplete publication identity")
        if receipt.get("status") != "succeeded":
            unresolved.add(transaction_digest(receipt))
            continue
        if receipt.get("session_ids") != ids:
            raise WriteGateError("Prior receipt does not bind the same ordered sessions")
        if receipt["connector_receipt_schema_version"] not in ("2.0", "2.1"):
            raise WriteGateError("Unknown previous publication receipt schema")
        if receipt["connector_receipt_schema_version"] == "2.1":
            _check_receipt_scope(receipt, ids)
        if revision in receipts and receipt != receipts[revision]:
            raise WriteGateError("Ambiguous successful receipts for the same revision")
        receipts[revision] = receipt
        succeeded.add(transaction_digest(receipt))
        references[revision] = path.relative_to(layout.root).as_posix()
    if unresolved - succeeded:
        raise WriteGateError("Resolve the previous partial publication before creating a revision")

    result = {}
    for old, new in zip(previous["sessions"], release["sessions"], strict=True):
        if new["schedule"]["state"] in TERMINAL_STATES:
            continue
        sid = old["session_id"]
        key = (old["schedule"]["scheduled_for"], old["prescription"].get("title") or sid)
        for revision in sorted(receipts, reverse=True):
            receipt = receipts[revision]
            if sid not in receipt.get("projected_session_ids", ids):
                continue
            cal = receipt.get("calendar_readback", {})
            if (not isinstance(cal, dict) or not isinstance(cal.get("events"), list)
                    or any(not isinstance(e, dict) for e in cal["events"])
                    or cal.get("event_count") != len(cal["events"])):
                raise WriteGateError("Incomplete prior Calendar readback")
            events = [e for e in cal.get("events", []) if (e.get("date"), e.get("title")) == key]
            mappings = [m for m in receipt.get("database_identity_map", []) if m.get("session_id") == sid]
            if not events and not mappings and "projected_session_ids" not in receipt:
                continue  # legacy partial batch carried an earlier, unchanged published session
            if len(events) != 1 or cal.get("status") != "Calendar read back":
                raise WriteGateError(f"Missing or ambiguous Calendar identity for {sid}")
            event = _calendar_settings(events[0])
            if "calendar_targets" in receipt:
                timing = {k: events[0][k] for k in ("calendar", "start_time", "duration_minutes", "reminder_at")}
                if not isinstance(receipt["calendar_targets"], dict) or receipt["calendar_targets"].get(sid) != timing:
                    raise WriteGateError(f"Calendar timing differs from the published projection for {sid}")
            if (
                receipt.get("prescription_hashes", {}).get(sid, old["prescription_sha256"])
                != old["prescription_sha256"]
            ):
                raise WriteGateError(f"Prior receipt prescription differs for {sid}")
            # Prefer retained line breaks when they agree with the normalized EventKit readback.
            if "calendar_notes" in receipt:
                notes = receipt["calendar_notes"].get(sid) if isinstance(receipt["calendar_notes"], dict) else None
                if not isinstance(notes, str) or notes.split() != event["notes"].split():
                    raise WriteGateError(f"Calendar notes differ from the published projection for {sid}")
                event["notes"] = notes
            row = None
            if mappings or old["session_type"] == "strength" or is_home_core(old):
                db = receipt.get("database_readback", {})
                rows = [r for r in db.get("rows", []) if (r.get("date"), r.get("title")) == key]
                if (
                    len(mappings) != 1
                    or (mappings[0].get("date"), mappings[0].get("title")) != key
                    or len(rows) != 1
                    or type(rows[0].get("id")) is not int
                    or rows[0].get("sync_type") != "done"
                    or rows[0].get("delflag") != 0
                    or db.get("status") != "DB read back"
                    or db.get("active_not_sync") != 0
                    or receipt.get("synfit", {}).get("status") != "sync_type done"
                    or receipt.get("synfit", {}).get("pending_ids") != []
                    or receipt.get("synfit", {}).get("missing_ids", []) != []
                ):
                    raise WriteGateError(f"Missing or ambiguous Xunji evidence for {sid}")
                row = {"date": key[0], "title": key[1], "id": rows[0]["id"]}
                if row["id"] not in receipt.get("database", {}).get("inserted_ids", []):
                    raise WriteGateError("Prior database row is not part of the publication transaction")
                if "record_sha256" in rows[0]:
                    digest = rows[0]["record_sha256"]
                    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
                        raise WriteGateError(f"Invalid prior Xunji content evidence for {sid}")
                    row["record_sha256"] = digest
                elif receipt["connector_receipt_schema_version"] != "2.0":
                    raise WriteGateError(f"Missing prior Xunji content evidence for {sid}")
            result[sid] = {
                "event": event,
                "row": row,
                "receipt_sha256": canonical_sha256(receipt),
                "receipt_ref": references[revision],
                "receipt_revision": revision,
                "release_sha256": receipt.get("release_sha256"),
                "finished_at": receipt.get("finished_at"),
                "unchanged": old["prescription_sha256"] == new["prescription_sha256"],
            }
            break
        if sid not in result and (
            old["schedule"]["state"] == "published"
            or previous["status"] == "published"
            or receipts
            or any(e.get("kind") == "half_block_published" for e in old["schedule"]["history"])
        ):
            raise WriteGateError(f"No verified publication receipt for {sid}")
    return result
