# slop-churner

An autonomous development loop. Give it a prompt; it decomposes the request
into small tasks, then — for each task — runs an **implement → test → self-review → PR**
cycle, and on any failure re-enters a **fix** loop until it's green or the
iteration budget is exhausted.

Every step is driven by a fresh-context coding agent (default: [`pi`](https://github.com/badlogic/pi-mono) in
non-interactive `pi -p` mode). There is no persistent session between steps:
the only shared state is the git repo and a small on-disk state file, so the
run is resumable and easy to inspect.

```
        ┌──────────────────────────────────────────────────────────────┐
        │                          slop-churner run "…"                       │
        └──────────────────────────────────────────────────────────────┘
                                   │
                          ┌────────▼────────┐
                          │   PLANNER agent │  reads the repo, emits tasks.json
                          └────────┬────────┘
                                   │  N small, ordered, independently-testable tasks
        ┌──────────────────────────┴───────────────────────────────────────┐
        │ for each task (sequentially, on a dedicated worktree + branch)   │
        │                                                                  │
        │   ┌─────────┐   ┌─────────┐   ┌─────────┐   ┌─────────┐         │
        │   │IMPL/FIX │──▶│  TEST   │──▶│ REVIEW  │──▶│   PR    │──▶ next │
        │   └─────────┘   └─────────┘   └─────────┘   └────┬────┘  task   │
        │        ▲                                          │              │
        │        └──────────────────────────────────────────┘              │
        │        any step fails → fix loop (up to --max-iterations)        │
        └──────────────────────────────────────────────────────────────────┘
```

## Why this design? (and the name)

It follows the [Ralph](https://ghuntley.com/ralph/) idea: instead of one long,
context-bloated agent session, you run many short, focused agent invocations
against a shared, durable artifact (here: the repo + a state file). Each
invocation starts clean, does one job, and hands off. That makes the loop
resilient to context rot, cheap to retry, and trivially resumable.

The name is just more honest: it churns slop, over and over, until it's
green.

## Install

```bash
pip install -e .            # puts a `slop-churner` entrypoint on PATH
# or, without installing:
python3 -m slop_churner --help                        # from the project root
python3 /path/to/slop-churner/slop-churner.py --help     # standalone launcher, from anywhere
```

Requires Python ≥ 3.10, `git`, and an agent binary on `PATH` (default `pi`).
No third-party Python dependencies.

## Quick start

```bash
cd /path/to/your/project
slop-churner run "Add rate limiting to the /api/login endpoint using a token bucket"
```

What happens:

1. **Plan** — an agent inspects your repo and writes `.slop-churner/tasks.json`:
   an ordered list of small, self-contained tasks plus a `test_cmd`.
2. **Per task** — slop-churner creates a worktree + branch (`slop-churner/<id>-<slug>`) off
   the run's *staging branch* (so each task builds on the previous ones), then loops:
   - **implement/fix** — a fresh agent implements (or fixes) the task.
   - **test** — slop-churner runs the test command in the worktree.
   - **self-review** — a fresh agent inspects the diff against the task
     description (completeness, correctness, scope creep, leftover debug
code) and must answer `APPROVE` or `REJECT: <reason>`. It is handed real
     evidence to reject against: the task's pre-task baseline commit
     (`task.base_commit`, recorded when the worktree is created, so the prompt
     can name `git diff <base>..HEAD`) and the test stage's own output, and it
     must walk the acceptance criteria one by one (met / not met / partial) —
     listing any concrete issue forces a `REJECT`. It's an *advisory*
     gate: a `REJECT` feeds back into the fix loop like a failing test. The
     verdict is parsed out of the whole review output
     (`slop_churner/review.py`), so `**REJECT** — …` or an `- APPROVE` buried
     under a paragraph still counts, while `approved`/`approval`/`rejected` in
     ordinary prose does not — and a review that speaks without ever stating a
     verdict token fails the gate (`review: NO VERDICT`) instead of being
     rubber-stamped as an approval. A review that is still rejecting when the
     iteration budget runs out fails the task with a report that leads with
     `review rejected (iteration i/N): <reason>` plus the reviewer's own bullets,
     so the run report says *what was missing* instead of quoting the tail of the
     review's prose. If the reviewer agent is unavailable, or it
     ran but produced nothing at all, the stage is skipped rather than blocking
     the run (disable it for every run with `self_review = False` in
     `slop_churner/config.py`, or for one run in the web UI by switching its
     **Self-review** stage off before approving).
   - **PR** — commits and merges the branch into the staging branch
     (`slop-churner/run`, or `slop-churner/run-<id>` in the web UI). Best-effort push if a
     remote exists. **Your base branch is not touched yet.**
   - If test, self-review, or PR fails, the failure log is fed back into the **fix** step.
3. **Review gate** — when the run finishes, slop-churner shows a per-file diff
   (`base...staging`) and asks you to decide:
   - **accept** — push the reviewed staging branch and open a PR/MR
     (`slop-churner accept` / Accept button). The base branch stays unchanged;
     merge the PR in the forge after review and CI.
   - **reject** — the staging branch and worktrees are discarded; your base
     branch is exactly as it was before (`slop-churner reject` / Reject button).
   - **later** — the staging branch stays around until you run
     `slop-churner accept` or `slop-churner reject`. `slop-churner run --yes` auto-accepts.

A failed task keeps its worktree (under `<repo>-slop-churner/`) so you can inspect it.

## Commands

```bash
slop-churner run "PROMPT"            # plan (if needed) and execute all tasks
slop-churner run "PROMPT" --dry-run  # plan and print the task list, do nothing else
slop-churner run "PROMPT" --task 3   # run only task #3
slop-churner run "PROMPT" --force-plan
                              # re-plan even if .slop-churner/state.json exists

slop-churner status                  # show state, per-task progress, last errors
slop-churner tasks                   # print full task descriptions + last error
slop-churner retry 3                 # reset and re-run task #3
slop-churner retry-failed            # reset and re-run all failed tasks
slop-churner clean                   # remove leftover worktrees (keeps state)
slop-churner web                     # serve the web dashboard + API (see below)

# after a run finishes, its work is staged on 'slop-churner/run' — decide:
slop-churner accept                  # push the staged branch and open a PR/MR
slop-churner reject                  # discard the staged run (branch + worktrees)
slop-churner run "PROMPT" --yes      # auto-accept at the end (no prompt)
slop-churner run "PROMPT" --pr       # also open a real PR/MR when the run finishes
```

## Web UI

`slop-churner web` starts a local dashboard (stdlib only, no extra dependencies) where
you can create runs, watch them progress live, and read every step's log:

```bash
slop-churner web                          # http://127.0.0.1:8787
slop-churner web --port 9000 --open       # different port, open a browser
slop-churner web --db /path/to/slop-churner.db   # custom database location
slop-churner web --no-http2               # HTTP/1.1 only
slop-churner web --tls-cert cert.pem --tls-key key.pem   # https:// with ALPN h2/http1.1
```

The web server speaks both HTTP/1.1 and cleartext HTTP/2 (h2c, prior
knowledge) on the same port: connections are sniffed on the HTTP/2 client
preface. This uses the `h2` package (an optional dependency); if it is not
installed, or `--no-http2` is given, the server serves HTTP/1.1 only. SSE
works over both protocols. E.g.
`curl --http2-prior-knowledge http://127.0.0.1:8787/api/health`.

Browsers (Chrome, Firefox) never use cleartext h2c — they only negotiate
HTTP/2 via ALPN over TLS. With `--tls-cert`/`--tls-key` (PEM cert + key,
e.g. from `mkcert` or a self-signed cert) the same port serves `https://`
and advertises `h2` + `http/1.1` via ALPN, so DevTools' network panel will
show `h2`. The h2c path above still works for server-to-server and curl.

The new-run form accepts an OpenAI-compatible **model provider URL** (for
example `http://127.0.0.1:1234/v1` for LM Studio or
`http://127.0.0.1:8080/v1` for Strata) and an optional API key. Changing the
URL refreshes the model list automatically; it is also refreshed every five
seconds. Runs are disabled while no model is available. The server rechecks
availability before planning, approving, discussing, and retrying tasks.
Each run keeps its provider URL, and Pi uses an isolated configuration for
that endpoint without changing your global Pi settings. API keys are retained
in the private run database for approval/retries and omitted from run API responses.

Features:

- **New run form** — a prompt plus all the usual parameters (repo, base
  branch, agent, model, max iterations, max tasks, budget, test command,
  timeouts).
- **Isolation select** — in the form's `parameters` block, choose how the agent
  and test commands run: `none` (run on this host) or `firecracker`
  (microVM), the two modes of `--isolation`. The form asks `GET /api/isolation`
  and warns when firecracker is unusable on the server, falling back to `none`;
  each run's detail row shows the mode it was started with.
- **Live progress** — runs execute in the background; task statuses and step
  logs update in real time over Server-Sent Events (no page refresh).
- **Step logs** — expand any task to see each iteration's `implement`/`fix`,
  `test`, `review` and `pr` transcripts with pass/fail and duration.
- **Cancel & retry** — cancel an active run (takes effect at the next safe
  point), or retry a failed task from its row.
- **Acceptance gate** — when a run finishes, it parks in
  `awaiting_acceptance`: a graphical diff of every changed file
  (per-file +/− stats, expandable patches, commit list) with **Accept**
  (publish the run branch and create a PR) or **Reject** (discard the staging branch).
  The base branch stays unchanged; the PR is merged in the forge.
- **Workflow canvas** — every run detail draws that run's own stage graph: a
  node per stage in `position` order (left→right, rows wrapping), an arrow per
  edge labelled `pass` or `fail` (green/red), and a line under the canvas
  spelling every transition out (`test → fix`). The node the selected task is on
  is highlighted — `implementing` / `testing` / `fixing` / `review` / `pr` /
  `done` map to the stage doing it, and a task that failed keeps the stage it
  stopped on flagged `.failed`, read off the run's own records (its transcript
  step keys `<task_id>:<stage>`, or its `steps` rows where an agent streamed
  nothing) so a page loaded onto an already-failed run flags what someone
  watching it fail saw. `task_updated` re-flags the canvas even for the update
  that fails a task, which names no stage itself — so the panel answers "where
  is this run?", live or reloaded. Each agent stage carries its own prompt
  editor on the node it belongs to (**Save**, **Reset to default**) and a
  **thinking** level select built from the payload's `thinking_levels` (the
  levels *this run's* model supports, opened on the level the stage carries even
  when that list does not name it), so an edit is saved one stage at a time
  through `PUT /api/runs/<id>/workflow` as `{stage_key, prompt, thinking}` — or
  `{stage_key, thinking}` for an agent stage with no prompt — and the panel is
  rebuilt from the workflow the server answers with (and from the
  `workflow_updated` event). Like the plan itself, the editors are open only
  while the run is `awaiting_approval` and read-only afterwards; stage order and
  edges are drawn, not editable.
- **Optional stages are switchable** — a stage the graph marks `optional` (today:
  self-review) carries an **enabled** checkbox on its node, PUTting
  `{"stages": [{"stage_key": "review", "enabled": false}]}`. Turning it off redraws
  the node as `.off` and drops its prompt editor — a stage that runs nothing has
  no text to send — and the same checkbox row is drawn in the plan review area,
  so which stages the run will run is decided where the plan is approved. A
  refused switch (a stage that is not optional, a run past plan review) leaves the
  checkbox on the stored value and shows the server's message where it was clicked.
  Either checkbox is locked only while its own PUT is in flight and handed back
  when the answer lands, and a switch moved on a node is mirrored in the plan
  review area (and vice versa) off the server's copy — so the stage is a toggle,
  not a removal: the node keeps its place in the graph, the approved run of an off
  stage records `implement`, `test`, `pr` with no review step, and switching it
  back on before approving puts the reviewer agent back in that run.

History is kept in a local SQLite database (`$SLOP_CHURNER_DB`, else
`~/.slop-churner/slop-churner.db`) with `runs`, `tasks` and `steps` tables, so old runs and
their logs stay available after a server restart. Each self-review attempt is
recorded in `steps.verdict` (`approve` / `reject` / `skipped`, NULL for the
other stages and for rows written before the column existed), so history can
tell a rejected review from an approved one — the step card shows it as
`review · rejected`. The UI and CLI share the
same engine; the CLI's `.slop-churner/` artifacts (state file, file logs, worktrees)
are unchanged.

A small JSON API is available for scripting:

```bash
GET  /api/runs                        # list runs
POST /api/runs                        # {prompt, repo, base, agent, ...} -> {run_id}
GET  /api/runs/<id>                   # run + tasks
GET  /api/runs/<id>/tasks/<tid>       # task + step logs
GET  /api/runs/<id>/diff              # staged diff: files, patches, commits
GET  /api/runs/<id>/events            # SSE stream of live events
POST /api/runs/<id>/cancel            # cancel an active run
POST /api/runs/<id>/retry/<tid>       # re-run a failed task
POST /api/runs/<id>/accept            # publish the staged branch and create a PR
POST /api/runs/<id>/discard           # discard the staged run (branch + worktrees)
GET  /api/runs/<id>/plan              # the run's plan: tasks + test_cmd
PUT  /api/runs/<id>/plan              # edit it while the run awaits approval
GET  /api/runs/<id>/workflow          # the run's stage graph + its own prompt bodies
PUT  /api/runs/<id>/workflow          # edit prompts / turn the optional stage off
POST /api/runs/<id>/workflow/reset    # one stage back to its built-in prompt
```

Note: only one active run per repo is allowed (the state file and git repo
are shared), enforced by the server.

`GET /api/runs/<id>/workflow` answers for any run — it reports `entry`,
`terminal`, the `edges`, every stage with its `position`, `optional` and
`enabled` flags, its current `prompt`, the `default_prompt` a reset would
restore and the `thinking` level it asks its agent at, and beside them
`thinking_levels`: the levels *this run's* model supports
(`agent.model_thinking_levels` read off the run's `agent`/`model` params —
`agent.DEFAULT_THINKING_LEVELS` for a provider-backed run, whose model came from
a `/v1/models` list that names ids only, or for a model pi's catalog does not
list). `PUT` takes `{"stages": [{"stage_key": …, "prompt": …, "thinking": …,
"enabled": …}]}` — one entry per stage to change, each naming any one of the
three — and `POST …/workflow/reset` `{"stage_key": …}`, both only while the run
is `awaiting_approval` (409 afterwards, like a plan edit), both publishing a
`workflow_updated` event on `/api/runs/<id>/events`. A prompt must keep its
stage's `prompts.REQUIRED_PLACEHOLDERS` (400 naming the ones that are missing),
a `thinking` must be a level `workflow.THINKING_LEVELS` names — 400 naming the
levels that are, read through `workflow.normalize_thinking` so `" HIGH "` is
`high` and blank or `null` is `workflow.DEFAULT_THINKING` — and is accepted for
any stage of the run, including the two that run no agent, `enabled` is refused
for a stage that is not `optional` — today only the self-review stage is — and a
request that tries to reshape the graph (`edges`, `entry`, `terminal`,
`add_stage`, `remove_stage`) is refused with 400 by *both* endpoints, a reset
being an edit like any other rather than an edit that accepts the keys it cannot
apply and drops them: stage order and edges are not editable through the API
yet.

What is stored here is the run's own, in both halves. The stage graph lives in
`workflow_stages` / `workflow_edges`, seeded when the run is created: turning one
run's self-review off leaves every other run's on. A saved prompt body lives on
the stage row of the run that saved it (`workflow_stages.prompt_body`), and while
a run has saved none its stage sends the shipped body of the `prompt_templates`
row its `template_key` names. So "the review prompt of run 7" is a body only run 7
reads: `GET /workflow` on another run still reports its own, a run created after
the edit gets the shipped text, and resetting one run's stage undoes that run's
edit instead of overwriting a body other runs are sending. (A database written by
a build that kept prompt edits in the shared template row is migrated into the
same shape: each of its runs is given its own copy of the body it was already
sending, and the shared row goes back to the shipped text.) A stage's level sits
on that same row (`workflow_stages.thinking`), so a run that asks its fixer to
think at `high` asks at `high` alone — and a reset is prompt-only, restoring text
and leaving a level where the edit put it.

What the graph decides is already honoured: on approval `web._worker` hands the
stored workflow to `engine.run`, `engine._apply_workflow` writes it to
`state.json`, and `runner.run_task` walks it — so an approved run, and a retry of
one of its failed tasks, executes the edited pipeline. The prompt bodies a run
saves are exposed and edited through these endpoints, and stored per run for the
stage that reads them; rendering each agent stage from the run's saved body,
instead of from `prompts.DEFAULT_TEMPLATES`, is the next step.

`POST /api/runs` also accepts `isolation` (`none` or `firecracker`, default
`none`), validated exactly like the CLI's `--isolation`: an unknown mode is
refused before the run is created. The mode is saved with the run and used by
planning, approval and retries. `GET /api/isolation` answers what the form needs
to offer — the supported modes and whether firecracker is usable on this server
(`available`, binary, version, kernel/rootfs), mirroring how `GET /api/forge`
reports `gh`/`glab`.

### Common flags (all subcommands)

| flag | default | meaning |
| --- | --- | --- |
| `--repo` | `.` | target git repository |
| `--base` | `main` | base branch to branch off / target with a PR |
| `--agent` | `pi` | agent binary to invoke |
| `--model` | — | model pattern/ID passed to the agent |
| `--max-iterations` | `3` | implement→test→review→PR attempts per task |
| `--max-tasks` | `8` | cap on how many tasks the planner may emit |
| `--budget` | ∞ | global cap on total iterations across all tasks |
| `--test-cmd` | planner's | override the test command |
| `--agent-timeout` | `1800` | seconds per agent call |
| `--test-timeout` | `900` | seconds per test run |
| `--auto-stash` | on | stash dirty working tree before run, pop after |
| `--no-auto-stash` | off | fail on dirty base repo instead of auto-stashing |
| `--isolation` | `none` | run agent and test commands inside a firecracker microVM (`none` or `firecracker`) |
| `--dry-run` | off | plan + print only |

You can also set `SLOP_CHURNER_AGENT` instead of passing `--agent`.

## State & artifacts

Everything slop-churner writes lives in two places, both easy to delete:

- **`.slop-churner/`** inside the target repo (auto-added to `.git/info/exclude`):
  - `state.json` — task list, statuses, iteration counts, last errors, each
    task's pre-task baseline commit (the self-review stage's diff baseline),
    and the run's stage graph (`slop_churner/workflow.py` as a dict), so a
    resume or a retry walks the pipeline the run was planned with.
  - `tasks.json` — the planner's raw output.
  - `logs/taskNN-<slug>/NN-<stage>.log` — every agent/test/PR transcript.
- **`<repo>-slop-churner/`** as a sibling of the target repo: the per-task worktrees
  (only surviving ones from failed tasks).

To start completely fresh: `slop-churner clean` then delete `.slop-churner/`.

## Staging and acceptance

Tasks commit and merge only into the run's staging branch (`slop-churner/run`,
or `slop-churner/run-<id>` in the web UI). Tasks and retries never push.
The complete run is then shown as one reviewable diff against the base branch.

**Accept** pushes the reviewed staging branch and opens a PR/MR by default.
It never merges into or pushes the base branch. Merge the PR in GitHub/GitLab/Tangled
when review and CI are complete. The staging branch remains available for PR
review and updates. **Reject** discards the staged work without publishing it.

If a push or PR creation fails, the run stays in `awaiting_acceptance`, the
error is shown, and acceptance can be retried after fixing authentication or
the reported problem. The acceptance screen lets you turn off **Open a PR/MR**
and retry with just a branch push on hosts without a supported PR integration.
The accept API also accepts
`{"pr_enabled": false}` for this retry. A successful acceptance returns `pr_url`, saved per run
and displayed as **Open pull request** in the web UI.

Without a remote, acceptance keeps the staged branch locally. The base branch
still stays unchanged; no PR can be opened until a remote is configured.

## Opening a PR/MR

PR creation is enabled by default in the CLI and web UI. `--pr` remains
available for compatibility; `--no-pr` (or unchecking **open a PR/MR after
accepting the changes**) publishes only the run branch, never the base branch.
The preference is saved for a later `slop-churner accept` invocation.

Install and authenticate the CLI for the target forge on the server:

- GitHub: `gh auth login`, or set `GITHUB_TOKEN`.
- GitLab: `glab auth login`, or set `GITLAB_TOKEN`.
- Tangled: install [tangled-cli (`tgl`)](https://tangled.org/oviiione.eu/tangled-cli),
  then run `tgl auth login --handle your.handle` in a terminal and enter an app
  password. For headless use, set `TGL_ACCOUNT` and `TGL_APP_PASSWORD` in the
  server environment. Credentials belong in the user credential store or server
  environment, never in repository files or Nix expressions.

The target repository's push remote determines the CLI (`gh`, `glab`, or `tgl`),
regardless of which other CLIs are authenticated. PR creation explicitly selects
that repository, base branch and staging branch without switching the checkout.
Tangled supports both repository DID remotes (for example,
`user@tangled.org:did:plc:...`) and legacy `owner/repo` URLs. Its PRs capture the
changes when created; later pushes require `tgl pr update` to update the PR.
For self-hosted servers, set `GH_HOST` or `GITLAB_HOST` to the server hostname.
Other hosts can publish branches with PR creation disabled.
`GET /api/forge` reports availability and authentication status for all three
clients; `GET /api/forge?repo=/path/to/repo` checks only the target repository's
client. The web form refreshes this check when the repo field changes.

The web form shows a warning when authentication is missing. If no supported CLI
is installed, the PR checkbox is disabled and acceptance publishes only the
run branch. An explicit API request with `pr_enabled: true` and no CLI is
rejected before creating the run. Missing credentials can be fixed before
acceptance; they do not affect local task execution.

## Design notes

- **Fresh context per step.** Each agent call is a separate process with no
  session history. The only things it sees are: its role prompt, the task
  spec (or the previous failure log), and the repo. This is what keeps long
  multi-task runs from degrading.
- **One task at a time, strictly sequential.** Each task merges into the
  staging branch before the next starts, and each new task branches off that
  tip — so task N+1 is implemented against a repo that already contains 1..N.
  That matches the planner's contract and avoids cross-task merge tangles.
- **The pipeline is data, and the runner walks it.** `slop_churner/workflow.py`
  writes the per-task pipeline down as a stage graph, and `runner.run_task`
  executes that graph: it starts at the graph's entry stage, runs the handler its
  `HANDLERS` registry maps that stage key to (`implement`, `fix`, `test`,
  `review`, `pr`, `done`), and asks `Workflow.next_stage(key, 'pass'|'fail')`
  what to run next. The graph is the run's own — `state.workflow`, so a resume or
  a retry walks the pipeline it was planned with — falling back to
  `default_workflow(self_review=cfg.self_review)` when a state carries none, which
  is the loop the runner used to hardcode. One implement-or-fix run is one
  attempt, and `--max-iterations` bounds attempts exactly as it bounded loop
  iterations before; the stage names, step events, logs and statuses are the
  graph's stage keys, so a UI reading the step history cannot tell the two apart.
  The optional self-review stage is skipped when the graph leaves it out or marks
  it disabled, and `cfg.self_review` stays the single switch that seeds the
  default graph rather than a second flag the runner also honours — which is why
  the web worker builds its Config from the run's stored graph too
  (`_build_cfg(params, store.get_workflow(run_id))` reads `self_review` off the
  review stage's `enabled`): a run switched off in the canvas and a run started
  with `self_review = False` describe the same pipeline, and neither a plan edit
  nor an approval re-derives the stage the user removed.
  What each agent stage *says* is data too, stored per run next to the graph
  (`workflow_stages.prompt_body`, edited through `PUT /api/runs/{id}/workflow`):
  `GET`/`reset` already read and restore that run's own body, and having the
  runner render a stage from it instead of from `prompts.DEFAULT_TEMPLATES` is
  the step that follows.
- **The fix loop is the inner loop.** `test`, `self-review` and `PR` are
  gates; failing any of them routes back to the `fix` agent with the
  captured failure log, up to `--max-iterations`. `self-review` is advisory
  in one extra sense: if the reviewer agent can't run at all (infra
  failure), the stage is skipped instead of failing the task. When it *does*
  run, the verdict is parsed by `slop_churner/review.py` (bare `approve` /
  `reject` on word boundaries, markdown wrappers and `Verdict:` prefixes
  stripped, bullets collected as `issues`), and a review that states no verdict
  is treated as a rejection. The decision itself is part of the step record
  (`ok` is the gate's verdict, `verdict` names it), not just the console line.
- **Failures are inspectable, not destructive.** A failed task's worktree is
  left in place and its last error is recorded in `state.json`. When the failure
  is a review gate that never relented, that last error leads with
  `review rejected (iteration i/N): <reason>`, the reviewer's findings, and the
  full review output under a `--- reviewer output ---` separator (capped at
  4000 chars) — which is what the run report prints (`✗ … — review rejected`
  with up to three findings under it) and what `slop-churner status` shows for
  that task.

## Limitations / TODO

- Sequential by design; parallel task execution is a natural next step (the
  planner already emits independent tasks).
- No CI gating on the opened PR/MR — merge it on green in the forge if you
  want a real CI gate (e.g. GitHub Actions).
- No cost/token budgeting yet (only wall-clock timeouts and iteration caps).
- The planner is a single agent call; a critic/refine pass could improve task
  quality.
- The workflow API edits what a stage says, how hard it thinks and whether the
  optional stage runs; the canvas edits all three — a stage's prompt, its
  `thinking` level and the optional stage's **enabled** switch. Neither edits the
  graph's *shape*: `edges`, `entry`, `terminal`,
  `add_stage` and `remove_stage` are refused with 400 by
  `PUT /api/runs/<id>/workflow` and `POST /api/runs/<id>/workflow/reset` alike,
  and the canvas offers no control that the API refuses — it draws the nodes and
  arrows, edits each stage's prompt and thinking level and carries the optional
  stage's **enabled** checkbox (on the node and in the plan review area), but
  nothing adds a stage, reorders them or moves an edge. So turning self-review
  off is a flag on the stage row, never a deletion from the graph. Every body
  they do save is the run's own (see the workflow endpoints above); what is not
  done yet is having the runner send those saved bodies instead of
  `prompts.DEFAULT_TEMPLATES`, and making the stage set itself editable.

## Development

```bash
python3 tests/smoke.py        # offline end-to-end test (agent is stubbed)
python3 tests/web_smoke.py    # web API + store end-to-end test (agent stubbed)
python3 tests/retry_test.py   # offline retry/failure-handling test (dirty base, auto-stash, retry-failed reset)
python3 tests/review_db_test.py  # review verdict in the steps DB (event -> DB -> API, migration)
python3 tests/review_report_test.py  # final-iteration review rejection: reported findings
python3 tests/store_test.py   # store archive support + schema migrations
python3 tests/workflow_db_test.py  # per-run stage graph + per-run prompt bodies in the DB
python3 tests/workflow_state_test.py  # the stage graph in state.json: build/save/load/resume
python3 tests/workflow_runner_test.py  # the runner walking the stage graph: order, fix routing, review on/off, attempt cap
python3 tests/workflow_api_test.py  # the /workflow endpoints: read, edit prompts, per-run isolation, toggle review, reset, refusals
```
