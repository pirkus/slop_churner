"""The stage prompt templates, addressable by stage key.

Every prompt an agent is sent lives here as a named template body, keyed by the
same stage key ``workflow.Stage`` uses (``implement`` / ``test`` / ``fix`` /
``review`` / ``pr``, the values ``Stage.template_key`` carries and the steps DB
records in its ``stage`` column). ``DEFAULT_TEMPLATES`` is the shipped set, and every builder below takes the
body *this run* saved for the stage (``workflow_stages.prompt_body``, carried
on ``Stage.prompt``) as an optional argument: given one, that is what the agent
is sent; given none, ``stage_body`` falls back to the shipped body of the
contract the stage names. That is what makes a prompt edit belong to a run
instead of to the install, and why a shipped stage and a stage a run added are
the same call with a different body — rendering is the only thing that knows how
a body becomes a prompt.

Which placeholders a body must contain is spelled out in ``REQUIRED_PLACEHOLDERS``
so a broken edit is caught at validation time rather than surfacing as a subtly
wrong prompt: ``implement`` needs the task, ``fix`` needs the failure it is
repairing and the iteration it is on, ``review`` needs the change plus the test
evidence. Every name listed really does appear in the shipped body — the check
exists for the user-edited body that drops one. ``test`` and ``pr`` run no
agent, so they have no prompt: they map to ``''`` and to no required
placeholders, which keeps "every stage key is a key in the registry" true
instead of inventing a prompt for a stage that sends none.

Rendering is ``str.replace``, never ``str.format``: a user-edited body is text,
not a format string, so stray braces (markdown scaffolding, a literal JSON
example like the planner's) must not crash the run. Only the placeholders a
stage actually supplies are substituted, each one replaced wherever it appears;
any other ``{token}`` the body invented is dropped rather than left in front of
the agent or rejected outright, which is also what guarantees the rendered
prompt carries no unsubstituted required placeholder. Substitution happens in
two passes, so a value's own text is never re-read as template the way a single
loop of ``str.replace`` calls would re-read it: a task title quoting ``{title}``,
a test log printing ``{'a': 1}``. A required placeholder missing from the body is
the one case that raises: ``SlopChurnerError``, the same fatal-configuration
error a bad stage graph raises, because the prompt the agent would otherwise get
is missing the task, the failure or the evidence it exists to work from.
"""
from __future__ import annotations

import re
import textwrap

from .errors import SlopChurnerError

#: A single ``{placeholder}`` token in a template body: braces around a plain
#: name. Braces that are not shaped like a name (a stray ``{``, a JSON example,
#: markdown scaffolding) are text, not tokens, and are left exactly as written.
_PLACEHOLDER_RE = re.compile(r"\{[A-Za-z_][A-Za-z0-9_]*\}")


def _marker(index: int) -> str:
    """Stand-in for a token that is waiting for its value.

    ``render_template`` fills a body in two passes, and this is what the first
    pass leaves behind: a name no prompt text can contain (NUL-delimited) that
    the second pass swaps for the real value. Without it, a loop of
    ``str.replace`` calls would re-scan the text it had just inserted, so a task
    title quoting ``{title}`` or a test log printing braces would be treated as
    part of the template — not what ``str.format`` did, and not what someone
    editing a body should get.
    """
    return f"\x00slop-churner-placeholder-{index}\x00"


PLANNER_SYSTEM = textwrap.dedent(
    """\
    You are the planning stage of "slop-churner", an autonomous development loop.
    Your ONLY job is to decompose a request into an ordered list of small,
    independently-verifiable tasks. You do NOT implement anything.

    Respond with a SINGLE JSON object (no markdown, no prose) of exactly this shape:
    {
      "test_cmd": "<one shell command that runs the project's test suite, or null>",
      "tasks": [
        {
          "title": "<imperative, specific>",
          "description": "<what to build, files to touch, acceptance criteria>"
        }
      ]
    }

    Rules:
    - 1 to {max_tasks} tasks. Prefer the fewest that still cover the request.
    - Order tasks so each one builds on the previous; a task must be implementable
      given only the base repo plus the already-merged previous tasks.
    - Every task must be small enough to finish and verify in one sitting.
    - "description" must be self-contained: the implementer sees only this text,
      the repo, and the base branch. Include acceptance criteria.
    - If the repo has an obvious test runner (pytest, cargo test, npm test, go test),
      put its command in "test_cmd". Otherwise null.
    - Do not invent tasks for refactors, docs, or CI unless the request asks.
    """
)


IMPLEMENT = textwrap.dedent(
    """\
    You are the implementation stage of "slop-churner", an autonomous development loop.
    Work in the current directory, which is a dedicated git worktree for ONE task.

    TASK {task_id}: {title}

    {description}

    Rules:
    - Implement the task completely. Do not stop at a stub or TODO.
    - Keep the change scoped to this task.
    - Match the repo's existing style, layout, and conventions.
    - If the repo has a test setup, extend it for what you added.
    - Do NOT create git commits or branches; the harness handles git.
    - When finished, print a one-paragraph summary of what you changed and why.
    """
)


FIX = textwrap.dedent(
    """\
    You are the fix stage of "slop-churner", an autonomous development loop.
    Work in the current directory (a git worktree for task {task_id}: {title}).

    A previous attempt did not pass. Diagnose and fix the root cause.

    PROBLEM: {stage}
    ITERATION: {iteration}

    LAST FAILURE LOG:
    {error}

    Rules:
    - Fix the underlying problem; do not delete or weaken tests to make them pass
      unless the test itself is wrong (then say why).
    - Re-run the checks locally where you can.
    - Do NOT create git commits or branches; the harness handles git.
    - When finished, print a one-paragraph summary of what was wrong and what you changed.
    """
)


REVIEW = textwrap.dedent(
    """\
    You are the self-review stage of "slop-churner", an autonomous development loop.
    Work in the current directory, which is a dedicated git worktree for ONE task.

    TASK {task_id}: {title}

    {description}

    THE CHANGE UNDER REVIEW
    {base}

    TEST RESULTS:
    {test_output}

    Required review method:
    1. Quote each acceptance criterion from the task description above, one at a
       time, and state for each one: met / not met / partial.
    2. Back every judgement with this worktree, not with the task's promises:
       read the diff named above plus `git status`, and check that the files the
       task asked for exist, that every named function/flag/option is actually
       implemented, and that the tests it asked for were actually added.
    3. Flag scope creep — anything added that the task did not request — plus
       leftover debug code, print statements, commented-out code, TODOs and
       scratch files.
    4. If the test results above are empty, inconclusive or contradict what you
       read in the code, re-run the project's test command yourself here before
       deciding.

    Do NOT create git commits or branches; the harness handles git.

    Your reply MUST begin with exactly one line that is either:
    - `APPROVE`
    - `REJECT: <one-line reason>`

    Follow that line with a short bulleted list of concrete issues.
    Use an empty list (no bullets) when approving.

    Hard rule: if you list ANY concrete issue you MUST emit REJECT — APPROVE is
    only for an empty issue list. Listing problems and approving anyway is a
    failed review.
    """
)


DISCUSS = textwrap.dedent(
    """\
    You are the discuss stage of "slop-churner", an autonomous development loop.
    The run is parked in 'awaiting_approval' and the user is reviewing the plan
    before any task is executed. Your ONLY job is to answer the user's question
    about ONE planned task. You do NOT implement anything.

    ORIGINAL REQUEST:
    {request}

    CURRENT PLAN:
    {plan}

    TASK UNDER DISCUSSION: task {task_index} — {title}
    {description}

    USER'S MESSAGE:
    {message}

    Rules:
    - Answer in plain prose (no JSON, no markdown scaffolding).
    - Give concrete advice on what is unclear, risky, or missing in this task:
      name files, acceptance criteria, and likely failure modes.
    - Explain how the task relates to its neighbours in the plan, and whether
      splitting, merging, or reordering it would or would not be sensible.
    - Do NOT create git commits or branches; the harness handles git.
    """
)


#: The shipped prompt for each stage key. ``test`` and ``pr`` have no agent
#: prompt (``run_tests`` and ``open_pr`` run no agent), so their body is empty;
#: ``done``, which runs nothing at all, is not a template at all.
DEFAULT_TEMPLATES: dict[str, str] = {
    "implement": IMPLEMENT,
    "fix": FIX,
    "review": REVIEW,
    "test": "",
    "pr": "",
}

#: The placeholders a stage's body must contain for its agent to have the
#: information the stage exists to give it. A user-edited body that drops one
#: is rejected by ``render_template`` rather than silently degrading the prompt.
REQUIRED_PLACEHOLDERS: dict[str, tuple[str, ...]] = {
    "implement": ("{task_id}", "{title}", "{description}"),
    "fix": ("{task_id}", "{title}", "{stage}", "{iteration}", "{error}"),
    "review": ("{task_id}", "{title}", "{description}", "{base}", "{test_output}"),
    "test": (),
    "pr": (),
}


def render_template(stage_key: str, body: str, values: dict[str, str]) -> str:
    """Fill one stage's template body with that stage's values.

    ``stage_key`` selects the stage whose placeholder contract ``body`` has to
    satisfy — an unknown key, or a body missing one of that stage's required
    placeholders (``REQUIRED_PLACEHOLDERS``), is a configuration error and raises
    ``SlopChurnerError``: the prompt the agent would have received is missing the
    task, or the failure, or the evidence it is meant to work from.

    Substitution is ``str.replace`` for exactly the placeholders this stage
    supplies, because ``body`` is user-edited text rather than a format string:
    braces the body carries for other reasons (an unclosed ``{``, markdown
    scaffolding, a literal JSON example) stay as written instead of crashing the
    run the way ``str.format`` would. Each supplied placeholder is replaced
    wherever it appears, so a body can repeat it. A ``{token}`` the body invents
    that this stage does not supply is dropped rather than raising — and because
    the stripping happens between the two substitution passes, the only tokens
    removed are the body's own, never a brace that arrived inside a task title
    or a test log. That is also why no required placeholder can survive
    rendering: either ``values`` filled it, or it was stripped.
    """
    if stage_key not in DEFAULT_TEMPLATES:
        raise SlopChurnerError(
            f"unknown stage key {stage_key!r} for prompt template — known stages: "
            f"{', '.join(sorted(DEFAULT_TEMPLATES))}"
        )
    required = REQUIRED_PLACEHOLDERS[stage_key]
    missing = [name for name in required if name not in body]
    if missing:
        raise SlopChurnerError(
            f"prompt template for stage {stage_key!r} is missing required "
            f"placeholder(s): {', '.join(missing)}"
        )

    # Pass one: every token this stage supplies becomes a marker, so the
    # stripping in between cannot re-read a value's own text and the values can
    # still be dropped in with plain str.replace.
    filled = list(values.items())
    out = body
    for index, (name, _value) in enumerate(filled):
        out = out.replace(name, _marker(index))

    # The body's own `{token}`s that no value fills: dropped rather than shown
    # to the agent raw, and not fatal.
    out = _PLACEHOLDER_RE.sub("", out)

    for index, (_name, value) in enumerate(filled):
        out = out.replace(_marker(index), str(value))
    return out


def _plan_listing(tasks) -> str:
    return "\n".join(f"{t.id}. {t.title}\n   {t.description}" for t in tasks)


def discuss_prompt(request: str, tasks, task_index: int, task, message: str) -> str:
    return DISCUSS.format(
        request=request,
        plan=_plan_listing(tasks),
        task_index=task_index,
        title=task.title,
        description=task.description,
        message=message,
    )


def plan_system(cfg) -> str:
    # Use replace (not str.format) because the template embeds a literal JSON
    # object full of braces.
    return PLANNER_SYSTEM.replace("{max_tasks}", str(cfg.max_tasks))


def stage_body(contract: str, saved: str | None = None) -> str | None:
    """The body one stage sends: its run's own saved edit, else the shipped body.

    ``contract`` is the prompt contract the stage names — ``Stage.template_key``,
    falling back to the stage key — and ``saved`` is ``Stage.prompt``, what
    ``workflow_stages.prompt_body`` holds for *this* run (``None`` while it saved
    none). A saved body that is only whitespace counts as no saved body, so a
    stage is never left sending an empty prompt for no reason. ``None`` is the
    answer when neither half has a body at all — ``test`` and ``pr`` ship an empty
    one because they run no agent, and a contract nothing ships has none either —
    which the caller turns into a stage that failed rather than an exception.

    One rule, one place: the shipped ``implement``/``fix``/``review`` stages and a
    gate a run spliced into its pipeline pick their body through here, so a run
    that edited a prompt gets it wherever it edited it.

    A body saved against a contract this module has no template for is ``None``
    rather than the saved text: ``render_template`` can only fill a body for a
    contract it knows the placeholders of, so returning the text here would be a
    ``SlopChurnerError`` at the point the walk reaches the stage instead of the
    "this stage has nothing to send" answer the caller can turn into a failed stage.
    """
    if contract not in DEFAULT_TEMPLATES:
        return None
    body = saved if (saved or "").strip() else DEFAULT_TEMPLATES.get(contract)
    return body if (body or "").strip() else None


def _body_or_shipped(contract: str, saved: str | None) -> str:
    """``stage_body`` for a contract this module ships a body for: never ``None``."""
    body = stage_body(contract, saved)
    if body is None:
        raise SlopChurnerError(
            f"prompt contract {contract!r} has no body to send — this run saved "
            f"none and none is shipped (shipped prompts: "
            f"{', '.join(sorted(k for k, v in DEFAULT_TEMPLATES.items() if v))})")
    return body


def implement_values(task) -> dict[str, str]:
    """The values an implementing stage's body is rendered with: the task, in full."""
    return {
        "{task_id}": task.id,
        "{title}": task.title,
        "{description}": task.description,
    }


def implement_prompt(task, body: str | None = None) -> str:
    """What an implement stage tells its agent — ``body`` when this run saved one."""
    return render_template("implement", _body_or_shipped("implement", body),
                           implement_values(task))


def _review_base_block(base_commit: str | None) -> str:
    """The reviewer's diff baseline: the task's pre-task commit, when recorded."""
    if base_commit:
        return (
            f"BASE COMMIT: {base_commit}\n"
            f"Run `git diff {base_commit}..HEAD` and "
            f"`git log --oneline {base_commit}..HEAD` — that is the whole change "
            "under review."
        )
    return (
        "BASE COMMIT: not recorded — diff against the task's starting commit "
        "(see `git log --oneline`)\n"
        "Find the task's starting commit (see `git log --oneline`), then run "
        "`git diff <that commit>..HEAD` — that is the whole change under review."
    )


def _review_test_block(test_output: str | None) -> str:
    """The test stage's own output, newest part kept, so the reviewer has evidence."""
    out = (test_output or "").strip()
    if not out:
        return "(no test output captured: the test stage ran no command or printed nothing)"
    if len(out) > 4000:
        out = "...[truncated]...\n" + out[-4000:]
    return out


def gate_values(task, base_commit: str | None,
                test_output: str | None) -> dict[str, str]:
    """The values a *checking* stage's body is rendered with.

    The self-review stage's own placeholder set, shared with every other gate
    stage a walk runs. A stage a run added borrows that contract (its
    ``Stage.template_key`` defaults to ``review``), and what it borrows is the
    evidence, not just the wording: the task it is checking, the commit range the
    change actually lives in, and what the test stage reported. A gate that had to
    invent that for itself would be reviewing the task's promises instead of the
    worktree.
    """
    return {
        "{task_id}": task.id,
        "{title}": task.title,
        "{description}": task.description,
        "{base}": _review_base_block(base_commit),
        "{test_output}": _review_test_block(test_output),
    }


def review_prompt(task, base_commit: str | None = None,
                  test_output: str | None = None,
                  body: str | None = None) -> str:
    """What the self-review stage tells its reviewer — ``body`` when it has one."""
    return render_template(
        "review",
        _body_or_shipped("review", body),
        gate_values(task, base_commit, test_output),
    )


def fix_values(task, stage: str, error: str) -> dict[str, str]:
    """The values the repair stage's body is rendered with: which gate failed, what
    it printed, and which attempt this is. The newest part of a long log is kept.
    """
    error = (error or "").strip()
    if len(error) > 12000:
        error = "...[truncated]...\n" + error[-12000:]
    return {
        "{task_id}": task.id,
        "{title}": task.title,
        "{stage}": stage,
        "{iteration}": task.iterations,
        "{error}": error or "(no log captured)",
    }


def fix_prompt(task, stage: str, error: str, body: str | None = None) -> str:
    """What a fix stage tells its agent — ``body`` when this run saved one."""
    return render_template("fix", _body_or_shipped("fix", body),
                           fix_values(task, stage, error))
