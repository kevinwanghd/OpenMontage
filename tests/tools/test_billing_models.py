"""tools/billing_models.py —— 计费模型登记表。"""
from __future__ import annotations

from tools.billing_models import BILLING_MODELS, VALID_BILLING_MODELS


def test_every_entry_is_a_valid_model():
    for name, model in BILLING_MODELS.items():
        assert model in VALID_BILLING_MODELS, f"{name} 的计费模型 {model!r} 不在允许集合里"


def test_local_tools_are_declared():
    assert BILLING_MODELS.get("frame_sweep") == "local"
