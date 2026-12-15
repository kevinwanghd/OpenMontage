# 决策记录

这里记录**用户亲口定下**的长期约定。Agent 动手前先读；定过的事不再重复问。

## 2026-12-12 独立质检 agent 必须进常规流程（用户定）

- 用户原话：**「以后质检agent应该加到常规的视频制作流程里面」**。
- 由来：本会话中用户连着抓出 4 个作者自审没发现的问题（图片质量、音色、字幕与音频不同步、内容价值点太少）。作者与审稿人是同一个模型时，会不自觉替自己的作品辩护——**自审不能当门**。
- 硬性规则（立即生效，不等 manifest 改动）：
  1. **交付给用户之前，必须有一个独立 agent 质检过成片。** 独立 = 全新上下文、不知道作者意图、brief 里不得包含作者的自我评价。
  2. **脚本质检优先于渲染。** 脚本阶段先过独立质检，再去生成素材和渲染——避免把 13 分钟渲染和用户等待浪费在会被推翻的选题上。
  3. **阻塞项清零才能推进/交付**；建议项记录但不阻塞。
  4. **阻塞项改完后必须重新派独立质检复核**，不得由作者自证"已改好"。
  5. **降级必须显式**：独立 agent 不可用时，交付时必须标注「未经独立质检」并告知用户，不得默默降级为自审。
- 质检 brief 的写法（首次实践见 `projects/parents-1988/qa_brief.md`）：只给事实与文件路径，不给评价；明写「不要替作者辩护」「只写问题，不写鼓励」「找不到问题就明说未发现」；限定只读权限（可抽帧、不可改文件、不可重渲、不可花钱）。
- **实现状态（2026-12-12 已完成）**：PRD `docs/prd-qa-gate.md` 与需求卡 `E:\ClaudeCode\01_设计方案\openmontage-qa-gate-requirement-cards.md` 均已确认并落地：
  - `skills/meta/qa-gate.md`（质检标准集 + brief 模板 + 派发协议 + 降级规则）
  - `schemas/artifacts/qa_report.schema.json`（canonical 报告格式）
  - `lib/checkpoint.py` 的 **QA GATE VIOLATION**（读 verdict/blockers，不判内容）
  - `pipeline_defs/animated-explainer.yaml` 声明 `qa_gate_stages: {script: qa_report_script, compose: qa_report_compose}`
  - `tools/qa/frame_sweep.py`（机械抽帧清单扫描，已注册为工具）
  - `tests/contracts/test_qa_gate.py`（12 个契约测试）

## 2026-12-12 项目目录只保留资产与成品（用户定）

- 用户原话：**「所有的视频只保留资产和成品，过程文件都可以删除了」**。
- 规则（每个视频项目通用）：
  - **保留**：`assets/`（成片实际引用的素材）、`renders/`（每个 episode 的终稿）、`artifacts/`（canonical 产物、QA 报告、决策日志、发布物料）、`history/`、`checkpoint_*.json`、`project.json`、`decision_log.json`、`events.jsonl`
  - **删除**：构建脚本（项目根的 `*.py`）、brief 草稿、探针/试听/对齐临时目录、抽帧与快照、合成工作区（`hyperframes*/`）、中间渲染版本、`_raw`/`_ref`/候选素材
  - **必须保留**（丢了不可逆）：`project.json`、`decision_log.json` / `decision_log.jsonl`、`events.jsonl`、全部 `checkpoint_*.json`、项目级 `*.md`（`art-direction.md` / `README.md` / `STORYBOARD.md` / `SCRIPT.md` / `DESIGN.md`）、合成入口源码（`index.tsx`）、`artifacts/`（含 canonical 产物、QA 报告、`deleted_manifest.json` 删除记账）
  - **唯一副本默认先移走，不删**（用户 2026-12-13 追加）：任何"只有这一份"的东西——源码（`index.tsx` / `public/` / `scripts/` / `hyperframes/` / 装配脚本）、设计文档、决策日志、导出成片（`renders/export/`）——清理时**先移入 `artifacts/_source/`**，只有确认是重复件或可再生产物才删。理由：删掉之后就再也重做不了那个项目（源码没了 = 片子只能看不能改）。
  - **Agent 必须先判断再执行**：用户给的是规则，遇到"规则与唯一副本冲突"的情况，**先把冲突摆出来让用户裁定**，不得自行扩大删除范围；批量清理前必须逐项目 dry-run 并核对文件名，而不是跑完脚本再看结果。
- 工具：`tools/project/cleanup_project.py`（**先 `--dry-run`**，再执行）。它按「renders 引用的资产」判定保留，不靠文件名猜。
- 合成源码要留一份到 `artifacts/composition*/index.html`——否则删掉工作区后就无法复现。
- 踩过的坑（已修）：
  1. 第一版把过程目录名写成含 `audio`，误删了真实资产目录 `assets/audio/`。**process 目录名不得包含 audio / images / music / publish。**
  2. 白名单没覆盖项目级审计/设计文件，清理老项目时删掉了 `decision_log.jsonl`、`art-direction.md`、`README.md`、`index.tsx` 等 17 个文件。`projects/` 从未入库，**删了不可恢复**。白名单已补齐（见上），且工具现在会在删除前把清单写进 `artifacts/deleted_manifest.json` 记账。
  3. 没有 `asset_manifest.json` 的老项目无法判定"哪些素材被用到"→ 工具改为**保守保留全部素材**（否则会误删整个 assets/）。

## 2026-12-12 成片不得出现任何 AI 声明字样（用户定）

- 用户原话：**「以后生成的视频里面不要有"AI生成示意"字样，写成规则」**。
- 规则：**成片画面里不出现「AI生成示意」「AI复原」「画面由AI生成」等任何 AI 声明/水印/角标。** 包括但不限于：角标、片尾字幕、画面内文字、贴纸。
- 适用范围：所有流水线、所有成片（含样片）。已落地：第 2 期《两代人的怕》的角标已移除，重渲为 `renders/liangdai-ep1-v8.mp4`。
- **披露的位置（待用户最终确认）**：建议放在**发布文案 / 置顶评论**里，而不是画面上——画面去掉声明是为了质感，披露是为了不让观众误以为是真实家庭老照片。**若用户明确不要在文案里提，则按用户执行，但"观众可能误认为真实史料"的风险已知会由用户承担。**
- 推论：**质检 agent 不得再把"缺少 AI 声明"列为问题或建议项**；`skills/meta/qa-gate.md` 的标准集与 brief 模板已同步此规则。

## 2026-12-12 质检两轮制（用户确认采纳）

- 用户原话：**「同意」**（针对"两轮制采纳吗？"与"需求卡确认"）。
- **第 1 轮 · 脚本轮：必须派独立 agent**（与作者不同模型、全新上下文、brief 不含作者自评），产物 `artifacts/qa_report_script.json`，`reviewer` 形如 `independent-agent:codex`，**必须带 dispatch_id**。blockers 非空 → 阶段不得 completed。改完必须**重新派一轮独立 agent** 复核，不得由作者自证。
- **第 2 轮 · 成片轮：跑机械扫描** `tools/qa/frame_sweep.py`（黑帧 / 空白底卡 / 场景交界 / cue 是否触发 / 音画互相关 / 技术参数），产物 `artifacts/qa_report_compose.json`，`reviewer` = `mechanical-sweep`。有 blocker → 成片不得交付。
- **分工依据**（六轮实测）：第 1–2 轮抓到的是方向/事实层问题（数据无出处、清单不同框、报告发布年份说错）——**只有独立 agent 能抓**；第 3–6 轮抓到的是渲染层问题（黑帧、跨栏、断词、cue 绑错词）——**脚本更快更全**。
- **降级**：独立 agent 不可用时不得用作者自审顶替；阶段不得推进；交付时标注「未经独立质检」并写 `decision_log`（`category: fallback_decision`）。
- **QA 模型轮换（用户确认采纳）**：**固定一个质检模型也会形成它自己的盲区**——本次 Codex 轮就漏掉了「cue 绑错词」与「空卡闪现」，最后由机械扫描抓出。因此规则为：**脚本轮派独立 agent，模型在 `claude` / `codex` 之间轮换，每 3–4 条片或每 6–8 轮必须换一次**。挑选命令：`python tools/qa/pick_qa_model.py --author-model <作者模型>`（状态记在 `.state/qa_rotation.json`）；实际使用的模型必须写进 `qa_report_<stage>.json` 的 `reviewer` 字段（`independent-agent:<model>`）并记入 `decision_log`。
- **作者自审（`skills/meta/reviewer.md`）降级为"自检"**，不再承担门禁职责。

## 2026-12-12 视频一律不烧字幕（用户定）

- 用户原话：**「为了以后视频不出问题，我建议视频里以后就不要加字幕了，直接放音频。这样文字和音频不一致，别人也看不出来。」**
- 落地：**成片不再烧录字幕轨**。关键信息只以**画面元素**（数字卡、收据、显影字卡）呈现，且这些元素必须**按词级时间轴**入场（见下条）。
- 派生规则（写脚本/剪辑时必须遵守）：
  1. 旁白里的数字、专名不要只靠字幕承载，必须有对应的画面文字；画面文字与旁白**不得是同一句话**（要么画面给数字、旁白讲句子，要么反过来）。
  2. 画面文字的入场时刻 = 那个词被说出来的时刻，**不得手填秒数**。
  3. 字幕文件仍可生成（`artifacts/subtitles.ass`）作为存档与无障碍备用，但**默认不烧进成片**。
- 已知代价：静音观看者会失去旁白信息。缓解办法是第 1、2 条——画面上保留关键数字与结论。

## 2026-12-12 画面文字必须词级对齐（用户反馈后定的工程规则）

- 由来：用户发现**视频上的字幕/文字与音频对不上**。实测：音频在成片里的位置与计划**偏差 0.00 秒**（逐段互相关验证），**问题出在画面元素是按手填秒数淡入的**（例：「58万」实际在 8.37s 才说出来，卡片却在 6.28s 就冒出来，差 2 秒）。
- 规则：任何与旁白对应的画面元素，其入场时刻必须由 **TTS 词级边界**推导（TTS 返回的 `sentences[].words[]` / edge-tts 的 `WordBoundary`），**禁止手填偏移**。做法见 `projects/parents-1988/resync_cues.py`（生成 `artifacts/cue_map.json`）→ `build_composition.py` 按 cue map 排入场。
- 自检：渲染后必须做 **逐段互相关**（源音频 vs 成片音频），确认偏差 ≈ 0；并抽帧核对关键文字出现时刻。

## 2026-12-12 默认配音 = 豆包「刘飞」音色（zh_male_liufei_uranus_bigtts）

- 用户原话：**「记住我这个选择，以后默认都是刘飞」**。
- 指的是**豆包（火山引擎）TTS 的音色 `zh_male_liufei_uranus_bigtts`，模型 `seed-tts-2.0`**，不是配音演员刘飞的声音、也不是别的平台的近似音色。
- 由来：用户《黄仁勋》视频（`projects/huang-renxun-second-ouster` 的 v9_liufei 版，2026-12-05）与《流感谣言》项目（`projects/cold-snap-flu-rumors`，2026-12-07）都用这把声音，已成系列统一音色。
- 落地：`.env` 的 `DOUBAO_SPEECH_VOICE_TYPE` 已改为 `zh_male_liufei_uranus_bigtts`——`doubao_tts` 工具不传 `voice_id` 时就用它，因此**所有新项目默认就是刘飞**，不用每次再问。
- 选型口径（以后选 TTS 时的优先级）：
  1. 豆包 `zh_male_liufei_uranus_bigtts`（默认，用户已定）
  2. 用户未明确反对且豆包不可用时，先给试听再换（edge-tts / MiniMax speech-02），**不得默默换音色**
- 已知阻塞（2026-12-12）：当前 `.env` 里的 `DOUBAO_SPEECH_API_KEY` 已无豆包语音合成授权，调用返回 `55000000 requested resource not granted`；最后一次成功合成是 2026-12-07 10:02，而 `.env` 修改时间是 12-07 11:11，高度疑似换 key 导致。**恢复方式：换一把有授权的 key，或在火山引擎控制台给当前 key 重新开通语音合成（seed-tts-2.0 / 大模型音色）**。恢复前不得用别的音色冒充"刘飞"。
- 相关：语速默认 `speech_rate=+10`（与《黄仁勋》《流感谣言》两片的既成效果一致）；字幕时间轴用豆包返回的 `sentences[].words[]`，不要按字数估。

## 2026-11-15 合并权归 AgentGate

- AgentGate gate 是唯一合并权威：治理检查（mr-validate / risk-scan / secret-scan / test-check）、仓库 CI（`auto_merge.ci_workflows`）、AI 审查（`auto_merge.ai_review`）、人工审批四道门都在这里。
- agent-autoloop 只做外围自动化（早报、巡检、issue 跟进、通知），不再承担合并；其交付规则已 pause。
- critical 路径（`governance.config.yml`、`.github/workflows/**`、`AGENTS.md` 等）由人决定，bot 不自动合并。

## 2026-11-15 AI 审查的边界

- 审查只报会出错的问题（逻辑、安全、数据、契约），不报风格。
- 纯文档改动（`docs/*.md` 与根 README）免 AI 审查，且免审视为满足（`review=pass`），不设「skip 即放行」的旁路。
- 例外：`protected_paths` 里的文档（本文件、`declined.md`、`AGENT_GUIDE.md` 等）虽同样跳过 AI 审查，但必须经过 gate 的人工审批环节，bot 不会自动合并。
- 审查 fail-closed：模型或密钥不可用时不放行，宁可挡住。

## 2026-11-15 草稿与送审

- 草稿 PR 不跑 AI 审查、不等 CI；转正式（ready_for_review）后整轮重跑。
- 何时送审由人或 Agent 判断，不做 push 即开 PR。

## 2026-11-15 no-mistakes 不采用

- 评估过 `no-mistakes`（本地 git 代理门禁：review/test/document 三阶段后放行 push），结论是**不接入流程**。
- 理由三条：本地门可被绕过（push 路径不受控）；职责与 AgentGate 重叠（合并权威已统一到 gate）；成本不划算（一次试跑 45 分钟仍未走完 document 阶段）。
- 二进制保留在本机，随时可再评估；不进 CI、不进推送链路。

## 2026-11-16 公开窗口与安全开关

- 私有仓库 Actions 分钟额度用尽后，OpenMontage 与 UseGEO 临时转为公开仓库（公开库标准 runner 免费），计划两周后调回私有。
- 公开期间开启：Secret scanning、Push protection、CodeQL、Dependabot alerts、私有漏洞上报、fork PR 全量审批；分支保护要求 `agentgate / gate-decision` 必过。
- 上述开关里 Secret scanning、Push protection、CodeQL、分支保护只对公开库免费，**转回私有时会失效**，届时需重新评估是否升级 Pro。

## 2026-11-16 流程改动必须先入 PRD（原则）

- **顺序不可颠倒**：PRD（含全部澄清）→ **用户确认 PRD** → 拆需求卡 → **用户确认卡** → 代码 → 测试验收 → PR。任何流程改动先同步到 PRD；两道用户确认门都不可跳过，**未确认卡不得进入开发**。不允许先写代码再补文档，也不允许把设计只留在对话里。
- **什么算流程改动**（命中任一项即是）：阶段产出物 / 门的判定条件 / 审核点 / 角色分工 / 决策与审计记录格式 / 降级路径。
- **PRD 源头**：`E:\ClaudeCode\01_设计方案\`（短剧平台 = `short-drama-platform-v2.5-director-layer.md`，需求卡 = `short-drama-v2.5-requirement-cards.md`）。仓库内文档是派生物，不是源头。
- **例外**：纯 bug 修复（不改流程语义）可直接修；但若修复暴露了流程缺口，缺口本身仍须回写 PRD 后再拆卡。
- 由来：2026-11-16 讨论"教训进化机制"时用户定下——设计不落 PRD 就会随会话蒸发，下一次又从零争论。

## 2026-11-16 lessons schema 迁移：reason_code 变为可选（CARD-L08）

- **变更**：`lib/lessons.py` 的 `HARD_REQUIRED_FIELDS` 去掉了 `reason_code`；hard 仍强制 `predicate` + `regression_fixture`。
- **原因**：教训的身份是 predicate。`REASON_CODES` 只服务"驳回→怎么重做"的策略表，只有真会出现在审核决策里的失败类才有码。
- **下游影响与迁移**：
  - 读取 lesson 的代码必须把 `reason_code` 当可空字段（`Lesson.reason_code: Optional[str]`，当前实现已如此）。
  - 任何"用 reason_code 索引 `STRATEGIES`"的代码必须先判空；`STRATEGIES` 只覆盖已注册码，缺省不应 KeyError。
  - 已有教训记录不需要改：旧的 `reason_code` 保留生效；新 hard 教训只有在同时登记了审核码时才填。
- **回退**：把 `reason_code` 加回 `HARD_REQUIRED_FIELDS` 即恢复旧约束；既有数据无需迁移。

## 2026-11-16 lesson gate 与「Python 只做工具」边界的裁决

- **冲突**：审查规则要求编排/审核决策留在 Agent 层；PRD v2.6 §4 要求 `_preflight_stage` 求值 hard lesson 并 BLOCKED。
- **裁决（用户确认）**：按 PRD。hard lesson 只有在人工确认（status=confirmed/promoted）后才会进入仓库，代码侧只是执行这条已确认事实，不产生新的策略；与 D19 agent-model、continuity 前置门同构。
- **边界**：阈值/条件必须写在 lesson 记录里（predicate 参数），Python 不得内联新策略；soft lesson 永不阻塞。
- **回退**：删除 `_preflight_stage` 中的 `_lesson_gate` 调用即回到 P0 行为，lesson 数据不受影响。
- 由来：PR #100 的 AI 审查按旧规则判 FAIL，用户裁决保留 driver 门禁并在此记录例外。
## 2026-11-16 lessons schema 迁移：reason_code 变为可选（CARD-L08）

- **变更**：`lib/lessons.py` 的 `HARD_REQUIRED_FIELDS` 去掉了 `reason_code`；hard 仍强制 `predicate` + `regression_fixture`。
- **原因**：教训的身份是 predicate。`REASON_CODES` 只服务"驳回→怎么重做"的策略表，只有真会出现在审核决策里的失败类才有码。
- **下游影响与迁移**：
  - 读取 lesson 的代码必须把 `reason_code` 当可空字段（`Lesson.reason_code: Optional[str]`，当前实现已如此）。
  - 任何"用 reason_code 索引 `STRATEGIES`"的代码必须先判空；`STRATEGIES` 只覆盖已注册码，缺省不应 KeyError。
  - 已有教训记录不需要改：旧的 `reason_code` 保留生效；新 hard 教训只有在同时登记了审核码时才填。
- **回退**：把 `reason_code` 加回 `HARD_REQUIRED_FIELDS` 即恢复旧约束；既有数据无需迁移。

## 2026-11-21 P0 审片阻断与「Python 只做工具」边界的裁决（CARD-G01）

- **冲突**：`ops/review-points.md` 要求审核决策留在 Agent 层；PRD v2.7 族⑱ GATE-01 要求在 `lib/checkpoint.py` 写入时拒绝带 P0 finding 的 `completed`。PR #105 的 AI 审查据此判 FAIL。
- **裁决（用户确认，2026-11-21）**：按 PRD。判定权仍在 Agent/reviewer（`severity: P0|P1` 由审查侧标注），代码侧只拒绝持久化与 P0 矛盾的状态，不产生新策略；与 `human_approved` → GATE VIOLATION 同构，也与 2026-11-16 lesson gate 的裁决同构。
- **边界**：Python 只认 `severity == "P0"` 这一个已标注字段；不得内联质量阈值、维度或判定规则。无 severity 的历史数据一律放行（向后兼容，有测试）。
- **回退**：删除 `write_checkpoint` 中 `_p0_review_findings` 的调用即回到旧行为；无数据迁移。
- 由来：PR #105 ai-review 按旧规则判 FAIL，用户裁决保留该门禁并在此记录例外；处理程序参照 PR #102。

## 2026-11-21 产物边界校验与「Python 只做工具」边界（CARD-G02）

- **冲突**：`ops/review-points.md` 要求审核决策留在 Agent 层；PRD v2.7 GATE-02 要求在 checkpoint 写入时校验 `asset_manifest` 声明的产物。PR #108 的 AI 审查据此判 FAIL。
- **裁决（用户确认，2026-11-22）**：沿用 2026-11-21 GATE-01 的同一裁决。规则全部来自 manifest 与角色卡（provider/model/sha256/voice_id/character_id），Python 只做逐字段比对：文件是否存在、哈希是否一致、`voice_id` 是否等于角色卡登记值。代码不新增策略、不内联阈值、不做质量评价。
- **边界**：只对 `pipeline_type == "short-drama"` 且 `status == "completed"` 的 `keyframe/shot_gen/assembly` 生效；未声明 `provenance_version` 的旧清单只告警。
- **回退**：删除 `write_checkpoint` 中 `_validate_artifacts` 的调用即回到旧行为。
- **确认结论**：本条为用户对 GATE-01 裁决的同构延伸，已于 2026-11-22 经用户追认。理由：Agent 层有 N 个调用入口，且 11-17 事故正是因为绕过 driver 后 QA 整段静默跳过；checkpoint 是阶段推进的唯一必经点，校验放在那里才不可绕过。代价是 Agent 不能再手工放入未登记的产物推进阶段，这是有意的。
- **新增门的准入判据**：答案能从已声明文件（manifest / 角色卡 / review 结论）查出来 → 放在 checkpoint 边界由 Python 执行；答案需要看片、听声或主观判断 → 留在 Agent/reviewer 层。后续门禁按此判据裁决，不再逐条讨论。

## 2026-11-22 G03/G05 接线范围（用户确认）

- **冲突**：CARD-G03 写的是“各 provider 工具提交/轮询处接入”，仓库约 30 个 provider；CARD-G05 写的是“scene_plan 每场声明”，但 schema 字段可选、旧项目没有。
- **裁决（用户确认，2026-11-22）**：
  - G03 只接实际付费且在本项目使用的两个 provider：**PixVerse**（`tools/video/pixverse_video.py`）与 **MiniMax**（`tools/video/minimax_video.py`、`tools/graphics/minimax_image.py`）。其余 provider 未接入，属于已知缺口，不在本轮范围。
  - G05 采取“**新计划必产出，老项目豁免**”：scene-plan 技能要求新 `scene_plan` 的每个 scene 声明 `generation_block_seconds` 与 `edit_beats`；checkpoint 在 `scene_plan` 写 `completed` 时执行 `lib/generation_blocks.validate_scene_plan`，但未声明这两个字段的旧计划只告警、不阻断。
- **边界**：账本以 `output_path` 向上找到最近含 `artifacts/` 的目录作为项目根；无 `output_path` 时不记账（工具仍可用，结果标记 `unscoped`）。超时/断连记为 `unknown`，不自动重提。
- **回退**：删除三个 provider 中的 `ledger_for_artifact/begin_submission` 调用即回到无账本行为；删除 `checkpoint.py` 的 GATE-05 段即回到只告警。

## 2026-11-23 门禁声明化与审片严重度词汇（CARD-D1/D2/D3）

- **冲突**：产物边界门与生成块门写死 `pipeline_type == "short-drama"`；通用 reviewer 用 `critical/suggestion/nitpick`，而 `_p0_review_findings` 只认 `P0`。换流水线做内容时，门禁静默失效。
- **裁决（用户确认 PRD v2.8 + 需求卡，2026-11-23）**：
  - 门是否生效由 manifest 声明：`artifact_gate_stages`（数组）与 `generation_block_gate`（布尔），默认不生效；short-drama 显式声明原行为。
  - 严重度只做词汇映射：`P0`/`critical` 为阻断级，`P1`/`suggestion`/`nitpick` 与非空其它值不阻断，缺失 severity 不阻断。Python 不判断内容轻重。
  - 儿童教育方向（动画角色讲解）首批接入 `animated-explainer` 与 `character-animation` 的 `review_blocking`；两条流水线的产物边界门与生成块门暂不开启。
- **边界**：未知 pipeline 名抛错；清单损坏记 warning 并降级为不触发，与 `_stage_requires_approval` 一致。
- **回退**：删除 manifest 中的三个声明即回到 v2.7 行为；词汇映射回退为只认 `P0` 需同时回退 D3 的两条声明，否则 critical 不再阻断。

## 2026-12-11 「机制已实现」不等于「已验收」（原则）

- **约定**：任何阶段性目标的「完成」必须拆成两个互相独立的状态，**两者都通过才算完成**：
  - **M-A 机制验收通过**：实现存在 + 契约/单元测试全绿 + 注册表自检通过。**不代表任何生产指标达标。**
  - **I-A 指标验收通过**：指标实测达标 + 真实运行取证。**不得由 M-A 推导。**
- **本次适用对象**：吞吐 PRD Part I。判定式 **Part I 完成 = M-A ∧ I-A**。
  - M-A 已达成（2026-12-11：23/23 卡有实现 + 测试，0 失败）。
  - I-A 未达成：4 项指标全未达标（production waste 21.2 / 重写率 27.14% / 失败率 20.55% / 真实调用成本覆盖率 54.23%），且机制上线后 **0 部真实 production 运行**。
- **口径纪律**（违反任一条即判不通过）：
  - 指标取自同一份报告的同一人口；不得分别取不同口径的数字拼出「达标」。
  - **工具声明口径不得替代调用口径**（例：成本覆盖率 89/89=100% 是工具声明，不能顶替真实调用 54.23%）。
  - 只统计机制上线之后的数据；历史数据仅作基线对照。
  - 证据不足（样本不够 / 账本缺失 / 数据窗口为空）→ **判不通过**，不得回退到 legacy 口径宣布通过。
  - 不得靠降分辨率 / 时长 / 镜头数达标。
- **对外表述**：I-A 达成前只能说「机制验收通过、指标未验收」，**不得说「Part I 完成」**。
- **回退**：本条是对「实现即验收」习惯的修正，不是新增门禁；若用户另行拍板放宽，改 PRD §1.4 即可，不改代码。
- 由来：2026-12-11 全量验收发现 PRD 状态行长期写「唯一未验收项 = T14」，而实测有 5 项与已确认决策冲突、4 张卡验收项缺失、3 个指标未达标。根因是把「代码已合入」当成了「已验收」。用户拍板拆两状态（选项 A）。
- 依据：`E:\ClaudeCode\01_设计方案\openmontage-throughput-100x-prd.md` v1.20 §1.4；验收报告 `openmontage-throughput-100x-part1-acceptance.md`；需求卡 CARD-T18。

## 2026-12-11 Part I 不做 UI：操作面 = CLI + 报告

- **约定**：吞吐 PRD **Part I 不新增任何 UI 交付物**。本轮全部需求（含收口卡 T18–T22）的交付形态只有四种：**CLI / 报告（Markdown+JSON）/ 配置 / 内部生产路径**。
- **§12 UI 附加门在 Part I 不触发**：该门约束的是「涉及 UI 的需求」；Part I 无 UI 需求 → 无门可过，**不需要交高保真设计稿**。
- **Factory Console 原型判为不可用**：`prototypes/factory-console.html` 是**过期沟通稿**（自述非 PRD 交付物；数据停留在 PRD v0.4 口径的 2,775 点 / 82 部/天；其 README 列的 4 个待确认参数现已全部有答案导致页面数字过期；未经用户确认，不构成「已确认高保真设计稿」）→ **不得作为任何开发依据**。
- **存量 UI 本轮不改**：Backlot 只读看板（`backlot/ui/`）、L1 审核台（`web/review-console/`，属短剧线，设计规格见 `short-drama-platform-design.md` §6）。
- **将来要做操作面**：**单独立 PRD → 先出高保真设计稿 → 用户确认 → 才拆 UI 卡**；不得在现有卡内顺手加界面。
- **回退**：若用户改为要做界面，按上一条走新 PRD + 设计稿门；本条不限制任何已存在的 UI。
- 由来：2026-12-11 用户追问「Part I 是否有 UI 开发、为何没看到保真设计稿」。核实后确认 Part I 本就无 UI 交付物、UI 门空转、唯一那份设计稿已过期。用户拍板按选项 A 继续（不做界面）。
- 依据：`E:\ClaudeCode\01_设计方案\openmontage-throughput-100x-prd.md` v1.20 §1.5 / §12；需求卡 v1.2「界面形态（Part I 全卡）」。
