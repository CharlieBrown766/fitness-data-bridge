"""Read-only feedback inventory, independent of statistics and settlement eligibility."""
from __future__ import annotations

from collections import Counter, defaultdict
from copy import deepcopy

from .feedback_source import action_notes
from .io import canonical_sha256
from .prompt_evidence import compare_action, unique_baselines
from .reconciliation import deleted, receipt_links


def feedback_id(surface, record_id, text, action_key=None, action_index=None):
    # Keep legacy correction references stable, even when new metadata is available.
    return canonical_sha256({"surface": surface, "record_id": record_id, "action_key": action_key,
                             "action_index": action_index, "text": text})


def record_links(sessions, records, receipts, confirmed=()):
    """Join by evidence, not display title, calendar time or a row's position in a batch."""
    links = receipt_links(receipts)
    ids = defaultdict(set)
    titles = defaultdict(set)
    known = {}
    for s in sessions:
        sid = s["session_id"]
        known[sid] = s
        titles[s["prescription"].get("title") or sid].add(sid)
        for rid in links.get(sid, ()):
            ids[rid].add(sid)
    for link in confirmed:
        if link["session_id"] in known and link.get("original_text") and len(link.get("source_sha256", "")) == 64:
            ids[str(link["record_id"])].add(link["session_id"])
    result = []
    for record in records:
        rid = str(record.get("id"))
        matches = set(ids.get(rid, ()))
        if record.get("id") not in ("", None):
            for sid, s in known.items():
                actual = (s.get("execution") or {}).get("actual") or {}
                if (isinstance(actual, dict) and str(actual.get("xunji_record_id")) == rid
                        and actual.get("source_content_sha256")
                        and actual["source_content_sha256"] == record.get("source_content_sha256")):
                    matches.add(sid)
        strong = bool(matches)
        if not matches:
            matches.update(titles.get(record.get("title"), ()))
        sid = next(iter(matches)) if len(matches) == 1 else None
        basis = ("ambiguous" if len(matches) > 1 else "verified" if strong else
                 "candidate" if sid else "unlinked")
        if sid:
            s = known[sid]
            actual = (s.get("execution") or {}).get("actual") or {}
            if (s["schedule"]["state"] in {"cancelled", "skipped"} or
                    isinstance(actual, dict) and actual.get("xunji_record_id") is not None and
                    str(actual["xunji_record_id"]) != rid):
                basis = "conflicting_state"
        result.append({"record_id": record.get("id"), "session_id": sid, "identity": basis,
                       "candidate_session_ids": sorted(matches)})
    return result


def inventory(records, links, baselines=(), *, source=None):
    """All surfaces, including deleted, incomplete, unmatched and changed-to-empty notes."""
    source = source or {}
    by_id = unique_baselines(baselines)
    by_session = unique_baselines(baselines, by="session_id")
    output = []
    counts = Counter()
    for r, link in zip(records, links, strict=True):
        state = ("deleted" if deleted(r) else "completed" if r.get("is_completed") else
                 "in_progress" if r.get("start") not in (0, "0", -1, "-1", None, "") else "unstarted")
        counts[state] += 1
        base = {**source, **link, "record_version": r.get("version"), "date": r.get("datestr"),
                "record_sha256": r.get("source_content_sha256"), "title": r.get("title"),
                "sync_type": r.get("sync_type"), "record_state": state}
        verified = link["identity"] == "verified"
        baseline = by_id.get(str(r.get("id"))) if verified else None
        if baseline and baseline["session_id"] != link["session_id"]:
            baseline = None
        if not baseline and link["identity"] == "candidate":
            baseline = by_session.get(link["session_id"])

        def add(surface, evidence, *, diff=None, key=None, label=None, index=None, occurrence=None):
            text = evidence["text"]
            if not text and not evidence.get("issues") and (diff or {}).get("change") != "cleared":
                return
            uid = feedback_id(surface, r.get("id"), text, key, index)
            item = {**base, "surface": surface, "feedback_id": uid, "action_index": index, "action_key": key,
                    "label": label, "occurrence": occurrence, "text": text, "raw": deepcopy(evidence.get("raw")),
                    "positions": evidence.get("positions", []), "issues": list(evidence.get("issues", [])),
                    "alternatives": evidence.get("alternatives", []), "text_sha256": canonical_sha256(text),
                    **(diff or {"change": "experience", "change_text": text, "fold": False})}
            item["requires_review"] = not item["fold"] and state != "deleted"
            output.append(item)

        note = r["note_evidence"]
        counts["experience_" + note["state"]] += 1
        add("experience_feedback", note)
        occurrence = Counter()
        for i, action in enumerate(r["actions"]):
            key = action.get("key")
            occurrence[key] += 1
            for variant in action_notes(r, action, i) or [{"text": "", "raw": None}]:
                diff = compare_action(r, i, variant, baseline, verified_identity=verified)
                add("action_feedback", variant, diff=diff, key=key, index=i, label=action.get("label"),
                    occurrence=occurrence[key])
        for note in r.get("unbound_notes", []):
            add("action_feedback", note, diff={"change": "unverified", "change_text": note["text"], "fold": False})
    return {"items": output, "coverage": {**counts, "pinned_action_notes": "not_covered",
            "completed_action_notes": action_note_counts(output),
            "needs_review": sum(i["requires_review"] for i in output),
            "unclassified": sum(bool(i["issues"]) for i in output),
            "changes": dict(Counter(i["change"] for i in output))}}


def action_note_counts(items):
    """Nonempty notes on completed records. Include unverified and candidate matches."""
    notes = [i for i in items if i["surface"] == "action_feedback" and i["record_state"] == "completed"
             and (i.get("raw") not in (None, "") or i.get("text"))]
    unchanged = sum(i["change"] == "unchanged" for i in notes)
    appended = sum(i["change"] == "appended" for i in notes)
    return {"nonempty": len(notes), "unchanged": unchanged, "appended": appended,
            "other": len(notes)-unchanged-appended, "candidate": sum(i["identity"] == "candidate" for i in notes),
            "folded": sum(i["fold"] for i in notes),
            "requires_review": sum(i["requires_review"] for i in notes)}
