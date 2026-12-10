# Throughput calibers (CARD-T13a)

`scripts/throughput_baseline.py` is the authority for every throughput claim.
This file documents the three calibers CARD-T13a added, because S4 is judged
against them and a number without a caliber is not a number. CARD-T14 added a
fourth one — the orchestration waste caliber — and moved the CARD-T14
acceptance verdict onto it.

All three live in `lib/throughput_metrics.py`; the script only formats them.

## A (每部串行墙钟工时)

PRD §3.1 defines A as **the sum of every session of one title** — serial, never
a union.

| caliber | field | meaning |
|---|---|---|
| sum (canonical) | `a_caliber.sum_hours_per_accepted` | Σ over accepted titles of (that title's session spans) ÷ titles |
| legacy union | `a_caliber.union_hours_per_accepted` | all sessions merged first, then ÷ titles — overlapping titles are paid for once |
| delta | `a_caliber.delta_hours_per_accepted` | sum − union = exactly the overlap the sum caliber charges for |

A session ends after `--session-gap-min` (default 30) of quiet. On the legacy
single-session baseline the overlap is ≈0, so the two calibers nearly agree —
the delta is reported so a reader can tell "no overlap" from "measured
differently".

The window used for A is the **accepted window**: the acceptance ledger's
`accepted_at` min/max when the ledger exists, the disk event window otherwise
(`a_caliber.window_basis`). `a_caliber.within_window` re-computes A with the
sessions clipped to that window, so titles that ran outside it are visible
instead of silently averaged in.

## 每部调用数 (depth-0 finished) — 参考口径

| field | meaning |
|---|---|
| `calls_per_title.calls_per_accepted` | finished depth-0 calls of the **accepted titles themselves** ÷ accepted titles (PRD baseline 23.4, reference target ≤12) |
| `calls_per_title.calls_target_reference.meets_target` | whether the *total* call count is under 12 — **reference only**, never the acceptance verdict |
| `calls_per_title.waste.calls_per_output_all` | all finished depth-0 calls, including titles that never got accepted ÷ accepted (PRD baseline 51.8) |
| `calls_per_title.production` | the same caliber over production titles only (probes excluded) |
| `calls_per_title.series` / `.standalone` | series episodes and standalone films, counted separately |
| `calls_per_title.distribution` | median / p90 / max per title |

The population is the accepted **deliverables** that still have disk state
(one title = one finished film or one series episode). Lineage-deduplicated
representatives remain the throughput denominator; a series episode is a title
of its own and is counted as one.

Failed titles are not part of the headline number: their calls belong to the
failure rate and the rework metric, not to the cost of a delivered title.

**Since CARD-T14 the total call count is reported, not judged.** The
historical review proved that "每部调用数 ≤12" is structurally unreachable
under the current shot shape (optimistic estimate 13.0), so the acceptance
caliber moved to the orchestration waste below.

## 编排浪费调用 (orchestration waste calls) — CARD-T14 验收口径

| field | meaning |
|---|---|
| `calls_per_title.waste_calls.asset_calls` | the calls that produced a **first-time asset** |
| `calls_per_title.waste_calls.waste` | depth-0 finished calls − asset calls (all waste) |
| `calls_per_title.waste_calls.waste_per_accepted` | Σ waste ÷ accepted titles — **the acceptance number** (target ≤12) |
| `calls_per_title.waste_calls.meets_target` | whether the waste caliber is under target — this is what `calls_per_title.meets_target` now reports |
| `calls_per_title.waste_calls.production` / `.series` / `.standalone` | the same caliber over the production / series / standalone buckets |
| `TARGET_WASTE_CALLS_PER_ACCEPTED` | 12.0, the frozen target |

One call is an **asset** when it is a depth-0 `finish` event with
`success is True`, a non-empty `output_path`, and that `output_path` appears
for the **first time in the project** (de-duplicated by path string).
Everything else is orchestration waste:

* a failed call — it produced nothing;
* a successful call without an `output_path` — it produced nothing;
* a successful call that rewrote a path another call already produced — the
  asset was made twice.

`waste_calls_per_accepted` uses the same denominator set as
`calls_per_accepted` (accepted titles), so the two numbers are comparable on
the same population. Measured on the current baseline: **8.57** overall
(120 waste / 14 accepted) and **21.2** for production (106 / 5) — the
production bucket does not meet the ≤12 target yet, the overall number does.

## 协议性转换 (protocol transitions)

Every checkpoint status transition is classified once:

| kind | transitions | counted as |
|---|---|---|
| protocol | `in_progress->completed`, `awaiting_human->completed` | not rework — the normal forward path of a gated stage |
| failure | target status is `failed` | a failure (failure-rate metric), not a rewrite |
| rewrite | everything else | 非协议性重写 — a completed stage re-run, a failed stage redone, a gate sent back |

`checkpoint_transitions.rewrite_rate` = rewrites ÷ all transitions, over the
accepted titles (CARD-T13 target ≤15%). The per-transition breakdown
(`by_transition`) is printed so the number can be challenged.

The transition history is reconstructed from `history/checkpoint_*.json` plus
the current checkpoint of each stage. `in_progress` refreshes are never
archived (they are progress heartbeats, not versions), so a stage's sequence
is its real version history.

## Frozen identifiers

CARD-T13a changes no frozen identifier: `accepted-v1` (the accepted
predicate) and `probes-v1` (the probe list) are untouched, and the 14
accepted/day target is not a script constant.
