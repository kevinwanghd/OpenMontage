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
  require_pricing: true          # CARD-T19：无法定价的付费调用默认拒绝（见 §7）
  pricing_exemptions: []         # CARD-T19：显式豁免清单，每项必须带 reason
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
| 定价闸（CARD-T19） | §7；`tests/lib/test_quota_gate.py`、`tests/contracts/test_quota_cli.py`、`tests/contracts/test_quota_wrapper.py` |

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


---

## 7. 定价闸：默认要求可定价 + 显式豁免清单（CARD-T19）

> 依据：PRD v1.19 §9.1 第 8 项（2026-12-11 用户确认，选项 B）。

### 7.1 问题与决策

89 个付费工具里有 **36 个拿不出单价**：竞价 / 实时报价模型（fal、FLUX 3）、
按账户套餐计价的会员与区域定价（PixVerse、HeyGen、MAI、Molica、Holopix）、
以及几个按控制台价计费的接口（DashScope ASR）。这类调用过去把预留记成 **$0**，
闸门看不出来，$20/天 的上限对它们**完全失效**——实测可定价覆盖只有 **59.6%**。

**决策（用户 2026-12-11 拍板）**：配额闸**默认要求可定价**。

| 情况 | 行为 |
|---|---|
| 付费工具能给出单价 | 正常预留、正常提交 |
| 付费工具拿不出单价 **且** 不在豁免清单 | **拒绝提交**：`paused_quota` / `reason: cost_unknown`，**不提交 provider、不写账本** |
| 付费工具拿不出单价 **且** 在豁免清单 | 放行，但在 `om quota status` / `om doctor` 里**显式可见**（工具名 + 豁免理由） |
| `billing_model == "local"` | 不受影响（负控） |

判定信号就是「拿不到价格」：

- **估算器抛异常**（报价必需类工具：需要实时报价 / 账户报价）→ 拿不到价格；
- **估算器给出 0**，而工具**自己算不出这个 0 的来由**（它声明「我的成本不可观测」，
  也没有实现自己的估算器）→ 拿不到价格；
- **估算器给出 0，但工具算得出**（声明的免费分支：促销价、已付费任务的取回；
  或工具自己实现了估算器并算出 0）→ **0 就是价格**，放行。

这条区分很重要：**0 只有在没人能解释它的时候才是盲区**。把它一律当成免费，
就会误杀「取回一个已经付过钱的视频」这种本来就免费的调用。

### 7.2 配置

```yaml
# config.yaml
budget:
  mode: cap
  total_usd: 20.00
  require_pricing: true          # 默认开启
  pricing_exemptions:             # 显式豁免清单
    - tool: pixverse_video
      reason: "PixVerse 按账户套餐计价，单部成本以真实账单核对（PRD §9.1-2）"
```

- `require_pricing` 默认 `true`（`lib/config_model.py` → `BudgetConfig`）。
- `pricing_exemptions` 的每一项**必须**同时有 `tool` 与 `reason`。
  **缺 `reason`（或写成空白）的配置在加载时被拒绝**：`OpenMontageConfig.load` 抛校验错误。
  闸门读到这种配置时：**只丢掉这份豁免清单**，`budget.mode` / `budget.total_usd`
  **照常生效**（$20/天 上限不会被一份笔误解除），并在 `om quota status` /
  `om doctor` 的 `policy.reason` 里写明「豁免清单被拒绝」。**豁免不生效 = 该工具照常被拒**
  （fail closed），所以它不会变成一个没人知道的预算洞。
- 仓库默认 `pricing_exemptions: []`：**上线前先用 `om doctor` 看清单，再逐个加豁免**
  （见 §7.5）。

### 7.3 生效值：状态文件 vs config

**只有运维自己的开关能盖住 config**：

1. 状态文件里的 `require_pricing` **是运维写的**（`om quota limit --require-pricing` /
   `--allow-unpriced` 会同时写一个 `require_pricing_set_by: operator` 标记）→ **状态文件赢**；
2. 其它情况 → **`config.yaml` 的 `budget.require_pricing`** 说了算；
3. 两边都没有 → 默认 `true`（开）。

这条规则解决两个坑：

- **旧状态文件**：升级前写下的 `require_pricing: false` 不是运维的选择（那时根本没有这个开关），
  它**不再**盖住 config 的 `true`——新默认在存量仓库里也能生效。
- **武装闸门不会把 config 冻住**：`activate_from_config` 只把日上限写进状态文件，
  不复制定价开关，所以之后改 `config.yaml` 立刻生效。

`pricing_exemptions` **只来自 `config.yaml`**：它是一份仓库级白名单，CLI 没有写入入口，
改了**立刻生效**（不需要重新武装状态文件，也不需要 `resume`）。

`om quota status --json` 会显示：

| 字段 | 位置 | 含义 |
|---|---|---|
| `require_pricing` | `pricing` 段（doctor 也在 `quota` 段里再给一份） | 当前**生效**的值 |
| `require_pricing_source` | 同上 | `state`（运维开关）/ `config`（配置文件）/ `default`——谁说了算 |
| `state_require_pricing` | `pricing` 段 | 状态文件里**原始**的值（可能是旧的默认值，不算数） |
| `config_require_pricing` | `pricing` 段 | `config.yaml` 里的值 |
| `require_pricing_mismatch` | `pricing` 段 | 运维开关与 config 不一致时为 `true`（运维开关赢） |
| `state_value` / `state_value_is_effective` / `config_value` / `mismatch` | `quota` 段（`om doctor --json`） | 同一件事的原始值与「是否算数」的标记 |

### 7.4 覆盖度：三个数字

`om quota status --json` 与 `om doctor --json` 的 `pricing` 段（`om quota status` 的文本输出
也会把同一段摘要打出来）：

| 字段 | 含义 |
|---|---|
| `priceable` | **能**给出单价的付费工具数 |
| `unpriceable` | **不能**给出单价的付费工具数 |
| `exempted` | 其中被豁免清单放行的数量 |
| `rejected` | 当前配置下**会被拒绝**的付费工具数 |
| `total_paid_tools` | 分母：注册表里的付费工具（`runtime in {api, hybrid}` 且 `billing_model != local`） |
| `coverage_pct` | `priceable / total_paid_tools` |
| `exemptions` | 豁免清单全文（工具名 + 理由 + 是否真的用得上） |
| `rejected_tools` | 当前配置下**会被拒绝**的付费工具清单（工具名 + 原因） |

当前实测（2026-12-11，注册表 89 个付费工具）：

```
priceable 53 / unpriceable 36 / exempted 0 / rejected 34   （可定价覆盖 59.55%）
```

- `rejected`（34）比 `unpriceable`（36）少两个：这两个工具**每一通电话都是免费的**
  （`agnes_video` 的促销价、`bailian_chat` 的免费额度），它们的 0 是**已知的价格**，
  所以不被拒。剩下的 34 个里有调用拿不到价格 → 会被拒（除非豁免）。
- 视频生成器大半落在不可定价的一侧（竞价模型 + 账户套餐定价）。

> **两个「覆盖率」不是一回事**：`tools/cost_coverage_audit.py` 报的是**成本可观测率**
> （调用结束后能不能看到花了多少，100%）；这里报的是**调用前可定价率**（提交前能不能
> 算出这次要花多少，59.55%）。PRD §9.1-8 引用的是后者。

### 7.5 迁移步骤：先看清单，再开跑

```powershell
# 1. 看当前配置下会被拒绝的付费工具清单（工具名 + 原因）
om doctor --json
om quota status --json

# 2. 逐个决定豁免谁：把真要用的工具写进 config.yaml 的 pricing_exemptions（每项带 reason）
#    ...
#    pricing_exemptions:
#      - tool: pixverse_video
#        reason: "PixVerse 按账户套餐计价，单部成本以真实账单核对"

# 3. 确认清单变短了（rejected 变小、exempted 变大），再开跑
om doctor --json

# 4. 运行中真被拒了，看当天的拒绝计数与原因
om quota status --json      # pricing_refusals_today
```

要点：

- **先加豁免、再开跑**。豁免是**按工具**的，不影响同 provider 的其它工具。
- 豁免理由要写「为什么这个工具拿不到价格、钱怎么核对」，不是「先放行」。
- 本仓库自己的流水线也会撞上：短剧流水线的 PixVerse（`pixverse_video`，按账户套餐计价）
  在拒绝清单里，MiniMax（`minimax_video`）能定价、不在清单里。跑生产前先按上面的步骤
  把 `pixverse_video` 写进豁免清单（理由写清「按账户套餐计价，单部成本以真实账单核对」）。

### 7.6 不变的行为（负控）

- `billing_model == "local"` 的工具**完全不受影响**：不花钱，没有定价问题。
- `budget.mode: warn` / `observe` 时**行为不变**：闸门不武装，定价要求也不生效
  （只有 `cap` 模式与已存在的状态文件会真的拦）。
- **已声明的免费分支不受影响**：促销价、免费额度、取回已付费任务——这些 0 是
  **已知的价格**，照常放行（`tools/provider_cost_extraction.py` → `ZERO_COST_BRANCHES`）。

### 7.7 已知边界

- 覆盖度按**代表调用**计算（从 input schema 推导的输入 + 时长提示）。
  某一次具体调用拿不到价格（例如时长缺失）同样会被拒（fail closed），
  但这类情况**不出现在清单里**——清单是「工具级」的判断。
- 定价拒绝是**按调用**的：它不写 provider 级持久暂停，所以加好豁免后**立即恢复**，
  不需要 `om quota resume`；provider 级持久暂停仍然只由余额阈值与日上限产生。
- 工具声明自己能报成本（`cost_reporting: provider`）时，它算出来的 0 被当作**价格**：
  闸门信工具的声明，但这类调用在账本里仍然是 $0 预留。
- **本项不替代真实账单核验**：它保证「不可定价的调用不能被静默当免费」，
  **不等于**解决单部成本核验——单部 ≤ $1.43 仍以**真实账单**为准（§2、PRD §9.1-2）。
