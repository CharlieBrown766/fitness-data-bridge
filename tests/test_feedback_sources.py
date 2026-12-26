"""Anonymous contract fixtures. No workspace, credentials or running app."""
from copy import deepcopy
import hashlib
import json
import unittest

from fitness_data_bridge.api_facts import normalize_api_week
from fitness_data_bridge.facts_review import review_payload
from fitness_data_bridge.feedback_source import decode_note, interval, restore_experience
from fitness_data_bridge.observations import inventory, record_links
from fitness_data_bridge.prompt_evidence import capture_prompts, text_diff, verified_prompts
from fitness_data_bridge.sqlite_executor import planned_record_digest


def sample(movements, *, note=None, end=1767603600, deleted=0):
    registry = json.dumps({"by_key": {"demo": "Demo", "other": "Other"}, "aliases": {},
                           "ambiguous_labels": {}}).encode()
    caps = json.dumps({"actions": [{"key": "demo", "label": "Demo",
                                    "write_semantics": {"exetype": "weight"}}]}).encode()
    train = {"localid": 10, "datestr": "2026-01-05", "start": 1767600000, "end": end, "title": "Test",
             "movements": movements, "note": note, "delflag": deleted}
    return normalize_api_week({"res": {"trains": [train]}}, week_start="2026-01-05",
        registry_data=registry, registry_sha256=hashlib.sha256(registry).hexdigest(),
        capabilities_data=caps, capabilities_sha256=hashlib.sha256(caps).hexdigest())


def baseline(text="Instruction"):
    key = {"date": "2026-01-05", "title": "Test"}
    app = {**key, "movements": [{"key": "demo", "note": text}]}
    receipt = {"status": "succeeded", "release_sha256": "a"*64,
               "database_identity_map": [{**key, "session_id": "s"}],
               "database_readback": {"rows": [{**key, "id": 10, "record_sha256": planned_record_digest(app)}]}}
    original = deepcopy(app)
    receipt["published_prompts"] = capture_prompts(receipt, [app])
    assert app == original
    return receipt


def inspect(payload, receipt, *, repeat=False):
    records = review_payload(payload, {})["records"]
    sessions = [{"prescription": {"title": "Test"}, "session_id": "s", "schedule": {"state": "published"}}]
    if repeat:
        sessions.append({**sessions[0], "session_id": "s2"})
    return inventory(records, record_links(sessions, records, [receipt]), verified_prompts(receipt))


class SourceNotes(unittest.TestCase):
    def test_only_explicit_later_decisions_supersede_same_binding(self):
        from fitness_data_bridge.facts_review import apply_feedback_dispositions
        first = {"effect": {"source_sha256": "s", "feedback_id": "f"}, "event_id": "old",
                 "status": "pending", "observed_at": "2026-01-01T00:00:00Z"}
        last = {"effect": {**first["effect"], "supersedes_event_ids": ["old"]}, "event_id": "new",
                "status": "applied", "observed_at": "2026-01-02T00:00:00Z"}
        for update, expected in ((last, "applied"), ({**last, "status": "pending"}, "conflicting_decisions_require_review"),
                                 ({**last, "observed_at": first["observed_at"]}, "conflicting_decisions_require_review")):
            note = {"feedback_id": "f"}
            week = {"source_sha256": "s", "summary": {"action_feedback": [note], "experience_feedback": []}}
            apply_feedback_dispositions([week], [update, first])
            self.assertEqual(expected, note["disposition"])

    def test_plain_text_and_wrappers(self):
        for raw, expected in (("test note", "test note"), ("123", "123"), ("false", "false"), ("0", "0"),
                              ({"text": "test"}, "test"), ('"plain"', "plain"), ('{"text":"a"}', "a"),
                              (None, ""), ("calorie:123 extra", "calorie:123 extra")):
            data = sample([], note=raw)
            self.assertEqual(expected, data["records"][0]["experience_text"])
            self.assertEqual(raw, data["records"][0]["source_note"])
            self.assertEqual(expected, review_payload(data, {})["records"][0]["experience_text"])

    def test_metadata_and_unknown(self):
        for value in ("calorie:", "calorie:230", "earphoneHealthWorkoutId:aa-aa calorie:42", {"calorie": 1}):
            self.assertEqual("metadata", decode_note(value, source="api")["state"])
        for value in ('{"text":', {"novel": 1}, [{"text": "test"}], {"text": ["x"]}):
            self.assertEqual("needs_review", decode_note(value)["state"])
            self.assertEqual(value, decode_note(value)["raw"])
        self.assertEqual("needs_review", decode_note("incomplete", truncated=True)["state"])
        self.assertEqual("absent", decode_note()["state"])
        self.assertEqual("empty", decode_note(None)["state"])

    def test_old_derived_empty_does_not_hide_source(self):
        data = sample([{"name": "Demo", "note": "本次", "sets": []}], note="个人感受")
        r = data["records"][0]
        r.update(experience_text="", note_text="")
        r["actions"][0]["note"] = ""
        self.assertEqual(["个人感受", "本次"], [i["text"] for i in inspect(data, baseline())["items"]])
        self.assertEqual("", r["experience_text"])
        self.assertEqual(["个人感受", "conflict"], restore_experience({**r, "note_text": "conflict"})
                         ["note_evidence"]["alternatives"])

    def test_superset_child_changes_and_wrapper(self):
        rows = [{"items": [{"name": "Demo", "note": text, "set": {"done": True}}]} for text in ("first", "second")]
        data = sample([{"sets": rows, "note": "wrapper"}])
        items = inspect(data, baseline())["items"]
        self.assertEqual(["first", "second", "wrapper"], [i["text"] for i in items])
        self.assertEqual([0, 1], [i["positions"][0]["round_index"] for i in items[:2]])
        self.assertTrue(all(i["requires_review"] for i in items))

    def test_unfinished_deleted_and_unmatched_survive(self):
        for end, flag, status in ((None, 0, "in_progress"), (1767603600, 1, "deleted")):
            data = sample([], note="today", end=end, deleted=flag)
            result = inspect(data, baseline())["items"][0]
            self.assertEqual(status, result["record_state"])
            self.assertEqual(flag == 0, result["requires_review"])
            self.assertFalse(review_payload(data, {})["summary"]["experience_feedback"])

    def test_prompt_integrity_and_copy(self):
        receipt = baseline()
        data = sample([{"name": "Demo", "sets": [], "note": "Instruction"}])
        self.assertTrue(inspect(data, receipt)["items"][0]["fold"])
        data["records"][0]["id"] = 11
        item = inspect(data, receipt)["items"][0]
        self.assertEqual(("candidate", False, "unchanged"), (item["comparison"], item["fold"], item["change"]))
        self.assertEqual("ambiguous", inspect(data, receipt, repeat=True)["items"][0]["identity"])
        receipt["published_prompts"][0]["prompts"][0]["text"] = "changed"
        self.assertEqual([], verified_prompts(receipt))
        receipt = baseline()
        receipt["database_readback"]["rows"][0]["record_sha256"] = "b"*64
        self.assertEqual([], verified_prompts(receipt))

    def test_reorder_and_repeat(self):
        a = {"name": "Demo", "sets": [], "note": "Instruction"}
        b = {"name": "Other", "sets": [], "note": "定滑轮"}
        result = inspect(sample([b, a]), baseline())["items"]
        self.assertEqual([False, True], [r["fold"] for r in result])
        result = inspect(sample([a, a]), baseline())["items"]
        self.assertEqual(["ambiguous", "ambiguous"], [r["comparison"] for r in result])
        self.assertEqual([1, 2], [r["occurrence"] for r in result])

    def test_differences_and_deletion(self):
        for text, kind in (("本次做", "unchanged"), ("本次做\n为什么？", "appended"), ("先看 本次做", "prepended"),
                           ("本次不做", "edited"), ("定滑轮", "edited"), ("", "cleared")):
            item = inspect(sample([{"name": "Demo", "sets": [], "note": text}]), baseline("本次做"))["items"][0]
            self.assertEqual((kind, text), (item["change"], item["text"]))
        self.assertEqual("不", text_diff("本次做", "本次不做")["spans"][0]["added"])

    def test_round_with_replaced_exercise_has_its_own_note(self):
        sets = [{"items": [{"name": name, "note": name, "set": {"done": True}}]}
                for name in ("Demo", "Other", "Demo")]
        result = inspect(sample([{"sets": sets}]), baseline())
        notes = result["items"]
        self.assertEqual([("demo", "Demo"), ("other", "Other")], [(i["action_key"], i["text"]) for i in notes])
        self.assertEqual([0, 2], [p["round_index"] for p in notes[0]["positions"]])
        self.assertEqual(2, result["coverage"]["completed_action_notes"]["nonempty"])

    def test_timing_units(self):
        self.assertEqual("mixed_timestamp_units", interval(1767600000, 1767600009000)["reason"])
        self.assertEqual(9000, interval(1767600000, 1767600009)["elapsed_ms"])
        self.assertEqual(9999, interval("1767600000000", 1767600009999)["elapsed_ms"])
        for start, end in ((0, 20), (-1, -1), (1767600000, 1767600000), (1767600000, None),
                           (1767600000, 1767700000), (True, 1234)):
            self.assertIn("reason", interval(start, end))
