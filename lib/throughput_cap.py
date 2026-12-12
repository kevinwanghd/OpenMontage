"""封顶算式（CARD-T20）—— PRD §3.5 的机器可判定式。

PRD §3.5 把「当前产能撑不撑得住 14 部/天」钉成一行式子：

    T = C × u × 24 / A
    capped = (T < 14)

三个输入的口径钉死在这里，报告必须原样带出去：

``C`` 并发 agent 会话数
    **配置值**。默认 4 = PRD §3.4 的目标配置，运行时可覆盖。

``u`` 单会话活跃比例（该会话活跃时长 / 24 h）
    **假设值**。基线只测得到「人口利用率」：某个项目集合的活跃时长 ÷ 窗口时长。
    封顶判定用的 u 必须与 A **同人口** —— 即 accepted 标题集合（a_caliber 的
    人口）的活跃时长 ÷ 窗口时长；全活动并集利用率只作**诊断值**，不进主模型。
    人口不一致会系统性高估 T：分子用全活动工时、分母用 accepted 工时，
    等于把失败与探测项目的工时也算进产能（PRD §3.1 禁止把并集量当工时参数）。
    同人口时，C=1 的 T 在代数上就等于实测 accepted/天。

    同人口 u 仍是**假设值**：C > 1 时按「各会话均匀活跃」假设反解 PRD §3.1 的
    U_union = 1 − (1 − u)^C，得 u = 1 − (1 − U)^(1/C)；C = 1 时退化为恒等
    （u = U），因此 PRD §3.1 的基线校验（C=1、u=2.63%、A=1.611 → 0.392）
    可以原样复现。

``A`` 每部串行墙钟工时
    **求和口径**（PRD §3.1：该作品所有会话时长之和，不做并集）。
    并集口径只作诊断，封顶判定只用求和口径。

本模块只做算术与账本，**永远不写任何目标值**：

* :func:`cap_verdict` 算出四个量与 ``capped``；
* :func:`human_capacity` 按 PRD §5 / §9.5 / §9.6 算人审容量上限；
* :func:`record_revision` 向 ``.state/cap/revisions.jsonl`` 追加一条**建议**
  记录（append-only，按 (C, u, A, T, window) 幂等去重）。

目标变更必须用户拍板（``decision_log`` category=throughput_target）。
修订记录只是建议的账本，不是授权。
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Optional

from lib.state_file import read_jsonl, state_lock

# --- PRD §3.5 / §3.4 / §6.1 目标与配置 -----------------------------------

#: 封顶阈值：T < 该值即需重新封顶（PRD §6.1 的 14 accepted/天）。
CAP_TARGET_PER_DAY = 14.0

#: 并发会话数 C 的默认配置值（PRD §3.4 的目标配置行 C=4）。
DEFAULT_CONCURRENCY = 4

# --- PRD §9.5 / §9.6 已拍板的人审预算 -------------------------------------

#: H = 2 h/天（PRD §9.6 第 3 项）。
HUMAN_BUDGET_HOURS_PER_DAY = 2.0
#: r = 1 min / 审批单元（PRD §9.5 第 5 项）。
REVIEW_MINUTES_PER_UNIT = 1.0
#: 批大小 5、批次开销 2 min（PRD §5）。
APPROVAL_BATCH_SIZE = 5
APPROVAL_BATCH_OVERHEAD_MINUTES = 2.0
#: 5 门（cinematic / animated-explainer）与 9 门（short-drama）。
GATES_FIVE = 5
GATES_NINE = 9

#: 14/天 的目标人口只含 5 门流水线（PRD §9.6-1）。
TARGET_POPULATION_GATES = GATES_FIVE

CAP_FORMULA = "T = C × u × 24 / A ; capped = (T < 14)"

U_FOLD_FORMULA = (
    "u = 1 − (1 − U)^(1/C)（U = 与 A 同人口的实测利用率；各会话均匀活跃假设；"
    "C=1 时退化为 u = U）"
)

HUMAN_CAPACITY_FORMULA = (
    "capacity = H×60 / (gates×r + ceil(gates/batch_size)×batch_overhead)"
)


def fold_union_utilization(u_union: float, concurrency: int) -> float:
    """并集利用率 → 单会话活跃比例（各会话均匀活跃假设）。

    PRD §3.1 给了 ``U_union = 1 − (1 − u)^C``：并集量在 C > 1 时**不等于**
    单会话量 u。基线只测得到并集量，所以要反解出单会话比例：

        u = 1 − (1 − U_union)^(1/C)

    C = 1 时退化为恒等（u = U_union），PRD §3.1 的基线校验
    （C=1、u=2.63%、A=1.611 → 0.392）因此可以原样复现。
    """
    value = min(max(float(u_union), 0.0), 1.0)
    if concurrency <= 1:
        return value
    if value >= 1.0:
        return 1.0
    return 1.0 - (1.0 - value) ** (1.0 / concurrency)


def human_capacity(
    gates: int,
    *,
    h_hours_per_day: float = HUMAN_BUDGET_HOURS_PER_DAY,
    r_minutes: float = REVIEW_MINUTES_PER_UNIT,
    batch_size: int = APPROVAL_BATCH_SIZE,
    batch_overhead_minutes: float = APPROVAL_BATCH_OVERHEAD_MINUTES,
) -> dict[str, Any]:
    """人审容量上限（部/天），按 PRD §5 / §9.5 / §9.6 的算式。

    每部所需审批分钟 = 门数 × 单单元阅读分钟 + 批次数 × 批次开销分钟，
    批次数按「该部的审批单元落在几批里」取上整（PRD §9.6-2：5 门 = 5×1 + 1×2
    = 7 min；9 门 = 9×1 + ceil(9/5)×2 = 13 min）。容量 = H×60 ÷ 每部分钟。
    """
    batches = math.ceil(gates / batch_size) if batch_size else 0
    minutes_per_title = gates * r_minutes + batches * batch_overhead_minutes
    capacity = (
        (h_hours_per_day * 60.0) / minutes_per_title if minutes_per_title else None
    )
    return {
        "gates": gates,
        "minutes_per_title": round(minutes_per_title, 2),
        "batches_per_title": batches,
        "capacity_per_day": round(capacity, 2) if capacity is not None else None,
        "formula": HUMAN_CAPACITY_FORMULA,
        "inputs": {
            "H_hours_per_day": h_hours_per_day,
            "r_minutes_per_unit": r_minutes,
            "batch_size": batch_size,
            "batch_overhead_minutes": batch_overhead_minutes,
        },
        "basis": "PRD §5 / §9.5 / §9.6",
    }


def cap_verdict(
    *,
    concurrency: int,
    u_measured_accepted_population: Optional[float],
    a_sum_hours: Optional[float],
    window: str,
    window_basis: str = "event",
    window_start: Optional[str] = None,
    window_end: Optional[str] = None,
    window_days: Optional[float] = None,
    target_per_day: float = CAP_TARGET_PER_DAY,
    u_assumed_override: Optional[float] = None,
    u_measured_union: Optional[float] = None,
    u_population_note: str = (
        "u 与 A 同人口：accepted 标题集合（a_caliber 人口）的活跃时长 ÷ 窗口时长"
    ),
    a_source: str = "a_caliber.sum_hours_per_accepted",
    a_unclipped_diagnostic: Optional[float] = None,
    h_hours_per_day: float = HUMAN_BUDGET_HOURS_PER_DAY,
    r_minutes: float = REVIEW_MINUTES_PER_UNIT,
    batch_size: int = APPROVAL_BATCH_SIZE,
    batch_overhead_minutes: float = APPROVAL_BATCH_OVERHEAD_MINUTES,
) -> dict[str, Any]:
    """算出封顶算式的四个量与 ``capped`` 判定。

    ``u_measured_accepted_population`` 是与 A **同人口**的利用率（accepted
    人口活跃时长 ÷ 窗口时长）；``u_measured_union`` 是全活动并集利用率，只作
    诊断值。返回值里每个量都带自己的口径与来源标注：``u`` 是**假设值**，
    ``C`` 是**配置值**，``A`` 是**求和口径**。
    """
    c_value = float(concurrency)
    c_reported = int(concurrency) if float(concurrency).is_integer() else float(concurrency)
    union = None if u_measured_union is None else float(u_measured_union)
    population = (
        None
        if u_measured_accepted_population is None
        else float(u_measured_accepted_population)
    )

    if u_assumed_override is not None:
        u_value: Optional[float] = float(u_assumed_override)
        u_source = "cli"
        u_note = "假设值：由 --session-utilization 显式给定（配置值，非实测）"
    elif population is None:
        u_value = None
        u_source = "unavailable"
        u_note = "无可用数据：窗口内没有事件，测不到同人口利用率"
    else:
        u_value = fold_union_utilization(population, concurrency)
        u_source = "fold_from_accepted_population_uniform_sessions"
        u_note = (
            "假设值：与 A 同人口（accepted 标题集合）的利用率，按各会话均匀活跃假设"
            "折算（u = 1 − (1 − U)^(1/C)），不得当成实测的单会话比例"
        )

    a_value = None if a_sum_hours is None else float(a_sum_hours)
    t_value: Optional[float] = None
    if u_value is not None and a_value:
        t_value = c_value * u_value * 24.0 / a_value

    capped: Optional[bool] = None
    if t_value is not None:
        capped = bool(t_value < target_per_day)

    human_five = human_capacity(
        GATES_FIVE,
        h_hours_per_day=h_hours_per_day,
        r_minutes=r_minutes,
        batch_size=batch_size,
        batch_overhead_minutes=batch_overhead_minutes,
    )
    human_nine = human_capacity(
        GATES_NINE,
        h_hours_per_day=h_hours_per_day,
        r_minutes=r_minutes,
        batch_size=batch_size,
        batch_overhead_minutes=batch_overhead_minutes,
    )

    # PRD §3.3: T = min(agent 墙钟, 人工容量, 本地渲染容量, 配额容量)。
    # 目标人口只含 5 门流水线（PRD §9.6-1），所以绑定目标的人审约束取 5 门值。
    constraints = {
        "agent_wall_clock": round(t_value, 4) if t_value is not None else None,
        "human_five_gates": human_five["capacity_per_day"],
        "human_nine_gates": human_nine["capacity_per_day"],
        "local_render": None,
        "quota": None,
    }
    unavailable = {
        "local_render": (
            "基线不测量 compose 墙钟与整机核数（PRD §3.3 要求 cores 与 compose_h 同口径），"
            "该约束取 null，不参与取最小值"
        ),
        "quota": (
            "基线不测量 provider 配额/余额（PRD §3.3 的 Q / q_per_video；"
            "PRD §9.1 改按 USD 流量评估），该约束取 null，不参与取最小值"
        ),
    }
    usable = [
        value
        for value in (constraints["agent_wall_clock"], constraints["human_five_gates"])
        if value is not None
    ]
    suggested_target = round(min(usable), 2) if usable else None
    if suggested_target is None:
        suggested_reason = (
            "算不出建议目标：C/u/A 至少有一项缺失（见 report.cap 的各量来源）"
        )
    else:
        suggested_reason = (
            "PRD §3.3 的 T = min(agent 墙钟, 人工容量, 配额容量)；"
            "本地渲染与配额容量基线测不到（取 null，不参与取最小值），"
            f"故建议目标 = min({constraints['agent_wall_clock']}, "
            f"{constraints['human_five_gates']})"
        )

    quota_note = unavailable["quota"]

    return {
        "formula": CAP_FORMULA,
        "target_per_day": target_per_day,
        "C": c_reported,
        "C_source": "config",
        "C_note": (
            "并发会话数（配置值；默认 "
            f"{DEFAULT_CONCURRENCY} = PRD §3.4 的目标配置，--concurrency 可覆盖）"
        ),
        "u": round(u_value, 8) if u_value is not None else None,
        "u_source": u_source,
        "u_note": u_note,
        "u_fold_formula": U_FOLD_FORMULA,
        "u_population_note": u_population_note,
        "u_population_rule": (
            "u 与 A 必须同人口：跨人口相除会系统性高估 T（分子含失败与探测项目的"
            "工时、分母只含 accepted 项目的工时）；PRD §3.1 禁止把并集量当工时参数"
        ),
        "u_measured_accepted_population": (
            round(population, 8) if population is not None else None
        ),
        "u_measured_accepted_population_source": "measured",
        "u_measured_accepted_population_note": (
            "与 A 同人口的实测利用率（accepted 标题集合活跃时长 ÷ 窗口时长）"
        ),
        "u_measured_union": round(union, 6) if union is not None else None,
        "u_measured_union_source": "measured",
        "u_measured_union_note": (
            "全活动并集利用率（实测，**诊断值**，人口与 A 不同，**不进主模型**）"
        ),
        "A": round(a_value, 6) if a_value is not None else None,
        "A_caliber": "sum（求和口径，PRD §3.1：该作品所有会话时长之和，不做并集）",
        "A_source": a_source,
        "A_unclipped_diagnostic": (
            round(a_unclipped_diagnostic, 6)
            if a_unclipped_diagnostic is not None
            else None
        ),
        "A_note": "封顶判定只用求和口径；并集口径只作诊断",
        "T": round(t_value, 4) if t_value is not None else None,
        "T_unit": "accepted/天",
        "capped": capped,
        "window": {
            "id": window,
            "basis": window_basis,
            "start": window_start,
            "end": window_end,
            "days": window_days,
            "note": "C/u/A 取自同一窗口（账本窗优先，无账本时用事件窗）",
        },
        "human_capacity": {
            "five_gates": human_five,
            "nine_gates": human_nine,
            "target_population": (
                "14/天 的分子只含 5 门流水线（cinematic / animated-explainer），"
                "PRD §9.6-1；short-drama 单列，不计入 14/天"
            ),
        },
        "capacity_constraints": constraints,
        "capacity_constraints_unavailable": unavailable,
        "suggested_target": suggested_target,
        "suggested_target_reason": suggested_reason,
        "suggested_human_capacity": human_five["capacity_per_day"],
        "suggested_human_capacity_basis": (
            "PRD §5 / §9.5 / §9.6：H=2 h/天、r=1 min、批 5、批次开销 2 min、5 门 → "
            f"{human_five['minutes_per_title']} min/部 → {human_five['capacity_per_day']} 部/天；"
            f"9 门（short-drama）→ {human_nine['minutes_per_title']} min/部 → "
            f"{human_nine['capacity_per_day']} 集/天"
        ),
        "suggested_quota_note": quota_note,
        "note": (
            "目标变更需用户拍板（decision_log category=throughput_target），"
            "脚本不自动改"
        ),
    }


def revision_key(
    *,
    c_value: Optional[float],
    u_value: Optional[float],
    a_value: Optional[float],
    t_value: Optional[float],
    window: str,
) -> str:
    """幂等键：同一 (C, u, A, T, window) 视为同一条建议。"""
    payload = json.dumps(
        {
            "C": None if c_value is None else round(float(c_value), 6),
            "u": None if u_value is None else round(float(u_value), 8),
            "A": None if a_value is None else round(float(a_value), 6),
            "T": None if t_value is None else round(float(t_value), 6),
            "window": window,
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def revision_record(verdict: Mapping[str, Any], *, ts: Optional[str] = None) -> dict[str, Any]:
    """把判定整理成一条 append-only 的修订**建议**记录。"""
    window = verdict.get("window") or {}
    window_id = str(window.get("id") or "")
    stamp = ts or datetime.now(timezone.utc).isoformat()
    record = {
        "ts": stamp,
        "C": verdict.get("C"),
        "u": verdict.get("u"),
        "A": verdict.get("A"),
        "T": verdict.get("T"),
        "capped": verdict.get("capped"),
        "window": window_id,
        "suggested_target": verdict.get("suggested_target"),
        "suggested_human_capacity": verdict.get("suggested_human_capacity"),
        "suggested_quota_note": verdict.get("suggested_quota_note"),
        # 追加的可追溯字段（不改变上面九个字段的语义）
        "target_per_day": verdict.get("target_per_day"),
        "u_source": verdict.get("u_source"),
        "suggested_target_reason": verdict.get("suggested_target_reason"),
        "suggested_human_capacity_basis": verdict.get("suggested_human_capacity_basis"),
        "dedupe_key": revision_key(
            c_value=verdict.get("C"),
            u_value=verdict.get("u"),
            a_value=verdict.get("A"),
            t_value=verdict.get("T"),
            window=window_id,
        ),
        "note": (
            "这是修订**建议**，不是授权；目标变更须用户拍板"
            "（decision_log category=throughput_target）"
        ),
    }
    return record


def default_revisions_path(repo_root: Optional[Path] = None) -> Path:
    """``.state/cap/revisions.jsonl`` 的默认位置（仓库根下）。"""
    root = Path(repo_root) if repo_root else Path(__file__).resolve().parents[1]
    return root / ".state" / "cap" / "revisions.jsonl"


def record_revision(path: Path, record: Mapping[str, Any]) -> dict[str, Any]:
    """向修订账本追加一条建议（append-only，幂等）。

    幂等口径：同一 (C, u, A, T, window) 重复运行**不重复追加**（CARD-T20 验收
    第 2 条 / J6）。已存在同键记录时返回 ``appended=False``。
    """
    target = Path(path)
    key = str(record.get("dedupe_key") or "")
    with state_lock(target):
        existing = read_jsonl(target)
        for row in existing:
            row_key = str(row.get("dedupe_key") or "")
            if key and row_key == key:
                return {
                    "appended": False,
                    "path": str(target),
                    "reason": "duplicate（同 C/u/A/T/window 已记录，不重复追加）",
                    "dedupe_key": key,
                    "records": len(existing),
                }
            if not key and _same_inputs(row, record):
                return {
                    "appended": False,
                    "path": str(target),
                    "reason": "duplicate（同 C/u/A/T/window 已记录，不重复追加）",
                    "dedupe_key": key,
                    "records": len(existing),
                }
        target.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(dict(record), ensure_ascii=False) + "\n"
        payload = line.encode("utf-8")
        fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o666)
        try:
            written = os.write(fd, payload)
            if written != len(payload):
                raise OSError(f"short write to {target}: {written} of {len(payload)} bytes")
        finally:
            os.close(fd)
    return {
        "appended": True,
        "path": str(target),
        "reason": "appended",
        "dedupe_key": key,
        "records": len(existing) + 1,
    }


def _same_inputs(row: Mapping[str, Any], record: Mapping[str, Any]) -> bool:
    """没有 dedupe_key 的旧记录，按 (C, u, A, T, window) 逐项比对。"""
    for field in ("C", "u", "A", "T", "window"):
        left = row.get(field)
        right = record.get(field)
        if isinstance(left, (int, float)) and isinstance(right, (int, float)):
            if abs(float(left) - float(right)) > 1e-9:
                return False
        elif left != right:
            return False
    return True
