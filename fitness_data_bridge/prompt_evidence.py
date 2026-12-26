"""Compare instance notes with the exact Xunji projection, never with current templates."""
from __future__ import annotations

from collections import Counter, defaultdict
from copy import deepcopy
from difflib import SequenceMatcher

from .io import canonical_sha256
from .reconciliation import deleted


def capture_prompts(receipt, app_records):
    """Workspace receipt attachment only. The app receives no internal markers."""
    from .sqlite_executor import planned_record_digest

    baselines = []
    for item in receipt.get("database_identity_map", []):
        def same(row):
            return (row.get("date"), row.get("title")) == (item.get("date"), item.get("title"))
        rows = [r for r in receipt.get("database_readback", {}).get("rows", []) if same(r) and not deleted(r)]
        records = [r for r in app_records if same(r)]
        if len(rows) != 1 or len(records) != 1 or rows[0].get("id") is None:
            continue
        record = records[0]
        digest = planned_record_digest(record)
        if digest != rows[0].get("record_sha256"):
            continue
        occurrence = Counter()
        prompts = []
        for index, movement in enumerate(record["movements"]):
            key = movement.get("key")
            occurrence[key] += 1
            text = movement.get("note") or ""
            prompts.append({"key": key, "index": index, "occurrence": occurrence[key],
                            "text": text, "sha256": canonical_sha256(text)})
        baselines.append({"session_id": item["session_id"], "record_id": rows[0]["id"],
                          "release_sha256": receipt.get("release_sha256"), "record_sha256": digest,
                          "record": deepcopy(record), "prompts": prompts})
    return baselines


def verified_prompts(receipt, releases=(), *, layout=None):
    """Verify a receipt attachment or replay an immutable release and verify full record bytes."""
    if receipt.get("status") != "succeeded" or not receipt.get("release_sha256"):
        return []
    direct = receipt.get("published_prompts")
    if direct is not None:
        if not isinstance(direct, list) or not all(isinstance(x, dict) and isinstance(x.get("record"), dict)
                                                   and isinstance(x["record"].get("movements"), list) for x in direct):
            return []
        verified = capture_prompts(receipt, [item["record"] for item in direct])
        return verified if verified == direct else []
    if layout is None:
        return []
    from .session_bridge import project_session

    for release in releases:
        if release.get("status") != "confirmed" or canonical_sha256(release) != receipt["release_sha256"]:
            continue
        wanted = {row["session_id"] for row in receipt.get("database_identity_map", [])}
        app_records = []
        for session in release["sessions"]:
            if session["session_id"] in wanted and session["schedule"]["state"] == "scheduled":
                app_records.extend(project_session(session, layout=layout)["app_records"])
        return capture_prompts(receipt, app_records)
    return []


def text_diff(before, after):
    def clean(s):
        return s.replace("\r\n", "\n").replace("\r", "\n").strip()
    a, b = clean(before), clean(after)
    if a == b:
        kind = "unchanged"
    elif not b:
        kind = "cleared"
    elif not a:
        kind = "added"
    elif b.startswith(a):
        kind = "appended"
    elif b.endswith(a):
        kind = "prepended"
    else:
        kind = "edited"
    spans = [{"operation": op, "before": [i, j], "after": [k, l], "removed": a[i:j], "added": b[k:l]}
             for op, i, j, k, l in SequenceMatcher(None, a, b, autojunk=False).get_opcodes() if op != "equal"]
    # Partial replacements need both contexts. Never turn a missing word into a new instruction.
    changed = {"unchanged": "", "appended": b[len(a):], "prepended": b[:len(b)-len(a)]}.get(kind, b)
    return {"change": kind, "baseline_text": before, "original_text": after, "change_text": changed.strip(),
            "spans": spans}


def compare_action(record, index, note, baseline, *, verified_identity):
    """An ambiguous comparison may be shown but never silently hidden."""
    action = record["actions"][index]
    key = action.get("key")
    unknown = {"change": "unverified", "original_text": note["text"], "change_text": note["text"],
               "fold": False, "comparison": "unavailable"}
    if not baseline or not key or note.get("issues"):
        return unknown
    candidates = [p for p in baseline["prompts"] if p["key"] == key]
    matches = [a for a in record["actions"] if a.get("key") == key]
    if len(candidates) != 1 or len(matches) != 1:
        return {**unknown, "comparison": "ambiguous" if candidates else "unmatched"}
    prompt = candidates[0]
    diff = text_diff(prompt["text"], note["text"])
    reliable = (verified_identity and not deleted(record)
                and str(record["id"]) == str(baseline["record_id"]))
    return {**diff, "comparison": "verified" if reliable else "candidate",
            "fold": reliable and diff["change"] == "unchanged",
            "baseline": {k: baseline[k] for k in ("record_id", "session_id", "release_sha256", "record_sha256")},
            "prompt_index": prompt["index"], "prompt_sha256": prompt["sha256"]}


def unique_baselines(baselines, *, by="record_id"):
    grouped = defaultdict(dict)
    for item in baselines:
        grouped[str(item[by])][canonical_sha256(item)] = item
    return {key: next(iter(group.values())) for key, group in grouped.items() if len(group) == 1}
