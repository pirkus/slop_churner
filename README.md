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
     review's prose (a verdict gate the run added is named for what it is —
     `review rejected by stage 'triage' (iteration i/N): …`). If the reviewer agent is unavailable, or it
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
  and test commands run: `none` (run on this host) or `bubblewrap`
  (a `bwrap` sandbox), the two modes of `--isolation`. The form asks `GET /api/isolation`
  and warns when bubblewrap is unusable on the server, falling back to `none`;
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
- **Workflow canvas** — every run detail draws that run's own stage graph,
  laid out the way the runner walks it (**flow**): the `pass` chain from the entry
  is drawn as one row — the *spine* — and a stage the graph can only reach by
  *failing* (`fix`, or a stage a run spliced into a fail transition) is placed in a
  lane under the column of the gate that hands work to it. Arrows that run against
  the flow (the loop's return leg, `fix —pass→ test`) travel in a channel below
  every lane, each in its own strip, so a loop never cuts back through the nodes it
  loops to; arrows that leave one node, or arrive at one node from several gates,
  fan out along that side instead of stacking on one point. Each arrow is labelled
  `pass` or `fail` (green/red) on a small plate so the word stays readable where
  arrows cross, the spine is drawn heaviest, and the return legs are dashed. A
  **flow / order** switch keeps the old drawing available — stages in `position`
  order, wrapped into rows — and **fit**, **1:1**, **+** and **−** scale a graph
  wider than the panel into it (the canvas arrives fitted) or give the prompt
  editors their full size back. A line under the canvas spells every transition out
  (`test → fix`). The node the selected task is on
  is highlighted — `implementing` / `testing` / `fixing` / `review` / `pr` /
  `done` map to the stage doing it, and `working` — the status a stage the shipped
  pipeline has no status of its own for carries, i.e. one this run added — is followed
  the same way. What names the stage is the task's own record first: the runner writes
  `current_stage` on the task at the start of every stage and clears it at the terminal
  one, so it travels on `task_updated` and in `state.json`, and it names a stage of *this
  run's* pipeline where a status names either none (`working`) or a shipped stage this run
  may not have. It is honoured while a walk is holding it — live, or failed, which is the
  stage it stopped on — and nowhere else: `retry`, `retry-failed` and a run cancelled mid-walk
  all put a task back in the queue through `Task.queued_again`, which clears the stage alongside
  the status, and the canvas ignores a stage key on a queued or finished task anyway, because a
  node lit for a task nothing is running is a lie. A stage key the drawn pipeline does not have is
  ignored — a task row outlives the pipeline it was written into. The run's other records are the fallback for
  payloads that carry no such field: the `stage` on each streamed line and on each `step`,
  and on a reloaded page the transcript step keys `<task_id>:<stage>` or the task's `steps`
  rows. A task that failed keeps the stage it
  stopped on flagged `.failed`, read the same way, so a page loaded onto an
  already-failed run flags what someone watching it fail saw. `task_updated` re-flags
  the canvas even for the update that fails a task, which names no stage itself, and a
  `working` task is re-flagged when its *stage* moves and not only when its status
  does, so a run walking through two added gates in a row moves the highlight with it.
  So
  the panel answers "where is this run?", live or reloaded. Those same records say *how the task got
  there*: the transitions the flagged task actually walked are drawn heavier with a
  `x3` count on the arrow (and in the transition list), the stages it ran carry a
  dot, and hovering a stage holds its arrows lit while the rest of the graph falls
  back — click the stage's key to pin that neighbourhood open, and the pin is put back
  on the canvas each time a save, an edit or a stage change redraws it (dropped when the
  stage it was pinned on is no longer in the graph, which would otherwise dim everything
  with nothing lit). Each agent stage carries its own prompt
  editor on the node it belongs to (**Save**, **Reset to default**), so an edit
  is saved one stage at a time through `PUT /api/runs/<id>/workflow` and the
  panel is rebuilt from the workflow the server answers with (and from the
  `workflow_updated` event). Like the plan itself, the editors are open only
  while the run is `awaiting_approval` and read-only afterwards.
- **The graph itself is editable** — the same PUT carries one graph operation at
  a time. Each arrow on the canvas has a **+** on it: clicking it opens a form for
  *that transition* (`insert a stage on test —pass→ review`) where the new stage is
  named, given a kind (ask an agent to check it, whose `APPROVE`/`REJECT` decides;
  ask an agent to do something, which passes once it ran; or run a shell command,
  whose exit code decides) and given its own instructions or command. Each node has a
  **+ before** button for inserting a stage *in front of that stage* — the way a
  pipeline gets a new first stage, since there is no transition to split at the front.
  The outcome word on an arrow (`pass`, `fail`) is a control too: clicking it opens
  *move this transition*, which re-aims that one outcome at another stage of the run.
  A stage's name is editable on its node; its key beside it is not, because the key is
  what the run's step rows and stage logs are already filed under. A stage the
  run added carries a **Remove** button on its node (two clicks, since its
  instructions go with it; the confirmation for it is drawn under the transition list,
  because it is the one edit whose own node is gone by the time the answer arrives). The
  shipped stages carry no Remove on their nodes — the canvas turns `review` off with the switch on
  its node — while the server's own rule is `optional`, not `is_default`: `Store.remove_stage`
  refuses a stage a pipeline cannot do without (`implement`, `test`, `fix`, `pr`, `done`) and does
  take out `review`, which is the shipped stage that is optional, so `PUT {"remove_stage":
  "review"}` gives the run the `test --pass→ pr` pipeline a `self_review = False` run always had. The
  server validates the graph each operation produces before storing anything — a
  stage that leaves `test` with no way onward, a handler the runner does not
  implement, a command stage with no command, a duplicate key, a prompt missing its
  contract's placeholders — and a refusal answers 400 with the rule it broke while
  the run keeps the pipeline it had. A stage spliced into a transition keeps the
  link it split and gets its own `fail` edge back to `fix`, because a stage inside
  the fix loop has to be able to fail. See the workflow endpoints below.

  What a stage's *command* is worth knowing before editing it: it is stored as part of the run and
  the runner hands it to a shell in that task's worktree, with the privileges the slop-churner
  server itself already uses for the run's `--test-cmd`. `isolation=bubblewrap` is what puts a
  sandbox between a command and the host; with the default `isolation=none`, a stage command is the
  server running a command. The same applies to the other commands a run carries: the `test` stage runs the
  run's `--test-cmd` (or the `test_cmd` a plan edit stored on the run), and a stage with the
  `run_tests` handler runs that same command — every command a pipeline holds arrives through an edit
  or a flag a caller already had the privileges to make, which is why editing a run's graph is a
  privileged thing to hand out rather than a form to put in front of strangers.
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
PUT  /api/runs/<id>/workflow          # edit stage fields, or one graph operation
POST /api/runs/<id>/workflow/reset    # one stage back to its built-in prompt
```

Note: only one active run per repo is allowed (the state file and git repo
are shared), enforced by the server.

`GET /api/runs/<id>/workflow` answers for any run — it reports `entry`,
`terminal`, the `edges`, and every stage with its `position`, `optional`,
`is_default`, `enabled`, `handler`, `gate` and `command`, its current `prompt` and
the `default_prompt` a reset would restore (`optional` says a stage may be switched
off or taken out; `is_default` says it is one of the stages every pipeline ships —
`review` is both, which is why a UI needs the pair).

`PUT` takes either field edits — `{"stages": [{"stage_key": …, "prompt": …,
"enabled": …, "label": …}]}` — or **one** graph operation, never both in one
request, because a graph edit is stored all-or-nothing while field edits are stored
stage by stage:

```jsonc
{"add_stage":    {"stage_key": "lint", "source": "test", "outcome": "pass",
                  "label": "Lint gate", "handler": "run_command", "command": "ruff check ."}}
{"add_stage":    {"stage_key": "security", "source": "review", "outcome": "pass",
                  "handler": "run_agent", "prompt": "…{task_id}…{test_output}…"}}
{"add_stage":    {"stage_key": "notes", "source": "test", "handler": "run_agent",
                  "gate": "none", "prompt": "…"}}      // runs, decides nothing
{"add_stage":    {"stage_key": "triage", "before": "implement",
                  "handler": "run_agent"}}             // the pipeline starts here now
{"remove_stage": "lint"}
{"set_edge":     {"source": "review", "outcome": "fail", "target": "fix"}}
{"remove_edge":  {"source": "review", "outcome": "pass"}}
{"stages":       [{"stage_key": "review", "label": "Security pass"}]}
```

`source`/`outcome` name the transition a new stage is spliced into; the store gives
it the `pass` edge on to whatever the transition led to and a `fail` edge back to
`fix`. `before` names the stage to land in front of instead, taking over every
transition that led to it — and in front of the first stage it is the only way to add
one at the front: the new stage becomes the stage an iteration starts at, and the
stage it preceded gets the `fail` edge its retry used to be (`implement —fail→ fix`,
which is where the runner already sent a hard failure). Either way one operation
names one place for the new stage; `handler` is `run_agent` (default), `run_command`,
`run_tests`, `open_pr` or `''` (the terminal no-op); an agent stage's `template_key`
names the prompt contract it sends (default `review`) and its own `prompt` is
validated against that contract's placeholders. Every operation is checked by
`Workflow.validate()` and the store's own rules before anything is written — a stage
left with no `pass` way onward, a gate with no `fail` edge, a handler the runner does
not implement, a command stage with no command, a duplicate or malformed stage key, a
prompt missing `{task_id}`/`{test_output}`/…, or removing a stage a pipeline cannot
do without — and a refusal answers 400 with the rule it broke while the run keeps the
pipeline it had. Two edits of one pipeline cannot interleave: `Store.edit_workflow`
holds its lock from reading the graph to writing the new stage and edge rows, so
reshapes a run receives apply one after the other — each one against the graph the
previous left — rather than each rewriting the same starting state and one of them
winning. `remove_stage` applies to a stage the run added, and to `review` (the
shipped `optional` one); taking out the stage at the front hands the start to the stage
it led to. `label` renames a stage's node — of a stage's two names the label is
presentation and `stage_key` is the `stage` column of every `steps` row, the `stage`
field of every `step` event and the name in each stage's log file, so the key is not
editable.
`POST …/workflow/reset` `{"stage_key": …}`
puts one prompt back and refuses the graph keys outright rather than resetting the
stage it understood and dropping the rest. Both endpoints work only while the run is
`awaiting_approval` (409 afterwards, like a plan edit) and both publish a
`workflow_updated` event on `/api/runs/<id>/events`; a prompt edit must keep its
stage's `prompts.REQUIRED_PLACEHOLDERS` (400 naming the ones that are missing — the
same check `Store.set_stage_prompt` applies, which also refuses a body for a stage whose
handler sends no prompt). An
`edges` key — a bulk replacement of the edge set — is refused too: this API changes
one validated transition at a time. So are `entry` and `terminal`, which are not
per-run settings: the stage an iteration starts at has no stage leading into it, and
the stage a task is finished at is where the walk ends, so re-declaring either one
strands stages this run may not delete (`Workflow`/`Store` still expose
`set_entry`/`set_terminal` for a relink held in one `Workflow.batch`; per run, the
ends of the pipeline move by inserting a stage in front of the first one or taking it
back out).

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
sending, and the shared row goes back to the shipped text.)

What the graph decides is already honoured: on approval `web._worker` hands the
stored workflow to `engine.run`, `engine._apply_workflow` writes it to
`state.json`, and `runner.run_task` walks it — so an approved run, and a retry of
one of its failed tasks, executes the edited pipeline. The prompt bodies a run
saves are exposed and edited through these endpoints, and stored per run for the
stage that reads them; rendering each agent stage from the run's saved body,
instead of from `prompts.DEFAULT_TEMPLATES`, is the next step.

`POST /api/runs` also accepts `isolation` (`none` or `bubblewrap`, default
`none`), validated exactly like the CLI's `--isolation`: an unknown mode is
refused before the run is created. The mode is saved with the run and used by
planning, approval and retries. `GET /api/isolation` answers what the form needs
to offer — the supported modes and whether bubblewrap is usable on this server
(`available`, binary, version, `sandbox` (can it start one at all), `net`, `home`),
mirroring how `GET /api/forge` reports `gh`/`glab`.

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
| `--isolation` | `none` | run agent and test commands in a bubblewrap sandbox (`none` or `bubblewrap`) |
| `--dry-run` | off | plan + print only |

You can also set `SLOP_CHURNER_AGENT` instead of passing `--agent`.

## Isolation (`--isolation`)

`isolation.py` decides how every agent and test command is executed. Two modes:

- **`none`** (default) — a plain `subprocess` in the task worktree, with the
  privileges the slop-churner server already has.
- **`bubblewrap`** — the command runs inside a `bwrap` sandbox: the whole host
  tree is mounted read-only, the task worktree (and the repository's git dir, so
  `git` works in a linked worktree) is rebound read-write, `/dev` and `/proc` are
  private, `/tmp` and `/var/tmp` are fresh tmpfs, and the user/PID/IPC/UTS/cgroup
  namespaces are unshared. The sandbox mounts the *real* worktree, so an agent's
  edits land in the worktree directly — no packing, no copy to reconcile.

What it is not: a VM. The sandbox shares the host kernel (a kernel bug is an
escape), `bwrap`'s seccomp filter covers only its fixed deny list, and there is
no memory or CPU ceiling — bound those with cgroups, e.g.
`systemd-run --scope -p MemoryMax=2G slop-churner run …`.

Prerequisites, reported by `GET /api/isolation` and named by the error a refused
run raises: a `bwrap` binary, and unprivileged user namespaces (verified by
starting one throwaway sandbox). Nothing else is needed — no kernel image, no
rootfs image, no KVM, no root.

| env var | default | meaning |
| --- | --- | --- |
| `SLOP_CHURNER_BWRAP_BIN` | `bwrap` on PATH | the bubblewrap executable to use |
| `SLOP_CHURNER_BWRAP_NET` | shared | `1` unshares the network namespace (no network at all in the sandbox). Left shared by default because the agent stage has to reach its provider API |
| `SLOP_CHURNER_BWRAP_HOME` | `host` | `sandbox` gives the sandbox a private `$HOME` under `<worktrees_dir>/sandbox-home` instead of keeping the real one writable |
| `SLOP_CHURNER_BWRAP_GIT` | on | bind the repository's git dir read-write; turn it off and `git` inside a linked worktree cannot write anything |
| `SLOP_CHURNER_BWRAP_TMPFS` | — | whitespace-separated dirs to mask with an empty tmpfs (`~/.ssh ~/.pi`), mounted after every bind so nothing can re-expose them |
| `SLOP_CHURNER_BWRAP_RO_BINDS` | — | extra read-only binds, each `src[:dest]` (whitespace-separated) |
| `SLOP_CHURNER_BWRAP_RW_BINDS` | — | extra read-write binds, same form — e.g. a fixture dir a test command reads and writes |
| `SLOP_CHURNER_BWRAP_ARGS` | — | extra raw `bwrap` flags, e.g. `--cap-drop ALL` |

A run's test command keeps working as-is in a sandbox, because the sandbox sees
the same host toolchain (`/run/current-system`, the Nix store) read-only. Paths
*outside* the worktree that a command needs — a fixture directory, a host temp
catalog — arrive through `SLOP_CHURNER_BWRAP_RO_BINDS`/`RW_BINDS` or the
`ro_binds` argument of `isolation.run`; `/tmp` is the sandbox's own, so a host
temp path is not visible without one of those.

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
  stage *kind* selects (`run_agent`, `run_tests`, `run_command`, `open_pr`, and the
  terminal no-op — `runner.handler_for(stage)`, not a registry keyed by stage name),
  and asks `Workflow.next_stage(key, 'pass'|'fail')` what to run next. The graph is
  the run's own — `state.workflow`, so a resume or a retry walks the pipeline it was
  planned with — falling back to `default_workflow(self_review=cfg.self_review)` when
  a state carries none, which is the loop the runner used to hardcode. One
  implement-or-fix run is one attempt, and `--max-iterations` bounds attempts exactly
  as it bounded loop iterations before; the stage names, step events, logs and
  statuses are the graph's stage keys, so a UI reading the step history cannot tell
  the two apart — except that a stage no shipped pipeline has gets `Status.WORKING`
  while it runs, rather than another stage's status borrowed. The optional
  self-review stage is skipped when the graph leaves it out or marks it disabled,
  and `cfg.self_review` stays the single switch that seeds the default graph rather
  than a second flag the runner also honours — which is why the web worker builds
  its Config from the run's stored graph too
  (`_build_cfg(params, store.get_workflow(run_id))` reads `self_review` off the
  review stage's `enabled`): a run switched off in the canvas, a run whose graph had
  the review stage removed, and a run started with `self_review = False` describe the
  same pipeline, and neither a plan edit nor an approval re-derives the stage the
  user removed.
  What each agent stage *says* is data too, stored per run next to the graph
  (`workflow_stages.prompt_body`, edited through `PUT /api/runs/{id}/workflow`), and
  `runner.run_task` renders **every** agent stage from that body — the shipped
  `implement`, `fix` and `review` included, not only a stage the run added — through
  `prompts.stage_body`, which takes the run's saved body when it saved one and the
  shipped body of the stage's `template_key` contract when it saved none. That is what
  makes a prompt edit belong to a run instead of to the install, and what lets a stage
  a run added say something the shipped pipeline never imagined. A stage whose contract
  nothing ships a body for fails with a message saying so instead of sending nothing.
- **A graph edit is one validated operation.** `Workflow`'s reshaping calls
  (`add_stage`, `insert_before`, `remove_stage`, `set_edge`, `remove_edge`, `set_entry`,
  `set_terminal`) each mutate and then `validate()`, and `Workflow._reshaping` puts
  the graph back if the result cannot be run — so a splice refused for, say, a
  handler the runner does not implement does not leave behind half a pipeline. The
  two ways to place a new stage are the two ways a caller can point at a graph: split
  one transition (`add_stage`), or land on a stage and take over every transition that
  led to it (`insert_before`) — the second is also how a pipeline gets a new first
  stage, since the entry has no way in, and the stage pushed off the front is given
  the `fail` edge its retry used to be. A moved entry or terminal reports the stages it
  strands as *the move*, not as `validate()`'s "stage(s) unreachable": from
  `set_entry`/`set_terminal` themselves when a caller reshapes one call at a time, and from
  `validate()` when the move happened inside a `Workflow.batch` — which is how every stored
  graph edit is applied — where `Workflow.fixed_moves` says which move it was. Same wording
  either way, because the move is the fault and the stranded stages are the symptom, and
  because "unreachable" on its own hides that `insert_before` was the operation wanted. The
  store applies the same rule in SQLite: `Store.edit_workflow` validates the graph
  the operation produced and rewrites the run's stage and edge rows in one
  transaction, rolling back rather than leaving a run with the new stage but no edge
  reaching it. `Workflow.batch` is where a *sequence* is validated once at the end,
  because relinking legitimately passes through intermediate graphs that do not
  validate on their own (moving the terminal means one stage gains a way onward
  exactly as another stops leading on). HTTP carries one operation per request for
  the same reason: a body mixing `add_stage` with `stages` field edits is refused,
  because field edits are stored stage-by-stage and a graph edit is not.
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
  left in place and its last error is recorded in `state.json`, leading with
  `stage=<the stage that failed>` — the stage's *key*, whatever it is called, since
  the runner's handler blocks are selected by kind and name the stage they were
  handed rather than themselves. When the failure
  is a review gate that never relented, that last error leads instead with
  `review rejected (iteration i/N): <reason>` — `review rejected by stage 'x' …`
  when the gate that refused is one the run added — the reviewer's findings, and the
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
- The workflow API and the canvas edit the graph's shape one validated operation
  at a time (`add_stage` — split a transition with `source`/`outcome` or land on a
  stage with `before` — `remove_stage`, `set_edge`, `remove_edge`, and `label` on a
  stage entry), so turning self-review off is a flag on the stage row while taking it
  out of the pipeline is a graph edit — both are stored, both are the run's own, and
  every one of them has a control on the canvas. What is not done yet:
  `remove_edge` is accepted by the API and nearly always refused by validation (a
  stage left with no way onward, a gate with no way to fail), so the canvas draws no
  button for it. The two ends of the pipeline are not per-run settings — `entry` and
  `terminal` are refused with the reason they cannot be honoured — and what is not removable is
  what a pipeline cannot do without: `implement`, `test`, `fix`, `pr` and `done` are refused by
  `remove_stage` (which takes out any stage marked `optional`, `review` among them, so "no
  self-review in this pipeline" is a graph edit a run may ask for while "run without tests" or
  "never merge" is not). Turning `review` off and taking it out are different edits — the first is
  a flag on its row, the second deletes the stage and the prompt saved on it
  (`Workflow`/`Store` still expose `set_entry`/`set_terminal` for a relink held in one
  `Workflow.batch`). Node positions come from the order the walk takes
  them: they are neither draggable nor stored, deliberately — the graph is what is
  edited here, not its geometry, and a node dragged somewhere the graph does not say
  it belongs would be a lie on the canvas. A stage's *key* is not editable either, only
  its label (see `Store.set_stage_label`): keys are what this run's step rows, stage
  logs and `state.json` are already written against. And graph editing is a web-API and
  canvas feature — the CLI has the `self_review` flag and no way to reshape its run's
  graph, and `slop_churner/forge.py` is PR/MR creation, not a workflow surface.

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

python3 -m pytest tests/     # the whole suite: the files with test_* functions, plus — through
                             # tests/standalone_suites_test.py — every script above (run as a
                             # subprocess) and every `node` suite below
```

The five UI suites drive `slop_churner/ui.html` through a fake DOM in `node`:

```bash
node tests/workflow_canvas_test.js      # the workflow canvas: layout, prompt editors, insert /
                                        # move / remove, what the canvas flags while a run moves
node tests/forge_form_test.js           # the forge form
node tests/model_form_test.js           # the provider/model form
node tests/isolation_form_test.js       # the isolation form
node tests/review_verdict_step_test.js  # the review verdict step card
```

And the canvas has a text view, for seeing what the browser draws without a browser:

```bash
node tools/render_ascii.js            # node boxes, arrows and label plates as ASCII, for the
                                      # shipped pipeline or a graph given as JSON: node
                                      # tools/render_ascii.js "$(cat myrun_workflow.json)"
                                      # WF_MODE=order renders the `position` layout instead
```

It evaluates the same slice of `slop_churner/ui.html` the canvas test does — between the
`// ---- workflow canvas` and `// ---- live streaming inside a task row` marks — and exits with a
complaint rather than a picture when those marks have moved, which is the same thing
`tests/workflow_canvas_test.js` asserts.

Scripts in this tree come in two shapes: files with `test_*` functions, which pytest collects, and
self-checking scripts that check themselves in `main()` and print a final `… TEST PASSED`, which
pytest has nothing to collect. `tests/standalone_suites_test.py` runs the second shape and the
`node` suites as subprocesses so `pytest tests/` covers all of it, and it refuses to let a new
self-checking script or a new `tests/*.js` file arrive without being named there — the shape of
mistake that once left a UI test asserting a string the page no longer contained, green.
