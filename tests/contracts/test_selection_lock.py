"""CARD-T14: a selection is made once, then inherited by the series."""

from __future__ import annotations

import json
from pathlib import Path

from lib.selection_lock import (
    STYLE_SELECTION,
    VOICE_SELECTION,
    SelectionLockError,
    freeze_selection,
    lock_summary,
    resolve_selection,
    select_once,
)


def _project(root: Path, name: str, derived_from: str | None = None) -> Path:
    project = root / name
    project.mkdir()
    meta = {"pipeline_type": "short-drama"}
    if derived_from:
        meta["derived_from"] = derived_from
    (project / "project.json").write_text(json.dumps(meta), encoding="utf-8")
    return project


def test_the_chooser_runs_once_then_the_frozen_value_is_used(tmp_path):
    _project(tmp_path, "ep01")
    calls = []

    def chooser():
        calls.append(1)
        return {"voice_id": "female_lead"}

    first, ran_first = select_once(tmp_path, "ep01", VOICE_SELECTION, chooser)
    second, ran_second = select_once(tmp_path, "ep01", VOICE_SELECTION, chooser)

    assert first == second == {"voice_id": "female_lead"}
    assert ran_first is True
    assert ran_second is False
    assert len(calls) == 1


def test_a_busy_lock_warns_but_the_chooser_still_answers(tmp_path, monkeypatch, capsys):
    """A lock that cannot be written must not fail the chooser."""
    import lib.selection_lock as lock_module

    _project(tmp_path, "ep01")

    def busy(*args, **kwargs):
        raise SelectionLockError("could not lock selection lock")

    monkeypatch.setattr(lock_module, "freeze_selection", busy)

    selection, ran_chooser = select_once(
        tmp_path, "ep01", VOICE_SELECTION, lambda: {"voice_id": "female_lead"}
    )

    assert selection == {"voice_id": "female_lead"}
    assert ran_chooser is True
    assert "not frozen" in capsys.readouterr().err


def test_a_series_episode_inherits_the_root_selection(tmp_path):
    _project(tmp_path, "series")
    _project(tmp_path, "ep02", derived_from="series")
    freeze_selection(tmp_path, "series", STYLE_SELECTION, {"style": "cold-neon"})

    inherited = resolve_selection(tmp_path, "ep02", STYLE_SELECTION)

    assert inherited["selection"] == {"style": "cold-neon"}
    assert inherited["frozen_by"] == "series"
    # The episode itself has no lock file: inheritance, not a copy.
    assert not (tmp_path / "ep02" / "selection_lock.json").exists()


def test_replacing_a_frozen_selection_keeps_the_old_value_for_audit(tmp_path):
    _project(tmp_path, "ep01")
    freeze_selection(tmp_path, "ep01", VOICE_SELECTION, {"voice_id": "v1"})
    replaced = freeze_selection(
        tmp_path, "ep01", VOICE_SELECTION, {"voice_id": "v2"}, replace=True
    )

    assert replaced["selection"] == {"voice_id": "v2"}
    assert replaced["revisions"][0]["selection"] == {"voice_id": "v1"}


def test_without_replace_the_first_freeze_wins(tmp_path):
    _project(tmp_path, "ep01")
    freeze_selection(tmp_path, "ep01", VOICE_SELECTION, {"voice_id": "v1"})
    attempt = freeze_selection(tmp_path, "ep01", VOICE_SELECTION, {"voice_id": "v2"})

    assert attempt["already_frozen"] is True
    assert resolve_selection(tmp_path, "ep01", VOICE_SELECTION)["selection"] == {
        "voice_id": "v1"
    }


def test_summary_reports_inherited_locks(tmp_path):
    _project(tmp_path, "series")
    _project(tmp_path, "ep02", derived_from="series")
    freeze_selection(tmp_path, "series", STYLE_SELECTION, {"style": "x"})
    freeze_selection(tmp_path, "ep02", VOICE_SELECTION, {"voice_id": "y"})

    summary = lock_summary(tmp_path, "ep02")

    assert summary[VOICE_SELECTION]["frozen_by"] == "ep02"
    assert summary[STYLE_SELECTION]["frozen_by"] == "series"