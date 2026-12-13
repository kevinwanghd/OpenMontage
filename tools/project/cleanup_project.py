"""项目目录清理：只保留 assets（在用资产）+ renders（终稿）+ artifacts（canonical 产物与 QA 报告）。

按用户 2026-12-12 的规则：**「所有的视频只保留资产和成品，过程文件都可以删除了」**。

保留：
  assets/   —— 只保留最终成片实际引用的素材（按 renders 的引用关系判定）
  renders/  —— 只保留每个 episode 的终稿（KEEP_RENDERS 指定或按文件名最新判定）
  artifacts/—— canonical 产物、QA 报告、决策日志（小体积，审计链需要）
  history/  —— checkpoint 归档
  checkpoint_*.json / project.json / decision_log.json / events.jsonl
  artifacts/composition*/ —— 合成源码（index.html），保证可复现

删除：
  顶层构建脚本（*.py）、brief 草稿、探针目录（assets/probe）、试听目录（assets/audio/audition）、
  合成工作区（hyperframes*/）、快照与抽帧目录、中间渲染版本、_raw / _ref / 候选素材

用法：
    python tools/project/cleanup_project.py projects/<project> --dry-run
    python tools/project/cleanup_project.py projects/<project> --keep-render a.mp4 --keep-render b.mp4
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

KEEP_TOP_FILES = {
    "project.json", "decision_log.json", "events.jsonl",
}
KEEP_TOP_SUFFIX = ("checkpoint_*.json",)
KEEP_ASSET_DIRS = {"publish"}
# 只列"确实是过程目录"的名字。**不要**把 audio / images / music / publish 放进来——
# 那是真实资产目录名，误伤会删掉成片的源素材（踩过一次）。
PROCESS_DIR_NAMES = {
    "probe", "audition", "piper", "align", "frames", "snapshots", ".hyperframes",
}


def referenced_assets(project: Path, renders: list[Path]) -> set[str]:
    """资产引用：从 composition 源码 + 渲染文件名里粗略判定被用到的素材。"""
    used: set[str] = set()
    for comp in project.glob("artifacts/composition*/**/*.html"):
        text = comp.read_text(encoding="utf-8", errors="ignore")
        used.update(re.findall(r'assets/(?:images|audio|music)/[\w.\-]+', text))
    for manifest in project.glob("artifacts/*asset_manifest*.json"):
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for asset in data.get("assets", []):
            path = asset.get("path")
            if path:
                used.add(path.split("assets/", 1)[-1] if "assets/" in path else path)
    return used


def plan(project: Path, keep_renders: list[str]) -> dict:
    keep_files: list[Path] = []
    drop_files: list[Path] = []
    drop_dirs: list[Path] = []

    for entry in sorted(project.iterdir()):
        if entry.is_dir():
            if entry.name in {"assets", "renders", "artifacts", "history"}:
                continue
            drop_dirs.append(entry)
            continue
        if entry.name in KEEP_TOP_FILES or any(fnmatch(entry.name, pat) for pat in KEEP_TOP_SUFFIX):
            keep_files.append(entry)
            continue
        drop_files.append(entry)

    renders = sorted((project / "renders").glob("*.mp4"))
    if keep_renders:
        keep_set = set(keep_renders)
    else:
        # 每个 episode 留最后一个：取文件名里版本号最大的
        buckets: dict[str, tuple[int, Path]] = {}
        for path in renders:
            match = re.search(r"-(v\d+)\.mp4$", path.name)
            key = path.name.split("-")[0]
            version = int(match.group(1)[1:]) if match else 0
            if key not in buckets or version > buckets[key][0]:
                buckets[key] = (version, path)
        keep_set = {p.name for _, p in buckets.values()}
    for path in renders:
        (keep_files if path.name in keep_set else drop_files).append(path)

    used = referenced_assets(project, renders)
    assets = project / "assets"
    for entry in sorted(assets.rglob("*")):
        if entry.is_dir():
            if entry.name in PROCESS_DIR_NAMES and not (assets / entry.name).exists():
                continue
            continue
        rel = entry.relative_to(assets).as_posix()
        if entry.parent.name in PROCESS_DIR_NAMES or entry.name in {
            "_piper_in.txt", "_ref_concat.txt", "liufei_ref.mp3",
        } or entry.stem.endswith("_raw") or "_raw" in entry.stem or entry.stem.endswith("_ref") \
                or entry.stem.endswith("_crop") or entry.stem.endswith("_raw0") or entry.stem.endswith("_raw1"):
            drop_files.append(entry)
        elif rel in used or entry.parent.name in KEEP_ASSET_DIRS:
            keep_files.append(entry)
        else:
            drop_files.append(entry)

    return {"keep": keep_files, "drop_files": drop_files, "drop_dirs": drop_dirs}


def fnmatch(name: str, pattern: str) -> bool:
    import fnmatch as _fn
    return _fn.fnmatch(name, pattern)


def apply_plan(project: Path, plan_result: dict, dry_run: bool) -> None:
    for path in plan_result["drop_files"]:
        if path.exists():
            if not dry_run:
                path.unlink()
    for directory in plan_result["drop_dirs"]:
        if directory.exists() and directory.is_dir():
            if not dry_run:
                shutil.rmtree(directory)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Clean a video project down to assets + finals")
    parser.add_argument("project")
    parser.add_argument("--keep-render", action="append", default=[],
                        help="render file name to keep (repeatable)")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    project = Path(args.project).resolve()
    if not project.is_dir():
        print(f"not a project dir: {project}")
        return 1

    plan_result = plan(project, args.keep_render)
    freed = 0
    for path in plan_result["drop_files"]:
        if path.exists():
            freed += path.stat().st_size
    for directory in plan_result["drop_dirs"]:
        if directory.is_dir():
            freed += sum(f.stat().st_size for f in directory.rglob("*") if f.is_file())

    print(f"=== {project.name} ===")
    print(f"保留 {len(plan_result['keep'])} 个文件，删除 {len(plan_result['drop_files'])} 个文件 + "
          f"{len(plan_result['drop_dirs'])} 个目录，预计释放 {freed / 1e6:.1f} MB")
    if args.dry_run:
        print("-- dry-run，未实际删除 --")
        for path in plan_result["drop_files"][:40]:
            print("  -", path.relative_to(project).as_posix())
        for directory in plan_result["drop_dirs"]:
            print("  - ", directory.relative_to(project).as_posix(), "/")
        if len(plan_result["drop_files"]) > 40:
            print(f"  ... 还有 {len(plan_result['drop_files']) - 40} 个文件")
    else:
        apply_plan(project, plan_result, dry_run=False)
        print("已清理")
    return 0


if __name__ == "__main__":
    sys.exit(main())
