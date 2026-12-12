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

## 封顶算式 (CARD-T20) — PRD §3.5

`T = C × u × 24 / A`，`capped = (T < 14)`。基线脚本每次运行都算，并把四个量
与判定**写在报告里**（`cap` 段 + markdown 顶部的「封顶算式」段），不是只进日志。

| field | meaning |
|---|---|
| `cap.C` | 并发会话数，**配置值**（`--concurrency`，默认 4 = PRD §3.4 的目标配置） |
| `cap.u` | 单会话活跃比例，**假设值**（不是实测值） |
| `cap.u_measured_accepted_population` | 与 A **同人口**的实测利用率（accepted 标题集合活跃时长 ÷ 窗口时长）——进主模型 |
| `cap.u_measured_union` | 全活动并集利用率（实测，**诊断值**，人口与 A 不同，**不进主模型**） |
| `cap.A` | 每部串行墙钟工时，**求和口径**（`a_caliber.within_window.sum_hours_per_accepted`） |
| `cap.T` | `C × u × 24 / A`，单位 accepted/天 |
| `cap.capped` | `T < 14` 的布尔位 |
| `cap.window` | C/u/A 取自的窗口（账本窗优先，无账本时用事件窗，与 `canonical_window` 一致） |
| `cap.suggested_target` | 建议新目标（PRD §3.3 的 `min(agent 墙钟, 人工容量, 配额容量)`） |
| `cap.suggested_human_capacity` | 人审容量上限（H=2 h/天、r=1 min、批 5、批次开销 2 min；5 门 17.14 部/天、9 门 9.23 集/天） |
| `cap.suggested_quota_note` | 配额容量为什么取 null（基线不测配额/余额） |

**u 与 A 必须同人口**（验收修正，2026-12-11）：A 是 **accepted 标题集合**的求和
口径，所以 u 也必须是**同一集合**的利用率（该人口活跃时长 ÷ 窗口时长）。用全活动
并集利用率当 u 是跨人口相除——分子含失败与探测项目的工时、分母只含 accepted 项目
的工时，会系统性高估 T（2026-12-11 基线高估 22.56 / 11.01 = **2.05 倍**：T 报成
0.8106 accepted/天，而实测 accepted/天是 0.392）。PRD §3.1 禁止把并集量当工时参数。
同人口后，C=1 的 T 在代数上就等于实测 accepted/天（`u×24/A = 人口工时 ÷ 窗口 ÷
每部工时 = 部数 ÷ 天数`）。

**u 的折算**：同人口利用率记作 U；C > 1 时按 PRD §3.1 的 `U_union = 1 − (1 − u)^C`
在「各会话均匀活跃」假设下反解 `u = 1 − (1 − U)^(1/C)`；C=1 时退化为 `u = U`，所以
PRD §3.1 的基线校验（C=1、u=2.63%、A=1.611 → **0.392 accepted/天**）可以原样复现
（`tests/lib/test_throughput_baseline.py::test_cap_formula_arithmetic_reproduces_the_prd_calibration`）。
**生产喂数路径**的回归钩子是
`test_cap_formula_on_the_production_path_reproduces_the_measured_rate`：它用
PRD 基线形状的夹具（14 部 accepted、35.74 天窗口、A=0.7864 h，另加一个失败项目
制造人口差）跑真实的 `build_report`，断言 C=1 时 T = 0.392 = 实测 accepted/天，
C=4 时 u 与折算自洽。报告里 `u` 始终标成**假设值**，并集值单独标成**诊断值**——
两者不得混说。

**窗口一致性**：C/u/A 必须来自同一个窗口。账本存在时用账本窗（人口利用率与 A 都
裁剪到账本窗），无账本时用事件窗（此时 A 的窗口裁剪是恒等，等于未裁剪的求和口径）。
`cap.window.basis` 写明用的是哪个窗。

**修订建议账本**：`capped = true` 时向 `.state/cap/revisions.jsonl` 追加一条**建议**
（`ts, C, u, A, T, capped, window, suggested_target, suggested_human_capacity,
suggested_quota_note` + 可追溯字段）。同一 `(C, u, A, T, window)` 重复运行**不重复
追加**。这条记录是建议的账本，**不是授权**：目标变更须用户拍板并以
`decision_log`（`category: throughput_target`）落账，脚本永远不改目标值。

## 按流水线分列 (PRD §9.6-3)

`pipeline_split` 把 accepted/天按流水线分开列，**不得相加冒充 14/天**：

| bucket | pipelines | gates |
|---|---|---|
| 5 门 | `cinematic` + `animated-explainer` | 5 |
| short-drama | `short-drama` | 9 |
| 其他 | 其余（如 `animation`） | — |

`pipeline_split.totals` 是合计，`pipeline_split.totals_note` 写明「合计值，勿当作
14/天 目标的达成度」；报告顶部的 `accepted / day` 行也紧邻同一句提示。14/天 的分子
只含 5 门流水线（PRD §9.6-1）。

## 工具工时两口径 (PRD §6.1 口径钉死)

`tool_hours_calibers` 同时输出两个数，字段名自带口径：

| field | meaning |
|---|---|
| `tool_ok_hours_per_accepted_full` | **验收口径**：全部项目（含失败与在制）的成功工具工时 ÷ accepted（基线 0.705 h） |
| `tool_ok_hours_per_accepted_accepted_only` | **仅参考**：仅 accepted 项目自身的成功工具工时 ÷ accepted（基线 0.38 h） |
| `tool_ok_hours_total_all_projects` / `tool_ok_hours_total_accepted_only` | 两个口径的分子（小时） |
| `accepted_denominator` | 两个口径共用的分母（报告顶部的 accepted 计数） |

accepted-only 口径把失败项目与探测项目的工具消耗排除在外，改口径即达标，所以它
**只能作参考**，验收只看全量口径。

**旧字段已删除**：`throughput.tool_ok_hours_per_accepted`（= 0.38 h，accepted-only
口径）已删除——旧名字读起来像验收口径，按旧名取数就会拿到「仅参考」那个数，正是
本次验收要消灭的「改口径即达标」陷阱。迁移：`tool_ok_hours_per_accepted_full`
（**验收口径**，0.705 h）与 `tool_ok_hours_per_accepted_accepted_only`（参考，
0.38 h）；`definitions.tool_hours_calibers` 里写明了这层迁移关系。

## Part I 验收命令（CARD-T18）

```bash
python scripts/part1_acceptance.py --projects-dir D:/Code/OpenMontage/projects
```

一条命令输出 **M-A（机制）** 与 **I-A（指标）** 两个状态、I-1~I-4 四项指标的
实际值/目标/判定、证据缺口清单与封顶状态。它只读已有产物（基线报告、accepted
账本、状态文件），指标算法仍只有 `scripts/throughput_baseline.py` 一份。

| 退出码 | 含义 |
|---|---|
| `0` | I-A 通过（4 项指标全达标且 production 样本 ≥5 部） |
| `1` | I-A 未达标（指标超目标） |
| `3` | **证据不足**（production < 5 部 / accepted 账本缺失 / 数据窗口为空） |

退出码 `3` 与 `1` 分开，防止把「没有证据」说成「指标没达标」，也防止反过来用
「机制已实现」放行。可选 `--json-out <path>` / `--out <path>` 归档 Markdown + JSON。
口径与 PRD §1.4 逐条对应；`--projects-dir` 必须指向包含 `events.jsonl` 的项目根。

## Frozen identifiers

CARD-T13a changes no frozen identifier: `accepted-v1` (the accepted
predicate) and `probes-v1` (the probe list) are untouched, and the 14
accepted/day target is not a script constant.
