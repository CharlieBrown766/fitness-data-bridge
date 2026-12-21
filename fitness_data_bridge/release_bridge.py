"""Translate one governed Fitness v5.1 half-Block release into one batch."""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from typing import Any

from .errors import ValidationError, WriteGateError
from .io import canonical_sha256, load_json
from .layout import WorkspaceLayout, resolve_workspace, resolve_workspace_path
from .release_history import check_index, check_previous, previous_targets, release_receipts
from .sqlite_executor import planned_record_digest
from .session_bridge import (
    TERMINAL_STATES,
    _workspace_file,
    validate_numeric_set,
    load_action_capabilities,
    load_connector_registry,
    project_session,
    validate_session,
)


RELEASE_KEYS = {
    "half_block_release_schema_version",
    "training_rule_schema_version",
    "phase_id",
    "block_id",
    "release_id",
    "revision",
    "status",
    "cycle_positions",
    "evidence_refs",
    "basis",
    "sessions",
}
HALVES = {"first_half": ["A1", "B1"], "second_half": ["A2", "B2"]}
SLOTS = {"Push", "Pull", "Legs"}


def _nonempty_strings(value: Any, field: str) -> list[str]:
    if (
        not isinstance(value, list)
        or not value
        or not all(isinstance(item, str) and item.strip() for item in value)
    ):
        raise ValidationError(f"{field} must contain non-empty strings")
    return value


def _validate_strength_loads(session: dict[str, Any], field: str) -> None:
    if session["session_type"] != "strength":
        return
    movements = session["prescription"].get("movements")
    if not isinstance(movements, list):
        raise ValidationError(f"{field} has no movements")
    for index, movement in enumerate(movements):
        if not isinstance(movement, dict) or movement.get("section") != "main":
            continue
        working = [
            item
            for item in movement.get("sets", [])
            if isinstance(item, dict)
            and item.get("set_role") in {"technique", "effective"}
            and item.get("unit") == "kg"
        ]
        if not working:
            continue
        basis = movement.get("load_basis")
        if not isinstance(basis, dict):
            raise ValidationError(f"{field}.movements[{index}] has no load_basis")
        if basis.get("kind") == "comparable":
            _nonempty_strings(basis.get("evidence_refs"), "comparable evidence_refs")
            if not isinstance(basis.get("comparison_signature"), str) or not basis[
                "comparison_signature"
            ].strip():
                raise ValidationError("comparable load requires comparison_signature")
            if any(
                load is None
                for item in working
                for load in _set_load_values(item)
            ):
                raise WriteGateError("comparable kilogram working sets require numeric loads")
        elif basis.get("kind") == "calibration":
            settings = movement.get("settings")
            if not isinstance(settings, dict):
                raise ValidationError("calibration requires settings")
            if settings.get("calibration_reason") != "no_comparable_completed_record":
                raise WriteGateError("calibration lacks a documented no-match search")
            _nonempty_strings(settings.get("evidence_search_refs"), "evidence_search_refs")
            if not isinstance(settings.get("calibration_rule"), str) or not settings[
                "calibration_rule"
            ].strip():
                raise WriteGateError("calibration lacks an executable calibration_rule")
            if any(
                load is not None
                for item in working
                for load in _set_load_values(item)
            ):
                raise WriteGateError("calibration may not guess a kilogram load")
        else:
            raise WriteGateError("kilogram working sets require comparable or calibration load_basis")


def _set_load_values(target: dict[str, Any]) -> list[Any]:
    side_loads = target.get("side_loads")
    if isinstance(side_loads, dict):
        if set(side_loads) != {"left", "right"}:
            raise ValidationError("paired side_loads must contain left and right only")
        if target.get("load") is not None:
            raise ValidationError("paired side_loads may not accompany set.load")
        return [side_loads.get("left"), side_loads.get("right")]
    return [target.get("load")]


def _validate_session_evidence(session: dict, field: str) -> None:
    schedule = session["schedule"]
    if (
        any(
            not isinstance(session[k], str) or not session[k].strip()
            for k in ("session_id", "phase_id", "block_id")
        )
        or type(session["sequence"]) is not int
        or type(schedule["revision"]) is not int
        or schedule["revision"] < 0
        or not isinstance(schedule["history"], list)
        or any(
            not isinstance(e, dict) or not isinstance(e.get("kind"), str) or not e["kind"].strip()
            for e in schedule["history"]
        )
    ):
        raise ValidationError(f"{field} has malformed identity or schedule history")
    execution = session["execution"]
    if schedule["state"] in TERMINAL_STATES:
        completed = schedule["state"] == "completed"
        fields = {"completed_at", "actual"} if completed else {"decided_at", "reason"}
        if not isinstance(execution, dict) or set(execution) != fields | {"evidence_refs"}:
            raise ValidationError(f"{field} needs terminal evidence")
        _nonempty_strings(execution["evidence_refs"], "execution.evidence_refs")
        if not completed:
            _nonempty_strings([execution["reason"]], "execution.reason")
        try:
            datetime.fromisoformat(execution["completed_at" if completed else "decided_at"])
        except (TypeError, ValueError) as exc:
            raise ValidationError(f"{field} needs a valid execution timestamp") from exc
    elif execution is not None:
        raise ValidationError(f"{field} cannot have non-terminal execution evidence")
    movements = session["prescription"].get("movements", [])
    if not isinstance(movements, list) or (session["session_type"] == "strength" and not movements):
        raise ValidationError(f"{field} has invalid movements")
    for movement in movements:
        if (
            not isinstance(movement, dict)
            or not isinstance(movement.get("sets"), list)
            or not movement["sets"]
        ):
            raise ValidationError(f"{field} needs prescribed sets")
        for target in movement["sets"]:
            validate_numeric_set(target)


def _validate_structure(release: Any, *, require_publishable: bool) -> dict[str, Any]:
    if not isinstance(release, dict) or set(release) != RELEASE_KEYS:
        raise ValidationError("Release must use the exact Fitness v5.1 top-level keys")
    if release["half_block_release_schema_version"] != "5.1" or release[
        "training_rule_schema_version"
    ] != 5:
        raise ValidationError("Only Fitness half-Block release v5.1 is supported")
    release_id = release.get("release_id")
    if release_id not in HALVES or release.get("cycle_positions") != HALVES[release_id]:
        raise ValidationError("Release identity and Cycle positions disagree")
    if type(release["revision"]) is not int or release["revision"] < 1:
        raise ValidationError("Release revision must be positive")
    basis = release["basis"]
    if not isinstance(basis, dict) or set(basis) != {
        "phase_path",
        "block_path",
        "previous_release_path",
        "midpoint_review_path",
    }:
        raise ValidationError("Invalid release basis")
    _nonempty_strings([basis["phase_path"], basis["block_path"]], "release.basis")
    for required, key in (
        (release["revision"] > 1, "previous_release_path"),
        (release_id == "second_half", "midpoint_review_path"),
    ):
        if required:
            _nonempty_strings([basis[key]], key)
        elif basis[key] is not None:
            raise ValidationError(f"Unexpected release basis {key}")
    if require_publishable and release.get("status") != "confirmed":
        raise WriteGateError("Only a confirmed half-Block release may be published")
    _nonempty_strings(release.get("evidence_refs"), "release.evidence_refs")
    sessions = release.get("sessions")
    if not isinstance(sessions, list) or not sessions:
        raise ValidationError("Release sessions may not be empty")
    identities: set[str] = set()
    sequences: list[int] = []
    dates: list[date] = []
    slots = {position: set() for position in HALVES[release_id]}
    for index, raw in enumerate(sessions):
        field = f"release.sessions[{index}]"
        session = validate_session(raw)
        _validate_session_evidence(session, field)
        if session["phase_id"] != release["phase_id"] or session["block_id"] != release["block_id"]:
            raise ValidationError(f"{field} is outside the release Phase/Block")
        position = session["prescription"].get("cycle_position")
        if position not in HALVES[release_id]:
            raise ValidationError(f"{field} is outside the release half")
        state = session["schedule"]["state"]
        if state not in {"published", "scheduled"} | TERMINAL_STATES:
            raise WriteGateError(f"{field} must be scheduled or immutable")
        if require_publishable and state == "published" and release["revision"] == 1:
            raise WriteGateError(f"{field} may only carry a publication from an earlier revision")
        try:
            dates.append(date.fromisoformat(str(session["schedule"]["scheduled_for"])))
        except ValueError as exc:
            raise ValidationError(f"{field} requires an ISO date") from exc
        if session["session_id"] in identities:
            raise ValidationError("Release session_id values must be unique")
        identities.add(session["session_id"])
        sequences.append(session["sequence"])
        if session["session_type"] == "strength":
            slot = session["prescription"].get("slot")
            if slot not in SLOTS:
                raise ValidationError(f"{field} has an invalid strength slot")
            if slot in slots[position]:
                raise ValidationError(f"{field} duplicates {position} {slot}")
            slots[position].add(slot)
            _validate_strength_loads(session, field)
    if sequences != sorted(sequences) or len(sequences) != len(set(sequences)):
        raise ValidationError("Release sessions must have unique ascending sequences")
    if dates != sorted(dates):
        raise ValidationError("Release sessions must have ascending dates")
    if any(value != SLOTS for value in slots.values()):
        raise ValidationError("Each released Cycle requires Push, Pull, and Legs")
    return release


def validate_release(
    release: Any, *, require_publishable: bool = True, previous_release: dict | None = None
) -> dict[str, Any]:
    release = _validate_structure(release, require_publishable=require_publishable)
    if (release["revision"] > 1) != (previous_release is not None):
        raise ValidationError("Revised release requires its exact previous revision")
    if previous_release is not None:
        check_previous(_validate_structure(previous_release, require_publishable=False), release)
    return release


def _previous(layout: WorkspaceLayout, release: dict) -> dict | None:
    if release["revision"] == 1:
        return None
    relative = release["basis"]["previous_release_path"]
    if Path(relative).is_absolute() or ".." in Path(relative).parts:
        raise ValidationError("previous_release_path must be workspace-relative")
    previous = load_json(_workspace_file(layout.root, relative, field="previous_release_path"))
    check_previous(_validate_structure(previous, require_publishable=False), release)
    return previous


def _publication_base(layout: WorkspaceLayout, previous: dict) -> dict:
    """Walk checked local edits back to the snapshot whose dates reached the apps."""
    while previous["status"] != "published" and previous["revision"] > 1:
        previous = _previous(layout, previous)
    return previous


def _read_release(
    workspace: str | Path | WorkspaceLayout | None,
    release_path: str | Path,
) -> tuple[WorkspaceLayout, dict[str, Any]]:
    layout = resolve_workspace(workspace)
    source = Path(release_path)
    if not source.is_absolute():
        source = layout.root / source
    source = source.expanduser().resolve()
    if not source.is_relative_to(layout.root.resolve()):
        raise ValidationError("Release path must stay inside the Fitness workspace")
    return layout, load_json(source)


def load_release(
    workspace: str | Path | WorkspaceLayout | None,
    release_path: str | Path,
) -> tuple[WorkspaceLayout, dict[str, Any]]:
    layout, release = _read_release(workspace, release_path)
    _validate_structure(release, require_publishable=True)
    _previous(layout, release)
    return layout, release


def project_release(
    release: dict[str, Any],
    *,
    layout: WorkspaceLayout,
    registry: dict[str, Any] | None = None,
) -> dict[str, Any]:
    _validate_structure(release, require_publishable=True)
    previous = _previous(layout, release)
    check_index(layout, release, previous)
    prior = previous_targets(layout, _publication_base(layout, previous), release) if previous else {}
    registry = registry or load_connector_registry(layout)
    capabilities = load_action_capabilities(layout)
    scheduled_sessions = [
        session
        for session in release["sessions"]
        if session["schedule"]["state"] == "scheduled"
    ]
    if not scheduled_sessions:
        raise WriteGateError("Release has no scheduled sessions left to publish")
    projected = [
        project_session(
            session,
            layout=layout,
            registry=registry,
            capabilities=capabilities,
            previous_event=prior.get(session["session_id"], {}).get("event"),
            preserve_details=prior.get(session["session_id"], {}).get("unchanged", False),
        )
        for session in scheduled_sessions
    ]
    database_scope = [item for batch in projected for item in batch["database_delete_scope"]]
    database_identity_map = [
        item for batch in projected for item in batch["database_identity_map"]
    ]
    calendar_scope = [item for batch in projected for item in batch["calendar_delete_scope"]]
    app_records = [item for batch in projected for item in batch["app_records"]]
    events = [item for batch in projected for item in batch["calendar_events"]]
    if len({(item["date"], item["title"]) for item in database_scope}) != len(database_scope):
        raise ValidationError("Release contains duplicate Xunji date/title identities")
    if len({(item["calendar"], item["date"], item["title"]) for item in calendar_scope}) != len(calendar_scope):
        raise ValidationError("Release contains duplicate Calendar identities")
    previous_rows, previous_events = [], []
    protected = {
        (s["schedule"]["scheduled_for"], s["prescription"].get("title") or s["session_id"])
        for s in release["sessions"]
        if s["schedule"]["state"] != "scheduled"
    }
    old_by_id = {s["session_id"]: s for s in previous["sessions"]} if previous else {}
    for session, batch in zip(scheduled_sessions, projected, strict=True):
        sid = session["session_id"]
        if sid not in prior:
            # A prior local draft is not proof of an app write. Include its old
            # identity in the collision check, without granting deletion rights.
            if sid in old_by_id:
                old = old_by_id[sid]
                identity = {
                    "date": old["schedule"]["scheduled_for"],
                    "title": old["prescription"].get("title") or sid,
                }
                if batch["app_records"] and identity not in database_scope:
                    database_scope.append(identity)
                event = {"calendar": batch["calendar_events"][0]["calendar"], **identity}
                if event not in calendar_scope:
                    calendar_scope.append(event)
            continue
        target = prior[sid]
        event = target["event"]
        previous_events.append(event)
        old_calendar = {k: event[k] for k in ("calendar", "date", "title")}
        if old_calendar not in calendar_scope:
            calendar_scope.append(old_calendar)
        if bool(batch["app_records"]) != (target["row"] is not None):
            raise WriteGateError(f"Reconcile changed Xunji coverage for {sid} before replacing")
        if target["row"] is not None:
            if "record_sha256" not in target["row"]:
                # Legacy 2.0 readbacks predate record digests. Only an unchanged
                # prescription can supply the expected old payload on a date move.
                # Never derive this fingerprint from the live (possibly edited) row.
                if not target["unchanged"]:
                    raise WriteGateError(f"Reconcile legacy Xunji content before changing {sid}")
                target["row"]["record_sha256"] = planned_record_digest(batch["app_records"][0])
            previous_rows.append(target["row"])
            old_db = {k: target["row"][k] for k in ("date", "title")}
            if old_db not in database_scope:
                database_scope.append(old_db)
    if any((i["date"], i["title"]) in protected for i in calendar_scope + database_scope):
        raise WriteGateError("Replacement scope collides with a protected session")
    if len({(e["calendar"], e["date"], e["title"]) for e in previous_events}) != len(previous_events):
        raise WriteGateError("Ambiguous previous Calendar identities")
    if len({r["id"] for r in previous_rows}) != len(previous_rows):
        raise WriteGateError("Multiple sessions claim the same previous Xunji row")
    dates = [event["date"] for event in calendar_scope]
    return {
        "connector_contract_version": "2.1" if previous else "2.0",
        "source": {
            "phase_id": release["phase_id"],
            "block_id": release["block_id"],
            "release_id": release["release_id"],
            "revision": release["revision"],
            "release_sha256": canonical_sha256(release),
            "session_ids": [item["session_id"] for item in release["sessions"]],
            "previous_receipt_sha256": {sid: item["receipt_sha256"] for sid, item in prior.items()},
            "previous_release_sha256": canonical_sha256(previous) if previous else None,
            "prescription_hashes": {s["session_id"]: s["prescription_sha256"] for s in scheduled_sessions},
            "projected_session_ids": [item["session_id"] for item in scheduled_sessions],
            "immutable_completed_session_ids": [
                item["session_id"]
                for item in release["sessions"]
                if item["schedule"]["state"] == "completed"
            ],
        },
        "replacement_window": {"start": min(dates), "end": max(dates)},
        "database_previous_rows": previous_rows,
        "calendar_previous_events": previous_events,
        "database_delete_scope": database_scope,
        "database_readback_scope": list(database_scope),
        "database_identity_map": database_identity_map,
        "app_records": app_records,
        "calendar_delete_scope": calendar_scope,
        "calendar_events": events,
    }


def project_release_path(
    workspace: str | Path | WorkspaceLayout | None,
    release_path: str | Path,
) -> tuple[WorkspaceLayout, dict[str, Any], dict[str, Any]]:
    layout, release = _read_release(workspace, release_path)
    return layout, release, project_release(release, layout=layout)


def project_calendar_repair_path(
    workspace: str | Path | WorkspaceLayout | None, release_path: str | Path
) -> tuple[WorkspaceLayout, dict, dict]:
    """Bind repair to the recorded publication without reopening it for publication."""
    layout = resolve_workspace(workspace)
    path = resolve_workspace_path(layout.root, str(release_path), field="release_path")
    if path.name == "confirmed.json":
        path = path.with_name("artifact.json")
        if not path.is_file():
            raise WriteGateError("Missing published artifact for the retained confirmation")
    _, release = _read_release(layout, path)
    _validate_structure(release, require_publishable=False)
    if release["status"] == "confirmed" and Path(release_path).name != "confirmed.json":
        # Compatibility for older, unrecorded releases. Never bypass recovery
        # when Bridge has already started writing this revision.
        for _, receipt in release_receipts(layout, release):
            if receipt.get("revision") == release["revision"] and (
                receipt.get("status") != "failed" or "database" in receipt
            ):
                raise WriteGateError("Reconcile this publication before Calendar repair")
        return layout, release, project_release(release, layout=layout)
    if (
        release["status"] != "published"
        or path.name != "artifact.json"
        or not path.is_relative_to((layout.root / "计划/blocks").resolve())
        or path.parent.name != f"r{release['revision']:02d}"
        or path.parent.parent.name != release["release_id"]
    ):
        raise WriteGateError("Expected the active published half-Block artifact")
    check_index(layout, release, None, staged=True)
    snapshot = path.with_name("confirmed.json")
    if not snapshot.is_file():
        raise WriteGateError("Missing original confirmed release")
    _, confirmed = _read_release(layout, snapshot)
    _validate_structure(confirmed, require_publishable=True)
    _previous(layout, confirmed)
    if any(confirmed[k] != release[k] for k in RELEASE_KEYS - {"sessions", "status"}) or len(
        confirmed["sessions"]
    ) != len(release["sessions"]):
        raise WriteGateError("Published and confirmed release identities disagree")
    digest = canonical_sha256(confirmed)
    targets = previous_targets(layout, release, release)
    events = []
    for old, session in zip(confirmed["sessions"], release["sessions"], strict=True):
        sid = session["session_id"]
        schedule = session["schedule"]
        before = old["schedule"]
        if schedule["state"] in TERMINAL_STATES:
            if old["session_id"] != sid or old["prescription_sha256"] != session["prescription_sha256"]:
                raise WriteGateError("Terminal session differs from its confirmed identity")
            continue
        if schedule["state"] != "published" or not schedule["history"]:
            raise WriteGateError(f"Unpublished session in Calendar repair: {sid}")
        target = targets[sid]
        evidence = {
            "kind": "half_block_published",
            "at": target["finished_at"],
            "evidence_ref": target["receipt_ref"],
        }
        if not target["finished_at"] or schedule["history"][-1] != evidence:
            raise WriteGateError(f"Missing publication evidence for {sid}")
        if before["state"] == "scheduled":
            if target["receipt_revision"] != release["revision"] or target["release_sha256"] != digest:
                raise WriteGateError("Calendar receipt does not bind the original confirmation")
            before = {
                **before, "state": "published", "revision": before["revision"] + 1,
                "history": [*before["history"], evidence],
            }
        if session != {**old, "schedule": before}:
            raise WriteGateError(f"Published session differs from its confirmation: {sid}")
        events.append(target["event"])
    if not events or len({(e["calendar"], e["date"], e["title"]) for e in events}) != len(events):
        raise WriteGateError("Calendar repair requires unique, nonterminal published events")
    dates = [e["date"] for e in events]
    return layout, release, {
        "source": {
            **{k: release[k] for k in ("phase_id", "block_id", "release_id", "revision")},
            "release_sha256": canonical_sha256(release),
            "confirmed_release_sha256": digest,
            "session_ids": [s["session_id"] for s in release["sessions"]],
            "projected_session_ids": list(targets),
            "previous_receipt_sha256": {sid: target["receipt_sha256"] for sid, target in targets.items()},
        },
        "replacement_window": {"start": min(dates), "end": max(dates)},
        "calendar_events": events,
        "calendar_delete_scope": [],
    }
