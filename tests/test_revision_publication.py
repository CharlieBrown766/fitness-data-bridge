"""Release revision, synchronization and recovery tests on disposable SQLite files."""

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from fitness_data_bridge.calendar_eventkit import eventkit_plan
from fitness_data_bridge.calendar_reminders import reminder_at_values
from fitness_data_bridge.errors import ValidationError, WriteGateError
from fitness_data_bridge.io import canonical_sha256, load_json
from fitness_data_bridge.layout import WorkspaceLayout
from fitness_data_bridge.publisher import dry_run_release, publish_release
from fitness_data_bridge.release_bridge import project_release, validate_release
from fitness_data_bridge.sqlite_executor import SQLitePlanExecutor
from fitness_data_bridge.synfit import wait_for_sync
from test_data_bridge import WorkspaceFixture, dump, half_block_release


def calendar_readback(projection):
    events = [
        {k: e[k] for k in ("calendar", "title", "date", "start_time", "duration_minutes")}
        | {"reminder_at": reminder_at_values(e), "notes": e["notes"], "default_alarm_suppressed": True}
        for e in projection["calendar_events"]
    ]
    return {"status": "Calendar read back", "event_count": len(events), "events": events}


class PublicationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        WorkspaceFixture(self.root)
        self.layout = WorkspaceLayout(self.root)
        self.db = self.root / "test.db"
        self.execute(
            "create table localtrains (id integer primary key, openid text, datestr text, "
            "end integer, start integer, movement text, title text, templateid text, "
            "note text, watch integer, version integer, sync_type text, delflag integer)"
        )
        ids = iter(range(100, 1000, 100))
        self.executor = SQLitePlanExecutor(self.db, id_factory=lambda: next(ids))
        self.base = half_block_release()
        self.old = project_release(self.base, layout=self.layout)
        self.old["calendar_events"][-1].update(
            start_time="21:00", duration_minutes=45, reminder_times=["08:00", "18:30"], notes="custom"
        )
        self.first = self.executor.write(self.old)
        self.execute("update localtrains set sync_type='done'")
        self.receipt = {
            "connector_receipt_schema_version": "2.0",
            "status": "succeeded",
            **{
                k: self.old["source"][k]
                for k in ("phase_id", "block_id", "release_id", "revision", "session_ids", "release_sha256")
            },
            "projection_sha256": canonical_sha256(self.old),
            "database_identity_map": self.old["database_identity_map"],
            "database": self.first,
            "database_readback": self.executor.readback(self.old),
            "synfit": {"status": "sync_type done", "pending_ids": []},
            "calendar_readback": calendar_readback(self.old),
        }
        self.prior = self.layout.receipts_dir / "prior.json"
        dump(self.prior, self.receipt)
        self.base["status"] = "published"
        for s in self.base["sessions"]:
            s["schedule"]["state"] = "published"
        dump(self.root / "r1.json", self.base)
        self.r = deepcopy(self.base)
        self.r.update(revision=2, status="confirmed")
        self.r["basis"]["previous_release_path"] = "r1.json"
        for n, s in enumerate(self.r["sessions"]):
            d = s["schedule"]
            d.update(state="scheduled", revision=1)
            if n >= 4:
                target = f"2026-08-{21 + n:02d}"
                d["history"].append(
                    {
                        "kind": "date_moved",
                        "from": d["scheduled_for"],
                        "to": target,
                        "reason": "shift",
                        "changed_at": "2026-08-19T09:00:00+08:00",
                    }
                )
                d["scheduled_for"] = target
            else:
                d["history"].append({"kind": "release_reconfirmed"})
        dump(self.root / "r2.json", self.r)
        dump(self.root / "状态/session-index-v5.json", self.r["sessions"])

    def execute(self, command, args=()):
        with closing(sqlite3.connect(self.db)) as con, con:
            return con.execute(command, args).fetchall()

    def project(self):
        return project_release(self.r, layout=self.layout)

    def legacy_receipt(self):
        for batch in (self.receipt["database_readback"], self.receipt["database"]["readback"]):
            for row in batch["rows"]:
                row.pop("record_sha256")
        dump(self.prior, self.receipt)

    def test_legacy_content_is_checked_again_in_transaction(self):
        self.legacy_receipt()
        p = self.project()
        self.assertEqual("dry-run passed", self.executor.dry_run(p)["status"])
        original = self.execute("select movement from localtrains where id=106")[0][0]
        for change in ("note", "reps"):
            with self.subTest(change=change):
                movements = json.loads(original)
                if change == "note":
                    movements[0]["note"] = "local edit"
                else:
                    movements[0]["sets"][0]["reps"] = 123
                edited = json.dumps(movements, ensure_ascii=False, separators=(",", ":"))
                self.execute("update localtrains set movement=? where id=106", (edited,))
                with self.assertRaises(WriteGateError):
                    self.executor.write(p)
                preview = self.executor.dry_run(self.project())
                self.assertEqual(["record_edited"], [r["reason"] for r in preview["blocked_rows"]])
                self.assertEqual([(edited, 0)], self.execute("select movement,delflag from localtrains where id=106"))
                self.assertEqual([(6,)], self.execute("select count(*) from localtrains"))

    def test_legacy_unmodified_record_can_move_without_rewriting_receipt(self):
        self.legacy_receipt()
        original = self.prior.read_bytes()
        p = self.project()
        self.assertTrue(all(row.get("record_sha256") for row in p["database_previous_rows"]))
        self.assertEqual([101, 102, 103, 104, 105, 106], self.executor.write(p)["soft_deleted_ids"])
        self.assertEqual(original, self.prior.read_bytes())

    def test_missing_hash_is_never_an_executor_wildcard(self):
        p = self.project()
        del p["database_previous_rows"][-1]["record_sha256"]
        for artifact in (p, {k: v for k, v in p.items() if k != "database_previous_rows"}):
            self.assertEqual("dry-run blocked", self.executor.dry_run(artifact)["status"])
            with self.assertRaises(WriteGateError):
                self.executor.write(artifact)

    def test_changed_prescription_cannot_reconstruct_legacy_content(self):
        self.legacy_receipt()
        changed = self.r["sessions"][0]
        changed["prescription"]["movements"][0]["sets"][0]["reps"] = 17
        changed["prescription_sha256"] = canonical_sha256(changed["prescription"])
        dump(self.root / "状态/session-index-v5.json", self.r["sessions"])
        with self.assertRaisesRegex(WriteGateError, "legacy Xunji"):
            self.project()

    def test_move_with_both_scopes_and_receipt_times(self):
        p = self.project()
        self.assertEqual(8, len(p["database_delete_scope"]))
        self.assertEqual(p["database_delete_scope"], p["database_readback_scope"])
        self.assertEqual(8, len(eventkit_plan(p)["calendar_delete_scope"]))
        self.assertEqual(2, len(eventkit_plan(p)["calendar_absent_scope"]))
        event = p["calendar_events"][-1]
        self.assertEqual(
            ("21:00", 45, "custom"), (event["start_time"], event["duration_minutes"], event["notes"])
        )
        self.assertEqual(["2026-08-26 08:00", "2026-08-26 18:30"], reminder_at_values(event))
        self.execute(
            "insert into localtrains (id, datestr, title, delflag) values (2,'2026-08-25','Other',0)"
        )
        self.assertEqual("dry-run passed", self.executor.dry_run(p)["status"])
        result = self.executor.write(p)
        self.assertEqual([101, 102, 103, 104, 105, 106], result["soft_deleted_ids"])
        self.assertEqual([(7,)], self.execute("select count(*) from localtrains where delflag=0"))
        self.assertEqual("DB read back", self.executor.readback(p)["status"])
        self.execute("update localtrains set delflag=0 where id=105")
        self.assertEqual("DB readback mismatch", self.executor.readback(p)["status"])

    def test_nonexistent_id_must_not_report_synced(self):
        sync = wait_for_sync(self.executor, [101, 999], timeout_seconds=0)
        self.assertEqual([999], sync["pending_ids"])
        self.assertEqual([999], sync["missing_ids"])

    def test_in_progress_unknown_completed_and_partial_sets_block_under_lock(self):
        p = self.project()
        for start, end in [(1, -1), (-1, 9), (1, 2), (None, None), ("bad", 0), (0, 0)]:
            self.execute("update localtrains set start=?, end=? where id=105", (start, end))
            with self.subTest(start=start, end=end):
                self.assertEqual("dry-run blocked", self.executor.dry_run(p)["status"])
                with self.assertRaises(WriteGateError):
                    self.executor.write(p)
        row = json.loads(self.execute("select movement from localtrains where id=105")[0][0])
        row[0]["sets"][0]["done"] = True
        self.execute("update localtrains set start=-1, end=-1, movement=? where id=105", (json.dumps(row),))
        with self.assertRaises(WriteGateError):
            self.executor.write(p)
        self.assertEqual([(6,)], self.execute("select count(*) from localtrains where delflag=0"))

    def test_conflicting_destination_and_different_record_id_are_protected(self):
        p = self.project()
        self.execute(
            "insert into localtrains select 999,openid,'2026-08-26',end,start,movement,title,"
            "templateid,note,watch,version,sync_type,delflag from localtrains where id=106"
        )
        with self.assertRaises(WriteGateError):
            self.executor.write(p)
        self.execute("update localtrains set delflag=1 where id=999")
        self.execute("update localtrains set id=998 where id=106")
        with self.assertRaises(WriteGateError):
            self.executor.write(p)

    def test_missing_or_ambiguous_previous_receipt_blocks_published_replacement(self):
        dump(self.prior, dict(self.receipt, status="partial"))
        with self.assertRaises(WriteGateError):
            self.project()
        dump(self.prior, self.receipt)
        dump(self.layout.receipts_dir / "ambiguous.json", dict(self.receipt, projection_sha256="0" * 64))
        with self.assertRaises(WriteGateError):
            self.project()

    def test_partial_recovery_requires_the_same_release_and_projection(self):
        path = self.layout.receipts_dir / "partial.json"
        partial = dict(self.receipt, status="partial")
        dump(path, partial)
        self.project()
        for field, value in (("release_sha256", "0"*64), ("projection_sha256", "0"*64),
                             ("database", {**partial["database"], "inserted_ids": [999]}),
                             ("backup_operation_id", "another-operation")):
            dump(path, {**partial, field: value})
            with self.subTest(field=field), self.assertRaises(WriteGateError):
                self.project()

    def test_invalid_prior_digest_cannot_fall_back_to_legacy_reconstruction(self):
        for value in (None, "", "0" * 63, ["invalid"]):
            receipt = deepcopy(self.receipt)
            receipt["database_readback"]["rows"][0]["record_sha256"] = value
            dump(self.prior, receipt)
            with self.subTest(value=value), self.assertRaises(WriteGateError):
                self.project()

    def test_revision_receipt_needs_explicit_scope_and_sync_evidence(self):
        receipt = {
            **self.receipt,
            **self.old["source"],
            "connector_receipt_schema_version": "2.1",
            "database_session_ids": [m["session_id"] for m in self.old["database_identity_map"]],
            "synfit": self.executor.sync_status(self.first["inserted_ids"]),
        }
        dump(self.prior, receipt)
        self.project()
        for key in ("prescription_hashes", "projected_session_ids", "database_session_ids"):
            dump(self.prior, {k: v for k, v in receipt.items() if k != key})
            with self.subTest(missing=key), self.assertRaises(WriteGateError):
                self.project()
        for field in ("missing_ids", "deleted_ids"):
            dump(self.prior, dict(receipt, synfit={**receipt["synfit"], field: [105]}))
            with self.subTest(field=field), self.assertRaises(WriteGateError):
                self.project()

    def test_preview_can_use_parent_but_publication_needs_current_index_and_block(self):
        from fitness_data_bridge.release_history import check_index

        index = self.root / "状态/session-index-v5.json"
        dump(index, self.base["sessions"])
        preview = dry_run_release(self.root, release_path="r2.json", database=self.db)
        auth = self.authorization(preview)
        with (
            patch("fitness_data_bridge.publisher.sys.platform", "darwin"),
            patch("fitness_data_bridge.publisher.preflight_calendar") as calendar,
        ):
            with self.assertRaisesRegex(WriteGateError, "Reconcile"):
                self.publish(auth)
            calendar.assert_not_called()
        dump(index, [])
        with self.assertRaisesRegex(WriteGateError, "missing sessions"):
            check_index(self.layout, self.r, None, staged=True)
        dump(index, self.r["sessions"])
        state = self.layout.state_file
        state.write_text(state.read_text() + "current_block_path: plan/other.json\n")
        with self.assertRaisesRegex(WriteGateError, "active block"):
            self.project()

    def test_previous_and_index_terminal_protected(self):
        for source in (self.root / "r1.json", self.root / "状态/session-index-v5.json"):
            data = load_json(source)
            original = deepcopy(data)
            s = (data if isinstance(data, list) else data["sessions"])[0]
            s["schedule"]["state"] = "completed"
            s["execution"] = {
                "completed_at": "2026-08-20T20:00:00+08:00",
                "evidence_refs": ["test:done"],
                "actual": {},
            }
            dump(source, data)
            with self.subTest(source=source), self.assertRaises((ValidationError, WriteGateError)):
                self.project()
            dump(source, original)

    def test_bad_kg_duplicate_slot_and_unproven_completion(self):
        for val in ("bad", True, -1, float("inf"), float("nan")):
            r = half_block_release()
            s = r["sessions"][0]
            s["prescription"]["movements"][0]["sets"][0]["load"] = val
            s["prescription_sha256"] = canonical_sha256(s["prescription"])
            with self.subTest(val=val), self.assertRaises(ValidationError):
                validate_release(r)
        r = half_block_release()
        r["sessions"].append(dict(deepcopy(r["sessions"][-1]), session_id="extra", sequence=99))
        with self.assertRaises(ValidationError):
            validate_release(r)
        r = half_block_release()
        r["sessions"][0]["schedule"]["state"] = "completed"
        with self.assertRaises(ValidationError):
            validate_release(r)

    def authorization(self, preview, name="authorization.json"):
        p = preview["projection"]
        auth = {
            k: p["source"][k]
            for k in ("phase_id", "block_id", "release_id", "revision", "release_sha256", "session_ids")
        }
        auth.update(
            authorization_schema_version=preview["authorization_schema_version"],
            operation=preview["operation"],
            replacement_window=p["replacement_window"],
            projection_sha256=preview["projection_sha256"],
            confirmed=True,
            one_time=True,
            expires_at=(datetime.now(timezone.utc) + timedelta(minutes=30)).isoformat(),
        )
        if preview.get("resume_receipt_sha256"):
            auth["resume_receipt_sha256"] = preview["resume_receipt_sha256"]
        path = self.root / name
        dump(path, auth)
        return path

    def publish(self, auth, resume=None):
        return publish_release(
            self.root,
            release_path="r2.json",
            database=self.db,
            authorization_path=auth,
            resume_receipt=resume,
            sync_timeout_seconds=0,
        )

    def test_partial_then_calendar_only_resume_without_rewriting_database(self):
        preview = dry_run_release(self.root, release_path="r2.json", database=self.db)
        auth = self.authorization(preview)
        self.assertEqual("2.1", preview["authorization_schema_version"])
        # These are the only app boundaries. SQLite, backups, receipts and gates are real.
        with (
            patch("fitness_data_bridge.publisher.sys.platform", "darwin"),
            patch(
                "fitness_data_bridge.publisher.preflight_calendar",
                return_value={"status": "Calendar ready"},
            ),
            patch(
                "fitness_data_bridge.publisher.launch_synfit",
                side_effect=lambda: self.execute("update localtrains set sync_type='done'"),
            ) as launch,
            patch(
                "fitness_data_bridge.publisher.write_calendar",
                side_effect=WriteGateError("simulated failure"),
            ),
        ):
            with self.assertRaisesRegex(WriteGateError, "simulated failure"):
                self.publish(auth)
            launch.assert_called_once()
            with self.assertRaises(WriteGateError):
                self.publish(auth)
        (path,) = self.layout.receipts_dir.glob("*-r02.json")
        failed = load_json(path)
        self.assertEqual("partial", failed["status"])
        self.assertEqual("DB read back", failed["database_readback"]["status"])
        before = self.execute("select * from localtrains order by id")
        other = path.with_name("duplicate-attempt.json")
        dump(other, {**failed, "database": {**failed["database"], "inserted_ids": [999]}})
        with self.assertRaisesRegex(WriteGateError, "conflicting publication attempts"):
            dry_run_release(self.root, release_path="r2.json", database=self.db, resume_receipt=path)
        self.assertEqual(before, self.execute("select * from localtrains order by id"))
        other.unlink()
        resume = dry_run_release(self.root, release_path="r2.json", database=self.db, resume_receipt=path)
        retry_auth = self.authorization(resume, "resume.json")
        with (
            patch("fitness_data_bridge.publisher.sys.platform", "darwin"),
            patch(
                "fitness_data_bridge.publisher.preflight_calendar",
                return_value={"status": "Calendar ready"},
            ),
            patch("fitness_data_bridge.publisher.launch_synfit") as launch,
            patch(
                "fitness_data_bridge.publisher.write_calendar", return_value={"status": "Calendar written"}
            ) as write,
            patch(
                "fitness_data_bridge.publisher.readback_calendar",
                side_effect=[WriteGateError("not written"), calendar_readback(preview["projection"])],
            ),
        ):
            with self.assertRaises(WriteGateError):
                self.publish(auth, path)
            success = self.publish(retry_auth, path)
            self.assertEqual("succeeded", success["status"])
            self.assertEqual("confirmed", success["backup_confirmed"]["stage"])
            self.assertEqual(failed["backup_operation_id"], success["backup_operation_id"])
            self.assertEqual(before, self.execute("select * from localtrains order by id"))
            self.assertEqual(failed, load_json(path))
            write.assert_called_once()
            launch.assert_not_called()
            with self.assertRaises(WriteGateError):
                self.publish(retry_auth, path)

    def test_ambiguous_calendar_failure_rechecks_without_second_commit(self):
        preview = dry_run_release(self.root, release_path="r2.json", database=self.db)
        auth = self.authorization(preview)
        existing = calendar_readback(preview["projection"])
        with (
            patch("fitness_data_bridge.publisher.sys.platform", "darwin"),
            patch(
                "fitness_data_bridge.publisher.preflight_calendar",
                return_value={"status": "Calendar ready"},
            ),
            patch(
                "fitness_data_bridge.publisher.launch_synfit",
                side_effect=lambda: self.execute("update localtrains set sync_type='done'"),
            ) as launch,
            patch(
                "fitness_data_bridge.publisher.write_calendar", return_value={"status": "Calendar written"}
            ) as write,
            patch(
                "fitness_data_bridge.publisher.readback_calendar",
                side_effect=[WriteGateError("uncertain"), existing],
            ),
        ):
            with self.assertRaisesRegex(WriteGateError, "uncertain"):
                self.publish(auth)
            (path,) = self.layout.receipts_dir.glob("*-r02.json")
            resume = dry_run_release(
                self.root, release_path="r2.json", database=self.db, resume_receipt=path
            )
            retry_auth = self.authorization(resume, "recheck.json")
            result = self.publish(retry_auth, path)
            self.assertEqual("Calendar already matched", result["calendar"]["status"])
            self.assertEqual("succeeded", result["status"])
            launch.assert_called_once()
            write.assert_called_once()

    def test_recover_final_receipt_failure_after_backup_confirmation(self):
        from fitness_data_bridge.io import atomic_write_json

        preview = dry_run_release(self.root, release_path="r2.json", database=self.db)
        auth = self.authorization(preview)
        existing = calendar_readback(preview["projection"])

        def fail_success_receipt(path, data):
            if data["status"] == "succeeded":
                raise OSError("receipt disk error")
            atomic_write_json(path, data)

        with (
            patch("fitness_data_bridge.publisher.sys.platform", "darwin"),
            patch(
                "fitness_data_bridge.publisher.preflight_calendar",
                return_value={"status": "Calendar ready"},
            ),
            patch(
                "fitness_data_bridge.publisher.launch_synfit",
                side_effect=lambda: self.execute("update localtrains set sync_type='done'"),
            ) as launch,
            patch(
                "fitness_data_bridge.publisher.write_calendar", return_value={"status": "Calendar written"}
            ) as write,
            patch("fitness_data_bridge.publisher.readback_calendar", return_value=existing),
        ):
            with patch("fitness_data_bridge.publisher.atomic_write_json", side_effect=fail_success_receipt):
                with self.assertRaisesRegex(OSError, "receipt disk error"):
                    self.publish(auth)
            (path,) = self.layout.receipts_dir.glob("*-r02.json")
            failed = load_json(path)
            self.assertEqual("partial", failed["status"])
            self.assertEqual("confirmed", failed["backup_confirmed"]["stage"])
            resume = dry_run_release(
                self.root, release_path="r2.json", database=self.db, resume_receipt=path
            )
            retry = self.authorization(resume, "resume.json")
            with patch.object(SQLitePlanExecutor, "write") as dbwrite:
                result = self.publish(retry, path)
                dbwrite.assert_not_called()
            self.assertEqual("succeeded", result["status"])
            self.assertEqual(failed["backup_confirmed"], result["backup_confirmed"])
            launch.assert_called_once()
            write.assert_called_once()

    def test_invalid_preview_authorization_and_calendar_conflict_precede_db_changes(self):
        preview = dry_run_release(self.root, release_path="r2.json", database=self.db)
        auth = self.authorization(preview)
        good = load_json(auth)
        with (
            patch("fitness_data_bridge.publisher.sys.platform", "darwin"),
            patch(
                "fitness_data_bridge.publisher.preflight_calendar", side_effect=WriteGateError("collision")
            ) as check,
            patch.object(SQLitePlanExecutor, "write") as write,
            patch("fitness_data_bridge.publisher.launch_synfit") as launch,
        ):
            for key, value in (
                ("confirmed", 1),
                ("one_time", 0),
                ("projection_sha256", "wrong"),
                ("expires_at", "2000-01-01T00:00:00+08:00"),
            ):
                dump(auth, {**good, key: value})
                with self.assertRaises(WriteGateError):
                    self.publish(auth)
            check.assert_not_called()
            dump(auth, good)
            with self.assertRaisesRegex(WriteGateError, "collision"):
                self.publish(auth)
            check.assert_called_once()
            with self.assertRaisesRegex(WriteGateError, "already consumed"):
                self.publish(auth)
            write.assert_not_called()
            launch.assert_not_called()

    def test_published_siblings_remain_untouched_and_window_includes_old_dates(self):
        self.r["sessions"][:4] = deepcopy(self.base["sessions"][:4])
        dump(self.root / "状态/session-index-v5.json", self.r["sessions"])
        p = self.project()
        self.assertEqual(6, len(p["source"]["session_ids"]))
        self.assertEqual(2, len(p["source"]["projected_session_ids"]))
        self.assertEqual(4, len(p["database_delete_scope"]))
        self.assertEqual({"start": "2026-08-24", "end": "2026-08-26"}, p["replacement_window"])
        result = self.executor.write(p)
        self.assertEqual([105, 106], result["soft_deleted_ids"])
        self.assertEqual(
            [(4,)], self.execute("select count(*) from localtrains where id<=104 and delflag=0")
        )

    def test_preflight_is_rechecked_under_lock_and_user_edits_block_replacement(self):
        p = self.project()
        self.assertEqual("dry-run passed", self.executor.dry_run(p)["status"])
        note = json.dumps({"text": "training feedback", "calorie": 0})
        self.execute("update localtrains set note=? where id=106", (note,))
        with self.assertRaises(WriteGateError):
            self.executor.write(p)
        self.execute("update localtrains set note=(select note from localtrains where id=101) where id=106")
        changes = json.loads(self.execute("select movement from localtrains where id=105")[0][0])
        changes[0]["sets"][0]["weight"] = "60"
        self.execute("update localtrains set movement=? where id=105", (json.dumps(changes),))
        self.assertEqual("record_edited", self.executor.dry_run(p)["blocked_rows"][0]["reason"])
        with self.assertRaises(WriteGateError):
            self.executor.write(p)
        self.assertEqual([(6,)], self.execute("select count(*) from localtrains where delflag=0"))

    def test_changed_load_cannot_hide_inside_date_shift(self):
        s = self.r["sessions"][-1]
        s["prescription"]["movements"][0]["sets"][0]["load"] = 45
        s["prescription_sha256"] = canonical_sha256(s["prescription"])
        dump(self.root / "状态/session-index-v5.json", self.r["sessions"])
        with self.assertRaisesRegex(WriteGateError, "prescription"):
            self.project()

    def test_missing_sync_id_keeps_partial_evidence_and_recovery_checks_snapshots(self):
        preview = dry_run_release(self.root, release_path="r2.json", database=self.db)
        auth = self.authorization(preview)

        def sync_with_missing_row():
            self.execute("update localtrains set sync_type='done'")
            self.execute("update localtrains set id=3000 where id=105")

        with (
            patch("fitness_data_bridge.publisher.sys.platform", "darwin"),
            patch(
                "fitness_data_bridge.publisher.preflight_calendar",
                return_value={"status": "Calendar ready"},
            ),
            patch("fitness_data_bridge.publisher.launch_synfit", side_effect=sync_with_missing_row),
            patch("fitness_data_bridge.publisher.write_calendar") as write,
        ):
            with self.assertRaisesRegex(WriteGateError, "missing IDs"):
                self.publish(auth)
            write.assert_not_called()
        (path,) = self.layout.receipts_dir.glob("*-r02.json")
        failed = load_json(path)
        self.assertEqual("partial", failed["status"])
        self.assertEqual([105], failed["synfit"]["missing_ids"])
        with self.assertRaisesRegex(WriteGateError, "missing IDs"):
            dry_run_release(self.root, release_path="r2.json", database=self.db, resume_receipt=path)
        self.execute("update localtrains set id=105 where id=3000")
        self.execute("update localtrains set delflag=0 where id=105")
        with self.assertRaisesRegex(WriteGateError, "deletion state"):
            dry_run_release(self.root, release_path="r2.json", database=self.db, resume_receipt=path)
        self.execute("update localtrains set delflag=1 where id=105")
        (self.root / failed["backup_after"]["before_path"]).write_bytes(b"damaged test fixture")
        with self.assertRaisesRegex(WriteGateError, "before backup"):
            dry_run_release(self.root, release_path="r2.json", database=self.db, resume_receipt=path)

    def test_unpublished_prior_cannot_be_used_as_deletion_permission(self):
        self.base["status"] = "confirmed"
        for session in self.base["sessions"]:
            session["schedule"]["state"] = "scheduled"
        dump(self.root / "r1.json", self.base)
        dump(self.prior, {"status": "not a publication"})
        p = self.project()
        self.assertEqual([], p["database_previous_rows"])
        self.assertEqual(8, len(p["database_readback_scope"]))
        self.assertEqual("dry-run blocked", self.executor.dry_run(p)["status"])
        with self.assertRaises(WriteGateError):
            self.executor.write(p)

    def test_moving_earlier_preserves_relative_alarm_across_midnight(self):
        self.r["sessions"] = deepcopy(self.base["sessions"])
        s = self.r["sessions"][0]
        s["schedule"].update(
            state="scheduled",
            revision=1,
            scheduled_for="2026-08-18",
            history=[{"kind": "date_moved", "from": "2026-08-20", "to": "2026-08-18"}],
        )
        dump(self.root / "状态/session-index-v5.json", self.r["sessions"])
        event = self.receipt["calendar_readback"]["events"][0]
        event.update(start_time="00:15", reminder_at=["2026-08-19 23:45"])
        dump(self.prior, self.receipt)
        p = self.project()
        self.assertEqual({"start": "2026-08-18", "end": "2026-08-20"}, p["replacement_window"])
        self.assertEqual(["2026-08-17 23:45"], reminder_at_values(p["calendar_events"][0]))
        self.assertEqual([101], self.executor.write(p)["soft_deleted_ids"])

    def test_all_terminal_states_are_protected_in_both_revisions(self):
        for state in ("completed", "cancelled", "skipped"):
            before = deepcopy(self.base)
            s = before["sessions"][0]
            s["schedule"]["state"] = state
            s["execution"] = (
                {"completed_at": "2026-08-20T20:00:00+08:00", "actual": {}, "evidence_refs": ["test:done"]}
                if state == "completed"
                else {
                    "decided_at": "2026-08-20T20:00:00+08:00",
                    "reason": "test",
                    "evidence_refs": ["test:choice"],
                }
            )
            dump(self.root / "r1.json", before)
            self.r["sessions"][0] = deepcopy(s)
            dump(self.root / "状态/session-index-v5.json", self.r["sessions"])
            with self.subTest(state=state):
                projection = self.project()
                self.assertNotIn(s["session_id"], projection["source"]["projected_session_ids"])
                self.assertNotIn(101, [row["id"] for row in projection["database_previous_rows"]])
                self.r["sessions"][0]["execution"]["evidence_refs"] = ["test:changed"]
                with self.assertRaises(WriteGateError):
                    self.project()

    def test_pending_backup_cannot_be_removed_through_cleanup_scope(self):
        from fitness_data_bridge.backup import BackupManager

        manager = BackupManager(self.layout)
        operation = manager.before(label="retention test", source=self.db)
        snapshot = manager.root / "snapshots" / operation / "before-Xunji.db"
        for path in [snapshot, snapshot.parent, snapshot.parent.parent, manager.root]:
            with self.subTest(path=path), self.assertRaises(WriteGateError):
                manager.cleanup(targets=[path], confirmation="DELETE-LISTED-BACKUP-TARGETS")
            self.assertTrue(snapshot.exists())

    def test_missing_file_and_cross_workspace_previous_rejected(self):
        for path in ("gone.json", "../outside.json", str(self.root / "r1.json")):
            self.r["basis"]["previous_release_path"] = path
            with self.subTest(path=path), self.assertRaises(ValidationError):
                self.project()
