---
pipeline: short-drama
stage: idea
inputs: []
outputs:
  - brief
  - director_brief
  - reference_breakdown
schemas:
  brief: schemas/artifacts/brief.schema.json
  director_brief: schemas/artifacts/director_brief.schema.json
  reference_breakdown: schemas/artifacts/reference_breakdown.schema.json
slots: []
gates:
  checkpoint_required: true
  human_approval_default: true
  review_point: 1
failure_modes:
  - HOOK_WEAK
  - NARRATIVE_WEAK
  - OTHER
handoff:
  next_stage: beat_map
  artifact: brief
references:
  - pipeline_defs/short-drama.yaml
  - skills/meta/checkpoint-protocol.md
---

# Idea / Brief Director - Short-Drama Pipeline

The pipeline stage is `idea` (the repo-wide planning-stage name); its canonical
artifact is `brief`, and review point 1 records decisions under the review stage
`brief`. Keep the two names straight: `idea` schedules the stage, `brief` names
the artifact and the review vocabulary.

## When to Use

Read this before producing the first artifact of any short-drama episode. The
brief is the only stage where a wrong direction is still cheap to fix: every
later stage inherits its hook, audience, language, and duration. Do not start a
beat map until the user approves the brief.

## Inputs

No upstream artifact. The director gathers the user's premise, the target
platform, the spoken language/dialect, the series context (`series_id`,
`episode_number`, prior episodes, character roster) and the target duration.
When the user supplies a reference video, route through
`skills/meta/video-reference-analyst.md` first and record the grounded summary
in `brief.reference_material`.

When the user supplies a **benchmark to adapt from** (a hit episode, a link, a
clip they want to learn the opening from), that is a different input from a
reference video: it makes `brief.reference_material` non-empty, which turns on
the `reference_breakdown` requirement below.

## Outputs

Produce a schema-valid `brief` at
`projects/<project-id>/artifacts/brief.json`:

- `hook`: the visible conflict of the first 2-3 seconds, written as a shot, not
  as a title card.
- `key_points`: three to five escalating story beats.
- `core_message`: one sentence the episode must land.
- `target_audience`, `target_platform` (TikTok), `target_duration_seconds`
  (60-120 for P0), `tone`, `style`.

Also write the `director_brief` at
`projects/<project-id>/artifacts/director_brief.json` (v2.5 DIR-01). It is the
director's creative contract and carries exactly seven fields:
`hook_strategy`, `emotional_arc`, `dramatic_question`, `pacing_philosophy`,
`visual_tone`, `sound_emotional_curve`, `audience_emotional_trigger`. Every
downstream agent reads it (DIR-06); a missing field is an unspecified director
intent, not an optional field, so do not leave any blank.

## Reference Breakdown (v2.9 OPEN-01 / OPEN-03)

Produce `projects/<project-id>/artifacts/reference_breakdown.json` **before**
the brief whenever `brief.reference_material` is non-empty. The manifest
declares `reference_breakdown_gate: true`, so the `idea` checkpoint cannot be
written as `completed` or `awaiting_human` without it. An original episode with
no benchmark does not produce one.

1. **Query the three libraries first** (v2.9 OPEN-05). A new benchmark is
   rarely a new structure:

   ```bash
   python -m lib.shortdrama_library query --structure-name "<structure>" --node "<node>" --variable "<variable>"
   ```

   Read `data/shortdrama_library/{structures,variables,experiments}.yaml`
   through that command. Every record carries `has_published_data`: `true`
   means a published episode actually ran it, `false` means it is an untested
   structure or variable — keep the two apart when you brief the user, and
   never present an unverified entry as a proven one.

2. **Screen the benchmark** (`source.selection`): `fresh_within_7d` (still hot
   within 7 days), `low_follower_hit` (a low-follower account that
   over-performed), `production_feasible` (characters and locations
   concentrated enough to produce), `specific_hook_identified` (you can name
   the exact action or line that kept *you* watching). Record the evidence in
   `selection.notes`.

3. **Break the story into nodes** (`nodes`, at least 3). The default template
   is the five-node "underdog asks for help" shape — 弱者 → 求助 → 被拒绝 →
   道出真相 → 被救助 (underdog → asks for help → is refused → tells the truth →
   is helped). It is a template, not a schema enum: any motif with three or
   more nodes is accepted, because only this one shape has been observed to
   repeat.

4. **Write `emotional_expectancy`** — one sentence naming who the audience is
   worried about and what concrete outcome they are waiting for ("does she get
   the bowl of noodles or not"). It must state the same outcome as
   `director_brief.dramatic_question`. Conflict alone is not enough: an
   argument the viewer does not care about is still a scroll-past.

5. **Declare what is kept** (`kept`, at least 1) and **which single variable
   this episode changes** (`changes[]`: `node` must reference a declared node
   id, plus `variable`, `from`, `to`, and the `knock_on` edits the change
   forces on lines, actions, props and later causality).

6. **Declare originality** (`originality`): all four booleans must be true —
   characters, setting, dialogue and visual style are rewritten. Borrow the
   idea layer only, per `data/tropes/english_tropes.yaml`; never carry over
   specific plot, characters or lines.

Three migration moves that have worked (method hints, not rules):

- **Turn a line into an action** — if the benchmark's hook is a spoken
  accusation, stage the same pressure as something the character *does*.
- **Swap a prop, then pay it off** — a changed prop needs a setup and a payoff
  (`payoff_link`); a prop that appears once is decoration.
- **Add the missing causality in the middle** — if the benchmark's middle is
  thin, state the cause the later turn depends on.

## Slots

This stage resolves no capability slot. It is pure planning: zero external API
calls, zero spend. If a tool would be needed to inspect a reference, use the
local analysis tools and record their output in `reference_material`.

## Render Runtime Contract

The pipeline has no separate `proposal` stage, so the runtime conversation
happens here, before the brief is approved. When both Remotion and hyperframes
are available on the machine, **Present Both** runtimes to the user with a
one-sentence strength, a one-sentence tradeoff, and a recommendation tied to
this episode. Wait for explicit approval, then record the choice as
`render_runtime` in the brief metadata and log a `render_runtime_selection`
decision with every considered runtime in `options_considered`. If only one
runtime is installed, say so explicitly and record why the other was rejected.
Never silently default to Remotion; the runtime is carried unchanged through
assembly and delivery.

## Music Availability Preflight (D20)

The brief is the last zero-cost moment to catch a missing music library. Check
`music_library/` (via the `music_library` tool) for at least one registered
track that fits this episode's emotional arc (`music_library/licenses.json`).
If the library is empty or nothing fits, tell the user now and mark the episode
BLOCKED before any downstream spend: short-drama P0 requires a music bed
(AUD-08 revision) and sound_design may only use registered library tracks.
Never defer this to assembly, where the video budget is already spent.

## Gates

Checkpoint required, `human_approval_default: true` (review point 1). Present
the hook, the one-sentence proposition, the audience, and the duration. Then
stop and end the turn. Do not continue into `beat_map` in the same response.

## Failure Modes

- `HOOK_WEAK`: the opening is exposition, a date card, or a voice-over. Rewrite
  it as a visible conflict and re-present the brief.
- `NARRATIVE_WEAK`: the premise has no stakes or no reversal. Escalate the
  conflict before the beat map.
- `OTHER`: anything that does not fit; record evidence in the review decision.

## Process

1. Interrogate the premise: who wants what, who blocks it, what changes.
2. If a benchmark exists, query the three libraries, then write the
   `reference_breakdown` (screening, nodes, `emotional_expectancy`, kept,
   changes, originality) before drafting the brief.
3. Write three hook candidates and pick the most physical one.
4. Fix the language/dialect now; it cannot drift after TTS is chosen.
5. Fill the brief artifact and the seven-field `director_brief`, then
   self-evaluate both against their schemas.
6. Run the music availability preflight (D20); if the library cannot cover the
   emotional arc, mark the episode BLOCKED and say so in the checkpoint.
7. Write the `idea`-stage checkpoint with every produced artifact and present
   it.

## Self-Evaluate

Before checkpointing, answer: can a stranger name the conflict from the hook
alone? Can they also name **who they are worried about and what outcome they
are waiting for** — and does `director_brief.dramatic_question` state that same
outcome? Is the audience concrete? Is the duration compatible with the
120-second retention shape? Does `music_library/` hold a registered track that
fits this episode's emotional arc? If any answer is no, revise before asking
for approval.