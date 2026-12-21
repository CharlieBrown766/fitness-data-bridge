"""Optional development-only interop. Point FITNESS_PLANNER_SOURCE to the Planner checkout."""

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing, contextmanager, redirect_stdout
from copy import deepcopy
from datetime import date
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from fitness_data_bridge.calendar_repair import dry_run_calendar_repair, repair_calendar_events
from fitness_data_bridge.errors import ValidationError, WriteGateError
from fitness_data_bridge.io import atomic_write_json, load_json, sha256_file
from fitness_data_bridge.publisher import dry_run_release, publish_release
from test_data_bridge import WorkspaceFixture
from test_revision_publication import calendar_readback


@unittest.skipUnless(
    os.environ.get("FITNESS_PLANNER_SOURCE"), "set FITNESS_PLANNER_SOURCE to run both agents"
)
class PlannerInteropTests(unittest.TestCase):
    @contextmanager
    def workspace(self):
        planner = Path(os.environ["FITNESS_PLANNER_SOURCE"]).resolve()
        with patch.object(sys, "path", [str(planner), str(planner / "tests"), *sys.path]):
            from fitness_planner.errors import WriteGateError as PlannerGateError
            from fitness_planner.layout import WorkspaceLayout
            from fitness_planner.release_lifecycle import manage_release
            from test_release_revisions import (
                ACTION_CAPABILITIES,
                ACTION_REGISTRY,
                release,
            )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            WorkspaceFixture(root)
            registry = root / "用户/数据接入/connectors.json"
            config = load_json(registry)
            config["defaults"].update(
                start_time="19:00",
                reminder_times=["09:00", "17:00"],
                home_core={"start_time": "22:00", "reminder_times": ["21:00"]},
            )
            atomic_write_json(registry, config)
            layout = WorkspaceLayout(root)
            initial = release()
            path = "计划/blocks/test/releases/first_half/r01/artifact.json"
            atomic_write_json(root / path, initial)
            atomic_write_json(root / "状态/session-index-v5.json", initial["sessions"])
            caps = root / "用户/训练档案/动作能力.json"
            atomic_write_json(caps, ACTION_CAPABILITIES)
            atomic_write_json(
                root / "用户/训练档案/personal-data-v5.json",
                {
                    "action_capabilities": {
                        "path": caps.relative_to(root).as_posix(),
                        "sha256": sha256_file(caps),
                    }
                },
            )
            with layout.current_state.open("a", encoding="utf-8") as f:
                f.write(
                    f"current_phase_id: {initial['phase_id']}\ncurrent_block_id: {initial['block_id']}\n"
                    "current_phase_status: active\ncurrent_block_status: active\n"
                    "current_phase_path: plan/phase.json\ncurrent_block_path: plan/block.json\n"
                    "updated_at: '2026-09-01T10:00:00+08:00'\n"
                )
            layout.current_overview.write_text(
                "> Created time: 2026-09-01 12:00\n> Modified time: 2026-09-01 12:00\n\n"
                "# Fitness 总览\n\n## 当前安排\n\n待发布\n",
                encoding="utf-8",
            )
            database = root / "local.db"

            def execute(sql, args=()):
                with closing(sqlite3.connect(database)) as db, db:
                    return db.execute(sql, args).fetchall()

            execute(
                "create table localtrains (id integer primary key, openid text, datestr text,"
                "end integer,start integer,movement text,title text,templateid text,note text,"
                "watch integer,version integer,sync_type text,delflag integer)"
            )
            events = {}

            def key(e):
                return e["calendar"], e["date"], e["title"]

            def preflight(p):
                old = {key(e) for e in p["calendar_previous_events"]}
                self.assertEqual(old, {key(i) for i in p["calendar_delete_scope"] if key(i) in events})
                return {"status": "Calendar ready"}

            def write(p):
                preflight(p)
                for i in p["calendar_delete_scope"]:
                    events.pop(key(i), None)
                events.update({key(e): deepcopy(e) for e in p["calendar_events"]})
                return {"status": "Calendar written"}

            def read(p):
                if not all(events.get(key(e)) == e for e in p["calendar_events"]):
                    return {"status": "Calendar mismatch"}
                return calendar_readback(p)

            def publish(path, resume=None, *, record=True):
                preview = dry_run_release(root, release_path=path, database=database, resume_receipt=resume)
                self.assertEqual("dry-run passed", preview["status"])
                projection = preview["projection"]
                auth = {
                    k: projection["source"][k]
                    for k in (
                        "phase_id",
                        "block_id",
                        "release_id",
                        "revision",
                        "release_sha256",
                        "session_ids",
                    )
                }
                auth.update(
                    authorization_schema_version=preview["authorization_schema_version"],
                    operation=preview["operation"],
                    replacement_window=projection["replacement_window"],
                    confirmed=True,
                    one_time=True,
                    expires_at="2099-01-01T00:00:00+08:00",
                )
                if preview["authorization_schema_version"] == "2.1":
                    auth["projection_sha256"] = preview["projection_sha256"]
                if resume:
                    auth["resume_receipt_sha256"] = preview["resume_receipt_sha256"]
                authorization = root / "auth.json"
                atomic_write_json(authorization, auth)
                receipt = publish_release(
                    root,
                    release_path=path,
                    authorization_path=authorization,
                    database=database,
                    sync_timeout_seconds=0,
                    resume_receipt=resume,
                )
                if not record:
                    return receipt
                report = manage_release(layout, path, receipt_path=receipt["receipt_path"], apply=True)
                self.assertTrue(report["applied"])
                self.assertTrue(manage_release(layout, path)["overview_matches"])
                self.assertEqual(
                    load_json(root / path)["sessions"], load_json(root / "状态/session-index-v5.json")
                )
                return receipt

            def move(path, positions):
                dates = {initial["sessions"][i]["session_id"]: day for i, day in positions.items()}
                next_release = manage_release(
                    layout, path, dates=dates, reason="temporary change", apply=True
                )
                self.assertEqual(len(positions), len(next_release["changed_sessions"]))
                return next_release["release_path"]

            owners = dict(action_registry=ACTION_REGISTRY, action_capabilities=ACTION_CAPABILITIES)
            with (
                patch("fitness_planner.release_lifecycle.release_owners", return_value=owners),
                patch("fitness_data_bridge.publisher.sys.platform", "darwin"),
                patch(
                    "fitness_data_bridge.publisher.launch_synfit",
                    side_effect=lambda: execute("update localtrains set sync_type='done'"),
                ) as launch,
                patch("fitness_data_bridge.publisher.preflight_calendar", side_effect=preflight),
                patch("fitness_data_bridge.publisher.write_calendar", side_effect=write) as calendar,
                patch("fitness_data_bridge.publisher.readback_calendar", side_effect=read),
            ):
                self.root = root
                self.layout = layout
                self.initial = initial
                self.path = path
                self.events = events
                self.execute = execute
                self.publish = publish
                self.move = move
                self.launch = launch
                self.calendar = calendar
                self.manage = manage_release
                self.planner_gate = PlannerGateError
                yield

    def test_two_revisions_and_calendar_only_recovery(self):
        with self.workspace():
            root, initial, path = self.root, self.initial, self.path
            events, execute, publish, move = self.events, self.execute, self.publish, self.move
            launch, calendar, PlannerGateError = self.launch, self.calendar, self.planner_gate
            from fitness_data_bridge.layout import WorkspaceLayout as BridgeLayout
            from fitness_data_bridge.publisher import _publication_lock

            first = publish(path)
            with _publication_lock(BridgeLayout(root)):
                with self.assertRaisesRegex(PlannerGateError, "in progress"):
                    move(path, {7: "2026-09-09"})
            self.assertEqual(1, load_json(root / path)["revision"])
            self.assertEqual(10, len(events))
            self.assertEqual(8, len(first["database_identity_map"]))
            path = move(path, {7: "2026-09-09"})
            second = publish(path)
            self.assertEqual(1, len(second["projected_session_ids"]))
            path = move(path, {6: "2026-09-08"})
            third = publish(path)
            self.assertEqual(2, len(set(third["previous_receipt_sha256"].values())))
            self.assertEqual(10, len(events))
            self.assertEqual([(8,)], execute("select count(*) from localtrains where delflag=0"))
            self.assertEqual(3, launch.call_count)
            path = move(path, {9: "2026-09-11"})
            with patch(
                "fitness_data_bridge.publisher.readback_calendar",
                side_effect=RuntimeError("interrupted"),
            ):
                with self.assertRaisesRegex(RuntimeError, "interrupted"):
                    publish(path)
            (partial,) = (root / "运行/receipts/data-bridge").glob("*-r04.json")
            final = publish(path, partial)
            self.assertEqual("Calendar already matched", final["calendar"]["status"])
            self.assertEqual(3, launch.call_count)
            self.assertEqual(4, calendar.call_count)
            self.assertEqual(10, len(events))
            self.assertEqual(
                [s["prescription_sha256"] for s in initial["sessions"]],
                [s["prescription_sha256"] for s in load_json(root / path)["sessions"]],
            )

    def test_local_revisions_replace_only_last_published_identities(self):
        with self.workspace():
            first = self.publish(self.path)
            r2 = self.move(self.path, {7: "2026-09-09"})
            r3 = self.move(r2, {9: "2026-09-11"})
            r4 = self.move(r3, {9: "2026-09-12"})
            receipt = self.publish(r4)
            ids = first["session_ids"]
            self.assertEqual([ids[7], ids[9]], receipt["projected_session_ids"])
            self.assertEqual([ids[7]], receipt["database_session_ids"])
            self.assertEqual(1, len(receipt["database"]["soft_deleted_ids"]))
            self.assertEqual(10, len(self.events))
            self.assertEqual([(8,)], self.execute("select count(*) from localtrains where delflag=0"))
            alarms = {e["date"]: e["reminder_at"] for e in receipt["calendar_readback"]["events"]}
            self.assertEqual(["2026-09-09 21:00"], alarms["2026-09-09"])
            self.assertEqual(["2026-09-12 09:00", "2026-09-12 17:00"], alarms["2026-09-12"])
            self.assertEqual(2, self.launch.call_count)

    def test_preflight_failure_allows_another_move(self):
        with self.workspace():
            self.publish(self.path)
            r2 = self.move(self.path, {7: "2026-09-09"})
            with patch("fitness_data_bridge.publisher.preflight_calendar", side_effect=RuntimeError("offline")):
                with self.assertRaisesRegex(RuntimeError, "offline"):
                    self.publish(r2)
            r3 = self.move(r2, {9: "2026-09-11"})
            self.assertEqual("succeeded", self.publish(r3)["status"])
            self.assertEqual(2, self.launch.call_count)

    def test_interrupted_database_commit_keeps_revision_recoverable(self):
        with self.workspace():
            self.publish(self.path)
            r2 = self.move(self.path, {7: "2026-09-09"})
            with patch("fitness_data_bridge.publisher.write_calendar", side_effect=RuntimeError("offline")):
                with self.assertRaisesRegex(RuntimeError, "offline"):
                    self.publish(r2)
            (partial,) = (self.root / "运行/receipts/data-bridge").glob("*-r02.json")
            self.assertEqual("partial", load_json(partial)["status"])
            index = self.root / "状态/session-index-v5.json"
            before = index.read_bytes()
            with self.assertRaises(self.planner_gate):
                self.move(r2, {9: "2026-09-11"})
            self.assertEqual(before, index.read_bytes())
            self.assertFalse((self.root / r2.replace("r02", "r03")).exists())
            self.assertEqual("succeeded", self.publish(r2, partial)["status"])
            self.assertEqual(2, self.launch.call_count)
            self.assertEqual(2, self.calendar.call_count)
            self.assertEqual(10, len(self.events))
            self.publish(self.move(r2, {9: "2026-09-11"}))

    def test_successful_publication_requires_reconciliation_before_move(self):
        with self.workspace():
            receipt = self.publish(self.path, record=False)
            with self.assertRaises(self.planner_gate):
                self.move(self.path, {7: "2026-09-09"})
            self.manage(self.layout, self.path, receipt_path=receipt["receipt_path"], apply=True)
            self.publish(self.move(self.path, {7: "2026-09-09"}))

    def test_rebuilt_facts_review_uses_completed_execution_and_native_rpe(self):
        with self.workspace():
            from fitness_data_bridge.facts_refresh import WeekRange, query_week_records
            from fitness_data_bridge.facts_review import main
            from fitness_planner.prescription_evidence import review_evidence

            receipt = self.publish(self.path)
            row_id = receipt["database"]["inserted_ids"][0]
            movement = json.loads(self.execute("select movement from localtrains where id=?", (row_id,))[0][0])
            for item in movement:
                for row in item["sets"]:
                    row.update(done=True, rpe=8)
            self.execute(
                "update localtrains set start=1,end=2,movement=? where id=?", (json.dumps(movement), row_id)
            )
            span = WeekRange(date(2026, 8, 31), date(2026, 9, 6))
            records = query_week_records(self.root / "local.db", span)
            recorded = next(r for r in records if r["id"] == row_id)
            for item in recorded["actions"]:
                for row in item["sets"]:
                    del row["rpe"]  # Native source_actions retained the legacy measurement.
            atomic_write_json(self.root / "week.json", {
                "planning_eligible": True,
                "week": {"key": "2026-W36", "start": "2026-08-31", "end": "2026-09-06"},
                "records": records,
            })
            with self.layout.current_state.open("a", encoding="utf-8") as state:
                state.write("correction_events_path: ''\n")
            release = load_json(self.root / self.path)
            first = release["sessions"][0]
            first["schedule"]["state"] = "completed"
            first["execution"] = {
                "actual": {"xunji_record_id": row_id, "source_content_sha256": recorded["source_content_sha256"]},
                "completed_at": "2026-09-01T22:00:00+08:00", "evidence_refs": ["week.json"],
            }
            index = self.root / "状态/session-index-v5.json"
            atomic_write_json(index, release["sessions"])
            before = index.read_bytes()
            caps = load_json(self.root / "用户/训练档案/动作能力.json")
            for options in ([], ["--receipts", receipt["receipt_path"]]):
                argv = ["facts_review", "--workspace", str(self.root), "--facts", "week.json", *options]
                with patch.object(sys, "argv", argv), redirect_stdout(StringIO()) as output:
                    main()
                report = json.loads(output.getvalue())
                feedback = review_evidence(self.root, release, [], caps, [], report)["execution_feedback"]
                self.assertEqual(1, feedback["matched_sessions"])
                self.assertGreater(feedback["sessions"][0]["recorded_rpe_rows"], 0)
                self.assertEqual([], report["session_candidates"])
                edited = next(r for r in report["weeks"][0]["records"] if r["id"] == row_id)
                edited["actions"][0]["sets"][0]["rpe"] = 9
                feedback = review_evidence(self.root, release, [], caps, [], report)["execution_feedback"]
                self.assertEqual(0, feedback["matched_sessions"])
            self.assertEqual(before, index.read_bytes())

    def repair_authorization(self, preview):
        auth = {
            "authorization_schema_version": "1.1",
            "operation": "repair_release_calendar_event_details",
            **{k: preview["release"][k] for k in ("phase_id", "block_id", "release_id", "revision")},
            **{k: preview[k] for k in ("release_sha256", "session_ids", "replacement_window", "projection_sha256")},
            "confirmed": True, "one_time": True, "expires_at": "2099-01-01T00:00:00+08:00",
        }
        path = self.root / "repair.json"
        atomic_write_json(path, auth)
        return path

    def test_published_artifact_and_confirmed_copy_repair_only_existing_events(self):
        with self.workspace():
            self.publish(self.path)
            path = self.move(self.path, {7: "2026-09-09"})
            self.publish(path)
            confirmed = path.replace("artifact.json", "confirmed.json")
            for source in (path, confirmed):
                with self.assertRaises(WriteGateError):
                    dry_run_release(self.root, release_path=source)
            registry = self.root / "用户/数据接入/connectors.json"
            config = load_json(registry)
            config["defaults"]["home_core"]["start_time"] = "23:00"
            atomic_write_json(registry, config)
            before = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
            snapshots = []

            def read(projection):
                snapshots.append(deepcopy(projection))
                result = calendar_readback(projection)
                for e in result["events"]:
                    e["notes"] = " ".join(e["notes"].split())
                if update.call_count == 0:
                    result.update(status="Calendar mismatch")
                    result["events"][7].update(reminder_at=[], notes="missing")
                return result

            with (
                patch("fitness_data_bridge.calendar_repair.readback_calendar", side_effect=read),
                patch("fitness_data_bridge.calendar_repair.update_calendar_events",
                      return_value={"status": "Calendar notes and alarms updated"}) as update,
            ):
                preview = dry_run_calendar_repair(self.root, release_path=path)
                self.assertEqual(preview, dry_run_calendar_repair(self.root, release_path=confirmed))
                self.assertEqual("dry-run passed", preview["status"])
                self.assertEqual(10, preview["calendar"]["event_count"])
                self.assertEqual(["2026-09-09 21:00"], preview["calendar"]["changes"][7]["target_reminder_at"])
                self.assertEqual("22:00", snapshots[0]["calendar_events"][7]["start_time"])
                self.assertEqual([], snapshots[0]["calendar_delete_scope"])
                self.assertNotIn("app_records", snapshots[0])
                self.assertEqual(before, {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()})
                auth = self.repair_authorization(preview)
                result = repair_calendar_events(self.root, release_path=confirmed, authorization_path=auth)
                self.assertEqual("succeeded", result["status"])
                self.assertEqual("Calendar read back", result["calendar_readback"]["status"])
                with self.assertRaisesRegex(WriteGateError, "consumed"):
                    repair_calendar_events(self.root, release_path=path, authorization_path=auth)
                auth.write_text(json.dumps(load_json(auth), sort_keys=True), encoding="utf-8")
                with self.assertRaisesRegex(WriteGateError, "consumed"):
                    repair_calendar_events(self.root, release_path=confirmed, authorization_path=auth)
                update.assert_called_once_with(snapshots[0])
            self.assertEqual(2, self.launch.call_count)
            self.assertEqual(2, self.calendar.call_count)
            self.assertEqual(before, {p: p.read_bytes() for p in before})

    def test_repair_rejects_stale_artifacts_and_invalid_publication_evidence(self):
        with self.workspace(), patch("fitness_data_bridge.calendar_repair.readback_calendar") as read:
            first = self.publish(self.path)
            r2 = self.move(self.path, {7: "2026-09-09"})
            with self.assertRaises(WriteGateError):
                dry_run_calendar_repair(self.root, release_path=self.path)
            second = self.publish(r2)
            confirmed = self.root / r2.replace("artifact.json", "confirmed.json")
            for file, field, value in (
                (confirmed, "evidence_refs", ["other"]),
                (self.root / second["receipt_path"], "release_sha256", "a" * 64),
                (self.root / second["receipt_path"], "status", "partial"),
                (self.root / first["receipt_path"], "calendar_readback", {}),
            ):
                original = load_json(file)
                atomic_write_json(file, {**original, field: value})
                with self.subTest(field=field), self.assertRaises((WriteGateError, ValidationError)):
                    dry_run_calendar_repair(self.root, release_path=r2)
                atomic_write_json(file, original)
            read.assert_not_called()

    def test_repair_omits_terminal_sessions_and_rejects_duplicate_events(self):
        with self.workspace():
            release = self.initial
            terminal = release["sessions"][0]
            terminal["schedule"]["state"] = "completed"
            terminal["execution"] = {
                "actual": {}, "completed_at": "2026-09-01T22:00:00+08:00", "evidence_refs": ["week.json"],
            }
            atomic_write_json(self.root / self.path, release)
            atomic_write_json(self.root / "状态/session-index-v5.json", release["sessions"])
            self.publish(self.path)

            def duplicate(p):
                self.assertEqual(9, len(p["calendar_events"]))
                self.assertNotIn(terminal["session_id"], p["source"]["projected_session_ids"])
                actual = calendar_readback(p)
                actual["events"].append(actual["events"][0])
                return actual

            with patch("fitness_data_bridge.calendar_repair.readback_calendar", side_effect=duplicate):
                preview = dry_run_calendar_repair(self.root, release_path=self.path)
                self.assertEqual("dry-run blocked", preview["status"])
