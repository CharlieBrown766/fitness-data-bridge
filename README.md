> Created time: 2026-08-16 00:51
> Modified time: 2026-12-27 00:26

# Fitness Data Bridge compatibility reference

Fitness Agent ships the adapters inside [the unified integration module](../fitness-planner/fitness_agent/integration). Use the [Fitness Agent entry](../fitness-planner/skills/fitness/SKILL.md) for training, reviews and application operations. The current Shujian Agent combination has one Fitness plugin.

This repository preserves the earlier standalone implementation for existing dual-plugin installations, rollback checks and paired read-only comparisons. Keep historical inputs unchanged. New features belong in Fitness Agent. For interoperability tests set `FITNESS_PLANNER_SOURCE` to the adjacent Fitness Agent checkout and run `python -B -m unittest discover -s tests` here.

## Legacy adapter contract

- Xunji training, food and body-data clients, cache controls, single-slot credential import and endpoint-bound Open API read verification;
- source-attributed RPE, rest and heart-rate facts, plus a separate full-API review conversion with name/side/completeness checks;
- Xunji local SQLite publication with completed-record protection and exact readback;
- SynFit refresh launch and bounded synchronization polling on the target Mac; an already-running SynFit instance is restarted once before polling so a no-op `open` cannot leave new rows pending;
- Apple Calendar scoped write through EventKit with exact wall-clock reminders,
  per-event default-alert removal, readable prescription summaries and
  independent event-plus-reminder-plus-notes readback that also verifies the
  per-event default-alert suppression state;
- Apple Health overlapping merged-JSON snapshot ingestion, stable cross-snapshot deduplication, legacy ZIP staging and parsing into workspace facts;
- a v5.1 half-Block bridge that publishes all A1+B1 or A2+B2 sessions in one transaction/synchronization/Calendar/readback boundary;
- a legacy next-session route retained only for compatibility.

The Xunji adapter translates rule-model units into Xunji's native storage shape. Warm-up and cooldown movements default to Xunji's repetition-only record type; internal values such as `repetitions`, `warmup`, planning intent labels and provenance markers are not written into user-facing weight or note fields. Paired left/right prescriptions become one Mac-local Xunji row with `weight`, `left_weight` and movement-level `singleSide`; refreshed facts also accept the API/watch alias `leftWeight` and retain normalized side-set volume. Later half-Block revisions retain completed sessions in the governed identity while replacing only still-scheduled sessions.

The plugin contains no personal records or credentials. `fitness-planner` remains the owner of generic rules and validators; the Fitness workspace remains the owner of user intent, capabilities, plans, formal data and runtime material. Canonical workspace paths are `用户/数据接入/`, `数据/`, `状态/`, `计划/`, and `运行/`.

See [PRIVACY.md](PRIVACY.md), [TERMS.md](TERMS.md), and [SUPPORT.md](SUPPORT.md).

Dry-run one complete half-Block release:

```powershell
python scripts/fitness_data_bridge_release.py --workspace <Fitness-workspace> --release <workspace-release.json>
```

Supplying `--write` is not enough by itself. Live publication also requires the target Mac and an exact, unexpired one-time authorization file described in [operations.md](skills/fitness-data-bridge/references/operations.md).

For date changes, preview the entire new revision. The connector verifies
prior receipts, checks old and new identities and preserves per-session
Calendar details. Revised batches and recovery bind the exact projection
with schema `2.1`. Use [interrupted publication recovery](skills/fitness-data-bridge/references/operations.md#recover-an-interrupted-publication)
to resume a verified write without a second database transaction.

Refresh Apple Health facts from the workspace-owned exports:

```powershell
python -m fitness_data_bridge.apple_health --workspace <Fitness-workspace>
```

When `数据/体况/apple-health/merged/` contains `health-merged-*.json`, the
adapter aggregates all snapshots and removes overlap with the declared stable
key `type + startDate + endDate + value + unit + source`. This preserves
history as 48-hour windows arrive every 12 hours. The latest export day is
treated as partial unless `--keep-current-day` is supplied. If no merged JSON
exists, the adapter falls back to the newest legacy `HealthAll_*.zip` under
`raw/`.

## Local regression tests

Run `python3 -m unittest discover -s tests` from the development root.
Set `FITNESS_PLANNER_SOURCE` to the adjacent Planner source directory in a
test environment with its dependencies to include the cross-component
scenario. Tests use disposable workspaces, SQLite fixtures and app doubles.

## Source package validation

Component builders use the versioned local `tools/package_validation.py`
contract described in [shared package validation](../shujian-agent/docs/package-validation.md).
Install the build requirements with the Python selected for the builder:

```bash
python -m pip install -r requirements-build.txt
python tools/package_validation.py --check-dependencies
```

Dependencies are checked before outputs are created. Payload, skill, privacy
and archive checks complete in private staging before final artifacts are
published. `SHA256SUMS.json` records the validator identity, version and hash.
`--codex-home` is accepted only for legacy compatibility and is ignored.
These build requirements are separate from application and connector runtimes.
