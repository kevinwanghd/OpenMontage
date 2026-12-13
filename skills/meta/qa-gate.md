# QA Gate — 视频质检门（两轮制）

> 用户 2026-12-12 定：**「以后质检agent应该加到常规的视频制作流程里面」**，并采纳两轮制。
> 落地：`pipeline_defs/*.yaml` 的 `qa_gate_stages` 声明哪些阶段必须有 QA 报告；`lib/checkpoint.py` 强制。

## 0. 为什么是"两轮"，而不是"一个 agent 反复检"

六轮独立质检（`projects/parents-1988/artifacts/qa/`）的实测结论：

| 轮次 | 抓到的问题 | 性质 | 谁才能抓 |
|---|---|---|---|
| 1–2 | 数据无出处、清单不同框、结尾无关注指令、**报告发布年份说错** | **方向/事实层** | **只有独立 agent**（要读原文、查出处、判断价值） |
| 3–6 | 黑帧、跨栏粘连、断词、cue 绑错词、场景级元素晚进场 | **渲染层** | **机械抽帧清单脚本**（更快更全、零 token） |

所以：**脚本轮派 agent，成片轮跑脚本**。不要用 agent 去查黑帧。

---

## 1. 两轮制的硬规则

### 第 1 轮 · 脚本轮（独立 agent，阻塞）

- **必须派独立 agent**：全新上下文、不知道作者意图、brief 里不得夹带作者自评。
- **必须与作者当前所用模型不同**（作者用什么就避开什么；本会话作者模型是 MiniMax-M1）。
- **模型要轮换，不要固定**（用户 2026-12-12 定）：固定一个模型，它会形成自己的盲区——本次 Codex 轮就漏掉了"cue 绑错词"和"空卡闪现"，最后是机械扫描抓到的。用下面的挑选命令决定下一轮用谁：
  ```bash
  python tools/qa/pick_qa_model.py --author-model <作者模型>   # 打印下一个 agent id，并更新 .state/qa_rotation.json
  ```
  可选 agent：`claude` / `codex` / `opencode` / `devin`（以 `orca account list` 实际可用的为准）。
  **实际用的模型必须记进 `qa_report_<stage>.json` 的 `reviewer` 字段**（形如 `independent-agent:codex`），并在 `decision_log` 留一条轮换记录。
- 审查项：事实与口径 / 目标读者价值（点赞·收藏·转发·关注各 0–5）/ 五件套 / 文案质量 / 画面 / 音画同步 / 合规与风险。
- **画面层的既定规则（不要重复挑）**：成片不得出现任何 AI 声明字样（角标/水印/画面文字），披露由作者放在发布文案里。用户 2026-12-12 定的长期约定，见 `docs/decisions.md`。
- 产物：`artifacts/qa_report_script.json`，`reviewer = "independent-agent:<model>"`，必须带 `dispatch_id`。
- **blockers 非空 → 该阶段不得 completed。**
- 改完必须**重新派一轮独立 agent**复核（不能由作者自证）。

### 第 2 轮 · 成片轮（机械扫描，阻塞）

- 跑 `tools/qa/frame_sweep.py`：固定抽帧清单扫描（黑帧 / 空白底卡 / 场景交界 / cue 触发 / 音画互相关 / 技术参数）。
- 产物：`artifacts/qa_report_compose.json`，`reviewer = "mechanical-sweep"`。
- **有 blocker → 成片不得交付用户。**
- **降级**：独立 agent 不可用时，第 1 轮不得用作者自审顶替；交付时必须标注「未经独立质检」并告知用户（见 §4）。

---

## 2. 质检 brief 模板（照抄改，别自由发挥）

```
你是独立质检员，**不要替作者辩护**，不知道作者改了什么。

## 背景（只给事实）
- 账号：<受众>；目标：点赞/收藏/关注
- 待检成片：<绝对路径>
- 脚本：<路径> ｜ 入场时刻：<cue_map 路径> ｜ 词级时间：<segments 路径>
- 抽帧：ffmpeg -y -v error -ss <秒> -i <视频> -frames:v 1 -vf scale=360:-1 <输出.jpg>，再用 read 看图；小字用 1080 原尺寸裁切看
- 成片<不含字幕轨/其它已知取舍>（用户决定），不计为缺陷
- **成片按用户规则不出现任何 AI 声明字样**（角标/水印/画面文字）——这是既定取舍，**不要列为问题或建议项**；披露由作者放在发布文案里

## 第一部分：核对上一轮的 N 条阻塞是否修掉
逐条给：已修 / 部分修 / 未修 + 证据（时间点 + 帧文件）。没修好的给具体改法。

## 第二部分：重新独立打分
<7 项>，不要沿用上一轮分数。文案问题请原样抄出原句。

## 第三部分：找这一版**新引入**的问题
本版改了什么：<列出来>。请专查新的断词/溢出/文字与旁白不一致/时长/漏字。

## 交付
报告写到（**唯一指定的输出路径，不要写别的文件名**）：
<绝对路径>
（报告要写进 canonical 的 `artifacts/qa_report_<stage>.json`，`reviewer` 字段填 `independent-agent:<你实际用的模型>`，并带上本轮的 dispatch id）

结构：结论（可发布/需修改/不可发布）｜ 阻塞项（问题→证据→改法）｜ 建议项 ｜ 评分表（7 项 + 与上轮对比）
**只写问题，不写鼓励的话。** 找不到就明说"未发现"，不要凑数。

## 约束
- 只读文件、只抽帧，**不要修改任何文件**（除写你这一份报告）。不要重渲，不调付费接口。
- **不要修改或覆盖任何已有报告文件**（历史报告是审计记录）。
- 完成后回复报告路径 + 一句话结论。
```

**派发**（不要轮询；`worker-start` 之后**结束本轮等 Orca 唤醒**）：

```bash
ORCA="<orca 可执行文件>"          # Windows: C:/Users/<user>/AppData/Local/Programs/orca/resources/bin/orca.exe
"$ORCA" orchestration worker-start --environment local \
    --spec-file <brief.md> --worktree current --agent codex
```

**回报纪律**：报告原样转交用户，作者不得改写结论。

**轮换纪律**：每 3–4 条片（或每 6–8 轮）必须换一次 QA 模型；换了要在 `decision_log` 记一条（`category: fallback_decision` 不合适时用 `category: provider_selection`，subject 写"QA agent 模型轮换"）。

---

## 3. 成片轮：机械扫描怎么跑

```bash
python tools/qa/frame_sweep.py <成片> \
    --segments <segments_*.json> --cues <cue_map_*.json> \
    --out projects/<project>/artifacts/qa_sweep_<name>.json
```

它查 6 类问题，全部可机测：

1. **黑帧**（平均亮度 < 8）
2. **空白底卡**（高亮度 + 低局部方差 + 连续 ≥3 帧）
3. **场景交界异常**（每个交界前后 0.5s 内出现 1 或 2）
4. **cue 是否真的触发**（cue 前后 0.4s 的显著变化像素占比）
5. **音画对位**（源音频 vs 成片音轨互相关；峰值 < 0.25 视为"该段不在成片里"）
6. **技术参数**（时长/分辨率/音轨存在）

**扫描脚本本身也会有 bug**（实测踩过两次：转换音轨漏 `-y` 导致复用旧文件；归一化写错导致峰值落到窗口边缘）。**误报时必须手工复核再下结论**，不要直接改视频。

---

## 4. 降级与例外（必须显式）

- 独立 agent 不可用（Orca 不可达 / 派发失败）→ **不得用作者自审顶替**；阶段不得 completed；交付时标注「未经独立质检」并说明原因；写 `decision_log`（`category: fallback_decision`）。
- 历史项目**不追溯**：门禁只对声明 `qa_gate_stages` 的流水线生效，且只约束新的 checkpoint 写入。

---

## 5. 产物落盘约定

| 文件 | 谁写 | 说明 |
|---|---|---|
| `artifacts/qa_report_<stage>.json` | 作者（把 agent 报告/扫描结果**转成** canonical 格式） | gate 只读它 |
| `artifacts/qa/` | 归档 | 各轮 agent 报告的只读副本，**不被覆盖** |
| `artifacts/qa_sweep_<成片名>.json` | `tools/qa/frame_sweep.py` | 机械扫描原始结果 |

> 报告被覆盖过一次、两次。**输出路径必须写进 brief**，写完自己核对一遍。

---

## 6. 相关

- `skills/meta/reviewer.md` —— 作者自审（**降级为"自检"**，不再承担门禁职责）
- `lib/checkpoint.py` —— `QA GATE VIOLATION` 的实现（只读 verdict/blockers，不判内容）
- `schemas/artifacts/qa_report.schema.json` —— canonical schema
- `docs/decisions.md` —— 用户定的长期约定
