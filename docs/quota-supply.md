# 配额供给方案（CARD-T06b）

> 依据：PRD v1.16 §9.1 第 7 项细则（2026-12-11 用户确认）。
> 本文是**供给侧**的约定与操作手册；闸门机制本身见
> [`docs/shortdrama-cli-reference.md` 第 21 节](shortdrama-cli-reference.md#21-om-quota配额硬闸card-t06a)
> 与 `lib/quota_gate.py`。
> **升级到 `cap` 之前请先读 [§6 迁移说明](#6-迁移说明warn--cap)**：这是有意的行为变更，
> 会把“只告警”变成“真拦截”。

## 1. 供给方式：按量计费为主 + 1 个备用 key

- **主账户**：按量计费（pay-as-you-go），余额承担日常消耗，是唯一的日常供给来源。
- **备用 key**：同一供应商的**第二把 key**，只在下面三种情况下**手动切换**：
  1. 主 key 当日额度耗尽（余额不足 / 429 限流）；
  2. 主 key 被限流，需要错开；
  3. 主 key 鉴权失效（401 / 配额被回收）。
- **多账户方案暂不启用**：不做自动轮换、不做多账号并行。
- **不做自动充值 / 自动购买**：充值是人的动作，本方案不代劳。

### 切换备用 key 的硬约束

- 备用 key 与主 key 的消耗计入**同一日账本**、受**同一个 `budget.total_usd`** 约束。
  换 key 不刷新额度、不重置日上限。
- **切换 key 不得触发已提交任务的重投。** 已提交的 provider 任务（拿到 task id 的）
  继续在原 key 上轮询/取回；换 key 只影响**之后新发起**的提交。
  沿用既有 `retry_safe` 语义：判定“是否可重投”看 `failure_kind` × `submission_state`，
  不看当前用的是哪把 key。详见 `lib/retry_safety.py` 与
  [`docs/multi-session-runbook.md`](multi-session-runbook.md)。
- 备用 key 是**切换窗口储备**，额度要求 ≥ **一集**的实际账单成本（按 $1.15 估约 $1.15），
  不承担整日供给。
- 切换动作要在当日账本里留痕：`om quota record` 补记切换前的消耗，
  `om quota status` 核对当日已用量。

## 2. 日预算上限：$20/天

仓库配置即闸门：

```yaml
# config.yaml
budget:
  mode: cap                      # cap = 上限真的生效
  total_usd: 20.00               # 日预算上限 $20/天
  reserve_pct: 0.10              # 重试 / 收尾留存
  single_action_approval_usd: 0.50
  require_approval_for_new_paid_tool: true
```

- `mode: cap` 让 `budget.total_usd` 变成**真实上限**：首次使用付费工具时，
  状态文件 `.state/quota/quota_state.json` 自动写出并开始计数
  （写在 YAML 里的上限若不生效，就不是上限）。
- 换算：`reserve_pct`（10%）留给重试与收尾，实际可提交预算 ≈ $18/天。
- 月度口径：$20/天 × 30 ≈ **$600/月上限**；按 §8 基线（14 部/天 × $1.15 ≈ $16.1/天）
  预期实际支出 ≈ $480/月。总花费随产出增长是**预期且已接受**的。

### 一致性约束：单部成本必须 ≤ $1.43

供给能力按**美元流量**评估（点数渠道不参与，见 §4）：

```
14 部/天 × 单部实测账单成本 ≤ $20/天
⇒ 单部成本 ≤ $20 ÷ 14 ≈ $1.43
```

- 基线 $1.15/部 → 14 部/天 ≈ **$16.1/天**，留约 **24%** 余量覆盖重试与探测。
- **实测单部成本升破 $1.43，14/天 即不可达**：必须回调吞吐目标或降本，
  并把新的单部成本写回本节。
- 校准口径：以**真实账单**为准（`om quota status` 的 `spent_usd` 与 provider 账单对账），
  不是以 `estimate_cost` 的预估为准。

## 3. 80% 告警 / 100% 暂停

| 用量 | 行为 | 恢复方式 |
|---|---|---|
| < 80% | 正常放行，无事件 | — |
| ≥ 80% | 写入一条 `quota_warning` 事件（`reason: daily_limit_80pct`），日志 `warning` 一次；**放行判定不变** | 自动（同一天只写一次，跨天重置） |
| = 100% | T06a 自动 `paused_quota`：拒绝新的付费提交 | **必须显式** `om quota resume` |

- 告警阈值常量：`lib/quota_gate.py` → `WARN_USAGE_PCT = 0.80`。
- 告警事件：写进状态文件的 `events`，每条含
  `{"type": "quota_warning", "reason": "daily_limit_80pct", "at": ..., "spent_usd": ..., "daily_limit_usd": ...}`；
  同一天只写一次，跨天（UTC 自然日）重置。
- 告警是**观测**，不是判定：80% 的告警不影响放行，也不解除暂停。
- `om quota status --json` 显示 `usage_pct`（当日已用百分比，保留 2 位）与
  `warning_threshold_pct`（80）；没有上限时 `usage_pct` 为 `null`。
- 花费窗口按 **UTC 自然日**重置；**暂停信号不会自行解除**，跨天也一样。

### 恢复命令

```powershell
# 看当前用量与暂停状态（含 usage_pct）
om quota status --json

# 100% 暂停后：先确认暂停原因，再显式恢复
om quota status --json            # 看 paused / paused.reason
om quota resume --json            # 解全局暂停与所有 provider 级暂停

# 只解某个 provider 的暂停（全局暂停不动）
om quota resume --provider pixverse --json

# 改上限（例：临时提额，仍受同一日账本约束）
om quota limit --daily-usd 24 --json

# 换备用 key 前后核对当日已用量
om quota status --json
om quota record --provider pixverse --cost-usd 1.15 --json
```

> 恢复顺序永远是：**先解决原因（提额 / 换 key / 等到下一个 UTC 自然日）→ 再 `om quota resume`**。
> 只 `resume` 不解决原因，闸门会立刻再次暂停。

## 4. Molica / 灵力点数渠道：忽略

- 2026-12-11 用户拍板：**Molica / 灵力点数渠道不再作为供给判据**，可以忽略。
- 因此「36,400 点/天」与「点↔USD 换算」**不是**本卡的验收项；本卡只按真实账单
  校准单部 USD 成本。
- 供给容量只看**美元流量**：按量计费主账户没有点数日限额，真正的日上限就是
  **$20/天预算闸**。
- 会员制工具的点数余额仍会记进闸门的 provider 维度（`om quota balance`，
  余额低于阈值会暂停该 provider），但它**不影响 USD 日上限**的判定，也不参与
  §2 的一致性约束。

## 5. 验收对照（PRD §9.1 第 7 项落地动作）

| 验收项 | 落点 |
|---|---|
| 容量证明 | §2 一致性约束：14 × 单部成本 ≤ $20/天 ⇒ 单部 ≤ $1.43 |
| 80% / 100% 行为 | §3；`tests/lib/test_quota_gate.py`（80% 首次告警、同日不重复、跨天重置、不影响 100% 暂停、`usage_pct`） |
| 备用 key 演练 | §1 切换约束 + §3 恢复命令；切换不重投已提交任务 |
| 配置落地 | `config.yaml`：`budget.mode: cap`、`budget.total_usd: 20.00` |

---

## 6. 迁移说明（warn → cap）

**这是有意的行为变更。** 仓库默认配置从 `budget.mode: warn` + `total_usd: 10.00`
改为 `budget.mode: cap` + `total_usd: 20.00`（PRD v1.16 §9.1 第 7 项，2026-12-11
用户确认）。依赖旧默认的工作流会被**突然硬限制**——所以下面几条必须先读。

### 6.1 变的是什么

| | 旧默认 | 新默认 |
|---|---|---|
| `budget.mode` | `warn` | `cap` |
| `budget.total_usd` | `10.00` | `20.00` |
| 实际拦截强度 | **0**——`total_usd` 只是账面数字，超了只 `logging.warning` 一次，**任何付费提交照常放行** | **1**——`total_usd` 是硬上限，超了**拒绝提交** |
| 付费工具路径 | 每进程告警一次“当日上限没有被执行” | 闸门先判后提交：不允许就不连 provider、不写提交账本 |
| `om quota status` | `active: false`，`policy.reason` 说明“上限未生效” | `active: true`，`policy.mode: "cap"` |
| 80% 告警 | 无 | 写一条 `quota_warning` 事件 + 日志告警（同一天一次） |

一句话：**旧默认是“记账不管”，新默认是“记账并且真拦”。** 上限数字反而从
$10 提到了 $20，所以担心的不是“额度变小”，而是**额度开始生效**。

### 6.2 cap 下超限会发生什么

- 当日花费达到上限时，闸门**自动暂停**：`om quota check` 返回
  `{"status": "paused_quota", ...}`，退出码 `5`；付费工具的调用变成一次正常的
  工具失败（`failure_kind: "quota_paused"`），**不提交、不记账**。
- 暂停**不会自行解除**：跨 UTC 自然日也不会。恢复必须**显式**：

```powershell
om quota status --json     # 先看 paused / paused.reason / usage_pct
om quota resume --json     # 解全局暂停与所有 provider 级暂停
```

- 只 `resume` 不解决原因，闸门会立刻再次暂停。顺序永远是
  **先解决原因（提额 / 换备用 key / 等下一个 UTC 自然日）→ 再 `resume`**。
- 80% 告警是**观测**，不是判定：它不拦你，也不解除暂停（见 §3）。

### 6.3 升级后首次运行前，先检查这两处

1. **`.state/quota/quota_state.json`（状态文件）**
   - 文件**不存在** → cap 模式会在第一次用付费工具时自动创建，并写入
     `daily_limit_usd: 20.00`。**这一步之前不会拦任何东西**，可以先跑
     `om quota status --json` 确认 `active: true`、`daily_limit_usd: 20.0`。
   - 文件**已存在** → 闸门以**状态文件里自己的 `daily_limit_usd`** 为准，
     `config.yaml` 的 `total_usd` **不会覆盖它**（`activate_from_config` 只在
     状态文件不存在时写入）。所以旧状态文件里若留着 `10.0`、`null` 或别的数，
     要手动对齐：

     ```powershell
     om quota status --json                        # 看状态文件里的真实上限
     om quota limit --daily-usd 20 --json          # 把它对齐到 $20
     ```

     （`daily_limit_usd: null` 表示**没有 USD 日上限**——闸门本身是活的
     （provider 余额阈值等仍会暂停），但不按花费拦。）

   - 状态文件里若还留着 `paused` / `provider_pauses`，**换配置不会清掉它**：
     暂停信号不会自行解除，需要显式 `om quota resume`（或按 §6.2 的顺序处理）。
2. **当日已用预算**
   - `om quota status --json` 的 `spent_usd` / `usage_pct` 是**今天已经花掉的**，
     它直接决定还剩多少可用额度。升级当天若已有大额消耗，先按 §6.2 提额或
     `resume`，再继续排产。

```powershell
# 升级后第一条命令：看真实生效的上限、当日已用、是否有暂停
om quota status --json
om doctor --json        # 同一份信息，含 quota 段
```

### 6.4 如何退回 `warn`（不拦截）

```yaml
# config.yaml
budget:
  mode: warn            # 回到“只告警不拦截”
  total_usd: 20.00      # 数字保留，仍作为账面参考
```

- 改回 `warn` 后，**没有状态文件**时闸门不生效：付费工具路径恢复成每进程告警一次
  “当日上限没有被执行”，`om quota status` 回到 `active: false`。
- **但 `warn` 不会让一个已存在的状态文件失效**：状态文件在，闸门就按状态文件里的
  上限继续拦。要真正退回“不拦截”，必须把状态文件移走：

```powershell
# 仅在明确要退回“完全不拦”时执行
Move-Item .state/quota/quota_state.json .state/quota/quota_state.json.bak
om quota status --json     # 确认 active: false
```

- 退回 `warn` 是**降级安全**的动作，不是回到旧默认：旧默认还带 `total_usd: 10.00`，
  退回时保留 `20.00` 只影响账面参考。

### 6.5 谁受影响

- **依赖“超限也照跑”的流水线**：升级后会真的被拦，尤其是长批次/批量生成。
  先按 §2 的单部成本口径估一下当日总量，确认 ≤ $20 再开跑。
- **无人值守的定时任务**：它们没有人在 `om quota resume` 旁边——cap 下超限就是
  停在那里等人。排产时按 §6.3 先看 `usage_pct`。
- **CI / 共享环境**：`cap` 是仓库默认，任何跑在这个仓库里的付费调用都受同一个
  日账本约束。测试会话已隔离自己的账本（`tests/conftest.py`），不会消耗真实预算。
- **多会话并行**：同一份状态文件就是同一本账——并行会话共享同一个 $20/天，
  见 [`docs/multi-session-runbook.md`](multi-session-runbook.md)。

