#!/usr/bin/env python3
"""CARD-T22 evidence run: rewrite one scene, recompute only that scene.

Drives the animated-explainer pipeline on this machine with the real tools
(real image generation through ``image_selector``, real local narration through
``piper_tts``, a real HyperFrames compose) and — the part CARD-T22 is about —
through the *production write path* (``lib.artifact_write.write_artifact`` /
``lib.checkpoint.write_checkpoint``), which is where the scene invalidation is
wired in.

This script is an evidence harness, not a second production path: every stage
boundary goes through the same functions the agent calls, and the assets stage
asks the pipeline what has to be recomputed instead of assuming.

What the printed EVIDENCE block shows:

* the first pass generates one image per scene plus one narration per script
  section and renders a video;
* rewriting **one** scene's prompt marks **only that scene** stale;
* the recompute regenerates that scene's image only — the sibling scenes' files
  keep their mtime *and* their hash;
* writing a manifest that still carries the stale scene's old asset is refused
  by the production write path.

Usage::

    python scripts/scene_invalidation_live_run.py --env-file D:/Code/OpenMontage/.env
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Optional

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# risk:suppressed-warning reason:"import must follow the sys.path insertion above so the script resolves repo modules; the E402 suppression is intentional" owner:@kevinwanghd reviewed:2026-12-12
from dotenv import load_dotenv  # noqa: E402

# risk:suppressed-warning reason:"import must follow the sys.path insertion above so the script resolves repo modules; the E402 suppression is intentional" owner:@kevinwanghd reviewed:2026-12-12
from lib.artifact_write import ArtifactWriteError, write_artifact  # noqa: E402
# risk:suppressed-warning reason:"import must follow the sys.path insertion above so the script resolves repo modules; the E402 suppression is intentional" owner:@kevinwanghd reviewed:2026-12-12
from lib.checkpoint import init_project, write_checkpoint  # noqa: E402
# risk:suppressed-warning reason:"import must follow the sys.path insertion above so the script resolves repo modules; the E402 suppression is intentional" owner:@kevinwanghd reviewed:2026-12-12
from lib.paths import PROJECTS_DIR  # noqa: E402
# risk:suppressed-warning reason:"import must follow the sys.path insertion above so the script resolves repo modules; the E402 suppression is intentional" owner:@kevinwanghd reviewed:2026-12-12
from lib.scene_invalidation import asset_recompute_plan  # noqa: E402
# risk:suppressed-warning reason:"import must follow the sys.path insertion above so the script resolves repo modules; the E402 suppression is intentional" owner:@kevinwanghd reviewed:2026-12-12
from tools.tool_registry import registry  # noqa: E402

# risk:untested reason:"live evidence harness: requires real provider keys, a local Piper model and a real HyperFrames render; there is no deterministic unit-test path" owner:@kevinwanghd reviewed:2026-12-12

DEFAULT_PROJECT = "t22-scene-invalidation"

#: The scene whose prompt the run rewrites in the second half.
REVISED_SCENE = "scene-2"


# ---------------------------------------------------------------------------
# the production content (a real, small explainer: "why is the sky blue?")
# ---------------------------------------------------------------------------

RESEARCH_BRIEF = {
    "version": "1.0",
    "topic": "Why is the sky blue?",
    "research_date": "2026-12-11",
    "landscape": {
        "existing_content": [
            {"title": "The Atmosphere (UCAR SciEd learning zone)",
             "url": "https://scied.ucar.edu/learning-zone/atmosphere",
             "source": "UCAR SciEd", "angle": "atmosphere as a layered system",
             "what_it_covers": "how the atmosphere is structured and what it does",
             "what_it_misses": "no visual treatment of scattered light",
             "engagement_signal": "teachers use it as a unit opener"},
            {"title": "Earth Observatory (NASA)",
             "url": "https://science.nasa.gov/earth/earth-observatory/",
             "source": "NASA", "angle": "the atmosphere seen from orbit",
             "what_it_covers": "real photographs of the atmosphere from space",
             "what_it_misses": "no mechanism behind the colour",
             "engagement_signal": "the images are the hook"},
            {"title": "Optical effects (Met Office)",
             "url": "https://weather.metoffice.gov.uk/learn-about/weather/optical-effects",
             "source": "Met Office", "angle": "everyday optical effects",
             "what_it_covers": "rainbows, halos, blue sky, sunsets",
             "what_it_misses": "no quantitative sense of the scattering law",
             "engagement_signal": "curiosity: why is the sky not green?"},
        ],
        "saturated_angles": ["a list of every colour the sky can be"],
        "underserved_gaps": [
            "no explainer shows the same scene at noon and at sunset and "
            "explains both with one mechanism",
        ],
    },
    "data_points": [
        {"claim": "Air molecules scatter short wavelengths far more strongly "
                  "than long ones — roughly with the inverse fourth power of "
                  "the wavelength.",
         "source_url": "https://scied.ucar.edu/learning-zone/atmosphere",
         "source_name": "UCAR SciEd — The Atmosphere",
         "credibility": "secondary_source", "surprise_factor": "notable",
         "usable_as": "hook support"},
        {"claim": "The blue we see overhead is sunlight that was scattered "
                  "toward us by air molecules, not the light that came "
                  "straight from the sun.",
         "source_url": "https://science.nasa.gov/earth/earth-observatory/",
         "source_name": "NASA Earth Observatory",
         "credibility": "primary_source", "surprise_factor": "counterintuitive",
         "usable_as": "the core reveal"},
        {"claim": "At sunset the light travels a far longer path through the "
                  "atmosphere, so the short wavelengths are scattered away and "
                  "the long ones survive.",
         "source_url": "https://weather.metoffice.gov.uk/learn-about/weather/optical-effects",
         "source_name": "Met Office — Optical effects",
         "credibility": "primary_source", "surprise_factor": "expected",
         "usable_as": "payoff"},
    ],
    "audience_insights": {
        "common_questions": [
            "Why is the sky blue but not green?",
            "Why are sunsets red if the sky is blue?",
            "Why is the sky a different colour near the horizon?",
        ],
        "misconceptions": [
            {"myth": "The sky is blue because it reflects the ocean.",
             "reality": "The blue is scattered sunlight; there is no water "
                        "involved in a clear-sky view."},
        ],
        "knowledge_level": "beginner",
    },
    "angles_discovered": [
        {"name": "One mechanism, two skies",
         "hook": "The same physics gives you a blue noon and a red sunset.",
         "type": "data_driven",
         "why_now": "people see both every day and connect neither"},
        {"name": "The sky is a scattering chamber",
         "hook": "Every molecule in the air is a tiny billiard ball for light.",
         "type": "narrative", "why_now": "the molecule picture is memorable"},
        {"name": "Why not green",
         "hook": "The sun is greenish; the sky is not. Here is why.",
         "type": "contrarian", "why_now": "a question people search for"},
    ],
    "sources": [
        {"url": "https://scied.ucar.edu/learning-zone/atmosphere",
         "title": "The Atmosphere — UCAR SciEd learning zone",
         "used_for": "the scattering law behind scene 2", "reliability": "secondary"},
        {"url": "https://science.nasa.gov/earth/earth-observatory/",
         "title": "NASA Earth Observatory",
         "used_for": "what the atmosphere looks like from orbit",
         "reliability": "primary"},
        {"url": "https://www.noaa.gov/jetstream",
         "title": "NOAA JetStream — the atmosphere",
         "used_for": "the layered structure of the atmosphere", "reliability": "primary"},
        {"url": "https://weather.metoffice.gov.uk/learn-about/weather/optical-effects",
         "title": "Met Office — optical effects",
         "used_for": "sunset colours and the horizon effect", "reliability": "primary"},
        {"url": "https://science.nasa.gov/earth/earth-observatory/blue-marble-next-generation/",
         "title": "NASA — Blue Marble: Next Generation",
         "used_for": "the view of the blue atmosphere from space",
         "reliability": "primary"},
    ],
}

PROPOSAL_PACKET = {
    "version": "1.0",
    "concept_options": [
        {"id": "c1", "title": "One mechanism, two skies",
         "hook": "Blue noon and red sunset come from the same physics.",
         "narrative_structure": "problem_solution",
         "visual_approach": "clean geometric illustration, white beam on deep "
                             "blue, warm sunset palette in the last scene",
         "target_duration_seconds": 24,
         "why_this_works": "one idea, two payoffs, and the payoff is the thing "
                           "people already wondered about"},
        {"id": "c2", "title": "The molecule billiard table",
         "hook": "Light is a ball, the air is a room full of bumpers.",
         "narrative_structure": "analogy",
         "visual_approach": "illustrated analogy, many small dots and rays",
         "target_duration_seconds": 24,
         "why_this_works": "the analogy carries the mechanism"},
        {"id": "c3", "title": "Why not green",
         "hook": "The sun is greenish and the sky is not — that is the clue.",
         "narrative_structure": "myth_busting",
         "visual_approach": "question-mark typography over a spectrum strip",
         "target_duration_seconds": 24,
         "why_this_works": "answers a question people actually ask"},
    ],
    "selected_concept": {"concept_id": "c1",
                         "rationale": "one mechanism, two payoffs — the "
                                      "strongest hook-to-payoff ratio of the three"},
    "production_plan": {
        "pipeline": "animated-explainer",
        "playbook": "clean-professional",
        "stages": [
            {"stage": "assets", "tools": [
                {"tool_name": "image_selector", "role": "one illustration per scene",
                 "provider": "minimax", "available": True},
                {"tool_name": "piper_tts", "role": "one narration line per script section",
                 "provider": "piper", "available": True},
            ], "approach": "three stills, one per scene, plus local narration"},
        ],
        "render_runtime": "hyperframes",
        "renderer_family": "explainer-teacher",
    },
    "metadata": {
        "render_runtime_note": "Remotion is not installed on this machine "
                               "(video_compose render_engines: remotion=false, "
                               "hyperframes=true, ffmpeg=true). HyperFrames is "
                               "the runtime that can render stills with audio.",
    },
    "cost_estimate": {
        "total_estimated_usd": 0.05,
        "line_items": [
            {"tool": "image_selector", "operation": "generate 3 images",
             "quantity": 3, "estimated_usd": 0.04},
            {"tool": "piper_tts", "operation": "generate 3 narration lines",
             "quantity": 3, "estimated_usd": 0.0},
        ],
        "budget_verdict": "within_budget",
    },
    "approval": {"status": "approved"},
}

SCRIPT = {
    "version": "1.0",
    "title": "Why Is the Sky Blue?",
    "total_duration_seconds": 24,
    "sections": [
        {"id": "s1",
         "text": "Every clear noon, the sky is blue. But the sun itself is not "
                 "blue — so where does the blue come from?",
         "start_seconds": 0, "end_seconds": 8},
        {"id": "s2",
         "text": "Air is full of molecules, and those molecules bounce light "
                 "around — but not equally. Short wavelengths are scattered far "
                 "more strongly than long ones.",
         "start_seconds": 8, "end_seconds": 16},
        {"id": "s3",
         "text": "So a blue sky is sunlight scattered toward you. At sunset the "
                 "light travels a much longer path, the blue is scattered away, "
                 "and the red survives.",
         "start_seconds": 16, "end_seconds": 24},
    ],
}

SCENE_PLAN = {
    "version": "1.0",
    "style_playbook": "clean-professional",
    "scenes": [
        {"id": "scene-1", "type": "generated",
         "description": "A single white beam of sunlight entering from frame "
                        "left into a deep blue sky, minimal geometric shapes, "
                        "no text",
         "start_seconds": 0, "end_seconds": 8, "script_section_id": "s1"},
        {"id": "scene-2", "type": "generated",
         "description": "A field of small neutral air molecules scattering a "
                        "white beam into short blue rays and long red rays, "
                        "clean scientific illustration, no text",
         "start_seconds": 8, "end_seconds": 16, "script_section_id": "s2"},
        {"id": "scene-3", "type": "generated",
         "description": "A low sun over a warm orange horizon with a deep blue "
                        "sky above, minimal geometric shapes, no text",
         "start_seconds": 16, "end_seconds": 24, "script_section_id": "s3"},
    ],
}

#: The prompt the asset stage sends to the image provider per scene.
SCENE_PROMPTS = {
    "scene-1": "A single white beam of sunlight entering from frame left into a "
               "deep blue sky, minimal flat geometric shapes, clean editorial "
               "illustration, no text",
    "scene-2": "A field of small neutral air molecules scattering a white beam "
               "into short blue rays and long red rays, clean scientific "
               "illustration, minimal, no text",
    "scene-3": "A low sun over a warm orange horizon with a deep blue sky "
               "above, minimal flat geometric shapes, clean editorial "
               "illustration, no text",
}

#: The rewritten prompt for the revised scene (the change CARD-T22 is about).
REVISED_PROMPT = (
    "A field of small neutral air molecules scattering a white beam into short "
    "blue rays and long red rays, seen from the side, clean scientific "
    "illustration, minimal, no text"
)

#: The voice the narration is produced with (local Piper).
VOICE_ID = "en_US-lessac-medium"
NARRATOR_ID = "ch_narrator"


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------

def banner(text: str) -> None:
    print(f"\n{'=' * 78}\n{text}\n{'=' * 78}")


def require_human_approval(stage: str, artifacts: dict[str, Any]) -> None:
    """Ask the operator to approve a gated checkpoint in person.

    The evidence run writes through the production ``write_checkpoint`` path,
    which treats ``human_approved=True`` as a recorded human decision. The
    script must not assert that decision itself: it shows the stage and its
    artifact keys, then requires the operator to type the stage name. Any other
    input aborts before the ``completed`` checkpoint is written.
    """
    keys = ", ".join(sorted(artifacts)) or "no artifacts"
    print(f"\n[human approval required] stage={stage!r} artifacts: {keys}")
    try:
        answer = input(
            f"Review the {stage!r} artifacts, then type {stage!r} to approve "
            f"this checkpoint (anything else aborts): "
        )
    except EOFError:
        print("No interactive console available; cannot record human approval.")
        sys.exit(2)
    if answer.strip() != stage:
        print(f"Approval declined for {stage!r}; stopping before writing "
              f"'completed'.")
        sys.exit(2)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def fingerprint(path: Path) -> dict[str, Any]:
    stat = path.stat()
    return {"path": str(path), "mtime_ns": stat.st_mtime_ns,
            "size": stat.st_size, "sha256": sha256_file(path)}


def ffprobe(path: Path) -> dict[str, Any]:
    cmd = ["ffprobe", "-v", "quiet", "-print_format", "json",
           "-show_format", "-show_streams", str(path)]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if proc.returncode != 0:
        return {"error": proc.stderr.strip()[:400]}
    data = json.loads(proc.stdout)
    fmt = data.get("format", {})
    streams = data.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"), {})
    audio = next((s for s in streams if s.get("codec_type") == "audio"), {})
    return {
        "duration_seconds": round(float(fmt.get("duration", 0)), 2),
        "size_bytes": int(fmt.get("size", 0)),
        "video_codec": video.get("codec_name"),
        "audio_codec": audio.get("codec_name"),
        "resolution": f"{video.get('width')}x{video.get('height')}",
        "fps": video.get("r_frame_rate"),
    }


def find_piper_model(explicit: Optional[str] = None) -> Optional[Path]:
    """Locate a local Piper voice model (no network, no API key)."""
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit))
    env_model = os.environ.get("PIPER_MODEL")
    if env_model:
        candidates.append(Path(env_model))
    # The main checkout holds the voice model on the machines that run this.
    home = Path(os.environ.get("OPENMONTAGE_HOME") or "D:/Code/OpenMontage")
    candidates += [
        Path.home() / ".piper" / "models" / f"{VOICE_ID}.onnx",
        home / f"{VOICE_ID}.onnx",
    ]
    models_dir = Path.home() / ".piper" / "models"
    if models_dir.is_dir():
        candidates += sorted(models_dir.glob("*.onnx"))
    for candidate in candidates:
        if candidate.is_file() and candidate.with_suffix(
            candidate.suffix + ".json"
        ).is_file():
            return candidate
    return None


# ---------------------------------------------------------------------------
# the asset stage — driven by the invalidation plan
# ---------------------------------------------------------------------------

class AssetStage:
    """Generates assets for the scenes the pipeline says have to be redone."""

    def __init__(self, project_dir: Path, project_id: str, piper_model: Optional[Path],
                 prompts: Optional[dict[str, str]] = None):
        self.project_dir = project_dir
        self.project_id = project_id
        self.piper_model = piper_model
        self.prompts = prompts or SCENE_PROMPTS
        self.spend_usd = 0.0
        self.generated: list[str] = []
        self.kept: list[str] = []
        self.entries: dict[str, dict[str, Any]] = {}

    # -- tools --

    def _generate_image(self, scene_id: str, output: Path) -> dict[str, Any]:
        result = registry.get("image_selector").execute({
            "prompt": self.prompts[scene_id],
            "output_path": str(output),
            "aspect_ratio": "16:9",
        })
        if not result.success:
            raise RuntimeError(f"image generation failed for {scene_id}: {result.error}")
        cost = float(result.cost_usd or 0.0)
        self.spend_usd += cost
        provider = str((result.data or {}).get("provider") or "unknown")
        model = str((result.data or {}).get("model") or "unknown")
        print(f"    [paid] image_selector -> {provider} ({model}) "
              f"${cost:.4f} -> {output.name}")
        return {
            "provider": provider, "model": model,
            "sha256": sha256_file(output),
            "path": str(output.relative_to(self.project_dir)).replace("\\", "/"),
        }

    def _generate_narration(self, section_id: str, text: str,
                            output: Path) -> dict[str, Any]:
        if not self.piper_model:
            raise RuntimeError("no local Piper voice model found")
        result = registry.get("piper_tts").execute({
            "text": text,
            "output_path": str(output),
            "model": str(self.piper_model),
        })
        if not result.success:
            raise RuntimeError(f"narration failed for {section_id}: {result.error}")
        print(f"    [local] piper_tts -> {output.name} "
              f"({output.stat().st_size} bytes)")
        return {
            "provider": "piper", "model": VOICE_ID,
            "sha256": sha256_file(output),
            "path": str(output.relative_to(self.project_dir)).replace("\\", "/"),
            "duration_seconds": ffprobe(output).get("duration_seconds"),
        }

    # -- manifest entries --

    def _image_entry(self, scene_id: str, provenance: dict[str, Any],
                     suffix: str = "") -> dict[str, Any]:
        return {
            "id": f"img-{scene_id}", "type": "image",
            "path": provenance["path"], "source_tool": "image_selector",
            "scene_id": scene_id, "prompt": self.prompts[scene_id],
            "cost_usd": 0.0035, "provider": provenance["provider"],
            "model": provenance["model"],
            "provenance": {k: provenance[k] for k in ("provider", "model", "sha256")},
        }

    def _narration_entry(self, section_id: str, scene_id: str,
                         provenance: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": f"nar-{section_id}", "type": "narration",
            "path": provenance["path"], "source_tool": "piper_tts",
            "scene_id": scene_id, "prompt": "", "cost_usd": 0.0,
            "provider": provenance["provider"], "model": provenance["model"],
            "duration_seconds": provenance.get("duration_seconds"),
            "provenance": {
                "provider": provenance["provider"], "model": provenance["model"],
                "sha256": provenance["sha256"],
                "voice_id": VOICE_ID, "character_id": NARRATOR_ID,
            },
            "voice_performance": {
                "source_section_id": section_id,
                "delivery_cues_applied": False,
                "provider_text_used": True,
                "provider_settings": {"engine": "piper", "model": VOICE_ID},
            },
        }

    # -- the stage itself --

    def run(self, previous: Optional[dict[str, Any]] = None) -> tuple[dict[str, Any], dict[str, Any]]:
        """Generate what the plan says has to be generated; keep the rest.

        Returns ``(plan, manifest)``: the plan is what the pipeline asked for,
        the manifest is what was really produced.
        """
        plan = asset_recompute_plan(self.project_id, project_dir=self.project_dir)
        stale = set(plan["stale_scenes"])
        previous_entries = {
            str(a.get("id")): a for a in (previous or {}).get("assets") or []
            if isinstance(a, dict)
        }
        images_dir = self.project_dir / "assets" / "images"
        audio_dir = self.project_dir / "assets" / "audio"
        images_dir.mkdir(parents=True, exist_ok=True)
        audio_dir.mkdir(parents=True, exist_ok=True)

        for scene in SCENE_PLAN["scenes"]:
            scene_id = str(scene["id"])
            section_id = str(scene["script_section_id"])
            section = next(s for s in SCRIPT["sections"] if s["id"] == section_id)

            # -- the image --
            image_id = f"img-{scene_id}"
            if scene_id in stale:
                suffix = "-v2" if previous_entries else ""
                target = images_dir / f"{scene_id}{suffix}.png"
                provenance = self._generate_image(scene_id, target)
                self.entries[image_id] = self._image_entry(scene_id, provenance)
                self.generated.append(image_id)
            elif image_id in previous_entries:
                # The scene did not change: its asset is still valid — reuse
                # the file that is already on disk, do not regenerate it.
                self.entries[image_id] = dict(previous_entries[image_id])
                self.kept.append(image_id)
            else:
                provenance = self._generate_image(scene_id, images_dir / f"{scene_id}.png")
                self.entries[image_id] = self._image_entry(scene_id, provenance)
                self.generated.append(image_id)

            # -- the narration (one line per script section) --
            narration_id = f"nar-{section_id}"
            if narration_id in previous_entries:
                # The script did not change: the words did not change either,
                # so the recorded line is still the right audio.
                self.entries[narration_id] = dict(previous_entries[narration_id])
                self.kept.append(narration_id)
            else:
                target = audio_dir / f"narration-{section_id}.wav"
                provenance = self._generate_narration(section_id, section["text"], target)
                self.entries[narration_id] = self._narration_entry(
                    section_id, scene_id, provenance)
                self.generated.append(narration_id)

        manifest = {
            "version": "1.0",
            "provenance_version": 1,
            "assets": list(self.entries.values()),
            "total_cost_usd": round(self.spend_usd, 6),
            "metadata": {
                "music_status": "unavailable",
                "music_reason": "no music provider is configured on this machine "
                                "(music_generation 0/6)",
            },
        }
        return plan, manifest


# ---------------------------------------------------------------------------
# the edit + compose stages
# ---------------------------------------------------------------------------

def build_edit_decisions(project_dir: Path,
                         manifest: dict[str, Any]) -> dict[str, Any]:
    """One cut per scene, laid out on the timeline; narration per section."""
    lookup = {a["id"]: a for a in manifest["assets"]}
    plan = json.loads(
        (project_dir / "artifacts" / "scene_plan.json").read_text(encoding="utf-8")
    )
    cuts = []
    narration_segments = []
    for scene in plan["scenes"]:
        scene_id = str(scene["id"])
        start = float(scene["start_seconds"])
        end = float(scene["end_seconds"])
        cuts.append({
            "id": f"cut-{scene_id}", "source": f"img-{scene_id}",
            "in_seconds": start, "out_seconds": end, "layer": "primary",
            "transform": {"animation": "ken-burns-slow-zoom"},
        })
        narration_id = f"nar-{scene['script_section_id']}"
        if narration_id in lookup:
            duration = float(
                lookup[narration_id].get("duration_seconds") or (end - start)
            )
            narration_segments.append({
                "asset_id": narration_id,
                "start_seconds": start,
                "end_seconds": min(end, start + duration),
            })
    return {
        "version": "1.0",
        "render_runtime": "hyperframes",
        "renderer_family": "explainer-teacher",
        "cuts": cuts,
        "audio": {"narration": {"segments": narration_segments}, "music": {}},
        "subtitles": {"enabled": False},
        "metadata": {
            "playbook": "clean-professional",
            "target_duration_seconds": float(SCRIPT["total_duration_seconds"]),
        },
    }


def render(project_dir: Path, manifest: dict[str, Any],
           edit_decisions: dict[str, Any], output_name: str) -> dict[str, Any]:
    """Real compose through the production tool (video_compose).

    The runtime probe inside the tool reaches out to the npm registry; that
    probe fails from time to time on a flaky connection. A probe failure is
    not a render failure, so the call is retried — nothing else is changed.
    """
    renders = project_dir / "renders"
    renders.mkdir(parents=True, exist_ok=True)
    output = renders / output_name
    cwd = Path.cwd()
    last_error = ""
    for attempt in range(1, 4):
        try:
            # The manifest paths are relative to the project directory, so the
            # compose runs from there (the agent's working directory).
            os.chdir(project_dir)
            result = registry.get("video_compose").execute({
                "operation": "render",
                "edit_decisions": edit_decisions,
                "asset_manifest": manifest,
                "proposal_packet": PROPOSAL_PACKET,
                "output_path": str(output),
            })
        finally:
            os.chdir(cwd)
        if result.success:
            break
        last_error = str(result.error)
        if "not available on this machine" not in last_error:
            raise RuntimeError(f"compose failed: {last_error}")
        print(f"    [retry {attempt}] runtime probe failed, retrying in 10s")
        time.sleep(10)
    else:
        raise RuntimeError(f"compose failed: {last_error}")
    review = (result.data or {}).get("final_review") or {}
    return {
        "output": output,
        "probe": ffprobe(output),
        "final_review_status": review.get("status"),
        "final_review_issues": review.get("issues_found") or [],
    }


def write_render_report(project_dir: Path, render_info: dict[str, Any],
                        output_rel: str) -> dict[str, Any]:
    probe = render_info["probe"]
    report = {
        "version": "1.0",
        "outputs": [{
            "path": output_rel,
            "format": "mp4",
            "codec": probe.get("video_codec"),
            "audio_codec": probe.get("audio_codec"),
            "resolution": probe.get("resolution"),
            "fps": 30,
            "duration_seconds": probe.get("duration_seconds", 0),
            "file_size_bytes": probe.get("size_bytes", 0),
        }],
        "render_grammar": "explainer-teacher",
        "verification_notes": [
            f"ffprobe: {probe}",
            f"final_review: {render_info['final_review_status']}",
        ],
    }
    write_artifact(project_dir, "render_report", report)
    return report


# ---------------------------------------------------------------------------
# the run
# ---------------------------------------------------------------------------

def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", default=DEFAULT_PROJECT)
    parser.add_argument("--env-file", default=os.environ.get("OPENMONTAGE_ENV_FILE"),
                        help="path to the .env with the provider keys")
    parser.add_argument("--keep-project", action="store_true",
                        help="reuse an existing project directory")
    parser.add_argument("--piper-model", default=None,
                        help="path to a local Piper voice model (.onnx)")
    args = parser.parse_args(argv)

    env_files = [p for p in (args.env_file, str(ROOT / ".env")) if p]
    loaded = []
    for candidate in env_files:
        path = Path(candidate)
        if path.is_file():
            load_dotenv(path)
            loaded.append(str(path))
    if loaded:
        print("env:", ", ".join(loaded))

    registry.discover("tools")

    project_dir = PROJECTS_DIR / args.project
    if project_dir.exists() and not args.keep_project:
        shutil.rmtree(project_dir)
    init_project(args.project, title="Why Is the Sky Blue?",
                 pipeline_type="animated-explainer",
                 style_playbook="clean-professional")

    piper_model = find_piper_model(args.piper_model)
    print("piper model:", piper_model or "NOT FOUND (no narration)")

    # The narrator's voice identity — the artifact gate verifies every audio
    # asset against a character card.
    characters_dir = project_dir / "artifacts" / "characters"
    characters_dir.mkdir(parents=True, exist_ok=True)
    (characters_dir / f"{NARRATOR_ID}.json").write_text(json.dumps({
        "version": "1.0", "character_id": NARRATOR_ID, "name": "Narrator",
        "canonical_description": "Off-screen narrator voice, local Piper "
                                 "lessac-medium model.",
        "tts": {"voice_id": VOICE_ID, "resource_id": "piper-local"},
    }, indent=2), encoding="utf-8")

    banner("STAGES 1-4 — research / proposal / script / scene_plan")
    write_artifact(project_dir, "research_brief", RESEARCH_BRIEF)
    write_checkpoint(PROJECTS_DIR, args.project, "research", "completed",
                     {"research_brief": RESEARCH_BRIEF},
                     pipeline_type="animated-explainer")
    write_artifact(project_dir, "proposal_packet", PROPOSAL_PACKET)
    require_human_approval("proposal", {"proposal_packet": PROPOSAL_PACKET})
    write_checkpoint(PROJECTS_DIR, args.project, "proposal", "completed",
                     {"proposal_packet": PROPOSAL_PACKET},
                     pipeline_type="animated-explainer", human_approved=True)
    write_artifact(project_dir, "script", SCRIPT)
    require_human_approval("script", {"script": SCRIPT})
    write_checkpoint(PROJECTS_DIR, args.project, "script", "completed",
                     {"script": SCRIPT},
                     pipeline_type="animated-explainer", human_approved=True)
    write_artifact(project_dir, "scene_plan", SCENE_PLAN)
    require_human_approval("scene_plan", {"scene_plan": SCENE_PLAN})
    write_checkpoint(PROJECTS_DIR, args.project, "scene_plan", "completed",
                     {"scene_plan": SCENE_PLAN},
                     pipeline_type="animated-explainer", human_approved=True)
    print("  research / proposal / script / scene_plan written (production path)")

    banner("STAGE 5 — assets (first pass): what has to be computed?")
    stage = AssetStage(project_dir, args.project, piper_model)
    first_plan, manifest = stage.run()
    print("  plan:", json.dumps({k: first_plan[k] for k in
                                 ("stale_scenes", "retained_scenes",
                                  "recompute_units")}, ensure_ascii=False))
    write_artifact(project_dir, "asset_manifest", manifest)
    require_human_approval("assets", {"asset_manifest": manifest})
    write_checkpoint(PROJECTS_DIR, args.project, "assets", "completed",
                     {"asset_manifest": manifest},
                     pipeline_type="animated-explainer", human_approved=True)
    print(f"  generated: {stage.generated}")
    print(f"  kept:      {stage.kept}")
    print(f"  spend:     ${stage.spend_usd:.4f}")

    banner("STAGE 6 — edit + compose (real render)")
    edit_decisions = build_edit_decisions(project_dir, manifest)
    write_artifact(project_dir, "edit_decisions", edit_decisions)
    write_checkpoint(PROJECTS_DIR, args.project, "edit", "completed",
                     {"edit_decisions": edit_decisions},
                     pipeline_type="animated-explainer")
    render_info = render(project_dir, manifest, edit_decisions, "final.mp4")
    write_render_report(project_dir, render_info, "renders/final.mp4")
    write_checkpoint(PROJECTS_DIR, args.project, "compose", "completed",
                     {"render_report": json.loads(
                         (project_dir / "artifacts" / "render_report.json")
                         .read_text(encoding="utf-8"))},
                     pipeline_type="animated-explainer")
    print("  render:", json.dumps(render_info["probe"], ensure_ascii=False))
    print("  final_review:", render_info["final_review_status"],
          render_info["final_review_issues"])

    # -- fingerprints of every generated file before the revision --
    before = {
        path.name: fingerprint(path)
        for path in sorted((project_dir / "assets").rglob("*"))
        if path.is_file()
    }

    banner("REVISION — one scene's prompt is rewritten")
    revised = json.loads(json.dumps(SCENE_PLAN))
    for scene in revised["scenes"]:
        if scene["id"] == REVISED_SCENE:
            scene["description"] = (
                "A field of small neutral air molecules scattering a white beam "
                "into short blue rays and long red rays, seen from the side, "
                "clean scientific illustration, no text"
            )
            scene["shot_language"] = {"shot_size": "wide"}
    write_artifact(project_dir, "scene_plan", revised)
    require_human_approval("scene_plan", {"scene_plan": revised})
    write_checkpoint(PROJECTS_DIR, args.project, "scene_plan", "completed",
                     {"scene_plan": revised},
                     pipeline_type="animated-explainer", human_approved=True)
    print(f"  {REVISED_SCENE} prompt rewritten through the production write path")

    plan = asset_recompute_plan(args.project, project_dir=project_dir)
    print("  plan:", json.dumps({k: plan[k] for k in
                                 ("changed_scenes", "stale_scenes",
                                  "retained_scenes", "recompute_units")},
                                ensure_ascii=False))

    banner("RECOMPUTE — only the stale scene (the guard first)")
    try:
        write_artifact(project_dir, "asset_manifest", manifest)
        print("  UNEXPECTED: the stale manifest was accepted")
    except ArtifactWriteError as exc:
        print("  production write path refused the reused asset:")
        print("   ", str(exc))

    stage2 = AssetStage(project_dir, args.project, piper_model,
                        prompts={**SCENE_PROMPTS, REVISED_SCENE: REVISED_PROMPT})
    _, manifest2 = stage2.run(previous=manifest)
    write_artifact(project_dir, "asset_manifest", manifest2)
    require_human_approval("assets", {"asset_manifest": manifest2})
    write_checkpoint(PROJECTS_DIR, args.project, "assets", "completed",
                     {"asset_manifest": manifest2},
                     pipeline_type="animated-explainer", human_approved=True)
    print("  generated:", stage2.generated)
    print("  kept:     ", stage2.kept)
    print(f"  spend:     ${stage.spend_usd + stage2.spend_usd:.4f} (total)")

    banner("STAGES 6-7 — the downstream stages run again")
    edit_decisions2 = build_edit_decisions(project_dir, manifest2)
    write_artifact(project_dir, "edit_decisions", edit_decisions2)
    write_checkpoint(PROJECTS_DIR, args.project, "edit", "completed",
                     {"edit_decisions": edit_decisions2},
                     pipeline_type="animated-explainer")
    render_info2 = render(project_dir, manifest2, edit_decisions2, "final-v2.mp4")
    write_render_report(project_dir, render_info2, "renders/final-v2.mp4")
    write_checkpoint(PROJECTS_DIR, args.project, "compose", "completed",
                     {"render_report": json.loads(
                         (project_dir / "artifacts" / "render_report.json")
                         .read_text(encoding="utf-8"))},
                     pipeline_type="animated-explainer")
    print("  render:", json.dumps(render_info2["probe"], ensure_ascii=False))
    print("  final_review:", render_info2["final_review_status"],
          render_info2["final_review_issues"])

    banner("EVIDENCE")
    final = asset_recompute_plan(args.project, project_dir=project_dir)
    print("  final plan:", json.dumps({k: final[k] for k in
                                      ("stale_scenes", "retained_scenes",
                                       "recompute_units", "recomputed_scenes")},
                                      ensure_ascii=False))
    after = {
        path.name: fingerprint(path)
        for path in sorted((project_dir / "assets").rglob("*"))
        if path.is_file()
    }
    untouched = sorted(
        name for name, fp in before.items()
        if name in after and after[name] == fp
    )
    changed = sorted(
        name for name, fp in before.items()
        if name in after and after[name] != fp
    )
    print("  sibling files untouched (same mtime + same sha256):", untouched)
    print("  files changed:", changed)
    print("  new files:", sorted(set(after) - set(before)))

    print("\n  invalidation.jsonl (the production record):")
    log = project_dir / "_pipeline" / "invalidation.jsonl"
    for line in log.read_text(encoding="utf-8").splitlines():
        event = json.loads(line)
        if event.get("event_type") == "recompute_plan":
            print("   ", json.dumps({
                "ts": event["ts"], "event": "recompute_plan",
                "reason": event["reason"], "changed": event["changed_scenes"],
                "stale": event["stale_scenes"], "retained": event["retained_scenes"],
                "recomputed": event["recomputed_scenes"],
            }, ensure_ascii=False))
        elif event.get("event_type") == "stale":
            print("   ", json.dumps({
                "ts": event["ts"], "event": "stale", "node": event["node_id"],
                "cause": event["cause"],
            }, ensure_ascii=False))

    evidence = {
        "project": args.project,
        "spend_usd": round(stage.spend_usd + stage2.spend_usd, 6),
        "first_plan": plan,
        "final_plan": final,
        "generated_first_pass": stage.generated,
        "generated_after_revision": stage2.generated,
        "kept_after_revision": stage2.kept,
        "files_untouched": untouched,
        "files_changed": changed,
        "renders": {
            "final.mp4": render_info["probe"],
            "final-v2.mp4": render_info2["probe"],
        },
    }
    evidence_path = project_dir / "_pipeline" / "live_run_evidence.json"
    evidence_path.write_text(json.dumps(evidence, indent=2, ensure_ascii=False),
                              encoding="utf-8")
    print(f"\n  evidence file: {evidence_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
