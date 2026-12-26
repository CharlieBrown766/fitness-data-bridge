"""Loss-aware reading of Xunji fields. No matching, coaching or write authority."""
from __future__ import annotations

import json
import re
from copy import deepcopy
from datetime import datetime, timezone

_MISSING = object()
_SYSTEM = re.compile(r"(?:(?:earphoneHealthWorkoutId:[0-9a-fA-F-]+|calorie:(?:\d+(?:\.\d+)?)?)(?:\s+|$))+")
_METADATA = {"calorie", "heartRate", "earphoneHealthWorkoutId"}


def decode_note(value=_MISSING, *, source="native", truncated=False):
    """Retain raw evidence. Decode only known wrappers, never coerce scalar text."""
    result = {"source": source, "text": "", "state": "absent", "issues": []}
    if value is _MISSING:
        return result
    result["raw"] = deepcopy(value)
    result["state"] = "empty"
    if truncated:
        result["issues"].append("truncated")
    if isinstance(value, str):
        value = value.strip()
        if value.startswith(("{", "[", '"')):
            try:
                value = json.loads(value)
                result["encoding"] = "json"
            except (ValueError, RecursionError):
                result["issues"].append("malformed_or_literal")
                # Plain punctuation can itself be the user's note.
                result["text"] = value
    if isinstance(value, dict):
        if value.keys() - _METADATA - {"text"}:
            result["issues"].append("unknown_note_fields")
        if "text" not in value and not value:
            result["issues"].append("unknown_empty_object")
        if value.keys() & _METADATA:
            result["state"] = "metadata"
        value = value.get("text")
    if isinstance(value, str) and value.strip():
        if _SYSTEM.fullmatch(value.strip()) and source == "api" and not result.get("encoding"):
            result["state"] = "metadata"
        else:
            result.update(state="text", text=value.strip())
    elif value is not None and not isinstance(value, str):
        result["issues"].append("unknown_note_shape")
    if result["issues"]:
        result["state"] = "needs_review"
    return result


def experience_fields(raw, *, source, present=True, truncated=False):
    read = decode_note(raw if present else _MISSING, source=source, truncated=truncated)
    return {"experience_text": read["text"], "note_text": read["text"], "note_evidence": read}


def restore_experience(original):
    source = "api" if original.get("sync_type") == "api_read" else "native"
    raw = original.get("source_note", _MISSING)
    prior = original.get("note_evidence") or {}
    if raw is None and prior.get("state") == "absent":
        raw = _MISSING
    read = decode_note(raw, source=source, truncated="truncated" in prior.get("issues", []))
    seen = [read["text"], original.get("experience_text"), original.get("note_text")]
    alternatives = list(dict.fromkeys(t.strip() for t in seen if isinstance(t, str) and t.strip()))
    if len(alternatives) > 1 or (alternatives and raw is not _MISSING and not read["text"]):
        read.update(state="needs_review", alternatives=alternatives)
        read["issues"].append("conflicting_note_views")
    elif alternatives and raw is _MISSING:
        read.update(state="derived_only", text=alternatives[0])
    return {"experience_text": read["text"], "note_text": read["text"], "note_evidence": read}


def action_sources(record, action, index):
    """Yield precise source positions, including child notes changed between rounds."""
    movements = record.get("source_actions")
    pos = action.get("source_position") or {}
    i = pos.get("movement_index", index)
    if not isinstance(movements, list) or type(i) is not int or not 0 <= i < len(movements):
        return
    raw = movements[i]
    if not isinstance(raw, dict):
        return
    child = pos.get("child_index")
    if child is None:
        if raw.get("key") and raw.get("key") != action.get("key"):
            return
        if not pos and raw.get("label") and raw.get("label") != action.get("label"):
            return
        yield {"movement_index": i}, raw
        return
    # A later round may put another exercise in the same column.
    rounds = {loc["round_index"] for s in action.get("sets", [])
              if isinstance(loc := s.get("source_location"), dict) and "round_index" in loc}
    for j, row in enumerate(raw.get("sets") or []):
        if rounds and j not in rounds:
            continue
        items = row.get("items") if isinstance(row, dict) else None
        if isinstance(items, list) and type(child) is int and 0 <= child < len(items):
            item = items[child]
            if isinstance(item, dict):
                yield {"movement_index": i, "child_index": child, "round_index": j}, item


def action_notes(record, action, index):
    """Keep all variants. A display copy is not a second authored note."""
    values = []
    for position, raw in action_sources(record, action, index):
        if "note" in raw:
            values.append((position, raw["note"]))
    view = action.get("note")
    if view and not any(raw == view for _, raw in values):
        values.append((action.get("source_position") or {"movement_index": index}, view))
    entries = []
    for position, raw in values:
        if raw in (None, ""):
            continue
        prior = next((item for item in entries if item["raw"] == raw), None)
        if prior:
            prior["positions"].append(position)
        else:
            entries.append({"positions": [position], "raw": deepcopy(raw),
                            "text": raw if isinstance(raw, str) else "", "issues": [] if isinstance(raw, str)
                            else ["unknown_action_note_shape"]})
    if len(entries) > 1:
        for entry in entries:
            entry["issues"].append("multiple_note_variants")
    return entries


def unbound_notes(record):
    """Do not drop notes on unmatched movements, wrappers or nested items."""
    bound = {tuple(sorted(position.items())) for i, a in enumerate(record.get("actions", []))
             for position, _ in action_sources(record, a, i)}
    movements = record.get("source_actions") or []
    for i, raw in enumerate(movements if isinstance(movements, list) else []):
        if not isinstance(raw, dict):
            continue
        candidates = [({"movement_index": i}, raw)]
        for j, row in enumerate(raw.get("sets") or []):
            items = row.get("items") if isinstance(row, dict) else None
            for k, item in enumerate(items if isinstance(items, list) else []):
                candidates.append(({"movement_index": i, "round_index": j, "child_index": k}, item))
        for position, item in candidates:
            if (tuple(sorted(position.items())) not in bound and isinstance(item, dict)
                    and item.get("note") not in (None, "")):
                yield {"positions": [position], "raw": deepcopy(item["note"]),
                       "text": item["note"] if isinstance(item["note"], str) else "",
                       "issues": ["unbound_source_action"]}


def interval(start, end):
    """Normalize positive Unix timestamps. Never guess units from elapsed size."""
    def stamp(value):
        if isinstance(value, bool) or not str(value).isascii() or not str(value).isdigit():
            return None
        if len(str(value)) not in (9, 10, 12, 13):
            return None
        return int(value) * (1000 if len(str(value)) < 12 else 1)
    a, b = stamp(start), stamp(end)
    if not a or not b:
        return {"reason": "missing_or_unrecognized_timestamp"}
    if (len(str(start)) < 12) != (len(str(end)) < 12):
        return {"reason": "mixed_timestamp_units"}
    if b <= a:
        return {"reason": "nonpositive_interval"}
    if b - a >= 86400000:
        return {"reason": "long_interval_requires_review"}
    return {"start_ms": a, "end_ms": b, "elapsed_ms": b - a,
            "ended_at": datetime.fromtimestamp(b / 1000, timezone.utc).isoformat()}
