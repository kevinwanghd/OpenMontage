"""tools/project/cleanup_project.py —— 项目目录清理。"""
from __future__ import annotations

from pathlib import Path

import pytest

from tools.project.cleanup_project import plan, referenced_assets


def _make_project(tmp_path: Path) -> Path:
    project = tmp_path / "proj"
    (project / "renders").mkdir(parents=True)
    (project / "assets" / "images").mkdir(parents=True)
    (project / "assets" / "audio").mkdir(parents=True)
    (project / "assets" / "probe").mkdir(parents=True)
    (project / "artifacts").mkdir()
    (project / "renders" / "ep1-v1.mp4").write_bytes(b"x" * 100)
    (project / "renders" / "ep1-v2.mp4").write_bytes(b"x" * 100)
    (project / "assets" / "images" / "used.jpg").write_bytes(b"x")
    (project / "assets" / "images" / "used_raw.jpg").write_bytes(b"x")
    (project / "assets" / "audio" / "vo.mp3").write_bytes(b"x")
    (project / "assets" / "probe" / "scratch.jpg").write_bytes(b"x")
    (project / "build_thing.py").write_text("x", encoding="utf-8")
    (project / "checkpoint_script.json").write_text("{}", encoding="utf-8")
    (project / "project.json").write_text("{}", encoding="utf-8")
    (project / "artifacts" / "asset_manifest.json").write_text(
        '{"assets": [{"path": "assets/images/used.jpg", "type": "image"},'
        ' {"path": "assets/audio/vo.mp3", "type": "narration"}]}', encoding="utf-8")
    return project


def test_plan_keeps_manifest_assets_and_drops_raw(tmp_path):
    project = _make_project(tmp_path)
    result = plan(project, keep_renders=["ep1-v2.mp4"])
    kept = {p.relative_to(project).as_posix() for p in result["keep"]}
    dropped = {p.relative_to(project).as_posix() for p in result["drop_files"]}
    assert "assets/images/used.jpg" in kept
    assert "assets/audio/vo.mp3" in kept
    assert "assets/images/used_raw.jpg" in dropped
    assert "assets/probe/scratch.jpg" in dropped
    assert "build_thing.py" in dropped


def test_plan_keeps_only_requested_renders(tmp_path):
    project = _make_project(tmp_path)
    result = plan(project, keep_renders=["ep1-v2.mp4"])
    kept = {p.name for p in result["keep"] if p.suffix == ".mp4"}
    dropped = {p.name for p in result["drop_files"] if p.suffix == ".mp4"}
    assert "ep1-v2.mp4" in kept
    assert "ep1-v1.mp4" in dropped


def test_plan_without_explicit_keeps_latest_per_episode(tmp_path):
    project = _make_project(tmp_path)
    result = plan(project, keep_renders=[])
    kept = {p.name for p in result["keep"] if p.suffix == ".mp4"}
    assert "ep1-v2.mp4" in kept
    assert "ep1-v1.mp4" not in kept


def test_checkpoints_and_marker_are_never_dropped(tmp_path):
    project = _make_project(tmp_path)
    result = plan(project, keep_renders=[])
    kept = {p.relative_to(project).as_posix() for p in result["keep"]}
    assert "checkpoint_script.json" in kept
    assert "project.json" in kept


def test_referenced_assets_reads_manifest(tmp_path):
    project = _make_project(tmp_path)
    used = referenced_assets(project, [])
    assert "images/used.jpg" in used
    assert "audio/vo.mp3" in used


def test_source_dirs_are_moved_not_deleted(tmp_path):
    """回归：应移入 artifacts/_source/ 的目录不得同时出现在 drop_dirs。

    踩过的坑：plan() 曾把 move_dirs 留在 drop_dirs 里，apply_plan 先 rmtree 删掉、
    再"移动"时文件已不存在——唯一副本被静默删除（PR #155 AI 审查阻断项）。
    """
    project = tmp_path / "proj2"
    (project / "renders").mkdir(parents=True)
    (project / "renders" / "a.mp4").write_bytes(b"x")
    (project / "public").mkdir()
    (project / "index.tsx").write_text("x")
    (project / "project.json").write_text("{}")

    result = plan(project, keep_renders=["a.mp4"])
    moved = {d.name for d in result["move_dirs"]}
    dropped = {d.name for d in result["drop_dirs"]}
    assert "public" in moved
    assert "public" not in dropped, "要移走的目录不能留在删除列表里"

    from tools.project.cleanup_project import apply_plan
    apply_plan(project, result, dry_run=False)
    assert (project / "artifacts" / "_source" / "public").is_dir(), "目录必须被移入 _source，而不是删掉"
    assert not (project / "public").exists()


def test_same_named_move_files_keep_every_copy(tmp_path):
    """回归：不同子目录的同名文件归档时不得互相覆盖（PR #155 AI 审查阻断项）。"""
    project = tmp_path / "proj3"
    (project / "renders").mkdir(parents=True)
    (project / "renders" / "a.mp4").write_bytes(b"x")
    (project / "artifacts").mkdir()
    (project / "assets" / "en").mkdir(parents=True)
    (project / "assets" / "zh").mkdir(parents=True)
    (project / "assets" / "en" / "ep01.srt").write_text("EN", encoding="utf-8")
    (project / "assets" / "zh" / "ep01.srt").write_text("ZH", encoding="utf-8")
    (project / "artifacts" / "asset_manifest.json").write_text('{"assets": []}', encoding="utf-8")
    (project / "project.json").write_text("{}", encoding="utf-8")

    from tools.project.cleanup_project import apply_plan
    result = plan(project, keep_renders=["a.mp4"])
    assert len(result["move_files"]) == 2
    apply_plan(project, result, dry_run=False)

    archived = project / "artifacts" / "_source" / "assets"
    assert (archived / "en" / "ep01.srt").read_text(encoding="utf-8") == "EN"
    assert (archived / "zh" / "ep01.srt").read_text(encoding="utf-8") == "ZH"
    assert not (project / "assets" / "en" / "ep01.srt").exists()


def test_existing_archive_is_never_overwritten(tmp_path):
    """回归：目标已存在时拒绝执行，宁可停下也不覆盖旧归档（PR #155 AI 审查阻断项）。"""
    from tools.project.cleanup_project import apply_plan

    project = tmp_path / "proj4"
    (project / "renders").mkdir(parents=True)
    (project / "renders" / "a.mp4").write_bytes(b"x")
    (project / "artifacts" / "_source").mkdir(parents=True)
    (project / "assemble.sh").write_text("NEW", encoding="utf-8")
    (project / "artifacts" / "_source" / "assemble.sh").write_text("OLD", encoding="utf-8")
    (project / "project.json").write_text("{}", encoding="utf-8")

    result = plan(project, keep_renders=["a.mp4"])
    assert project / "assemble.sh" in result["move_files"]
    with pytest.raises(RuntimeError, match="冲突"):
        apply_plan(project, result, dry_run=False)
    assert (project / "assemble.sh").read_text(encoding="utf-8") == "NEW"
    assert (project / "artifacts" / "_source" / "assemble.sh").read_text(encoding="utf-8") == "OLD"