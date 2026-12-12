# Short-drama CLI Reference（`om`）

本文档由 `shortdrama/cli.py` 的实际 `--help` 输出整理，覆盖 M0 的完整命令文法。
命令、参数与退出码**以运行时代码为准**；契约测试
`tests/contracts/test_shortdrama_docs.py` 会逐项核对本文件与
`shortdrama.cli.build_parser()`、`shortdrama.errors` 是否一致。

- 入口：`om`（`setup.py` 的 `console_scripts`）
- 等价入口：`python -m shortdrama`（未安装 console script 时）
- 入口模块：`shortdrama/cli.py:main`
- M0 承诺：**只读/写本地文件，零外部 API 调用**

---

## 1. 全局选项

```
usage: om [-h] [--projects-dir PROJECTS_DIR] [--bindings-dir BINDINGS_DIR]
          [--verbose] {review,doctor,profile,demo,serve} ...
```

| 选项 | 作用 | 默认 |
|---|---|---|
| `-h`, `--help` | 打印帮助 | — |
| `--projects-dir PROJECTS_DIR` | 项目根目录 | `OPENMONTAGE_PROJECTS_DIR`，否则仓库根 `projects/` |
| `--bindings-dir BINDINGS_DIR` | bindings 根目录（profile/decision_log） | 仓库根 `bindings/` |
| `--verbose` | 输出绝对媒体路径（`review watch` 的 `media_path`） | 关闭 |

注意：

- 全局选项**必须写在子命令之前**：`om --projects-dir ./p review list`。
- `--json` 不是全局选项，每个叶子子命令各自定义，写在子命令之后。
- `--verbose` 只影响 `review watch` 的媒体路径展示；默认不暴露绝对路径。

---

## 2. 命令总览

```
om review list      [--episode EPISODE] [--stage STAGE] [--priority PRIORITY] [--stale] [--json]
om review show      review_id [--json]
om review decide    review_id --action ACTION [--candidate CANDIDATE] [--reason REASON]
                    [--note NOTE] [--prompt-patch PROMPT_PATCH] [--override]
                    [--evidence EVIDENCE] [--candidate-version CANDIDATE_VERSION]
                    [--yes] [--dry-run] [--json]
om review policy    episode [--mode {all,sampled}] [--ratio RATIO] [--json]
om review batch     --episode EPISODE [--dry-run] [--json]
om review undo      review_id --reason REASON [--json]
om review watch     episode --stage {assembly,delivery} [--verify]
                    [--watched-seconds WATCHED_SECONDS] [--json]
om review stats     [--episode EPISODE] [--json]
om doctor           [--profile PROFILE] [--json]
om profile list     [--json]
om profile use      name [--yes] [--json]
om demo             [--mock] [--json]
om demo             --real --approve-live --budget-usd BUDGET [--profile PROFILE]
                    [--stop-after STAGE] [--start-at STAGE] [--without-keyframes]
                    [--max-item-cost-cny CNY] [--dry-run-cost] [--json]
om checkpoint approve --project P --stage STAGE [--note TEXT] [--json]
om checkpoint approve --batch BATCH_ID [--state-dir DIR] [--json]
om batch create     --stage STAGE --items p1:stage,p2:stage --approver WHO
                    [--batch-id ID] [--state-dir DIR] [--json]
om ledger reconcile --project P --episode E --entry-id ID --state free|billed [--note TEXT] [--json]
om accept          [project] [--derived-from PLAN_ID] [--json]
om qa               --project P [--stage S] [--episode E] [--json]
om plan             [--project PROJECT] [--episode EPISODE] [--profile PROFILE] [--json]
om lesson capture   --reason-code CODE --stage STAGE --evidence TEXT
                    [--enforcement {soft,hard}] [--fix TEXT] [--regression TEXT]
                    [--predicate-kind KIND] [--fixture PATH] [--root ROOT] [--json]
om lesson list      [--path PATH] [--json]
om factory          [--interval SECONDS] [--watch-checkpoints] [--once] [--count N]
                    [--duration SECONDS] [--project ID] [--stage STAGE] [--reason TEXT]
                    [--state-dir PATH] [--json]
om agent-run        --watch [--interval SECONDS] [--once] [--max-events N]
                    [--duration SECONDS] [--state-dir PATH] [--json]
om quota status     [--provider PROVIDER] [--json]
om quota check      [--provider PROVIDER] [--cost-usd USD] [--json]
om quota limit      --daily-usd USD [--currency CUR] [--clear] [--require-pricing]
                    [--allow-unpriced] [--json]
om quota balance    --provider PROVIDER [--set-balance N] [--threshold N] [--unit UNIT]
                    [--json]
om quota resume     [--provider PROVIDER] [--json]
om quota pause      [--reason REASON] [--provider PROVIDER] [--json]
om quota record     --provider PROVIDER [--tool TOOL] [--cost-usd USD] [--points N]
                    [--entry-state {completed,unknown,failed}] [--failure-kind KIND]
                    [--json]
om provider health  [--json]
om brief add        [TITLE] [--from FILE] [--priority P0|P1|P2] [--topic T] [--state-dir DIR] [--json]
om brief list       [--state S] [--priority P] [--limit N] [--json]
om brief next       [--peek] [--only-priority P0,P1] [--owner ID] [--json]
om brief update     ID [--to queued|running|done|dropped] [--priority P] [--note TEXT] [--reason R] [--json]
om brief status     [--json]
om brief rebuild    [--json]
om sampling plan    --stage STAGE --units U1,U2,... [--seed N] [--state-dir DIR] [--json]
om sampling record  --unit UNIT [--severity P0|P1|P2]... --reviewer NAME
                    --batch-verdict {passed,rejected} [--stage STAGE] [--day YYYY-MM-DD]
                    [--state-dir DIR] [--json]
om sampling status  [--stage STAGE] [--state-dir DIR] [--json]
om serve            [--host HOST] [--port PORT] [--allow-remote] [--auth-token TOKEN]
                    [--projects-dir PROJECTS_DIR] [--json]
```

### `om serve`

同源启动 §10 API 与静态审核台（UI-11）：`http://127.0.0.1:8765/review-console/`。
只监听 loopback；`--allow-remote` 必须同时给 `--auth-token`（UI-02）。
`om serve` 是长驻进程，Ctrl+C 退出（退出码 130）。

### `om demo --real` 的人工前置条件

`--real` 只负责生成阶段。创作阶段（idea/beat_map/script/scene_plan）由
director skill 产出 artifact 后，必须已有 **completed + human_approved**
checkpoint；否则驱动在任何付费调用之前暂停（`BATCH_PRECONDITION_FAILED`，
`context.review_required=true`）。这就是"先审剧本和脚本、再生成"的门。

---

## 3. 退出码

`shortdrama/errors.py` 把错误码映射为稳定的 CLI 退出码：

| 退出码 | 含义 | 触发 |
|---|---|---|
| `0` | 成功 | 命令完成且结果正常 |
| `1` | 内部错误 | `INTERNAL_ERROR`（意外异常，带 `trace`） |
| `2` | 用法 / 校验 / 未找到 | 其余错误码（`VALIDATION_ERROR`、`REVIEW_NOT_FOUND`、`BATCH_PRECONDITION_FAILED` 等） |
| `3` | 没有待办 | `NOTHING_PENDING`；`review list` 空队列；`review watch` 无成片 |
| `4` | 过期或被阻塞 | `STALE_REVIEW`；`om doctor` 返回 `BLOCKED` |
| `5` | 预算阻断 | `BUDGET_EXCEEDED`；`om quota check` 返回 `paused_quota` |
| `130` | 操作员中断 | `KeyboardInterrupt` |

`argparse` 自身的参数错误（未知参数、缺少必填参数、非法 `choices`）直接以 `2` 退出。

---

## 4. `--json` 契约

### 4.1 成功

`--json` 把该命令的结果文档写到 **stdout**，结构由命令决定，例如：

- `review list` → `{items, count, policy}`
- `review show` → `{item, decision, stale}`
- `review decide` → `{review_id, project, episode, stage, slot, candidate_version, review_version, decision, created_at, idempotent_replay}`
- `review policy` → `{mode, detail_ratio, face_sim_threshold, sampling_salt}`
- `review batch` → `{ok, dry_run, checked, pending, stale, missing, not_in_episode, errors}`
- `review undo` → `{review_id, undone, event}`
- `review watch` → `{episode_id, stage, state, duration_s, shots, media_url?, version?, verified?}`
- `review stats` → `{scope, episodes, review, total_shots, shot_states}` 或 `{episode_id, review, total_shots, shot_states}`
- `doctor` → `{status, profile, reasons, degradation, cost_comparison}`
- `profile list` → `{active, profiles}`
- `profile use` → `{active, previous?, changed, decision_id?}`
- `demo --mock` → `{mock, project_id, episode_id, episode_dir, created_manifest, seeded_items, external_api_calls, next}`

### 4.2 失败：§10.3 错误信封

失败时 JSON 信封写到 **stderr**（stdout 不输出成功文档），并返回上表的退出码：

```json
{
  "code": "MISSING_REASON_CODE",
  "what": "reject was submitted without a reason_code",
  "fix": "retry with --reason CODE (API: reason_code)",
  "recovery": "fix-then-retry",
  "side_effects": "none",
  "context": { "review_id": "r_demo_reaction", "stage": "shot_gen" },
  "trace": "..."
}
```

- `trace` **只在意外失败（`INTERNAL_ERROR`）时出现**。
- 不带 `--json` 时，同一信封以人类可读的多行文本写到 stderr。
- 字段语义与全部错误码见 [shortdrama-error-codes.md](shortdrama-error-codes.md)。

---

## 5. 非交互模式与确认门

CLI 从不假设同意：

| 场景 | 交互式 TTY | 非交互（管道/CI/`-c`） |
|---|---|---|
| `review decide` 的 `reject` / `send-back` / `edit-prompt` | 询问 `[y/N]` | 必须 `--yes`，否则 `VALIDATION_ERROR` + 退出码 2 |
| `profile use` 切换活动 profile | 询问 `[y/N]` | 必须 `--yes`，否则 `VALIDATION_ERROR` + 退出码 2 |
| 其他只读命令 | 不需要确认 | 不需要确认 |

`--dry-run` 只存在于 `review decide` 与 `review batch`：

- `review decide --dry-run`：在临时 `ReviewStore` 上用真实 `decide()` 校验，不写真实日志；
- `review batch --dry-run`：把 `dry_run` 回显为 `true`。batch 本身只做前置条件检查，不写决策。

---

## 6. `om review list`

```
usage: om review list [-h] [--episode EPISODE] [--stage STAGE]
                      [--priority PRIORITY] [--stale] [--json]
```

列出待审项。默认只列未决项；`--stale` 改为列出“决策落在已被替换的
`candidate_version` 上”的项。

| 参数 | 说明 |
|---|---|
| `--episode EPISODE` | 只看某集 |
| `--stage STAGE` | 只看某阶段（`shot_gen`、`keyframe`、`assembly` 等） |
| `--priority PRIORITY` | 只匹配该优先级（`0` must-view / `1` recommended / `2` skippable） |
| `--stale` | 列过期决策，而不是待审项 |
| `--json` | 机器可读输出 |

退出码：有结果 `0`，空队列 `3`。

```powershell
om review list --episode ep01 --json
om review list --stale --json
```

---

## 7. `om review show`

```
usage: om review show [-h] [--json] review_id
```

返回单项的 `item`、`decision` 与 `stale`。`review_id` 不存在时返回
`REVIEW_NOT_FOUND`（退出码 2）。

```powershell
om review show r_demo_hook --json
```

---

## 8. `om review decide`

```
usage: om review decide [-h] --action ACTION [--candidate CANDIDATE]
                        [--reason REASON] [--note NOTE]
                        [--prompt-patch PROMPT_PATCH] [--override]
                        [--evidence EVIDENCE]
                        [--candidate-version CANDIDATE_VERSION] [--yes]
                        [--dry-run] [--json]
                        review_id
```

六个规范动作：`accept`、`reject`、`pick_variant`、`edit_prompt`、`send_back`、`skip`。
CLI 同时接受连字符拼写（`pick-variant`、`edit-prompt`、`send-back`），内部统一归一化。

| 参数 | 必填 | 说明 |
|---|---|---|
| `review_id` | 是 | 位置参数 |
| `--action ACTION` | 是 | `accept|reject|pick-variant|edit-prompt|send-back|skip` |
| `--candidate CANDIDATE` | `pick_variant` 必填 | 必须是 `item.candidates[]` 中的值 |
| `--reason REASON` | `reject` 必填 | 规范原因码；必须适用于该阶段 |
| `--note NOTE` | 否 | 自由文本备注 |
| `--prompt-patch PROMPT_PATCH` | 否 | `edit_prompt` 的提示词补丁 |
| `--override` | 否 | 人工解决 `UNKNOWN` |
| `--evidence EVIDENCE` | 与 `--override` 同时必填 | 谁/何时/看到什么 |
| `--candidate-version CANDIDATE_VERSION` | 否 | 过期检查的目标版本；不匹配返回 `STALE_REVIEW` |
| `--yes` | 有代价动作必填（非交互） | 确认 `reject`/`send-back`/`edit-prompt` |
| `--dry-run` | 否 | 只校验，不落盘 |
| `--json` | 否 | 机器可读输出 |

校验顺序（与 `lib.review.ReviewStore.decide` 一致）：

1. 动作是否属于六动作 → `INVALID_ACTION`
2. `reject` 是否有原因码 → `MISSING_REASON_CODE`
3. 原因码是否在规范目录 → `UNKNOWN_REASON_CODE`
4. 原因码是否适用于该阶段 → `REASON_CODE_NOT_APPLICABLE`
5. `pick_variant` 的候选是否存在 → `INVALID_CANDIDATE`
6. `override` 是否带证据 → `OVERRIDE_EVIDENCE_REQUIRED`
7. `candidate_version` 是否过期 → `STALE_REVIEW`
8. 有代价动作是否确认 → `VALIDATION_ERROR`（非交互缺 `--yes`）

```powershell
om review decide r_demo_hook --action accept --yes --json
om review decide r_demo_reaction --action reject --reason MOTION_WRONG --yes
om review decide r_demo_hook --action pick-variant --candidate sh_001_v2.mp4 --yes
om review decide r_demo_hook --action accept --dry-run --json
```

---

## 9. `om review policy`

```
usage: om review policy [-h] [--mode {all,sampled}] [--ratio RATIO] [--json]
                        episode
```

读取或更新某集的审核策略。不带 `--mode`/`--ratio` 时只打印当前策略。

| 参数 | 说明 |
|---|---|
| `episode` | 位置参数，剧集 id |
| `--mode {all,sampled}` | `all` 全量审核；`sampled` 按比例抽检 |
| `--ratio RATIO` | 抽检比例，取值 `0..1`（如 `0.35`） |
| `--json` | 机器可读输出 |

策略持久化在 `projects/<project>/<episode>/episode_manifest.json` 的
`review_policy` 字段（`mode`、`detail_ratio`、`face_sim_threshold`、`sampling_salt`）。
改比例只改变队列长度，不重新生成任何素材。

```powershell
om review policy ep01
om review policy ep01 --mode all
om review policy ep01 --mode sampled --ratio 0.5 --json
```

---

## 10. `om review batch`

```
usage: om review batch [-h] --episode EPISODE [--dry-run] [--json]
```

REV-07 批量**前置条件检查**（不写决策）。返回：

```json
{
  "ok": true,
  "dry_run": true,
  "checked": ["r_demo_reaction"],
  "pending": ["r_demo_reaction"],
  "stale": [],
  "missing": [],
  "not_in_episode": [],
  "errors": []
}
```

- `pending`：仍未决策的项；
- `stale`：决策基于旧 `candidate_version`；
- `missing`：`review_id` 不存在；
- `not_in_episode`：项属于别的剧集；
- `errors`：每项一个 §10.3 信封。

退出码：全部通过 `0`；否则取第一个错误的退出码（例如 `NOTHING_PENDING` → `3`、
`STALE_REVIEW` → `4`、`REVIEW_NOT_FOUND` → `2`）。

```powershell
om review batch --episode ep01 --dry-run --json
```

---

## 11. `om review undo`

```
usage: om review undo [-h] --reason REASON [--json] review_id
```

REV-13 补偿：向 `reviews.jsonl` **追加**一条 `event_type: "undo"` 记录（`supersedes`
指向原 `review_id`），当前有效决策变为空，该项回到待审状态；历史决策**不被改写**。

`--reason` 必填。

```powershell
om review undo r_demo_hook --reason "picked wrong candidate" --json
```

---

## 12. `om review watch`

```
usage: om review watch [-h] --stage {assembly,delivery} [--verify]
                       [--watched-seconds WATCHED_SECONDS] [--json]
                       episode
```

REV-11 整片观看面。

| 参数 | 说明 |
|---|---|
| `episode` | 位置参数 |
| `--stage {assembly,delivery}` | 必填；只有这两个阶段有整片观看 |
| `--verify` | 记录一条 `full_watch` 决策（绑定当前媒体 sha256） |
| `--watched-seconds WATCHED_SECONDS` | 操作员声称的观看秒数；`--verify` 时必须 ≥ `duration_s` |
| `--json` | 机器可读输出 |

媒体发现顺序：`media/final.mp4` → `renders/final.mp4` → `media/assembly.mp4` →
`media/delivery.mp4` → `media/*.mp4` / `renders/*.mp4` 中最新者。

不带 `--verify`：只报告 `state`（`ready` / `not-generated`）、`shots`、`version`
（sha256）与 `media_url`；有媒体退出 `0`，无媒体退出 `3`。

带 `--verify` 的前置条件：

1. 必须有成片媒体，否则 `MEDIA_NOT_FOUND`（`do-X-first`）；
2. 所有镜头状态必须是 `accepted` / `assembled` / `skipped`，否则
   `BATCH_PRECONDITION_FAILED`；
3. `--watched-seconds` 若提供，必须 ≥ `duration_s`，否则 `VALIDATION_ERROR`；
4. 成功后写入 `review_id = fw:<episode>:<stage>` 的 `full_watch` 决策；
   同一媒体版本重复执行返回 `already_verified: true`（幂等）。

```powershell
om review watch ep01 --stage assembly --json
om review watch ep01 --stage assembly --verify --watched-seconds 30 --json
```

---

## 13. `om review stats`

```
usage: om review stats [-h] [--episode EPISODE] [--json]
```

- 带 `--episode`：返回该集统计；
- 不带：聚合所有集，`scope: "all"`，并列出 `episodes[]`。

字段包含 `total_items`、`decided`、`pending`、`action_distribution`、
`reason_code_distribution`、`first_pass_accept_rate`；EpisodeLog 有镜头事件时还会
给出 `total_shots` 与 `shot_states`。

```powershell
om review stats --episode ep01 --json
om review stats --json
```

---

## 14. `om doctor`

```
usage: om doctor [-h] [--profile PROFILE] [--json]
```

X-13 三态体检：`GREEN` / `DEGRADED` / `BLOCKED`。

| 参数 | 说明 |
|---|---|
| `--profile PROFILE` | 指定 profile；默认取 `bindings/model_bindings.yaml` 的 `active_profile` |
| `--json` | 机器可读输出 |

`BLOCKED` 时退出码为 `4`，其余 `0`。doctor 只读本地 registry、profile 与
`account_state.yaml`，不发网络请求。

```powershell
om doctor --json
om doctor --profile tiktok-draft --json
```

---

## 15. `om profile list` / `om profile use`

```
usage: om profile list [-h] [--json]
usage: om profile use [-h] [--yes] [--json] name
```

- `profile list`：列出 `bindings/profiles/*.yaml` 与当前 `active`；
- `profile use <name>`：校验 profile 存在后，改写
  `bindings/model_bindings.yaml` 的 `active_profile`，并向
  `bindings/decision_log.json` 追加一条 `provider_selection` 决策。

非交互模式必须 `--yes`；已经是活动 profile 时不写盘，返回 `changed: false`。

```powershell
om profile list --json
om profile use seedance --yes --json
```

---

## 16. `om demo`

```
usage: om demo [-h] [--mock] [--json]
```

NFR-12 零 API hello-world。

| 参数 | 说明 |
|---|---|
| `--mock` | M0 **必填**；真实生成属于 M1 |
| `--json` | 机器可读输出 |

不带 `--mock` 返回 `VALIDATION_ERROR` 与退出码 `2`。成功时写入
`projects/demo/ep01/` 并确保两个 demo 审核项存在，`external_api_calls` 恒为 `0`。

```powershell
om demo --mock --json
```

---

## 17. `om checkpoint approve`

```
usage: om checkpoint approve [-h] [--project PROJECT] [--stage STAGE] [--batch BATCH_ID]
                             [--state-dir STATE_DIR] [--note NOTE] [--json]
```

把生成阶段写下的 `awaiting_human` 检查点推进为 `completed` + `human_approved=True`。
用于自动审片通过后由 agent 推进，不需要人工逐项确认。

`--batch` 与 `--project/--stage` **互斥**：批量批准只给 `--batch`（不需要
`--project/--stage`），单条批准必须同时给 `--project` 和 `--stage`（缺任一即报
`VALIDATION_ERROR`，退出码 2）。

### `om checkpoint approve --batch`（批量批准，T15b）

一次人工决定批准同一 stage 的多个检查点（1-5 个）。先由 `om batch create` 声明批次，
再由 `om checkpoint approve --batch <batch_id>` 应用：

- 写入前先**只读预检**全部条目（检查点存在、stage 匹配、可读、schema 合法）；
- 全部预检通过后逐个写入 `completed` + `human_approved=True` + `approval_ref`；
- 任一写入失败 → 回滚本批次已写文件到写入前内容并报错（**不允许部分成功**）；
- 成功后向批次首个项目追加 `category: "batch_approval"` 的 `decision_log` 条目；
- 重复提交同一批次是幂等 no-op；同 `batch_id` 不同内容直接拒绝；
- **人类守卫**：`OM_FACTORY_CONTEXT` 存在时（工厂/守护进程上下文）一律拒绝。

```powershell
om batch create --stage shot_gen --items ep01:shot_gen,ep02:shot_gen --approver kevin --json
om checkpoint approve --batch batch-1a2b3c4d5e6f --json
```

## 17.1 `om batch create`

```
usage: om batch create [-h] --stage STAGE --items ITEMS --approver APPROVER
                       [--batch-id BATCH_ID] [--state-dir STATE_DIR] [--json]
```

声明一个批次清单（`{batch_id, stage, items[], approver, created_at}`），存放在
`.state/approvals/<batch_id>.json`。校验：1-5 个条目、条目唯一、所有条目同一 stage
（条目格式 `<project_id>:<stage>`）、approver 非空。同 `batch_id` 重复声明是幂等 no-op；
同 `batch_id` 不同内容拒绝。

**人类守卫**：`OM_FACTORY_CONTEXT` 存在时（工厂/守护进程上下文）一律拒绝。

## 18. `om ledger reconcile`

```
usage: om ledger reconcile [-h] --project P --episode E --entry-id ID --state free|billed [--note NOTE] [--force] [--json]
```

provider 拒绝或崩溃后账本进入 `reconcile`；结算该条目后才能继续真实运行。只允许结算
`unknown` 条目，非 `unknown` 需 `--force`。

## 19. `om qa`

```
usage: om qa [-h] --project PROJECT [--stage {keyframe,shot_gen,assembly,delivery}] [--episode EPISODE] [--json]
```

自动审片门禁：确定性检查（画幅、时长、对白音轨、字幕时长、连续性引用）加审片 agent
持久化的 `artifacts/qa_visual.json`。`passed=false` 时退出码 `1`，driver 在
`shot_gen` / `assembly` 后自动调用同一套检查。

```powershell
om qa --project the-voicemail-m1 --stage shot_gen --json
```

---

## 20. `om accept`

```
usage: om accept [-h] [project] [--backfill] [--derived-from DERIVED_FROM] [--json]
```

把通过 `accepted-v1` 谓词的项目写入 append-only 验收账本
`projects/_acceptance/ledger.jsonl`（CARD-T04 / PRD §1.2）。

- 谓词 `accepted-v1`（冻结）：有 render（`renders/` 递归，`.mp4/.mov/.webm/.mkv`，
  `final.*` 优先）、`compose` 检查点为 `completed`；若存在 `publish` 检查点，
  则必须 `completed` 且 `human_approved: true`。谓词只有一份实现
  （`lib/acceptance_ledger.evaluate`），基线脚本直接引用它。
- 幂等键：`sha256(project_id + render_sha256 + predicate_version)`。重复验收同一
  渲染不产生第二条记录，返回 `status: already-accepted`。
- `--backfill`：**已禁用**，执行即报错退出（exit 2）。PRD §1.2 决定不做历史回填
  ——历史数字冻结为文档值，账本从新项目开始累积，新旧账本窗口不得混算；
  保留该参数只为给出明确错误，没有 `--force` 逃生口。
- `--derived-from`：记录变体的来源 plan id；缺省读 `project.json` 的
  `derived_from`，都没有则记 `null`。基线按血缘根去重计 `accepted`，并单独报
  `accepted_deliverables`。
- `accepted_at` 取谓词成立的证据时间（publish 批准 > compose 完成 > render mtime），
  不用“现在”，否则回填会把历史接受全部压到今天、账本窗口随即塌缩。
- `project` 只能是 projects 根下的目录名：绝对路径、`..`、符号链接越界一律拒绝；
  `project.json` 声明的 `project_id` 必须等于目录名。
- 账本只追加、不改写；并发写入由文件锁串行化（`filelock`，无该依赖时退回
  `O_EXCL` 锁），读路径用同一把锁。文件末尾的半行（写入进程被 kill）会被容忍并在
  下次写入时修复：尾行必须是一条**完整合法的条目**（必填字段齐全、幂等键与内容
  自洽），JSON 合法但字段缺失/幂等键不符的尾行同样会被截断，不会被补成永久损坏行。
  重复的幂等键按首次记录命中，都不算损坏。
- 账本损坏时报错退出，**不回退磁盘扫描**。
- 账本目录以 `_` 开头，Backlot 看板会跳过它。

```powershell
om accept the-voicemail-m1 --json
```

`scripts/throughput_baseline.py` 读账本：吞吐窗口取账本 `accepted_at` 的
min/max（canonical），同时并排给出磁盘 events 窗口的同一组数字；磁盘上已满足
谓词却不在账本里的项目会让账本判为“不完整”，此时 `accepted_per_day` 报 `null`、
`ledger_complete=false`、stderr 告警、退出码 3。

完备性口径（P1-A）：

- `missing_in_ledger` 只统计**终态 accepted 且非 probe** 的项目——终态指该
  pipeline manifest 没有 publish 阶段，或 publish checkpoint 已存在
  （completed / awaiting_human）；
- 还在制品（manifest 有 publish 阶段但还没有 publish checkpoint）的项目计入
  `pending_accept`，单列、不阻塞；
- probe（probes-v1）未入账只计入 `probes not in ledger`，不阻塞；
- `project.json` 的 `project_id` 与目录名不一致的项目计入 `project id mismatch`，
  同样不阻塞；
- 没有 `pipeline_type`、或 manifest 读不出来的项目无法证明“终态”，计入
  `unknown finality`，**阻塞**（退出码 3），不得当作在制品放过。

派生指标（active/tool/cost per accepted）的分母是**实测总体**
（`metric_population`：仍在磁盘上的 accepted 项目，每个血缘根一个代表），与分子
同总体；冻结的 accepted 计数仍是北极星。

`production` 按条目里记录的 `probe_version` 取对应的冻结 probe 名单判定，不用
当前名单追溯改写历史。
---

## 21. `om quota`（配额硬闸，CARD-T06a）

```
usage: om quota status     [--provider PROVIDER] [--json]
usage: om quota check      [--provider PROVIDER] [--cost-usd USD] [--json]
usage: om quota limit      [--daily-usd USD] [--currency CUR] [--clear] [--require-pricing] [--allow-unpriced] [--json]
usage: om quota balance    --provider PROVIDER [--set-balance N] [--threshold N] [--unit UNIT] [--json]
usage: om quota resume     [--provider PROVIDER] [--json]
usage: om quota pause      [--reason REASON] [--provider PROVIDER] [--json]
usage: om quota record     --provider PROVIDER [--tool TOOL] [--cost-usd USD] [--points N] [--entry-state {completed,unknown,failed}] [--failure-kind KIND] [--json]
```

配额闸门把三件事变成一个可判定的结论：**每日花费上限**、**unknown 预留计入**、
**provider 点数余额低于阈值**。状态文件默认在 `.state/quota/quota_state.json`，
可用环境变量 `OPENMONTAGE_QUOTA_STATE` 改到别处——**CLI 与付费工具读的是同一个文件**，
所以不要用只对单条命令生效的临时路径（那样闸门只存在于报表里，工具不会真的被拦）。

**没有状态文件时谁说了算**：`config.yaml` → `budget.mode`。

- `cap`：闸门**从配置自动激活**——`budget.total_usd` 就是当天的上限，首次使用付费
  工具时自动写出状态文件。一条写在 YAML 里的上限若不生效，就不是上限。
- `warn` / `observe`：闸门不生效，付费工具路径会 `logging.warning` 一次（进程内去重）
  说明“当日上限没有被执行”。`om quota status` 与 `om doctor` 都会明确报
  `active: false` 与原因。

**两条容易误读的规则**：

- 花费窗口按 **UTC 自然日**重置——新的一天，当日上限重新开始；
- **pause 信号不会自行解除**——跨天也不会自动放行，必须显式 `om quota resume`。

- `om quota check` 不花钱、不提交，只回答"能不能再发起一次付费提交"。
  允许时退出码 `0`，被闸门挡住时输出 `{"status": "paused_quota", ...}` 并以退出码 `5` 结束。
- 超限会**自动暂停**（`paused_quota`），此后所有检查都返回暂停，直到有人**显式**
  `om quota resume`；暂停不会因为跨天或时间流逝自行解除。
- 余额低于阈值的暂停只影响该 provider；每日上限与手动暂停是全局的。
  `om quota resume --provider P` 只解该 provider 的暂停（全局暂停不动），
  `om quota resume`（不带 provider）解全局暂停与所有 provider 级暂停。
- `unknown` 提交按**全额预留**计入当日花费（provider 可能已经计费），
  `failed` 提交释放预留。`om quota status --provider P` 给出该 provider 的
  余额、阈值、当日点数消耗与花费。
- 付费工具在 `tools/base_tool.py` 的执行包装里**先过闸门再连 provider**：
  闸门暂停时既不提交也不写提交账本。会员制 provider（如 molica）会把
  自己的点数余额回写给闸门，余额因此不会过期。
- 报价（`dry_run`）与缓存命中不是提交：不预留、不计花费，也不会因为闸门
  暂停而被拦。
- provider 无法给这次调用定价时（估算器抛报价异常，或给出 0——**0 不是价格**），
  该次提交按 0 计入并标记为 `unpriced`；`om quota status` 会报出
  `unpriced_submissions_today`（上限盖不住它）。
- **定价闸默认要求可定价（CARD-T19）**：`budget.require_pricing` 默认 `true`——
  拿不出单价的付费调用会被**拒绝提交**（`paused_quota` / `reason: cost_unknown`），
  **不提交 provider、不写账本**。要放行就在 `config.yaml` 的
  `budget.pricing_exemptions` 里**按工具**显式豁免（每项必须带 `reason`；
  缺 `reason` 的清单在加载时被拒绝——豁免不生效，工具照常被拒，日上限照常生效）。
  `om quota status` / `om doctor` 的 `pricing` 段给出可定价覆盖度
  （`priceable` / `unpriceable` / `exempted`）与
  **当前配置下会被拒绝的付费工具清单**（工具名 + 原因）。
  生效优先级与迁移步骤见 [`docs/quota-supply.md` §7](quota-supply.md)。
- **80% 告警（CARD-T06b）**：当日用量达到上限的 80% 时写一条 `quota_warning`
  事件（`reason: daily_limit_80pct`）并记一次日志告警；同一天只写一次，
  跨天重置。**告警不影响放行判定**——它只是提醒，100% 时仍由闸门自动暂停。
  `om quota status --json` 的 `usage_pct` 是当日已用百分比（保留 2 位，
  没有上限时为 `null`），`warning_threshold_pct` 恒为 `80`。

供给侧方案（按量主账户 + 1 个备用 key、$20/天上限、单部成本 ≤$1.43 的一致性约束、
备用 key 切换不重投已提交任务）见 [`docs/quota-supply.md`](quota-supply.md)。

```powershell
om quota limit --daily-usd 20 --json
om quota balance --provider pixverse --set-balance 2775 --threshold 500 --unit points --json
om quota check --provider pixverse --cost-usd 1.15 --json
om quota status --json          # 含 active / policy.reason / usage_pct
om doctor --json                # 含 quota 段（active / 当日上限 / pause）
```

## 22. `om factory`（CARD-T08 唤醒事件源）

```
usage: om factory [-h] [--interval SECONDS] [--watch-checkpoints] [--once]
                   [--count N] [--duration SECONDS] [--project ID] [--stage STAGE]
                   [--reason TEXT] [--state-dir PATH] [--json]
```

常驻时钟的**发射端**：只发唤醒事件，不写检查点、不调生成工具、不判断该不该推进
（推进策略留在 agent/技能层）。事件落点 `.state/factory/events.jsonl`（不在
`projects/` 下，Backlot 不会把它当项目），每行一个 JSON 对象，字段固定为
`{id, ts, project_id, stage, checkpoint_ts, reason}`。

| 参数 | 作用 |
|---|---|
| `--interval SECONDS` | 固定间隔发一次 tick（必须 > 0） |
| `--watch-checkpoints` | 检查点时间戳变化时发事件；不带 `--interval` 时只扫一轮就退出 |
| `--once` | 发一次就退出（等价于 `--interval` 模式的一拍） |
| `--count N` | 发满 N 条后退出 |
| `--duration SECONDS` | 跑够 N 秒后退出 |
| `--project` / `--stage` | tick 事件指向的 project / stage（缺省为 `*`） |
| `--reason TEXT` | 覆盖事件里的 `reason` |
| `--state-dir PATH` | 唤醒日志目录（默认 `.state/factory`） |

事件 id 按追加顺序单调递增（`evt_000000001`），并发写事件走跨进程锁 +
`O_APPEND`，不会丢事件也不会串行。

```powershell
om factory --interval 60 --json
om --projects-dir ./projects factory --watch-checkpoints --json
```

**人类守卫（T15b）**：本命令入口会把 `OM_FACTORY_CONTEXT=1` 写入**进程环境**
（因此本次运行派生的子进程也继承），用于禁止守护进程代替人做批量批准
（`om batch create` / `om checkpoint approve --batch` 在该变量存在时一律拒绝）。
`om agent-run --watch` 同样在入口设置该变量。

## 23. `om agent-run --watch`（CARD-T09 唤醒消费端）

```
usage: om agent-run [-h] [--watch] [--interval SECONDS] [--once] [--max-events N]
                     [--duration SECONDS] [--state-dir PATH] [--json]
```

常驻时钟的**消费端**：轮询 `.state/factory/events.jsonl`，按幂等键
`sha256(project_id + ":" + stage + ":" + checkpoint_ts)` 消费。同一键只推进一次——
位点 `.state/factory/consumer_offset.json` 保存 `last_event_id` 与最近 1000 个已处理
键，并在交给 agent 之前落盘，所以重复投递不会产生第二次阶段推进。启动时从
`last_event_id` 回放；漏发的事件从 `events.jsonl` 补齐。

| 参数 | 作用 |
|---|---|
| `--watch` | 必填。轮询模式（默认间隔 60 秒，验收要求 ≤5 分钟） |
| `--interval SECONDS` | 轮询间隔 |
| `--once` | 扫一轮就退出 |
| `--max-events N` | 消费满 N 条后退出 |
| `--duration SECONDS` | 跑够 N 秒后退出 |
| `--state-dir PATH` | 唤醒日志目录（默认 `.state/factory`） |

消费端只负责“把唤醒交出去”，不选阶段、不推进流水线、不调用生成工具。`--json` 下
每个交付一行 JSON（newline-delimited），最后一行是本轮汇总
`{delivered, duplicates, skipped, last_event_id, offset_path}`。

```powershell
om agent-run --watch --interval 30 --json
om agent-run --watch --once --json

---

## 24. `om retention`（保留策略与归档，CARD-T17）

```
usage: om retention plan    [--retention-days DAYS] [--delete-ratio R] [--archive-dir DIR] [--json]
usage: om retention apply   [--execute] [--yes] [--retention-days DAYS] [--delete-ratio R] [--archive-dir DIR] [--json]
usage: om retention status  [--refresh] [--json]
usage: om retention check   [--json]
usage: om retention pause   [--reason REASON] [--json]
usage: om retention resume  [--json]
usage: om retention restore PROJECT [--json]
```

保留策略让 14 部/天 的磁盘占用可持续：超出保留窗口（默认 90 天）的单元**移入归档层**
（默认 `projects/_archive/`，可配置到另一块盘），不做不可逆删除。

- `plan` 只扫描并报告会归档什么；`apply` 默认是 **dry run**，必须 `--execute`
  才真正移动，批量移动还要 `--yes`。
- 被其他单元 artifact/checkpoint 引用的文件**受保护**，其所属单元不会被归档；
  归档后 accepted 账本不变（账本只读，模块从不改写它）。
- 每次 keep/archive 决策连同引用计数写入 append-only 的
  `projects/_retention/decisions.jsonl`。
- `restore PROJECT` 把归档单元移回 `projects/`，用于误归档恢复。
- 磁盘 80% 触发告警，90% 暂停**新的付费提交**（`tools/base_tool.py` 在执行包装里
  先过磁盘闸门再连 provider）；`om retention status` 显示压力、策略与闸门状态，
  `check` 回答"现在能否发起新的付费提交"，`pause` / `resume` 手动控制。
- 策略在 `config.yaml → retention`：`retention_days`、`delete_ratio`、
  `archive_mode`（move/copy）、`archive_dir`、`warn_disk_percent`、
  `pause_disk_percent`、`disk_gate_mode`（enforce/warn/observe）。

```powershell
om retention plan --json
om retention apply --execute --yes --json
om retention status --refresh --json
om retention restore ep01 --json
```

---

---

## 26. `om provider health`（provider 健康度，CARD-T12）

```
usage: om provider health [--json]
```

按 provider 统计最近 **7 天**、最多 **50 次**已完成调用的成功率与连续失败数；
成功率达阈值以下（默认 80%，至少 5 次调用）或连续失败 3 次时标记为 `open`。
视频选择器会把 `open` 的 provider 降权到健康候选之后；当健康数据改变了原本的
第一选择时，会向项目的 `decision_log` 写一条 `provider_selection` 记录。
所有候选都 `open` 时保留评分最高者并记录 `all_open`，流水线不会因账本难看而停摆。

```powershell
om provider health --json

---

## 27. `om brief`（brief 队列，CARD-T15c）

```
usage: om brief add    [TITLE] [--from FILE] [--priority P0|P1|P2] [--topic T]
                       [--summary S] [--tags A,B] [--state-dir DIR] [--json]
usage: om brief list   [--state S] [--priority P] [--limit N] [--json]
usage: om brief next   [--peek] [--only-priority P0,P1] [--owner ID] [--json]
usage: om brief update ID [--to queued|running|done|dropped] [--priority P]
                       [--note TEXT] [--reason R] [--owner ID] [--json]
usage: om brief status [--json]
usage: om brief rebuild [--json]
```

- 来源：手工录入，或 `--from` 导入选题库（JSON/JSONL）；热点源接口预留但不接外部付费 API。
- 去重：标题/主题哈希；与近 30 天已发布重复则拒绝，拒绝写入 append-only 记录，`status` 可按原因统计。
- 优先级：P0–P2；P0 有每日上限（`--p0-limit` 或 `OM_BRIEF_P0_DAILY_LIMIT`），超限的 P0 留在 `queued` 并标记 `p0_deferred`，不会丢弃。
- 状态机：`queued → running → done / dropped`；非法迁移拒绝，`dropped` 必须带原因。
- `next` 只发放可运行 brief 并标记 `running`，不推进流水线、不写 checkpoint；空队列/积压/今日 P0 用量由 `status` 可见。
- 队列状态在 `.state/brief`（可用 `--state-dir` 覆盖），日志 append-only，快照可由 `rebuild` 重建。

```powershell
om brief add "The voicemail that should not exist" --priority P1 --topic mystery --json
om brief next --only-priority P0,P1 --json
om brief status --json
```

---

## 28. `om sampling`（抽样审核，CARD-T16）

```
usage: om sampling plan   --stage STAGE --units U1,U2,... [--seed N]
                          [--state-dir DIR] [--json]
usage: om sampling record --unit UNIT [--severity P0|P1|P2]... --reviewer NAME
                          --batch-verdict {passed,rejected} [--stage STAGE]
                          [--day YYYY-MM-DD] [--approver NAME]
                          [--approval-batch-id BATCH_ID] [--blind-note TEXT]
                          [--review-seconds SECONDS] [--state-dir DIR] [--json]
usage: om sampling status [--stage STAGE] [--state-dir DIR] [--json]
```

- 抽样单元 = 审批单元 id（`<project_id>:<stage>`）；接口只认字符串，不依赖任何上游实现。
- 每日抽样数 `min(U, max(4, ceil(5% × U)))`；`--seed` 决定抽样，可复现（未给 seed 时抽一个并记录）。
- 只有 P0/P1 计入缺陷；P2 只记录，不进缺陷率与漏检率。
- 记录 append-only 落在 `.state/sampling/records.jsonl`（计划在 `plans.jsonl`），可用 `--state-dir` 覆盖。
- 连续 3 个抽样批出现 P0/P1 → 该 stage 转全检；连续 3 个抽样批 0 个 P0/P1 → 解除。
- 0 个 P0/P1 时漏检率返回 `null`（不可估计），**不得**读作零漏检或达标；缺陷率上界按 rule of three 给 `3/n`，
  n=60 且 0 缺陷时为 `0.05`。
- **盲检门（CARD-T21）**：`--blind-note` 为空的记录不进缺陷率上界与漏检率分母；被排除的条数在
  `excluded_no_blind_note` / `excluded_note` 里显式给出，上界按排除后的 `n` 计算（更紧，不是更松）。
  升级前写入的旧记录没有 `blind_note`，一律视为「无盲检声明」而被排除（**不回填**），
  因此既有记录的统计结果会变；要恢复效力只能新增带 `blind_note` 的记录。
- **§9.5 复核条款（CARD-T21）**：`--review-seconds` 按 stage 统计连续 2 周（UTC 自然日）的中位数；
  样本 < 5 条或窗口 < 2 周 → 报「数据不足」不判定；中位数 > 1.5 min → 报「需要重开 §9.5」
  并给出按 r=2 min 重算的容量（5 门 2.80 h/天、9 门 5.07 h/天）。提示不等于自动改 `r`。
- **输出形态**：`om sampling status` 默认输出**人类可读文本**，**机器可读契约是 `--json`**。
  此前实现忽略 `--json` 恒输出 JSON，本次修正（CARD-T21）；依赖该旧行为的外部脚本需改用 `--json`。
- 本命令只产出数字，**不做审批决定**。

```powershell
om sampling plan --stage shot_gen --units proj1:shot_gen,proj2:shot_gen --seed 7 --json
om sampling record --unit proj1:shot_gen --severity P0 --reviewer kevin --batch-verdict passed --json
om sampling status --stage shot_gen --json
```

口径详见 [`docs/sampling.md`](./sampling.md)。

---

## 29. Windows 说明

- PowerShell 中直接调用 `om` 需要先激活 venv 或把 `Scripts` 加进 PATH；否则用
  `.\.venv\Scripts\python.exe -m shortdrama ...`。
- CLI 在输出边界对无法编码的字符做 `errors="replace"` 降级，GBK 控制台不会崩溃；
  需要稳定输出时优先 `--json`。
- 路径参数用正斜杠或反斜杠均可；本仓库内部统一按 `Path` 处理。