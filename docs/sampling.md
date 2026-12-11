# 抽样审核口径（CARD-T16，CARD-T21 增强）

抽样审核器决定「今天人审哪几个审批单元」，并把抽样结果变成可核对的数字。
实现见 `lib/sampling.py`，命令行见 [`docs/shortdrama-cli-reference.md`](./shortdrama-cli-reference.md#28-om-sampling抽样审核card-t16)。
本模块纯本地、无网络、**不做审批决定**：它只报数字，接受与否仍由人/闸门决定。

## 口径

| 概念 | 定义 |
|---|---|
| 抽样单元 | 审批单元 id 字符串 `<project_id>:<stage>`（接口只认字符串） |
| 每日抽样数 | `min(U, max(4, ceil(5% × U)))`，`U` = 当日该 stage 的审批单元数 |
| 认证轮 | 一个 stage 累计的已抽已审单元数 `n`，目标 `n = 60`；每次全检状态**切换**（进入或解除）即开启新一轮（切换前的样本描述的是已失效的口径） |
| 缺陷 | 只有 P0、P1 计入；P2 只记录，不进缺陷率与漏检率 |
| 漏检 | 记录里带 P0/P1，但同批 `batch_verdict = passed` |
| 缺陷率上界 | rule of three：`3 / n`（95%）；`n = 60` 且 0 缺陷时恰为 `0.05`（5%） |
| 漏检率 | 漏检的 P0/P1 实例数 ÷ 全部 P0/P1 实例数；**0 个 P0/P1 时为 `null`（不可估计）** |
| 全检 | 连续 3 个抽样批含 P0/P1 → 该 stage 全检；连续 3 个抽样批 0 个 P0/P1 → 解除 |

「一个抽样批」= 一个自然日内该 stage 的全部抽样记录。

## 盲检门（CARD-T21，PRD §9.4-4 / §9.4-7）

抽样记录新增 4 个**只增不改**的字段：

| 字段 | 含义 |
|---|---|
| `approver` | 批次审批人（人类标识） |
| `approval_batch_id` | T15b 的审批批 id（`om batch create` 产生，形如 `batch_20261211_001`）；**原样记录，不校验批次是否存在** |
| `blind_note` | 盲检声明（单人环境写「单人固定清单盲检」之类的说明） |
| `review_seconds` | 单审批单元阅读耗时（**秒**，人工填写；只含该单元的阅读，不含批次开销） |

旧记录缺这 4 个字段按空值读，**不迁移、不回填、不改写历史**。

**`approval_batch_id` 只存不校验**：该字段按输入**原样**写入记录，**不检查** T15b 的批次清单是否存在
（`.state/approvals/<batch_id>.json`）。理由：抽样记录可能在没有批次清单的环境里补录，批次清单也可能已归档或被清理，
写入时校验会把合法的补录挡在门外。**回指校验由消费方负责** —— 需要「这条抽样记录对应哪一次批次审批」时，
由读取方拿 `approval_batch_id` 去 T15b 的批次清单（`.state/approvals/<batch_id>.json`）与对应 checkpoint 核对。

**盲检门**：`blind_note` 为空的记录**不计入**缺陷率上界（rule of three 的 `n`）与漏检率分母（全检发现的 P0/P1 缺陷总数）——盲检无法证明的样本不能用于证明缺陷率。

- 被排除的条数**必须显式报告**：`excluded_no_blind_note` + `excluded_note`（「本次统计排除 N 条无盲检声明的记录」），不得静默排除。
- 上界按**排除后的 n** 计算，因此上界变大（更紧）：如 50 条带盲检声明 + 10 条不带 → `n=50` → 上界 `3/50 = 0.06`。
- 全部记录都无盲检声明时，缺陷率与上界均**不可估计**（`null`），并说明原因。

```json
{
  "n_sampled": 60,
  "blind_verified_n": 50,
  "excluded_no_blind_note": 10,
  "excluded_note": "本次统计排除 10 条无盲检声明的记录",
  "defect_rate_upper_bound": 0.06,
  "defect_rate_upper_bound_note": "样本未满 (n=50 < 60)，按 rule of three 给上界 3/50 = 0.06；本次统计排除 10 条无盲检声明的记录"
}
```

### 升级说明：旧记录的统计效力会变

CARD-T21 之前写入的抽样记录**没有** `blind_note` 字段。按盲检门规则，它们一律视为「无盲检声明」：

- **不计入**缺陷率上界（rule of three 的 `n`）与漏检率分母；
- 计入输出里的 `excluded_no_blind_note`，并出现在 `excluded_note`（「本次统计排除 N 条无盲检声明的记录」）里，
  **显式可见**，不静默丢弃；
- 因此**既有抽样记录的统计结果会变化**：上界按**排除后**的 `n` 重算（如 60 条旧记录 → 排除 60 条 → 上界不可估计，
  报「没有可用的盲检样本」）。这是收紧的预期结果，不是回归。

**旧记录不会被回填 `blind_note`** —— 记录只增不改，不迁移、不回填、不改写历史。要恢复统计效力，
只能**新增**带 `blind_note` 的新记录，旧记录保持原样。同理，旧记录没有 `review_seconds`，也不进 §9.5 的中位数样本。

## §9.5 复核条款（CARD-T21，PRD §9.5）

`review_seconds` 按 stage 统计**中位数**（偶数样本取中间两数平均），统计窗口 = **连续 2 周（UTC 自然日，含今天在内的最近 14 天）**。

| 判定 | 条件 | 输出 |
|---|---|---|
| 数据不足 | 窗口内样本 < 5 条 **或** 窗口覆盖 < 14 天 | 只报「数据不足」，**不判定**（既不视为达标，也不提示重开） |
| 需要重开 §9.5 | 样本与窗口都够，中位数 > 1.5 min（90 秒） | 提示「**需要重开 §9.5**」+ 按 r=2 min 重算的人工容量：**5 门 2.80 h/天、9 门 5.07 h/天**（9 门超 H=2 h/天） |
| 达标 | 其余 | 显示中位数与样本量 |

- 窗口「覆盖 14 天」= 窗口内最早的一条记录回溯到窗口第一天，即实测满连续 2 周。
- **本项不阻塞**：提示 ≠ 改参数，`r`（单审批单元阅读时间）的变更仍需用户拍板。
- 阅读速度按 stage 自己的窗口内记录统计，与认证轮的全检状态切换无关（状态切换改变的是缺陷率口径，不是读一个单元要多久）。

```json
{
  "review_time": {
    "window_start_day": "2026-11-28",
    "window_end_day": "2026-12-11",
    "window_days": 14,
    "window_span_days": 14,
    "sample_count": 14,
    "median_seconds": 120.0,
    "median_minutes": 2.0,
    "threshold_seconds": 90.0,
    "sufficient": true,
    "verdict": "reopen_9_5",
    "reopen_required": true,
    "note": "需要重开 §9.5：……中位数 120.0 秒（2.00 min）> 1.5 min（90 秒）；按 r=2 min 重算人工容量：5 门 2.80 h/天、9 门 5.07 h/天（9 门超出 H=2 h/天）",
    "capacity_if_r2min": {
      "r_seconds": 120,
      "gates_5_hours_per_day": 2.8,
      "gates_9_hours_per_day": 5.07
    }
  }
}
```

## 0 缺陷 ≠ 0 漏检

0 个 P0/P1 时，漏检率**不可估计**，返回 `null` 并带说明：

```json
{
  "miss_rate": null,
  "miss_rate_estimable": false,
  "miss_rate_note": "0 个 P0/P1 缺陷实例，漏检率不可估计（None）；没发现缺陷不等于不会漏检，不得据此宣称漏检率为零或达标"
}
```

分母为 0 时给出「0% 漏检率」是把「没发现缺陷」当成「证明不会漏检」，因此禁止该输出。

## 命令

```powershell
om sampling plan --stage shot_gen --units proj1:shot_gen,proj2:shot_gen [--seed 7] [--json]
om sampling record --unit proj1:shot_gen --severity P0 --reviewer kevin --batch-verdict passed [--stage shot_gen] [--day 2026-01-01] [--approver kevin] [--approval-batch-id batch_20261211_001] [--blind-note 单人固定清单盲检] [--review-seconds 95] [--json]
om sampling status [--stage shot_gen] [--json]
```

`--blind-note` 决定这条记录进不进缺陷率上界与漏检率分母；`--review-seconds` 决定它进不进 §9.5 的阅读时间中位数。

### 输出形态：`om sampling status` 默认是文本，`--json` 才是机器可读契约

`om sampling status` 默认输出**人类可读文本**；**机器可读契约是 `--json`**。

> 变更说明（CARD-T21）：此前实现忽略 `--json`、恒输出 JSON，本次修正为遵守该 flag —— 方向是把实现拉回
> CLI 参考里 `om sampling status [--stage STAGE] [--state-dir DIR] [--json]` 的约定（`--json` 可选 ⇒ 默认不是 JSON）。
> 这是**可观察的行为变更**：依赖「默认输出是 JSON」这一旧行为的外部脚本（管道给 `jq` 之类）需改为显式加 `--json`。
> 仓库内没有任何代码消费该命令的输出，故不影响仓库内流程。
>
> `om sampling plan` 与 `om sampling record` 目前仍恒输出 JSON（本次未改），需要脚本消费时直接用其输出即可。

## 存储

仓库状态，不在 `projects/`（Backlot 看板会把它当生产项目）：

```
.state/sampling/records.jsonl   append-only 审核记录（真相）
.state/sampling/plans.jsonl     append-only 每日抽样计划（含 seed，可复现）
```

两个文件都只追加，不改写、不删除；写入走 `lib.state_file.append_jsonl`，多会话并发抽样不会丢记录。
状态目录可用 `--state-dir` 或环境变量 `OPENMONTAGE_SAMPLING_STATE_DIR` 覆盖。

## 复现

抽样由 `random.Random(seed).sample` 产生：同一 seed + 同一单元集合 → 同一抽样结果。
不给 seed 时抽一个并写入计划记录，事后用该 seed 可复现同一抽样。
