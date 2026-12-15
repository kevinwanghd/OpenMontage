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
    # 审计链与可复现来源：丢了就再也回不来，清理时必须留下
    "decision_log.jsonl", "art-direction.md", "README.md", "index.tsx",
    "STORYBOARD.md", "SCRIPT.md", "DESIGN.md",
}
KEEP_TOP_SUFFIX = ("checkpoint_*.json", "*.md")
KEEP_ASSET_DIRS = {"publish"}
# 只列"确实是过程目录"的名字。**不要**把 audio / images / music / publish 放进来——
# 那是真实资产目录名，误伤会删掉成片的源素材（踩过一次）。
PROCESS_DIR_NAMES = {
    "probe", "audition", "piper", "align", "frames", "snapshots", ".hyperframes",
}

# 纯过程产物：直接删
THROWAWAY_DIRS = {
    "probe", "probes", "frames", "snapshots", "review_frames", ".final_review_frames",
    "tmp", "thumbnails", "rejected_take1", "__pycache__", ".pytest_cache", "node_modules",
    ".hyperframes", "align", "audition", "piper",
}
# 源码/设计/审计类：**移进 artifacts/_source/**，不删
SOURCE_DIR_NAMES = {"public", "scripts", "compositions", "components", "hyperframes",
                    "src", "assets_src", "ep01", "ep02", "ep03", "ep04"}
SOURCE_FILE_PATTERNS = ("index.tsx", "art-direction.md", "readme.md", "storyboard.md",
                        "script.md", "design.md", "decision_log.jsonl", ".ass", ".srt",
                        "assemble", "prompts")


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
    # 没有 asset_manifest 的老项目无法判定"哪些素材被用到"——保守起见全部保留，
    # 否则会把整个 assets/ 误删（这是第一版差点发生的事）。
    has_manifest = any(project.glob("artifacts/*asset_manifest*.json"))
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
        elif entry.parent.name in KEEP_ASSET_DIRS:
            keep_files.append(entry)
        elif not has_manifest:
            keep_files.append(entry)          # 无 manifest → 不动素材
        elif rel in used:
            keep_files.append(entry)
        else:
            drop_files.append(entry)

    # 分类：可丢的 vs 要移走的
    move_files, move_dirs = [], []
    for path in drop_files:
        name = path.name.lower()
        if any(pat in name for pat in SOURCE_FILE_PATTERNS):
            move_files.append(path)
        else:
            drop_files_dup = None
    drop_files_final = [p for p in drop_files if p not in move_files]
    for directory in drop_dirs:
        if directory.name.lower() in SOURCE_DIR_NAMES:
            move_dirs.append(directory)
    # 关键：要移走的目录必须从 drop_dirs 里剔除。
    # 否则 apply_plan 会先 shutil.rmtree() 把它删掉，随后的"移入 _source"就无从谈起——
    # 这正是 AI 审查（PR #155）抓到的阻断问题。
    drop_dirs_final = [d for d in drop_dirs if d not in move_dirs]
    return {"keep": keep_files, "drop_files": drop_files_final, "drop_dirs": drop_dirs_final,
            "move_files": move_files, "move_dirs": move_dirs}


def fnmatch(name: str, pattern: str) -> bool:
    import fnmatch as _fn
    return _fn.fnmatch(name, pattern)


def record_deleted(project: Path, plan_result: dict) -> None:
    """删之前先把"删了什么/移走了什么"记进 artifacts，删除不可逆，留个账。"""
    entries = []
    for path in plan_result["drop_files"]:
        try:
            stat = path.stat()
            entries.append({"path": path.relative_to(project).as_posix(), "bytes": stat.st_size})
        except OSError:
            entries.append({"path": path.relative_to(project).as_posix(), "bytes": None})
    for directory in plan_result["drop_dirs"]:
        entries.append({"path": directory.relative_to(project).as_posix() + "/", "bytes": None})
    archived = []
    for path in [*plan_result.get("move_files", []), *plan_result.get("move_dirs", [])]:
        rel = path.relative_to(project)
        archived.append({"from": rel.as_posix(),
                         "to": (Path("artifacts") / "_source" / rel).as_posix()})
    if not entries and not archived:
        return
    target = project / "artifacts" / "deleted_manifest.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps({"version": "1.0", "deleted": entries, "archived": archived},
                                 ensure_ascii=False, indent=2), encoding="utf-8")


def archive_conflicts(project: Path, plan_result: dict) -> list[str]:
    """归档目标冲突预检：目标已存在（或本次两项撞同一路径）都不能覆盖。"""
    archive = project / "artifacts" / "_source"
    seen: set[Path] = set()
    problems: list[str] = []
    for path in [*plan_result.get("move_files", []), *plan_result.get("move_dirs", [])]:
        target = archive / path.relative_to(project)
        if target in seen:
            problems.append(f"{path.relative_to(project).as_posix()} -> "
                            f"{target.relative_to(project).as_posix()}（与本次另一项同名）")
        elif target.exists():
            problems.append(f"{path.relative_to(project).as_posix()} -> "
                            f"{target.relative_to(project).as_posix()}（目标已存在）")
        seen.add(target)
    return problems


# risk:untested reason:"本会话禁止执行 Python 与测试命令，已补回归测试但未能本机运行，交由 CI 验证" owner:@kevinwanghd reviewed:2026-12-15
def apply_plan(project: Path, plan_result: dict, dry_run: bool) -> None:
    if not dry_run:
        conflicts = archive_conflicts(project, plan_result)
        if conflicts:
            raise RuntimeError("归档目标冲突，拒绝覆盖：" + "；".join(conflicts))
    for path in plan_result["drop_files"]:
        if path.exists():
            if not dry_run:
                path.unlink()
    for directory in plan_result["drop_dirs"]:
        if directory.exists() and directory.is_dir():
            if not dry_run:
                shutil.rmtree(directory)
    # 源码/设计/审计类：移进 artifacts/_source/，保住根目录干净但不丢东西。
    # 目标路径保留原相对结构，否则不同子目录的同名文件会互相覆盖（PR #155 AI 审查阻断项）。
    archive = project / "artifacts" / "_source"
    for path in plan_result.get("move_files", []):
        if path.exists() and not dry_run:
            target = archive / path.relative_to(project)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(path), str(target))
    for directory in plan_result.get("move_dirs", []):
        if directory.exists() and directory.is_dir() and not dry_run:
            target = archive / directory.relative_to(project)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(directory), str(target))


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
        for path in plan_result.get("move_files", []):
            print("  ~ 移入 artifacts/_source:", path.relative_to(project).as_posix())
        for directory in plan_result.get("move_dirs", []):
            print("  ~ 移入 artifacts/_source:", directory.relative_to(project).as_posix(), "/")
        if len(plan_result["drop_files"]) > 40:
            print(f"  ... 还有 {len(plan_result['drop_files']) - 40} 个文件")
    else:
        conflicts = archive_conflicts(project, plan_result)
        if conflicts:
            print("归档目标冲突，为避免覆盖未执行任何删除：")
            for item in conflicts:
                print("  !", item)
            return 1
        record_deleted(project, plan_result)
        apply_plan(project, plan_result, dry_run=False)
        print("已清理")
    return 0


if __name__ == "__main__":
    sys.exit(main())