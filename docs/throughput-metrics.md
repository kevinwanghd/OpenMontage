# Throughput calibers (CARD-T13a)

`scripts/throughput_baseline.py` is the authority for every throughput claim.
This file documents the three calibers CARD-T13a added, because S4 is judged
against them and a number without a caliber is not a number. CARD-T14 added a
fourth one — the orchestration waste caliber — and moved the CARD-T14
acceptance verdict onto it. Since PRD v1.16 that verdict is decided on the
**production** population (probe titles excluded); the probe-inclusive
headline is reported only.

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
| `calls_per_title.calls_target_reference.target_calls_per_accepted` | the reference target of the **total** call count — it lives **only** inside this reference block, never at the top level, so the headline total can never be paired with a target and read as a verdict |
| `calls_per_title.calls_target_reference.meets_target` | whether the *total* call count is under 12 — **reference only**, never the acceptance verdict |
| `calls_per_title.meets_target_caliber` | the caliber the top-level `meets_target` speaks for — `"orchestration_waste"` |
| `calls_per_title.waste.calls_per_output_all` | all finished depth-0 calls, including titles that never got accepted ÷ accepted (PRD baseline 51.8) |
| `calls_per_title.production` | the same caliber over production titles only (probes excluded) |
| `calls_per_title.series` / `.standalone` | series episodes and standalone films, counted separately |
| `calls_per_title.distribution` | median / p90 / max per title |

There is **no** top-level `calls_per_title.target_calls_per_accepted`: the
total-call target and its status are reported only under
`calls_target_reference`, so a dashboard that reads the headline total can
never render "24 against a target of 12" as if it were an acceptance result.

`calls_per_title.meets_target` is the CARD-T14 verdict. It is decided by the
orchestration waste caliber over the **acceptance population**, which is
**production** (PRD v1.16): probe titles are excluded from the verdict.
`calls_per_title.acceptance_population` (`"production"`) names that
population, and `calls_per_title.meets_target_caliber`
(`"orchestration_waste"`) names the caliber, so a reader never has to infer
either from the neighbouring fields. An empty production bucket is **not** a
pass — an unmeasured caliber never reads as met.

The headline `waste_calls.waste_per_accepted` (accepted titles, probes
included) is **reported only**: it carries
`waste_calls.headline_scope = "includes_probes_report_only"`, and its own
status lives in `waste_calls.headline_meets_target`. It never decides
acceptance.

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
| `calls_per_title.waste_calls.waste_per_accepted` | Σ waste ÷ accepted titles — **the headline number, report only** (includes probes; target ≤12) |
| `calls_per_title.waste_calls.headline_scope` | `"includes_probes_report_only"` — the headline number is never the verdict |
| `calls_per_title.waste_calls.headline_meets_target` | whether the probe-inclusive headline is under ≤12 — **report only** |
| `calls_per_title.waste_calls.meets_target` | the acceptance verdict over the **production** bucket (target ≤12) — the same value as `calls_per_title.meets_target` |
| `calls_per_title.waste_calls.meets_target_population` | `"production"` — the population the verdict is decided over |
| `calls_per_title.waste_calls.titles_total` | how many accepted titles the headline average was computed over |
| `calls_per_title.waste_calls.probe_titles` | how many of those titles are smoke probes |
| `calls_per_title.waste_calls.production_titles` | how many of those titles are production titles |
| `calls_per_title.waste_calls.production_meets_target` | whether the **production** bucket is under the ≤12 target on its own — the same value as the acceptance verdict; `false` also when there is no production title to measure |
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
the same population. Measured on the current baseline: **8.57** headline
(120 waste / 14 accepted, includes probes — report only) and **21.2** for
production (106 / 5) — **production does not meet the ≤12 target**, so the
CARD-T14 acceptance verdict on the current baseline is **not met**.

### Probe dilution: the acceptance population is production (PRD v1.16)

The headline `waste_calls.waste_per_accepted` is an average over **all**
accepted titles, and most of them are smoke probes: 9 of 14 accepted titles
on the current baseline are probes. A probe is cheap, so it drags the
average down, and the headline (8.57) meets the ≤12 target while the
production titles alone (21.2) do not. Reporting only the headline therefore
hides the real gap.

**The acceptance population is production.** The top-level
`calls_per_title.meets_target` is decided by the production bucket's waste
(`waste_calls.production.waste_per_accepted ≤ 12`), and
`calls_per_title.acceptance_population` says so explicitly. The probe-inclusive
headline is kept for reporting only and is labelled as such
(`waste_calls.headline_scope = "includes_probes_report_only"`).

The report therefore carries the population composition next to the number:

* `waste_calls.titles_total` / `.probe_titles` / `.production_titles` — how
  many titles, probes and production titles the average was computed over;
* `waste_calls.meets_target` (and the top-level
  `calls_per_title.meets_target`) — the **production** bucket against the ≤12
  target. This is the acceptance verdict. It is `false` when the production
  bucket is over the target *and* when there is no production title at all —
  an unmeasured caliber is never reported as a pass;
* `waste_calls.headline_meets_target` — the probe-inclusive headline, report
  only.

The markdown report prints the composition, the headline (marked report-only,
with the number of probe titles it contains) and the production row (labelled
`acceptance = production`) as three adjacent lines.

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
