# 多会话运行手册（CARD-T10）

并发放在 **provider 侧**，本地状态始终只有一个写者。本文是操作者在一天里真正跑
多个会话时的规则与恢复步骤。

## 1. 边界

- 一个仓库状态根（`projects/`）只有一个 **writer lease** 持有者；只有持有者可以
  写 checkpoint、manifest、artifact 落盘与 job ledger。
- 多个会话可以同时等待 provider（提交、轮询、下载），这一段不持有 lease。
- provider 调用前的意图先写入提交账本；已 `submitted` / `unknown` 的 job 不会被
  第二次提交，必须先 reconcile。

## 2. 启动并发会话

1. 每个会话使用独立的 `om agent-run --watch` 或独立进程；不要在同一会话里再开
   线程池去写状态。
2. 会话数量 `sessions` 是 provider 并发上限，不是本地写并发；建议从 2–4 开始，
   按 provider 的并发配额调整。
3. 先用 `om quota status` 确认花费闸门与余额；`disk gate` 见 `om retention status`。
4. 需要人工控制时，用 `om quota pause --reason ...` 暂停新提交；已提交的 job 仍然
   会被轮询完成，不会被丢弃。

## 3. 失败与恢复

| 现象 | 含义 | 动作 |
|---|---|---|
| `WriterBusy` | 另一个会话持有 writer lease | 等它释放；不要 kill 持锁进程以外的会话 |
| 提交后超时/断连 | `unknown`，可能已计费 | 先 reconcile 该 job；不得直接重提 |
| provider 轮询 429 | 已提交，仍在排队 | `retry_safe=False`，继续轮询，不要重新提交 |
| 会话进程被杀 | OS 释放 lease | 下一个会话可接管；未完成 job 仍是 `unknown`，需 reconcile |
| 磁盘 90% | disk gate 暂停新提交 | `om retention plan` → `apply --execute`，或 `om retention resume` |

恢复顺序：**先看账本，再决定是否重提**。`om ledger reconcile` 用于把 provider 侧
的真实状态写回；`unknown` 在 reconcile 之前一直保持不可重提。

## 4. 不变量

- 本地写入永远在 lease 内完成；provider 提交/轮询在 lease 外。
- 同一 job 的提交意图先于付费调用写入账本。
- 失败分类与 `submission_state` 共同决定 `retry_safe`；缺失状态按 `unknown`。
- 多会话不会因为并发而重复计费：重复指纹会被提交账本拒绝。