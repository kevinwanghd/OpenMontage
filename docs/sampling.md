# 抽样审核口径（CARD-T16）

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
om sampling record --unit proj1:shot_gen --severity P0 --reviewer kevin --batch-verdict passed [--stage shot_gen] [--day 2026-01-01] [--json]
om sampling status [--stage shot_gen] [--json]
```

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
