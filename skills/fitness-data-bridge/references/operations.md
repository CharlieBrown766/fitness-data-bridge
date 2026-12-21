> Created time: 2026-08-16 00:51
> Modified time: 2026-12-21 18:32

# Operations

## Preview half-Block release

Run `scripts/fitness_data_bridge_release.py --workspace <Fitness> --release <workspace-relative-release.json>`. Add `--database <Xunji.db>` only on a device with a safe local read-only target. The default output is one complete batch projection and performs no live write.

## Publish half-Block release

Live publication requires `--write --authorization <file>` on the target Mac. An initial publication uses schema `2.0` and operation `publish_half_block_release`. Every publication binds `phase_id`, `block_id`, `release_id`, `revision`, `release_sha256`, the ordered `session_ids`, the exact `replacement_window`, `confirmed: true`, `one_time: true`, and a timezone-aware `expires_at`.

Write scheduled strength and home-core sessions in one Xunji transaction
and launch SynFit once when the batch contains database records. Write all
scheduled Calendar events in one batch. Verify every applicable target before
finalizing one receipt. Keep the current index aligned with the revision before
publishing. Planner and Bridge share a local advisory lock. Coordinate writes
on one device at a time for a cloud-synced workspace.

Calendar defaults may specify `reminder_times` as unique same-day `HH:MM`
values that precede the event start. The connector writes these as exact alarm
timestamps and verifies them during unified readback. The legacy scalar
`reminder_minutes_before` remains supported and is interpreted directly in
minutes.

For new home-core events, an optional `defaults.home_core` object in the
workspace connector registry sets both `start_time` and `reminder_times`.
The list replaces the shared reminders. Each alarm must precede the start.
Only home recovery sessions with a core movement use this setting. Other
sessions keep the shared defaults. Date-only revisions retain the start
time and alarms from the last verified Calendar receipt.

## Revised releases

Use the complete confirmed artifact prepared by Planner. The previous release
and state-selected index must agree on identities and terminal evidence.
Unchanged published sessions remain in the ordered batch identity. Only the
scheduled subset is written. Match the most recent successful receipt per
session and preserve the previous event time, duration, notes and alarms when
only the date changes. Include the old and new identities in the replacement
window and verify that superseded records are absent.

For consecutive local edits, use the latest confirmed revision. The connector
follows each recorded predecessor to the last published dates. Resolve any
interrupted publication before advancing the index. For an older 2.0 receipt
without record digests, a date move requires an unchanged prescription whose
serialized movements and note match the existing record exactly.

Use the exact `authorization_schema_version` and `operation` advertised by
the preview. Revisions require schema `2.1`, operation
`publish_half_block_release` and the preview's `projection_sha256` in
addition to the initial publication fields. The preview's `projection.source`
contains the ordered `session_ids` and `release_sha256`. A database status of
`projection only` still requires target-device verification. Stop on missing,
ambiguous, in-progress, edited or unsynchronized rows. Review Calendar conflicts
before replacing events. The live route repeats Calendar preflight and
checks database identities in the transaction.

## Recover an interrupted publication

Retain all original receipts and backup snapshots. Reconcile the exact
revision first. When the database commit is recorded, pass the original
partial receipt to the same release command. The same route can inspect a
Calendar-only batch after an uncertain commit.

```sh
python3 scripts/fitness_data_bridge_release.py --workspace "$FITNESS" --release "$RELEASE" --database "$DB" --resume-receipt "$PARTIAL"
```

The recovery preview checks the committed IDs, synchronization and backup
evidence where applicable. A fresh one-time schema `2.1` authorization uses
`resume_half_block_release`, the same release and projection fields, and the
preview's `resume_receipt_sha256` (canonical JSON). Only on the authorized
target Mac, repeat with `--write --authorization "$AUTH"`. Recovery never
writes the database or relaunches SynFit. If Calendar already matches, verify
it without another commit. Otherwise require the exact prior state before
continuing. An uncertain database outcome, changed projection, missing backup
or unresolved ID needs manual reconciliation. Do not retry as a new release.
If the last backup was confirmed before the success receipt could be
saved, verify both snapshots and the existing Calendar batch. This recovery
can only finalize evidence. A Calendar mismatch stops it. Return the successful
receipt path to Planner for lifecycle reconciliation.

## Repair half-Block Calendar notes and reminders

Run `scripts/fitness_data_bridge_calendar_repair.py --workspace <Fitness> --release <workspace-relative-release.json>` on the target Mac for a read-only comparison of exact event identities, current notes and all EventKit alarm timestamps against the projection.

After Planner records publication, supply the current revision's `artifact.json`
or its retained `confirmed.json`. Both resolve to the same published events
through the active session index and successful receipts. Carried sessions
retain their own published clocks and alarms. Terminal sessions are excluded.
Repair preserves the calendar, title, date, start and duration, and never
creates or removes an event.

Live repair adds `--write --authorization <file>`. Its schema-1.1 authorization binds the exact release identity and hash, ordered session IDs, replacement window and projection hash with `operation: repair_release_calendar_event_details`, `confirmed: true`, `one_time: true`, and a timezone-aware `expires_at`. The operation changes only notes and alarms in place, sets the per-event default-alert suppression state, replaces explicit alerts with the exact projected alarms, performs one EventKit batch, and writes one notes-and-reminders readback receipt. Readback must verify that suppression state as well as both timestamps and the notes.

EventKit inspection and mutation require Full Calendar Access. Check with `scripts/fitness_data_bridge_calendar_access.py`; add `--request` only while the user is present to approve the macOS permission prompt. If a remote macOS session returns denied without displaying a prompt, stop retrying and have the user grant Full Calendar Access to the responsible remote-login process in System Settings before continuing.

## Legacy next-session compatibility

Run `scripts/fitness_data_bridge_session.py --workspace <Fitness>`. Add `--database <Xunji.db>` only on a device with a safe local read-only target. The default output is a projection and performs no live write.

## Legacy publish next session

Live publication requires `--write --authorization <file>` on the target Mac. The authorization JSON must contain exactly:

```json
{
  "authorization_schema_version": "1.0",
  "operation": "publish_next_session",
  "session_id": "exact-session-id",
  "prescription_sha256": "exact-64-character-hash",
  "scheduled_for": "YYYY-MM-DD",
  "confirmed": true,
  "one_time": true,
  "expires_at": "ISO-8601 timestamp with timezone"
}
```

Strength and home core sessions are written to Xunji SQLite, synchronized through SynFit and published to Apple Calendar. Cardio and other recovery sessions publish only their Calendar event. Receipts are stored under `运行/receipts/data-bridge/`. A partial failure retains before/after snapshots and writes a partial receipt. Use recovery for the original revision.

## Xunji API and facts

Use the narrow module entrypoint matching the requested domain: `xunji_client`, `xunji_plan`, `xunji_food`, `xunji_body`, `xunji_bulk_fetch`, or `facts_refresh`. Reads may populate workspace caches and facts. Mutations require their native dry-run and confirmation gates.

For a multi-week training-history refresh, enumerate every Monday in the exact
requested interval and run `facts_refresh --week-start YYYY-MM-DD` for each
week. Verify that each week-specific facts file exists; `latest_summary.md`
does not establish continuity. Formal Mac-local facts require the post-SynFit
database signature to remain stable for the configured settle interval.

## Review retained Xunji facts

For retained Xunji facts, `python -m fitness_data_bridge.facts_review --workspace <Fitness> --facts <week.json> [<week.json> ...]` recalculates statistics using the hash-bound personal catalog and returns traceable feedback. For open sessions, use publication receipt identities and user corrections to resolve candidates. For completed sessions, a matching execution record ID and content digest can restore a read-only link. Titles alone never establish completion. Skipped and cancelled sessions are excluded. `source_sync_eligible` describes the original refresh. `statistics_complete` independently describes classification completeness.

Live refresh retains the prior raw/facts bytes in sibling `history/<sha256>.json` before replacing a weekly latest view. Bind plan evidence to a retained snapshot and hash when reproducibility matters. Normalized fields never authorize rewriting completed Xunji rows.

## Apple Health

Use `python -m fitness_data_bridge.apple_health --workspace <Fitness> ...`.
The default route aggregates every `health-merged-*.json` under
`数据/体况/apple-health/merged/`, removes overlap by
`type + startDate + endDate + value + unit + source`, and writes derived daily
facts under `数据/体况/apple-health/parsed/`. The newest export day is excluded
as partial unless `--keep-current-day` is explicit. If no merged JSON exists,
the adapter falls back to the newest legacy `HealthAll_*.zip` under
`数据/体况/apple-health/raw/`. An explicit JSON or ZIP path remains supported;
the default copies external inputs and `--move-source` must be explicit before
the source is moved into its workspace-owned directory.


## Xunji execution authority

Active Xunji plans are the current execution arrangements; completed records and traceable user corrections establish actual execution. Calendar is reminder-only and may be stale. Never infer missed training from a Calendar mismatch or overwrite Xunji using Calendar. Reminder writeback requires an explicit user request. Preserve original workspace prescriptions and terminal states.

Refresh all relevant natural weeks before reconciliation, including the original and moved dates. Facts schema 5 retains deleted rows and raw action content for lineage review, but excludes deleted rows from workload totals. Exact completed source duplicates are annotated and counted once; future copied plans are never deduplicated. Source records remain intact. The record window is explicit: absence from it does not prove cancellation.

Run `python -m fitness_data_bridge.facts_review --workspace <Fitness> --facts <week.json> [<week.json> ...] --receipts <publication-receipt.json> [<receipt.json> ...]`. Inspect `reconciliation`: receipt IDs link directly, copy/delete successors remain candidates until lineage or user confirmation resolves them. A workspace `--confirmed-links <links.json>` array may contain `session_id`, `record_id`, `original_text`, workspace-relative `source_path` and the SHA-256 of its retained user-correction source as `source_sha256`. This is evidence overlay, never authorization to mutate lifecycle. Review active unfinished arrangements before generating or replacing a release.

Drop segments contribute repetition and load totals without adding main set rows. Unknown nested shapes or missing paired-side semantics mark statistics incomplete. Missing personal mappings list the affected actions and sets; do not infer recording types or per-hand loads from an official key alone.

For an application identity audit, run `python -m fitness_data_bridge.action_export --bundle <main.jsbundle> --app-version <version> --output <new-workspace-candidate.json>`. Output is candidate-only, includes source hash and duplicate keys, and never replaces a Planner registry automatically. Structural extraction is not proof of UI behavior.

## Xunji movement rest timers

Publication maps `settings.rest_seconds` to the current training movement’s `restTime` (seconds). An explicit `settings.warmup_rest_seconds` maps to `warn_restTime`. Values must be non-negative integers; zero is retained. Omitted values remain omitted so app defaults continue to apply. These fields never change persistent action defaults. Unified exact movement readback verifies the values, and `movement_rest_settings` in receipt rows exposes the stored timer settings. App display and countdown behavior require separate interface verification; a database match alone does not establish those behaviors.

## Local credential import and Open API read verification

Use `python -m fitness_data_bridge.xunji_key_manager --workspace <Fitness> ...`. All secrets remain under the workspace private directory. Supply a token through stdin or `--key-file`; never put it in a command argument, log, report or skill. Status reports presence and format/verification state without key text. Status is not current server authentication.

- `import --slot training --key-file <private-file>` merges one legacy credential without replacing other slots. An existing different value or active read binding requires explicit `--replace`. Food/body legacy slots remain isolated.
- `stage-open --key-file <private-file>` stages a new opaque Open API token without assuming an undocumented prefix or scope. It keeps legacy keys usable. Replacing a different staged key requires `--replace` and clears previous read grants.
- `verify-open --endpoint training.query --date YYYY-MM-DD` makes one uncached, rate-limited read against the registered training endpoint. `training.query_full` and official-plan `plan.query` are also available; the latter lists plans and needs no date. A failed or malformed response grants nothing. There is no retry loop, key issuance or revocation.
- Add `--activate-read` only when the user wants that successful endpoint verification to activate the staged key for reads. Verification is bound to the key digest and exact read URL. It does not grant cross-domain access, write/dry-run-upsert permission or access to another read endpoint. Environment-variable overrides retain their explicit legacy behavior.

The schema-2 credential document retains the schema-1 `xunji` slots and separately stores the staged key, verified read records and explicit read bindings. Old schema-1 files and text training-key files remain readable. This does not establish that the new Key replaces every old LLM Key. The app shows a full new Key once; reissuing or revoking it can invalidate agents. Those app operations require their own explicit request and are not performed by this manager.

## Retained full API response to review facts

`python -m fitness_data_bridge.api_facts --workspace <Fitness> --planner-root <selected-Planner> --api-file <retained-full-response.json> --week-start YYYY-MM-DD --output <new-workspace-file.json>` converts a retained cache envelope whose registered request records `include_full_data: true`, without calling apps. Both training-client and shared Open API cache formats are supported; bare responses, summary requests and mismatched request digests are refused. It verifies the exact state-bound Planner bundle and action registry hashes and the personal-capability binding. It refuses to overwrite an existing output.

API Chinese action names resolve only through the selected registry and its exact aliases; unresolved or ambiguous names remain incomplete. Superset children retain their source movement/round positions and completion flags; `dropSets` converts separately from native `dropset`. Left/right loads require explicit source laterality, never name-based guessing. RPE, target and actual rest, metrics and heart-rate summaries remain distinct optional evidence through retained-facts review. Older native snapshots can recover these measurements from matching retained raw actions.

The resulting API artifact is review evidence and carries `planning_eligible: false`: it has no post-SynFit settle attestation. It never replaces Mac-source provenance, advances lifecycle or publishes plans. Unknown nested shapes mark statistics incomplete.
