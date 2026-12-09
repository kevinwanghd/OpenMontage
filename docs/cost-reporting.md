# Cost reporting contract (CARD-T05, segment 1)

Every paid tool says **how its cost is observed**. The registry
(`tools/tool_registry.py`) refuses to register a metered / membership tool
that does not declare it.

## The three modes

| Mode | Meaning | Where the number comes from |
|---|---|---|
| `provider` | the tool reports the provider's per-call cost | `ToolResult.cost_usd` (published price or provider-reported usage) |
| `fixed` | subscription / membership gateway: one call always costs the same | `MEMBERSHIP_FIXED_COSTS` in `tools/cost_reporting.py` |
| `unavailable` | the cost cannot be observed | nothing — but a **reason is mandatory** |

`unavailable` is an *enumerated exception*, not a hole: the reason says what
is missing (a price table, a per-run charge, a quote). A tool cannot declare
`unavailable` without one.

## Where the declaration lives

`tools/cost_reporting.py` is the single source of truth:

- `COST_REPORTING` — tool name → mode. Every metered / membership tool has an
  explicit entry; there is no implicit default.
- `COST_REPORTING_REASONS` — tool name → why the cost is not observable.
- `MEMBERSHIP_FIXED_COSTS` — tool name → the fixed charge of one call.

A tool may repeat its mode on the class (`BaseTool.cost_reporting`), but then
the two must agree — the same "one source of truth" rule the billing map uses.

## Membership tools are never free

A membership call has no per-call invoice, but it is not free either: the
account's credits or compute points drop. Recording `0` would tell the cost
router "this provider is free" and hide the subscription spend, so a
membership tool must declare `fixed` and the fixed table must carry a
**positive** charge (in the gateway's own account unit, e.g. `credits`).

The cash value is optional and operator-owned: the gateway publishes no
tariff, so the USD rate comes from the environment
(`MOLICA_USD_PER_CREDIT`, `MOLICA_COST_USD_PER_VIDEO`). With a rate set, the
event's `cost_usd` carries the positive fixed price; without one, `cost_usd`
stays `None` (unknown — never a fake zero) and the event carries
`fixed_cost_amount` / `fixed_cost_unit`.

### When the charge is recorded

Evidence first, text second.

**The tool priced the call in its own unit** — `data["credits_required"]` (or
`charged_units` / `cost_units`). That number decides: `0` means the call was
free (a membership's free standard queue), a positive number means it was
charged.

Without that evidence:

| the tool reports | meaning | recorded |
|---|---|---|
| a successful call with no price | a real charge, price unknown | the fixed table fills the gap |
| a successful call with `0.0` | this call incurred no charge | nothing — no double count |

A **failed** call is charged only with evidence that the provider already
accepted it:

- the result carries submission evidence — a task id (`video_id`, `task_id`,
  `client_id`, `artwork_id`, …), `resumable: true` or `charged: true`; or
- the failure happened after the request went out — a timeout, a dropped
  connection, an unknown submission state, a provider error.

Everything else was never billed: a local validation error, a missing
credential, "credits are too low", "no task was created" (a message that says
nothing was submitted vetoes the failure kind). A provider refund
(`refunded: true`) cancels the charge, and a cache hit never costs anything.

**A membership tool that fails after the provider accepted the request must
report the submission evidence** (a task id or `resumable: true`), otherwise
its charge is lost. `molica_video` does this via `_still_running`.

When the account is unpriced, the recorded cost is **unknown, never zero**:
`cost_usd` is absent while `fixed_cost_amount` carries the positive charge in
the gateway's account unit.

`cost_source = "membership"` identifies the *gateway*, not the charge: the
charge itself is in `cost_usd` / `fixed_cost_amount`.

## What the event log carries

`cost_source` values:

| Value | Meaning |
|---|---|
| `cache_hit` | served from the asset cache, no provider call |
| `membership` | subscription gateway; its charge comes from the fixed table (or is recorded as unknown when the account is unpriced) |
| `provider_reported` | a positive cost the tool measured |
| `declared_unavailable` | the tool declared (with a reason) that its cost cannot be observed |
| `local` | local CPU/GPU work, no API cost |
| `unreported` | zero or missing cost that cannot be distinguished from missing instrumentation |

Finish events additionally carry `cost_reporting`, `cost_reporting_reason`
(only for `unavailable`) and, for membership tools, `fixed_cost_amount` /
`fixed_cost_unit` / `fixed_cost_usd`.

## Token ledger

Money is not the only cost of a model call. `lib/token_ledger.py` records the
token usage a provider reported for one inference call — input / output /
total, provider, model, project, stage — in
`projects/<project>/tokens.jsonl`, and aggregates it by any of those
dimensions.

Rules:

- **Never fabricate usage.** A provider that reports nothing yields
  `usage_reported=False` and `None` counts, not zeros.
- **Never raise into the production path.**
- **Append only.**

A call that cannot be attributed to a project is still recorded, in
`projects/tokens_unscoped.jsonl` — the tokens were spent, and dropping them
would make the ledger say "no tokens were used" when they were.

Wired today: `bailian_chat` (the DashScope free-quota text LLM). It writes no
file, so its `project_dir` input is how a call is attributed to a project.
Not wired yet: `gemini_omni_video`, `seedance_ark`, `dashscope_tts`,
`doubao_tts`, `inworld_tts`.
