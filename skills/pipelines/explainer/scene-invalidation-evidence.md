# Scene Invalidation Evidence — Explainer Pipeline

## When to Use

You are producing reproducible evidence for CARD-T22: **rewriting one scene's
prompt must recompute only that scene.** The mechanism is already wired into
the production write path (`lib/artifact_write`, `lib/checkpoint`,
`lib/scene_invalidation`); this page is the Agent-layer procedure that produces
a real run and records what happened.

The stage order, the content and the decision of what to regenerate stay with
you (the Agent). `scripts/scene_invalidation_live_run.py` only measures — it
does not run the pipeline and it does not write checkpoints.

> Architecture boundary: `ops/review-points.md` — Python does tools and
> persistence only; orchestration, creation, review and checkpoint decisions
> stay in the Agent/skill layer. Never move this procedure into a script.

## Prerequisites

| Layer | Resource | Purpose |
|---|---|---|
| Pipeline skills | `research-director` → `proposal-director` → `script-director` → `scene-director` → `asset-director` → `edit-director` → `compose-director` | The normal animated-explainer run |
| Invalidation decision gate | `asset-director.md` Step 0 | Ask the plan what to recompute |
| Revision prompt rules | `scene-director.md` Step 8b | What rewriting a scene costs |
| Evidence tool | `scripts/scene_invalidation_live_run.py` | Snapshot + verify (read-only) |
| Provider keys | `.env` with the real image provider | A real run needs real assets |

## Procedure

1. **First pass (Agent-driven).** Run the animated-explainer pipeline with the
   real tools, exactly as the skill pages say. Ask the human to approve every
   gated checkpoint; do not assert `human_approved` yourself. The assets stage
   starts at `asset-director` Step 0 (`python -m lib.scene_invalidation plan
   --project <id>`).
2. **Snapshot before the revision.** Once the first render exists, record the
   asset fingerprints:

   ```bash
   python scripts/scene_invalidation_live_run.py snapshot \
       --project <id> --output <workspace>/before.json
   ```

3. **Rewrite one scene.** Follow `scene-director` Step 8b: change a single
   scene's description in the `scene_plan` and write it through the production
   path (`write_artifact` / `write_checkpoint`). Keep the other scenes exactly
   as they were.
4. **Recompute only the stale scene.** Ask the plan, then use the answer — do
   not regenerate retained scenes:

   ```bash
   python -m lib.scene_invalidation plan --project <id>
   ```

   Generate the assets of every scene in `recompute_scenes`; reuse the files of
   `retained_scenes`. Re-run the edit and compose stages so their units clear.
   The narration belongs to the script section, so when only a scene
   description changed, keep the recorded narration.
5. **Collect the evidence.** Run the verification tool on the same project:

   ```bash
   python scripts/scene_invalidation_live_run.py verify \
       --project <id> \
       --before-fingerprints <workspace>/before.json \
       --revised-scene-plan projects/<id>/artifacts/scene_plan.json \
       --revised-scene <scene-id>
   ```

   It writes `projects/<id>/_pipeline/live_run_evidence.json` and prints:
   the current recompute plan, the files that are untouched / changed / new /
   missing, the rewritten scene, and the `recompute_plan` / `stale` events from
   `invalidation.jsonl`.

## Reading the Evidence

- **Pass**: the rewritten scene's image is in `files.changed` (or `files.new`),
  every sibling scene's image is in `files.untouched` (same mtime **and**
  sha256), `plan.retained_scenes` names those siblings, and `plan.stale_scenes`
  is empty once edit/compose re-ran.
- **Fail**: a sibling image shows up in `changed` or `new`; the plan still
  lists a scene as stale after the stages re-ran; or `retained_scenes` does not
  match what stayed on disk.

The tool reports facts only. Decide pass/fail here and record the decision in
the evidence review; do not add a verdict to the script.

## Notes

- The production write path records a stale-asset reuse as a **warning** and
  leaves the decision to the Agent (`asset-director` Step 0); it does not
  refuse the write. Unit tests own that behaviour.
- A human may decide a stale scene keeps its asset; record it with
  `python -m lib.scene_invalidation accept ...` (see
  `docs/stage-gates/scene-invalidation.md`).