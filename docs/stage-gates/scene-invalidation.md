# Scene invalidation gate (CARD-T22)

Rewriting one scene's prompt must cost one scene, not the whole video. The
graph that computes "this scene changed, so this scene and its downstream are
stale" already existed (`lib/invalidation.py`, CARD-T13) but nothing in a real
run ever asked it. This gate is the production wiring.

## What it does

| moment | what happens |
|---|---|
| the `scene_plan` is written (artifact or checkpoint) | the plan is mirrored into the invalidation graph; every scene whose own content changed is re-versioned and **its** asset unit plus the downstream stages (`edit`, `compose`) go stale |
| the assets stage starts | `python -m lib.scene_invalidation plan --project <id>` returns the scenes to regenerate (`recompute_scenes`) and the scenes whose assets stay valid (`retained_scenes`) |
| the `asset_manifest` is written | the manifest is persisted and any stale-scene reuse is recorded as a **warning** in the write report and as `stale_findings` in the checkpoint metadata; the agent's gate (below) is what requires regeneration |
| the `edit` / `compose` stage runs again | their units clear again — the recompute set converges to empty once the work is really done |

Sibling scenes are never invalidated: their assets stay valid and must not be
regenerated.

## Where it plugs in

Production code, not a side script:

* `lib/artifact_write.py::write_artifact` — `scene_plan` is recorded after it
  is written, stale assets in an `asset_manifest` are reported as warnings;
* `lib/checkpoint.py::write_checkpoint` — the `scene_plan` checkpoint records
  the plan (and puts the plan into `metadata.scene_invalidation`), the
  `assets` checkpoint records the manifest and its `stale_findings`;
* `lib/scene_invalidation.py` — the graph/query API and CLI the assets stage
  calls;
* `skills/pipelines/explainer/asset-director.md` — the **decision** gate:
  regenerate every scene in `recompute_scenes` (or record a human
  `accept`) before writing the manifest. Python does not make this call.

## Who opts in

A pipeline manifest declares it:

```yaml
scene_invalidation: true
```

Only `pipeline_defs/animated-explainer.yaml` declares it today (CARD-T22
J3: the first batch is animated-explainer only). A project of any other
pipeline behaves exactly as before.

## The record

`projects/<project-id>/_pipeline/invalidation.jsonl` — append-only. It names
the scene that changed (`node` event with the new prompt), the unit that went
stale (`stale` event) and the scene that was recomputed (`recompute_plan`
event). `projects/<project-id>/_pipeline/stale_assets.json` holds the
snapshot of the assets that went stale; it is what the write path compares
against.

## Proof it works on a real run

`scripts/scene_invalidation_live_run.py` drives a real animated-explainer
production run on this machine — real image generation, real narration, a real
HyperFrames render — and then rewrites one scene's prompt:

```bash
python scripts/scene_invalidation_live_run.py --env-file <path to .env>
```

It prints the plan before and after the rewrite, the refusal the production
write path issues when the stale asset is reused, and the fingerprints of
every asset file (the sibling scenes keep their mtime *and* their sha256).
The run's own evidence lands in
`projects/<project-id>/_pipeline/live_run_evidence.json`.

## Keeping a stale asset on purpose

When a human decides a stale scene keeps its asset, record the decision — do
not write the manifest with `strict=False`:

```bash
python -m lib.scene_invalidation accept --project <id> --scene <scene-id> --reason "<why>"
```

The decision is stored next to the snapshot and shows up in the audit trail.

## Agent instructions

`skills/pipelines/explainer/asset-director.md` (Step 0) tells the assets
director when to call the plan and what to do with the answer;
`skills/pipelines/explainer/scene-director.md` (Step 8b) tells the scene
director what rewriting a scene costs.
