# Art Direction — why-blood-red-or-blue

## Subject
地球上为什么有的生物是红血、有的是蓝血？一支 6–10 岁孩子能看懂的 3 分钟进化科普（《章鱼为什么有 3 颗心脏》系列续集）。
它的视觉难题是：**把分子层面的铁/铜、以及漫长进化里的“环境挑选”讲成看得见的颜色与选择题**——不能做成化学课件，也不能把进化画成“谁更高级”的阶梯。

## Palette
- 深海底 `#062a3a`（主背景，同系列深海蓝绿）
- 海青 `#16c7c1`（主题色、环境/进化分支、正确知识）
- 珊瑚橙 `#ff7a45`（标题强调、动作与印章；暖色不刺眼）
- 奶油白 `#fff8ec`（正文与标题）
- 语义红 `#ff5a5a`（红血 / 血红蛋白 / 铁 Fe）
- 语义蓝 `#4aa8ff`（蓝血 / 血蓝蛋白 / 铜 Cu）
- 金 `#ffd166`（奖励星星、CTA 高亮）

为什么：沿用同系列 6 张可用插画的真实色相（青绿海水 + 珊瑚橙 + 奶油白）；红/蓝只作为血液语义色成对出现，不在装饰里滥用。

## Type personality
- 标题 / 大字卡：`Microsoft YaHei` 900（数字用 `Arial Rounded MT Bold` 兜底）
- 正文标签：`Microsoft YaHei` 700，字距 0.02em
- 辅助说明：`Microsoft YaHei` 500，低对比奶油白
字号梯度 132 / 96 / 64 / 44 / 32 px，同一画面只用 2–3 个层级。

## Motion character
"深海浮力 + 气泡弹跳"：物件以 `spring({damping: 11–14, stiffness: 130–170, mass: 0.6})` 入场；大数字与标签 0.86→1 过冲；背景气泡匀速上浮；强调物 1.02 呼吸缩放。场景间 0.35s 交叉淡入淡出，永不切黑。
所有画面文字入场时刻只读 `cue_map.json`（由 `word_timings_global.json` 实际词边界推导，绝不手写秒数）。

## Layout & rhythm
- 全片同一深海渐变 + 浮动气泡背景。
- 视角交替：满幅插画（sc-01 / sc-03 / sc-05 / sc-13）→ 纯字体/图解卡（sc-02 / sc-06 / sc-08 / sc-10 / sc-11 / sc-12 / sc-15 / sc-18 / sc-20）→ 分屏/图标（sc-04 / sc-09 / sc-14 / sc-16 / sc-17 / sc-19）。
- 文字退到画面一侧或下方；每场只讲一件事。画面文字与旁白措辞不同句，不烧字幕。

## Signature device
**环境筛选罗盘（Environment Selector Ring）**：一枚青绿色圆环，环上是温度计与氧气表两枚指针；旁白说到“又冷又缺氧”时两枚指针同步下坠，罗盘内红色铁工具变灰、蓝色铜工具亮起。
只在 **sc-09** 出现一次，其他场景不重复，保持稀缺。

## Illustration & morphology gate
- 7 张生成图经逐张形态核对：`both_drops_hero`、`red_iron_hero`、`blue_copper_hero`、`octopus_blue`、`cold_crab_shrimp`、`icefish` 可用。
- `horseshoe_blue.png` 三次生成（初版 + 2 次重试）均未同时满足「马蹄形背甲 + 长剑尾 + 5 对附肢」；**不进最终画面**，改由 Remotion 手绘内联 SVG 鲎（`HorseshoeCrab`）在 sc-07 / sc-19 使用。费用仍如实记入 manifest。

## Anti-references
- 不是化学/生物 PPT：不要白底器官剪贴画、不要密集说明栏。
- 不把进化画成从低到高的阶梯；树状分支必须表现“各自适应”。
- 不重复上一支的「三心脉动环」。
- 不烧字幕、不出现任何 AI 声明字样（AI 标识按用户决定：发布平台勾选 AI 声明 + 文案披露）。
