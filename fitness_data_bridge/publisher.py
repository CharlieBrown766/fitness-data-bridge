"""Dry-run and explicitly authorized Fitness session or half-Block publication."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sys
from typing import Any

from .backup import BackupManager, discover_xunji_database
from .calendar_eventkit import eventkit_plan, preflight_calendar
from .calendar_writer import dry_run_calendar, readback_calendar, write_calendar
from .errors import ValidationError, WriteGateError
from .io import atomic_write_json, canonical_sha256, load_json, sha256_file
from .layout import WorkspaceLayout, resolve_workspace, resolve_workspace_path
from .release_bridge import project_release_path
from .release_history import check_index, release_receipts, transaction_digest
from .session_bridge import load_next_session, project_session
from .sqlite_executor import SQLitePlanExecutor
from .synfit import launch_synfit, wait_for_sync


AUTHORIZATION_KEYS = {
    "authorization_schema_version",
    "operation",
    "session_id",
    "prescription_sha256",
    "scheduled_for",
    "confirmed",
    "one_time",
    "expires_at",
}
RELEASE_AUTHORIZATION_KEYS = {
    "authorization_schema_version",
    "operation",
    "phase_id",
    "block_id",
    "release_id",
    "revision",
    "release_sha256",
    "session_ids",
    "replacement_window",
    "confirmed",
    "one_time",
    "expires_at",
}


def _authorization(
    path: str | Path, *, session: dict[str, Any], layout: WorkspaceLayout
) -> tuple[dict[str, Any], str]:
    source = Path(path).expanduser().resolve()
    value = load_json(source)
    if not isinstance(value, dict) or set(value) != AUTHORIZATION_KEYS:
        raise WriteGateError("Authorization must use the exact connector schema")
    expected = {
        "authorization_schema_version": "1.0",
        "operation": "publish_next_session",
        "session_id": session["session_id"],
        "prescription_sha256": session["prescription_sha256"],
        "scheduled_for": session["schedule"]["scheduled_for"],
        "confirmed": True,
        "one_time": True,
    }
    for key, item in expected.items():
        if value.get(key) != item:
            raise WriteGateError(f"Authorization mismatch: {key}")
    try:
        expires = datetime.fromisoformat(str(value["expires_at"]))
    except ValueError as exc:
        raise ValidationError("Authorization expires_at must be ISO-8601") from exc
    if expires.tzinfo is None or expires <= datetime.now(timezone.utc).astimezone(expires.tzinfo):
        raise WriteGateError("Authorization has expired")
    digest = sha256_file(source)
    if layout.receipts_dir.exists():
        for receipt_path in layout.receipts_dir.glob("*.json"):
            try:
                receipt = load_json(receipt_path)
            except (OSError, ValueError):
                continue
            if isinstance(receipt, dict) and receipt.get("authorization_sha256") == digest:
                raise WriteGateError("Authorization was already consumed")
    return value, digest


def dry_run_next(
    workspace: str | Path | WorkspaceLayout | None = None,
    *,
    database: str | Path | None = None,
) -> dict[str, Any]:
    layout, session = load_next_session(workspace)
    projection = project_session(session, layout=layout)
    database_result: dict[str, Any]
    if projection["app_records"]:
        if database is None:
            database_result = {
                "status": "projection only",
                "reason": "No Xunji.db path was supplied; target Mac dry-run remains required",
            }
        else:
            database_result = SQLitePlanExecutor(Path(database).expanduser().resolve()).dry_run(projection)
    else:
        database_result = {"status": "not applicable", "insert_count": 0}
    return {
        "status": "dry-run passed"
        if database_result.get("status") != "dry-run blocked"
        else "dry-run blocked",
        "session_id": session["session_id"],
        "projection_sha256": canonical_sha256(projection),
        "projection": projection,
        "database": database_result,
        "calendar": dry_run_calendar(projection),
        "live_write_performed": False,
    }


def publish_next(
    workspace: str | Path | WorkspaceLayout | None,
    *,
    authorization_path: str | Path,
    database: str | Path | None = None,
    sync_timeout_seconds: int = 180,
) -> dict[str, Any]:
    if sys.platform != "darwin":
        raise WriteGateError("Live publication requires the target macOS device")
    layout, session = load_next_session(workspace)
    projection = project_session(session, layout=layout)
    _, authorization_sha256 = _authorization(
        authorization_path, session=session, layout=layout
    )
    database_path = (
        Path(database).expanduser().resolve() if database is not None else discover_xunji_database()
    )
    timestamp = datetime.now().astimezone().strftime("%Y%m%d_%H%M%S_%f")
    receipt_path = layout.receipts_dir / f"{timestamp}-{session['session_id']}.json"
    receipt: dict[str, Any] = {
        "connector_receipt_schema_version": "1.0",
        "status": "started",
        "session_id": session["session_id"],
        "prescription_sha256": session["prescription_sha256"],
        "projection_sha256": canonical_sha256(projection),
        "authorization_sha256": authorization_sha256,
        "database_identity_map": projection.get("database_identity_map", []),
        "started_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }
    atomic_write_json(receipt_path, receipt)
    backup: BackupManager | None = None
    operation_id: str | None = None
    database_changed = False
    try:
        if projection["app_records"]:
            executor = SQLitePlanExecutor(database_path)
            preview = executor.dry_run(projection)
            receipt["database_dry_run"] = preview
            if preview["status"] != "dry-run passed":
                raise WriteGateError("Xunji database dry-run is blocked")
            backup = BackupManager(layout)
            operation_id = backup.before(
                label=f"publish {session['session_id']}", source=database_path
            )
            if not backup.pending_before_matches_source(
                operation_id=operation_id, source=database_path
            ):
                raise WriteGateError("Backup-before no longer matches Xunji.db")
            receipt["database"] = executor.write(projection)
            database_changed = True
            launch_synfit()
            affected_ids = receipt["database"]["soft_deleted_ids"] + receipt["database"]["inserted_ids"]
            receipt["synfit"] = wait_for_sync(
                executor, affected_ids, timeout_seconds=sync_timeout_seconds
            )
            if receipt["synfit"]["pending_ids"]:
                raise WriteGateError("SynFit synchronization timed out")
            database_readback = executor.readback(projection)
            receipt["database_readback"] = database_readback
            if database_readback["status"] != "DB read back" or database_readback["active_not_sync"]:
                raise WriteGateError("Xunji database read-back failed after SynFit sync")
        receipt["calendar"] = write_calendar(projection)
        receipt["calendar_readback"] = readback_calendar(projection)
        if receipt["calendar_readback"]["status"] != "Calendar read back":
            raise WriteGateError("Apple Calendar read-back did not match")
        if backup is not None and operation_id is not None:
            receipt["backup_after"] = backup.after(
                operation_id=operation_id, source=database_path
            )
            receipt["backup_confirmed"] = backup.confirm(operation_id=operation_id)
        receipt["status"] = "succeeded"
        receipt["finished_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
        atomic_write_json(receipt_path, receipt)
        return receipt
    except Exception as exc:
        receipt["status"] = "partial" if database_changed else "failed"
        receipt["error"] = str(exc)
        if backup is not None and operation_id is not None:
            try:
                pending = backup.status().get("pending")
                if isinstance(pending, dict) and pending.get("stage") == "before" and database_changed:
                    receipt["backup_after"] = backup.after(
                        operation_id=operation_id, source=database_path
                    )
                receipt["backup_abandoned"] = backup.abandon(
                    operation_id=operation_id,
                    reason="connector publication failed; snapshots retained for recovery",
                )
            except Exception as backup_error:
                receipt["backup_error"] = str(backup_error)
        receipt["finished_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
        atomic_write_json(receipt_path, receipt)
        raise


def _release_authorization(
    path: str | Path,
    *,
    release: dict[str, Any],
    projection: dict[str, Any],
    layout: WorkspaceLayout,
    resume_digest: str | None = None,
) -> tuple[dict[str, Any], str]:
    source = Path(path).expanduser().resolve()
    raw = source.read_bytes()
    value = json.loads(raw.decode("utf-8-sig"))
    extended = release["revision"] > 1 or resume_digest is not None
    keys = RELEASE_AUTHORIZATION_KEYS.copy()
    expected = {
        "authorization_schema_version": "2.1" if extended else "2.0",
        "operation": "resume_half_block_release" if resume_digest else "publish_half_block_release",
        "phase_id": release["phase_id"],
        "block_id": release["block_id"],
        "release_id": release["release_id"],
        "revision": release["revision"],
        "release_sha256": projection["source"]["release_sha256"],
        "session_ids": projection["source"]["session_ids"],
        "replacement_window": projection["replacement_window"],
        "confirmed": True,
        "one_time": True,
    }
    if extended:
        keys.add("projection_sha256")
        expected["projection_sha256"] = canonical_sha256(projection)
    if resume_digest:
        keys.add("resume_receipt_sha256")
        expected["resume_receipt_sha256"] = resume_digest
    if not isinstance(value, dict) or set(value) != keys:
        raise WriteGateError("Release authorization must use the exact advertised schema")
    for key, item in expected.items():
        if type(value.get(key)) is not type(item) or value[key] != item:
            raise WriteGateError(f"Release authorization mismatch: {key}")
    try:
        expires = datetime.fromisoformat(str(value["expires_at"]))
    except ValueError as exc:
        raise ValidationError("Authorization expires_at must be ISO-8601") from exc
    if expires.tzinfo is None or expires <= datetime.now(timezone.utc):
        raise WriteGateError("Authorization has expired")
    digest = hashlib.sha256(raw).hexdigest()
    for _, receipt in release_receipts(layout, release):
        if receipt.get("authorization_sha256") == digest or receipt.get(
            "authorization_content_sha256"
        ) == canonical_sha256(value):
            raise WriteGateError("Authorization was already consumed")
    return value, digest


def _publication_state(layout, release, projection, resume_receipt):
    prior = None
    attempts = set()
    if resume_receipt is not None:
        path = (layout.root / resume_receipt).resolve()
        if path.parent != layout.receipts_dir.resolve() or path.suffix != ".json":
            raise WriteGateError("Recovery needs an original workspace Bridge receipt")
    for location, entry in release_receipts(layout, release):
        revision = entry.get("revision")
        if type(revision) is not int:
            raise WriteGateError("Malformed prior publication receipt")
        if revision > release["revision"] and entry.get("status") != "failed":
            raise WriteGateError("A newer publication already exists")
        if revision != release["revision"]:
            continue
        status = entry.get("status")
        if status == "succeeded":
            raise WriteGateError("Revision already published. Reconcile its existing receipt")
        if status == "failed" and "database" not in entry:
            continue
        if resume_receipt is None:
            raise WriteGateError("Incomplete publication exists. Inspect it before recovery")
        attempts.add(transaction_digest(entry))
        if location.resolve() == path:
            prior = entry
    if resume_receipt is not None:
        if (
            not prior
            or prior.get("status") not in {"started", "partial"}
            or prior.get("release_sha256") != projection["source"]["release_sha256"]
            or prior.get("projection_sha256") != canonical_sha256(projection)
            or prior.get("session_ids") != projection["source"]["session_ids"]
            or (
                projection["app_records"]
                and (
                    prior.get("database", {}).get("status") != "DB written"
                    or not prior["database"].get("inserted_ids")
                )
            )
            or prior.get("database_identity_map") != projection["database_identity_map"]
        ):
            raise WriteGateError("Recovery requires a matching receipt with committed database IDs")
        if len(attempts) > 1:
            raise WriteGateError("Resolve conflicting publication attempts before recovery")
    return prior


def _verified_database(executor, projection, write, timeout, *, receipt=None):
    for key in ("soft_deleted_ids", "inserted_ids"):
        if not isinstance(write.get(key), list) or any(type(i) is not int for i in write[key]):
            raise WriteGateError("Malformed publication record IDs")
    ids = write["soft_deleted_ids"] + write["inserted_ids"]
    if len(set(ids)) != len(ids) or len(write["inserted_ids"]) != len(projection["app_records"]):
        raise WriteGateError("Unexpected publication record IDs")
    if set(write["soft_deleted_ids"]) != {r["id"] for r in projection["database_previous_rows"]}:
        raise WriteGateError("Previous record IDs differ from the transaction")
    sync = wait_for_sync(executor, ids, timeout_seconds=timeout)
    if receipt is not None:
        receipt["synfit"] = sync
    if (
        sync.get("pending_ids") != []
        or sync.get("missing_ids", [])
        or sync.get("status") != "sync_type done"
    ):
        raise WriteGateError(f"SynFit has pending or missing IDs: {sync.get('pending_ids')}")
    if set(sync.get("deleted_ids", [])) != set(write["soft_deleted_ids"]):
        raise WriteGateError("SynFit deletion state differs from the scoped transaction")
    result = executor.readback(projection)
    if receipt is not None:
        receipt["database_readback"] = result
    if (
        result.get("status") != "DB read back"
        or result.get("active_not_sync") != 0
        or {r["id"] for r in result.get("rows", [])} != set(write["inserted_ids"])
    ):
        raise WriteGateError("Xunji database read-back failed after SynFit sync")
    return sync, result


def _calendar_recovery(projection):
    # A Calendar commit may have succeeded just before a readback or process failure.
    try:
        current = readback_calendar(projection)
    except WriteGateError:
        current = None
    if current and current.get("status") == "Calendar read back":
        return current
    preflight_calendar(projection)  # only the exact untouched prior state is replaceable
    return None


def dry_run_release(
    workspace: str | Path | WorkspaceLayout | None,
    *,
    release_path: str | Path,
    database: str | Path | None = None,
    resume_receipt: str | Path | None = None,
) -> dict[str, Any]:
    layout, release, projection = project_release_path(workspace, release_path)
    prior = _publication_state(layout, release, projection, resume_receipt)
    if prior and projection["app_records"]:
        BackupManager(layout).verify_recovery(prior.get("backup_operation_id"))
        if database is None:
            raise WriteGateError("Recovery preview requires the original database")
        executor = SQLitePlanExecutor(Path(database).expanduser().resolve())
        sync, result = _verified_database(executor, projection, prior["database"], 0)
        database_result = {"status": "verified prior write", "readback": result, "synfit": sync}
    elif projection["app_records"]:
        if database is None:
            database_result = {
                "status": "projection only",
                "reason": "No Xunji.db path was supplied; target Mac dry-run remains required",
            }
        else:
            database_result = SQLitePlanExecutor(Path(database).expanduser().resolve()).dry_run(projection)
    else:
        database_result = {"status": "not applicable", "insert_count": 0}
    return {
        "status": "dry-run passed" if database_result["status"] != "dry-run blocked" else "dry-run blocked",
        "release": {
            "phase_id": release["phase_id"],
            "block_id": release["block_id"],
            "release_id": release["release_id"],
            "revision": release["revision"],
            "session_count": len(release["sessions"]),
        },
        "authorization_schema_version": "2.1" if prior or release["revision"] > 1 else "2.0",
        "operation": "resume_half_block_release" if prior else "publish_half_block_release",
        "resume_receipt_sha256": canonical_sha256(prior) if prior else None,
        "projection_sha256": canonical_sha256(projection),
        "projection": projection,
        "database": database_result,
        "calendar": dry_run_calendar(projection),
        "live_write_performed": False,
    }


@contextmanager
def _publication_lock(layout: WorkspaceLayout):
    """Both plugins lock the same inode. The OS releases the lock on process exit."""
    lock = resolve_workspace_path(layout.root, "运行/.half-block.lock", field="half-Block lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    with lock.open("a+b") as handle:
        try:
            if os.name == "posix":
                import fcntl

                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            else:
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise WriteGateError("Another half-Block update is in progress") from exc
        yield


def publish_release(
    workspace: str | Path | WorkspaceLayout | None,
    *,
    release_path: str | Path,
    authorization_path: str | Path,
    database: str | Path | None = None,
    sync_timeout_seconds: int = 180,
    resume_receipt: str | Path | None = None,
) -> dict[str, Any]:
    if sys.platform != "darwin":
        raise WriteGateError("Live publication requires the target macOS device")
    layout = resolve_workspace(workspace)
    with _publication_lock(layout):
        _, release, projection = project_release_path(layout, release_path)
        check_index(layout, release, None, staged=True)
        prior = _publication_state(layout, release, projection, resume_receipt)
        digest = canonical_sha256(prior) if prior else None
        auth, auth_hash = _release_authorization(
            authorization_path,
            release=release,
            projection=projection,
            layout=layout,
            resume_digest=digest,
        )
        source = projection["source"]
        label = f"{release['release_id']}-r{release['revision']:02d}"
        timestamp = datetime.now().astimezone().strftime("%Y%m%d_%H%M%S_%f")
        receipt_path = layout.receipts_dir / f"{timestamp}-{label}.json"
        receipt = {
            **source,
            "status": "started",
            "connector_receipt_schema_version": auth["authorization_schema_version"],
            "projection_sha256": canonical_sha256(projection),
            "authorization_sha256": auth_hash,
            "authorization_content_sha256": canonical_sha256(auth),
            "database_identity_map": projection["database_identity_map"],
            "database_session_ids": [m["session_id"] for m in projection["database_identity_map"]],
            "calendar_targets": {
                sid: {k: event[k] for k in ("calendar", "start_time", "duration_minutes", "reminder_at")}
                for sid, event in zip(
                    source["projected_session_ids"], eventkit_plan(projection)["calendar_events"], strict=True
                )
            },
            "calendar_notes": {
                sid: event["notes"]
                for sid, event in zip(
                    source["projected_session_ids"], projection["calendar_events"], strict=True
                )
            },
            "started_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "receipt_path": receipt_path.relative_to(layout.root).as_posix(),
        }
        if prior:
            receipt["resume_receipt_sha256"] = digest
            if projection["app_records"]:
                receipt.update(
                    database=prior["database"], backup_operation_id=prior.get("backup_operation_id")
                )
        atomic_write_json(receipt_path, receipt)
        return _execute_publication(
            layout, projection, receipt_path, receipt, label, database, sync_timeout_seconds, prior
        )


def _execute_publication(layout, projection, receipt_path, receipt, label, database, timeout, prior):
    backup = None
    operation_id = None
    changed = bool(prior)
    confirmed_backup = None
    try:
        if not prior:
            receipt["calendar_preflight"] = preflight_calendar(projection)
        if projection["app_records"]:
            db_path = (
                Path(database).expanduser().resolve() if database is not None else discover_xunji_database()
            )
            executor = SQLitePlanExecutor(db_path)
            backup = BackupManager(layout)
            if prior:
                operation_id = prior.get("backup_operation_id")
                if not operation_id:
                    raise WriteGateError("No retained backup identity for recovery")
                verified = backup.verify_recovery(operation_id)
                if verified["stage"] == "confirmed":
                    confirmed_backup = verified
            else:
                preview = executor.dry_run(projection)
                receipt["database_dry_run"] = preview
                if preview["status"] != "dry-run passed":
                    raise WriteGateError("Xunji database dry-run is blocked")
                operation_id = backup.before(label=f"publish {label}", source=db_path)
                receipt["backup_operation_id"] = operation_id
                atomic_write_json(receipt_path, receipt)
                if not backup.pending_before_matches_source(operation_id=operation_id, source=db_path):
                    raise WriteGateError("Backup-before no longer matches Xunji.db")
                receipt["database"] = executor.write(projection)
                changed = True
                atomic_write_json(receipt_path, receipt)
                launch_synfit()
            _verified_database(executor, projection, receipt["database"], timeout, receipt=receipt)
            atomic_write_json(receipt_path, receipt)
        if confirmed_backup:
            # An interruption after backup confirmation can only finalize the receipt.
            # Never issue another Calendar commit for a previously verified batch.
            existing = readback_calendar(projection)
            if existing.get("status") != "Calendar read back":
                raise WriteGateError("Previously confirmed Calendar batch no longer matches")
        else:
            existing = _calendar_recovery(projection) if prior else None
        if existing is None:
            changed = True
            receipt["calendar"] = write_calendar(projection)
            receipt["calendar_readback"] = readback_calendar(projection)
        else:
            receipt["calendar"] = {"status": "Calendar already matched"}
            receipt["calendar_readback"] = existing
        if receipt["calendar_readback"]["status"] != "Calendar read back":
            raise WriteGateError("Apple Calendar read-back did not match")
        from .prompt_evidence import capture_prompts
        receipt["published_prompts"] = capture_prompts(receipt, projection["app_records"])
        if confirmed_backup:
            receipt["backup_confirmed"] = confirmed_backup
        elif backup is not None:
            pending = backup.require_pending(operation_id)
            receipt["backup_after"] = (
                pending
                if pending.get("stage") == "after"
                else backup.after(operation_id=operation_id, source=db_path)
            )
            receipt["backup_confirmed"] = backup.confirm(operation_id=operation_id)
        receipt["status"] = "succeeded"
        receipt["finished_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
        atomic_write_json(receipt_path, receipt)
        return receipt
    except Exception as exc:
        receipt["status"] = "partial" if changed else "failed"
        receipt["error"] = str(exc)
        if backup is not None and operation_id is not None and not prior:
            try:
                if changed:
                    # Retain the pending pair for a verified, Calendar-only continuation.
                    if backup.require_pending(operation_id).get("stage") == "before":
                        receipt["backup_after"] = backup.after(operation_id=operation_id, source=db_path)
                else:
                    receipt["backup_abandoned"] = backup.abandon(
                        operation_id=operation_id,
                        reason="publication stopped before Xunji commit",
                    )
            except Exception as backup_error:
                receipt["backup_error"] = str(backup_error)
        receipt["finished_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
        atomic_write_json(receipt_path, receipt)
        raise
