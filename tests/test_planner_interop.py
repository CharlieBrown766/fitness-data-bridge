"""Optional development-only interop. Point FITNESS_PLANNER_SOURCE to the Planner checkout."""

import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from fitness_data_bridge.io import atomic_write_json, load_json, sha256_file
from fitness_data_bridge.publisher import dry_run_release, publish_release
from test_data_bridge import WorkspaceFixture
from test_revision_publication import calendar_readback


@unittest.skipUnless(
    os.environ.get("FITNESS_PLANNER_SOURCE"), "set FITNESS_PLANNER_SOURCE to run both agents"
)
class PlannerInteropTests(unittest.TestCase):
    def test_two_revisions_and_calendar_only_recovery(self):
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

            def execute(sql):
                with closing(sqlite3.connect(database)) as db, db:
                    return db.execute(sql).fetchall()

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
                self.assertTrue(all(events[key(e)] == e for e in p["calendar_events"]))
                return calendar_readback(p)

            def publish(path, resume=None):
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
