# execution

The `execution` block describes **what** to run and **how** cases are processed —
independent of the [runner](runner.md) (which agent runtime) and the backend (Local,
Harbor, EvalHub — always a `--runner` CLI flag). It separates *how many invocations*
(`mode`) from *what to execute* (`skill` **or** `prompt`).

```yaml title="eval.yaml (excerpt)"
execution:
  mode: case              # per-case (default) or batch
  skill: my-skill-name    # skill to test  (mutually exclusive with prompt)
  arguments: "{prompt}"   # resolved per case from input.yaml fields
  # timeout: 3600         # per-invocation wall-clock seconds
  # max_budget_usd: 5.0   # per-invocation cost cap
  # parallelism: 4        # concurrent cases (case mode only)
  # env:
  #   JIRA_TOKEN: $JIRA_TOKEN   # $VAR resolved from the caller's environment
  # project_hooks: true     # carry the project's .claude/settings.json hooks (default)
  # symlinks: [types]       # extra top-level project entries linked into each workspace
```

## Fields

| Field | Type | Default | Notes |
| --- | --- | --- | --- |
| `mode` | `case` \| `batch` | `case` | One invocation per case, or one invocation for all cases. |
| `skill` | string | `""` | Skill name to invoke (`/skill-name`). Mutually exclusive with `prompt`. |
| `prompt` | string | `""` | Direct prompt template — no skill wrapper. Mutually exclusive with `skill`. |
| `arguments` | string | `""` | Template resolved per case from `input.yaml`. See [Templating](#argument-templating). |
| `timeout` | int \| null | `null` → **3600** | Per-invocation wall-clock timeout in seconds. |
| `max_budget_usd` | float \| null | `null` → **100.0** | Per-invocation cost cap. |
| `parallelism` | int \| null | `null` → **1** | Max concurrent case executions (case mode only). Also caps how many cases are judged at once (`null` → CPU count there). |
| `judge_parallelism` | int \| null | `null` → `parallelism` | How many cases are judged at once, independent of `parallelism`. See [Gotchas](#gotchas). |
| `env` | map | `{}` | Env vars injected into each workspace's `.claude/settings.json`. See [env](#injecting-environment-variables). |
| `project_hooks` | bool | `true` | Append the project's `.claude/settings.json` `hooks` to each workspace's settings. See [project hooks](#carrying-the-projects-hooks). |
| `symlinks` | list of names | `[]` | Additional top-level project entries, files or directories, to link into each staged workspace in addition to the defaults. See [staging extra project entries](#staging-extra-project-entries). |
| `steps` | list | `[]` | Multi-step pipeline — sequential agent invocations sharing the case workspace. Replaces `skill`/`prompt`. See [Multi-step pipelines](#multi-step-pipelines). |

!!! note "Nulls become harness defaults"
    `timeout`, `max_budget_usd`, and `parallelism` are optional in the config (`None`).
    They only acquire their effective values (3600 s, $100, sequential) at run time.
    Explicit checks preserve `0` — set `max_budget_usd: 0` and you get a $0 cap, not
    the default.

!!! note "`parallelism` and `judge_parallelism` are checked at load"
    Each must be a whole number or `null`. A whole-number float such as `2.0` loads as `2`.
    Anything else, including `2.7`, a quoted string like `"4"`, or `true`, fails at load
    with an error naming the key. `0` and negative values still load and act as `1`.

## Choosing what to execute

```mermaid
flowchart TD
    E[execution block] --> M{mode}
    M -->|case| C[one invocation per case]
    M -->|batch| B[one invocation, all cases via batch.yaml]
    E --> W{skill or prompt?}
    W -->|skill:| S[/skill-name + arguments/]
    W -->|prompt:| P[direct prompt template]
```

`mode` (how many invocations) and `skill`/`prompt` (what to execute) are orthogonal —
any of the four combinations is valid. See
[the execution model](../../concepts/execution-model.md) for the conceptual overview
and [skill vs prompt](../../guides/skill-vs-prompt.md) for when to use each.

=== "Skill mode (case)"

    One invocation per case; `arguments` is resolved from each case's `input.yaml`.

    ```yaml
    execution:
      mode: case
      skill: rfe.create
      arguments: '--priority {{ input.priority }} "{{ input.prompt }}"'
    ```

=== "Skill mode (batch)"

    One invocation processes all cases; the skill loops internally over `batch.yaml`.

    ```yaml
    execution:
      mode: batch
      skill: rfe.speedrun
      arguments: '--input batch.yaml --headless'
    ```

=== "Prompt mode (case)"

    No skill wrapper — the agent receives the prompt directly. Leave `arguments` empty;
    `prompt` acts as the per-case template.

    ```yaml
    execution:
      mode: case
      prompt: "{{ input.prompt }}"
    ```

## Argument templating

`arguments` (skill mode) and `prompt` (prompt mode) support **two mutually exclusive**
placeholder styles. The style is **auto-detected**: if the template contains `{{` or
`{%`, it is rendered as Jinja2; otherwise brace substitution is used.

=== "Jinja2 — `{{ input.field }}`"

    Rendered with `input` bound to the case's `input.yaml`. Uses `StrictUndefined`, so a
    **missing field raises an error** rather than rendering empty.

    ```yaml
    arguments: '--priority {{ input.priority }} "{{ input.prompt }}"'
    ```

    For genuinely optional fields, guard them explicitly:

    ```yaml
    arguments: '{{ input.get("flags", "") }} {{ input.title | default("") }}'
    ```

=== "Brace — `{field}` / `{field?}`"

    Simple regex substitution against `input.yaml` keys.

    - `{field}` — **required**; a missing (or empty) value raises an error.
    - `{field?}` — **optional**; omitted when the field is missing or empty.

    ```yaml
    arguments: '--title "{title}" {extra_flags?}'
    ```

!!! tip "The `{prompt}` shortcut"
    `{prompt}` is the conventional single-field template — `/eval-analyze` generates it
    by default. In **batch** mode a bare `{prompt}` is filled from the first entry of the
    workspace `batch.yaml`.

!!! warning "Don't mix the two styles"
    A template with any `{{ … }}` is treated as Jinja2 in full — bare `{field}` braces in
    the same string are **not** substituted. Pick one style per template.

## Multi-step pipelines

Some skills form a **pipeline** — e.g. `create → refine → review`. Set `execution.steps`
to run several agent invocations per case, sequentially, in the **same workspace**.
`steps` replaces `skill`/`prompt` and is **case-mode only**.

```yaml
execution:
  mode: case
  steps:
    - id: refine                # required: unique; identifies the step
      skill: strategy-refine    # skill xor prompt, per step
      arguments: "STRAT-{{ input.id }}"
      env: { JIRA_TOKEN: $JIRA_TOKEN }   # merged over execution.env (step wins)
      timeout: 1800             # optional; falls back to execution.timeout
      max_budget_usd: 5.0       # optional; falls back to execution.max_budget_usd
      runner: { type: claude-code, effort: high }   # optional per-step override
    - id: review
      skill: strategy-review
      arguments: "{{ steps.refine.output }}"   # ← reference an earlier step
```

| Step field | Notes |
| --- | --- |
| `id` | Required, unique. Names the step for `{{ steps.<id> }}`, judge `step:`, and the Harbor step. |
| `skill` / `prompt` | One per step (mutually exclusive), same meaning as the top-level fields. |
| `arguments` | Resolved per step (see below). |
| `env` | Merged over `execution.env` (step wins); `$VAR` resolved from the caller. |
| `timeout`, `max_budget_usd`, `runner` | Optional per-step overrides; fall back to the `execution`/top-level defaults. |
| `on_failure` | `fail` (default — abort the remaining steps) or `continue`. |
| `continue_from` | Id of an earlier step whose agent session this step resumes (see below). `claude-code` runner only. |
| `repeat_until`, `max_attempts` | Retry the step until a condition holds, at most `max_attempts` times (see [Retrying a step](#retrying-a-step)). Set both or neither. |

**State passes through the shared workspace.** Every step runs in the same per-case
working directory, so files written by one step are visible to the next — the same model
[Harbor](../../guides/harbor.md) uses. Steps start a **fresh agent conversation** (no
carried context) unless they set `continue_from`.

**Continuing an earlier step's session.** `continue_from: <id>` resumes that step's agent
session instead of starting a new one: the step's `prompt`/`arguments` become the next user
turn, and the agent keeps everything the earlier step saw and did — its tool calls and
reasoning, not just its final message. Use it for a correction or nudge step that should
act like the same agent being told to try again:

```yaml
execution:
  mode: case
  steps:
    - id: analyze
      skill: my-skill
      arguments: "{{ input.ticket }}"
    - id: fix
      continue_from: analyze
      prompt: "The validator rejected your output; see validation.log. Fix it."
```

- `continue_from` must name an **earlier** step. Chains work: a step may continue a step
  that itself continued another.
- Both steps must run on a runner that can resume a session — currently `claude-code`.
  Any other runner (`runner.type`, a step's `runner:` override, or `--agent`) is rejected.
- If the earlier step left no session to resume (it crashed before the agent started),
  the case fails rather than silently starting fresh.
- Each step's metrics (cost, turns, tokens) count only that step's own turns.

**Referencing an earlier step.** A step's `arguments`/`prompt` may use a `{{ steps.<id> }}`
namespace in addition to `{{ input }}`:

- `{{ steps.<id>.output }}` — that step's final assistant message,
- `{{ steps.<id>.exit_code }}`, `{{ steps.<id>.files }}`,
- `{{ hooks.<id>.* }}` — the latest result of a [named hook](hooks.md#hook-results-in-step-templates).

**Shell work around steps** uses [hooks](hooks.md), not a step type: `before_each`/
`after_each` wrap the whole case; the `before_step`/`after_step` phases wrap each step
(with `STEP_ID`/`STEP_INDEX` in the hook env, so a global hook can target one step via
its `condition`).

**Scoring.** By default judges score the whole case (the final step's workspace). Add
`step: <id>` to a judge to scope it to that step's own trace
(`{{ conversation }}`/`{{ tool_trace }}`), while shared files stay whole-case:

```yaml
judges:
  - name: refine_grounding
    step: refine              # scored against the refine step's trace
    prompt_file: eval/prompts/grounding.md
  - name: feasibility        # whole case (final workspace)
    prompt_file: eval/prompts/feasibility.md
```

!!! note "Harbor round-trip"
    `execution.steps` generates a schema 1.4 `[[steps]]` Harbor task (one verifier per
    step; whole-case judges run on the final step). **Local-only**: `after_step` hooks,
    `continue_from`, `repeat_until`, and `{{ steps.<id> }}` / `{{ hooks.<id> }}` argument
    references — on Harbor, steps share state through the filesystem, so pass data between
    them via files rather than `{{ steps.output }}` (any of these fails Harbor task
    generation).

### Retrying a step

`repeat_until` + `max_attempts` re-run a step until a condition holds — typically a
correction step that loops until a validator passes:

```yaml
hooks:
  after_step:
    - id: validate
      command: python3 eval/scripts/validate.py
execution:
  mode: case
  steps:
    - id: analyze
      skill: my-skill
    - id: fix
      continue_from: analyze
      prompt: "Validation failed:\n{{ hooks.validate.output }}\nFix it."
      repeat_until: "{{ hooks.validate.exit_code == 0 }}"
      max_attempts: 3
```

- `repeat_until` is a Jinja template with the same values as the step's `prompt`
  (`input`, `steps`, and [`hooks`](hooks.md#hook-results-in-step-templates)). It must
  render `True` or `False`.
- It is checked **before every attempt**: when it already holds, the step runs **0
  times** (above: `analyze`'s output passed validation, so there is nothing to fix). Each
  attempt's `after_step` hooks refresh `hooks.*` before the next check.
- A reference to a hook that has not run yet counts as "not done". An id that no hook
  declares is rejected at load; any other undefined value (a misspelled field) fails the
  step instead of spending its attempts.
- Still false after `max_attempts` attempts → the step **fails** (exit code 1,
  `repeat_until still false after N attempt(s)`), and its `on_failure` applies. An
  attempt whose agent itself fails also follows `on_failure`, as for any step.
- With `continue_from`, attempt 1 resumes the named step's session and each later attempt
  resumes the previous attempt's — the same agent, told to try again. Without it, each
  attempt starts fresh (any runner). A later step that continues from a step which ran 0
  times resumes the session that step would have continued.
- Step hooks get `STEP_ATTEMPT` (1, 2, …); from attempt 2 the hook logs are named
  `<phase>:<step>.<n>` so earlier attempts' logs are kept.
- The step's metrics (`run_result.json` → `steps.<id>`) sum all attempts and add
  `attempts` and `repeat_until_met`; `steps/<id>/stdout.log` holds every attempt, so a
  `step:` judge sees the whole correction sequence.

## Injecting environment variables

`execution.env` writes variables into each case workspace's `.claude/settings.json`, so
they are visible to both the skill and its [hooks](hooks.md). Values beginning with `$`
are resolved from the **caller's** environment; a `$VAR` that is unset is **silently
omitted**. Literal values pass through unchanged.

```yaml
execution:
  env:
    JIRA_SERVER: http://localhost:8080   # literal
    JIRA_TOKEN: $JIRA_TOKEN              # resolved from os.environ["JIRA_TOKEN"]
```

!!! note "`execution.env` vs `runner.env`"
    `execution.env` targets the **workspace** (available to the skill and its hooks).
    [`runner.env`](runner.md) targets the **runner subprocess** itself. Both support the
    `$VAR` syntax.

!!! note "Managed keys under an OpenRouter plan"
    While `models.skill` is `openrouter:/…`, the provider plan owns the agent's routing
    variables on `execution.env` and the step `env:` blocks as on every other env
    surface — the rule is spelled out once in
    [models.providers → Validation](providers.md#validation). `max_budget_usd` keeps its
    per-invocation meaning; the run-wide pool is
    `models.providers.openrouter.budget.run_usd`.

## Carrying the project's hooks

A skill often relies on hooks declared in its project's `.claude/settings.json` — a
`SessionStart` handler matching `compact` that re-injects the pipeline state after an
auto-compaction, a `Stop` guard that refuses a premature end of turn. The harness
generates its own `settings.json` per workspace, so without a carry-over the skill would
run under eval **without** the machinery it has in production, and the eval would measure
something else.

With `project_hooks: true` (the default) the harness appends every event's handler
groups from the project's `.claude/settings.json` to the workspace settings:

- **after** its own hooks on the same event (`SubagentStop` transcript capture,
  `PreToolUse` tool interception keep running first),
- **before** [`runner.settings`](runner.md#settings), which is merged last and still wins.

Hook commands run with the **workspace** as their cwd, exactly as they run with the
checkout as cwd in production, so a relative command must name a file the harness links
into the workspace (`scripts/`, `.claude/`, `.context/`, …). Set `project_hooks: false`
to run the skill with the harness hooks only. A malformed `hooks` block is skipped, never
raised. Like the permission carry-over, this applies to local workspaces (isolated, batch,
and `workspace_mode: repo`); a Harbor task package carries `eval.yaml` permissions, not the
project's settings file.

```yaml
execution:
  project_hooks: false     # measure the skill without its production hooks
```

## Staging extra project entries

An isolated workspace is not the checkout: `workspace.py` links a fixed set of top-level
project entries into it — `scripts/`, `CLAUDE.md`, `.context/`, `skills/` and the
`.claude/` subdirectories (the workspace gets its own `.claude/settings.json`). A skill
whose scripts resolve a sibling directory next to themselves needs that sibling staged
too: under the fullsend runner the `scripts` link is materialised into a real copy inside
the workspace, so a script resolving its project root as the parent of its own file looks
for `<workspace>/types` and finds nothing.

`execution.symlinks` names additional top-level entries to link, after the defaults:

```yaml
execution:
  symlinks: [types]        # <project>/types -> <workspace>/types
```

- Each entry is a single name under the project root — no path separators, no `..`, not
  absolute (a config load error otherwise). Duplicates are dropped, order kept.
- Names the harness itself writes into a workspace are **reserved** and rejected at config
  load: `batch.yaml`, `case_order.yaml`, `cases`, `subagents`, `repo_snapshot_before.txt`,
  `input.yaml`, `answers.yaml`, `_metadata.yaml`, `hooks`, `tool_handlers.yaml`, `output`,
  `repo_modifications.txt`, `.claude`, `.fullsend-runs`, the runners' staging directories
  (`.staged-plugins`, `.agents`, `.cursor`, `.skills`) and the post-run files (`stdout.log`,
  `stderr.log`, `events.json`, `events.jsonl`, `hook_outputs.yaml`, `steps`, `_modified`),
  plus the first path component of every `outputs[].path` and every shared
  `dataset.workspace.files[].dest`. Linking one would let the harness write through the
  symlink into the project.
- A configured entry that does not exist in the project root, or whose real location lies
  outside the project root and every `runner.plugin_dirs` entry, is **skipped with one
  warning**; the run goes on. A missing default is skipped silently, as before, and
  defaults are not containment-checked.
- A configured entry whose destination already exists in the workspace (for example a
  per-case input file of the same name) **fails staging** with an error naming the entry
  and the colliding path; an existing symlink to the intended project path is left as is.
- Under [`extends:`](extends.md) the list follows the scalar-list policy: the profile's
  entries append to the base's, deduplicated.
- `workspace.py --symlinks a,b` replaces the whole list — the defaults **and** the
  configured entries — when both are given.
- This applies to **local** workspace staging (isolated per-case and batch workspaces).
  [Harbor](../../guides/harbor.md) and [EvalHub](../../guides/evalhub.md) ship project
  resources separately — baked into the task image, bind-mounted, or from a ConfigMap of
  `.claude/skills/`, `scripts/`, `.context/` and `CLAUDE.md` — and do not read this key.
  Staging that must also work under Harbor or EvalHub should use
  [`dataset.workspace.files`](dataset.md) `{dest, source}` instead, which is materialized
  as a real file and carried into Harbor task packages and EvalHub S3 packaging.

## Precedence

CLI flags on `/eval-run` (and `execute.py`) always override the config:

| Config field | CLI override | Falls back to |
| --- | --- | --- |
| `execution.timeout` | `--timeout` | 3600 s |
| `execution.max_budget_usd` | `--max-budget` | $100.0 |
| `execution.parallelism` | `--parallelism` | sequential (1) |
| `execution.judge_parallelism` | `score.py judges --parallelism` | `execution.parallelism`, then CPU count |
| `execution.arguments` / `prompt` | `--skill-args` | config value |
| `models.skill` | `--model` | *(required)* |
| `execution.symlinks` | `workspace.py --symlinks` (replaces defaults and config) | the defaults |

## Validation

These errors are raised at **config load time** (`EvalConfig.from_yaml`), not mid-run:

| Condition | Error |
| --- | --- |
| `mode` not in `case`/`batch` | `execution.mode must be one of ['case', 'batch']` |
| Both `skill` and `prompt` set | `execution.skill and execution.prompt are mutually exclusive` |
| `project_hooks` not a boolean | `execution.project_hooks must be a boolean` |
| `symlinks` not a list of names | `execution.symlinks must be a list of names` |
| A `symlinks` entry with a separator, `..` or empty | `execution.symlinks[] must be a single path segment …` |
| A `symlinks` entry naming a harness-written path | `execution.symlinks entry 'hooks' is reserved: …` |
| Required template field missing at run time | `Missing required field in template: …` |

!!! note "Deprecated top-level `skill:`"
    A top-level `skill:` (outside the `execution` block) still works but is
    auto-normalized into `execution.skill` with a deprecation warning. Author new configs
    with `execution.skill`.

## Gotchas

- **Case *execution* parallelism is case-mode only.** Batch mode is a single invocation, so there is
  nothing to parallelize there. With [`runner.workspace_mode: repo`](runner.md) parallelism is
  forced to `1` (all cases share the repo checkout).
- **`parallelism` also applies to judging.** The `--parallelism` flag (else
  `execution.judge_parallelism`, else `execution.parallelism`, else the CPU count) sets
  how many cases are judged at once, capped at the number of cases; judges within a case
  run sequentially. A higher value sends more simultaneous requests to the judge provider
  and may hit its rate limits — it does not reduce the number of judge calls. Conversely,
  a config that sets a low `execution.parallelism` to pace case *execution* paces judging
  at the same rate unless you decouple the two: set `execution.judge_parallelism` (also
  honored by callers that pass only the config, such as the EvalHub adapter and the
  Python API), or pass `score.py judges --parallelism <n>`.
- **Per-case hooks need case/prompt mode.** `hooks.before_each` / `after_each` are
  ignored in batch mode (a warning is emitted); use `before_all` / `after_all` there. See
  [hooks](hooks.md).
- **`timeout` and `max_budget_usd` are per invocation**, not per run. In case mode they
  apply to each case; the run's total budget is their sum.

## See also

<div class="grid cards" markdown>

- [**eval.yaml reference**](../eval-yaml.md) — all top-level keys
- [**runner**](runner.md) — the agent runtime and `runner.env` / `workspace_mode`
- [**models**](models.md) — model-per-role precedence
- [**Execution model**](../../concepts/execution-model.md) — case vs batch, skill vs prompt
- [**CLI**](../cli.md) — `--model`, `--timeout`, `--parallelism`, and other flags

</div>
