# Changelog

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses [Semantic Versioning](https://semver.org/). Before 1.0, minor versions may change the record format.

## [Unreleased]

## [0.2.1] - 2026-12-01

### Fixed

- `gateledger calibrate` prints a one-line error (exit 2) when the rubric or the label file is missing or a label is invalid, instead of a traceback.
- `PriceTable.bundled(name)` with an unknown name now says which tables are bundled and points to `PriceTable.load(path)`.

### Changed

- README (English and Japanese): the first screen now states who the library is for, the three troubles it answers and what it does about each, before the example and the results. The Japanese README carries the same runnable example as the English one. No API change.

## [0.2.0] - 2026-11-29

### Added

- `ClaudeCLIProvider`: calls Claude Code's `claude -p` as one LLM call, with tools, settings and MCP switched off and the system prompt replaced, in an empty working directory. Cache reads and writes are counted as input, so the recorded cost is what the same single request would cost at API list prices. Optional `raw_dir` keeps each raw CLI result. A usage limit (HTTP 429) raises `RateLimited`, separate from other errors. Moved from the example app (maint-agent), unchanged apart from messages.
- `CallBudget`: wraps any provider and raises before a call would exceed `limit`; the count so far is in `used`. Also moved from maint-agent.

## [0.1.0] - 2026-11-28

First public release.

### Added

- `Pipeline` with named stages. Every LLM call is recorded with the requested and the served model, token usage, cost, latency and a reason (`initial` / `repair` / `rejudge`).
- `Ledger`: append-only JSONL, one file per run (`run_start`, `call`, `stage`, `gate`, `run_end`).
- `PriceTable` with a bundled table (`2026-11`, Anthropic first-party prices). Models missing from the table raise `UnknownModelError` instead of being booked at $0.
- `Gate` with a required failure mode: `block`, `repair` (one retry with the findings) or `record`. `Pipeline.waive(stage, gate, reason)` is the only way past a gate and is always recorded. Mechanical gates run before judge gates.
- `Judge`: rubric files versioned by content hash, structured verdicts, and verdict reuse keyed by the fingerprint of what the judge was shown plus the rubric version.
- Calibration (`gateledger calibrate`): agreement, Cohen's κ with a bootstrap interval and a confusion matrix per (rubric version, served model). A judge may block only with κ ≥ 0.6 on at least 100 labels, and only when the served model is the requested one.
- Label source on calibrations (`human` / `model_panel`). A calibration from model-panel labels alone grants no blocking power unless `Pipeline(allow_panel_calibration=True)` is set.
- `gateledger report`: terminal table, SVG for a README and an HTML page.
- `gateledger watch` and `watch()`: compare recent runs with a baseline period. Facts (a new served model per stage or judge rubric, a stage, gate or rubric version on one side only) are flagged as is; shifts in cost per run, gate and judge fail rates, judged items per run and failed runs are tested with a permutation test over runs, Holm-adjusted. Exits with 1 when degradation is suspected.
- Providers: `FakeProvider` for tests and examples, `AnthropicProvider` (`pip install "gateledger[anthropic]"`).

### Known limitations

- Exception messages raised by the library are in Japanese. Reports, CLI output and the reasons recorded on judge verdicts (`advisory_reason`) are in English.
- Fallback calls are not yet recorded separately from the original call; the total uses the served model's price.
- Verdict reuse reads the JSONL ledger directly (no SQLite index yet).
- `watch` has been tried in one small experiment only (10 runs per side: 3 of 4 injected faults flagged, one unchanged rerun not flagged). Its false-alarm rate has not been measured.
