"""Offline tests for slop_churner.prompts: the named template registry.

Everything here is hermetic — plain strings in, ``SlopChurnerError`` out. No
agent binary, no git, no network, no I/O (beyond reading the module's own source
for the ``str.format``-never-used check).

What is covered:

* ``DEFAULT_TEMPLATES`` is addressable by stage key and covers exactly the five
  pipeline stages ``workflow`` names — with ``test`` and ``pr`` present but
  empty, because those stages run no agent — and its three bodies are the
  ``IMPLEMENT`` / ``FIX`` / ``REVIEW`` constants byte for byte;
* ``REQUIRED_PLACEHOLDERS`` names the placeholders each stage's body has to
  carry, and every one of them really appears in the shipped body (a contract
  that would otherwise be wishful);
* ``render_template`` reproduces the old ``str.format`` output exactly, for a
  fake task, including the review stage's base-commit and test-output blocks —
  which is what "the refactor changed nothing observable" means;
* the builders render through the registry (``implement_prompt`` /
  ``fix_prompt`` / ``review_prompt`` output is unchanged, truncation included);
* a user-edited body that drops a required placeholder — ``{error}`` from fix,
  ``{base}`` from review, ``{title}`` from implement — raises instead of
  silently sending the agent an incomplete prompt;
* an unknown stage key raises, so a typo in a DB row fails loudly;
* a body full of braces that are not placeholders (stray ``{``, unmatched ``}``,
  markdown scaffolding, a JSON example) renders without raising and without
  losing the parts of the body that are placeholders;
* a body may reorder or repeat placeholders and add its own ``{token}``, which
  is dropped rather than shown raw or rejected;
* braces that arrive inside a VALUE (a test log printing a dict, a task title
  quoting a placeholder) are passed through untouched, because the body's own
  tokens are settled before any value is inserted;
* a required placeholder the caller supplies no value for is stripped, so the
  agent is never shown a raw ``{placeholder}``;
* the renderer is ``str.replace``, never ``str.format``.

Run:  python3 -m pytest -q tests/templates_test.py
      python3 tests/templates_test.py
"""
from __future__ import annotations

import inspect
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from slop_churner import prompts  # noqa: E402
from slop_churner.errors import SlopChurnerError  # noqa: E402


class FakeTask:
    id = 7
    title = "Add feature X"
    description = "Do Y and Z, with acceptance criteria."
    iterations = 2


#: The stage keys ``workflow`` names for the per-task pipeline (``done`` runs
#: nothing at all, so it is not a prompt stage).
PIPELINE_STAGES = {"implement", "fix", "review", "test", "pr"}


def _values(task) -> dict[str, str]:
    """Every value the three agent stages can supply, for hand-built renders."""
    return {
        "{task_id}": task.id,
        "{title}": task.title,
        "{description}": task.description,
        "{stage}": "implement",
        "{iteration}": task.iterations,
        "{error}": "boom",
        "{base}": prompts._review_base_block("abc1234"),
        "{test_output}": prompts._review_test_block("42 passed"),
    }


def test_default_templates_cover_exactly_the_pipeline_stages() -> None:
    assert set(prompts.DEFAULT_TEMPLATES) == PIPELINE_STAGES
    # The stages that run no agent have a key (so every stage is addressable)
    # and no prompt.
    assert prompts.DEFAULT_TEMPLATES["test"] == ""
    assert prompts.DEFAULT_TEMPLATES["pr"] == ""
    assert all(isinstance(body, str) for body in prompts.DEFAULT_TEMPLATES.values())


def test_default_template_bodies_are_the_shipped_constants() -> None:
    assert prompts.DEFAULT_TEMPLATES["implement"] == prompts.IMPLEMENT
    assert prompts.DEFAULT_TEMPLATES["fix"] == prompts.FIX
    assert prompts.DEFAULT_TEMPLATES["review"] == prompts.REVIEW


def test_required_placeholders_match_the_spec() -> None:
    assert set(prompts.REQUIRED_PLACEHOLDERS) == PIPELINE_STAGES
    assert prompts.REQUIRED_PLACEHOLDERS["implement"] == (
        "{task_id}", "{title}", "{description}")
    assert prompts.REQUIRED_PLACEHOLDERS["fix"] == (
        "{task_id}", "{title}", "{stage}", "{iteration}", "{error}")
    assert prompts.REQUIRED_PLACEHOLDERS["review"] == (
        "{task_id}", "{title}", "{description}", "{base}", "{test_output}")
    assert prompts.REQUIRED_PLACEHOLDERS["test"] == ()
    assert prompts.REQUIRED_PLACEHOLDERS["pr"] == ()


def test_required_placeholders_are_in_the_shipped_bodies() -> None:
    for stage, required in prompts.REQUIRED_PLACEHOLDERS.items():
        body = prompts.DEFAULT_TEMPLATES[stage]
        for name in required:
            assert name in body, f"{stage} body lacks {name}"


def test_stage_keys_agree_with_the_workflow_graph() -> None:
    """The registry is keyed by the same keys ``workflow.Stage``/``template_key`` use."""
    from slop_churner.workflow import default_workflow

    wf = default_workflow()
    templated = {s.key for s in wf.stages_in_order() if s.template_key is not None}
    assert templated <= set(prompts.DEFAULT_TEMPLATES), templated
    assert templated == {"implement", "review", "fix"}
    assert wf.stage("test").template_key is None
    assert wf.stage("pr").template_key is None


def test_render_template_matches_the_old_str_format_output() -> None:
    task = FakeTask()

    expected = prompts.IMPLEMENT.format(
        task_id=task.id, title=task.title, description=task.description)
    assert prompts.render_template(
        "implement", prompts.DEFAULT_TEMPLATES["implement"],
        {"{task_id}": task.id, "{title}": task.title,
         "{description}": task.description}) == expected

    expected = prompts.FIX.format(
        task_id=task.id, title=task.title, stage="implement",
        iteration=task.iterations, error="boom")
    assert prompts.render_template(
        "fix", prompts.DEFAULT_TEMPLATES["fix"],
        {"{task_id}": task.id, "{title}": task.title, "{stage}": "implement",
         "{iteration}": task.iterations, "{error}": "boom"}) == expected

    expected = prompts.REVIEW.format(
        task_id=task.id, title=task.title, description=task.description,
        base=prompts._review_base_block("abc1234"),
        test_output=prompts._review_test_block("42 passed"))
    assert prompts.render_template(
        "review", prompts.DEFAULT_TEMPLATES["review"],
        {"{task_id}": task.id, "{title}": task.title,
         "{description}": task.description,
         "{base}": prompts._review_base_block("abc1234"),
         "{test_output}": prompts._review_test_block("42 passed")}) == expected


def test_builders_render_through_the_registry_unchanged() -> None:
    task = FakeTask()

    impl = prompts.implement_prompt(task)
    assert impl == prompts.IMPLEMENT.format(
        task_id=task.id, title=task.title, description=task.description)
    assert "TASK 7: Add feature X" in impl
    assert "Do Y and Z" in impl

    fix = prompts.fix_prompt(task, "implement", "boom")
    assert fix == prompts.FIX.format(
        task_id=task.id, title=task.title, stage="implement",
        iteration=task.iterations, error="boom")
    assert "PROBLEM: implement" in fix
    assert "ITERATION: 2" in fix

    review = prompts.review_prompt(task, "abc1234", "42 passed")
    assert review == prompts.REVIEW.format(
        task_id=task.id, title=task.title, description=task.description,
        base=prompts._review_base_block("abc1234"),
        test_output=prompts._review_test_block("42 passed"))
    assert "git diff abc1234..HEAD" in review
    assert "42 passed" in review

    # ...including the two truncations the builders keep doing themselves.
    long_error = "OLD\n" + "e" * 13000 + "NEWEST"
    fixed = prompts.fix_prompt(task, "test", long_error)
    assert "NEWEST" in fixed and "OLD" not in fixed
    assert "e" * 12001 not in fixed and "...[truncated]..." in fixed

    long_out = "OLDEST\n" + "x" * 5000 + "NEWESTDISTINCTIVE"
    reviewed = prompts.review_prompt(task, "abc1234", long_out)
    assert "NEWESTDISTINCTIVE" in reviewed and "OLDEST" not in reviewed
    assert "x" * 4001 not in reviewed


def test_no_builder_leaves_a_live_placeholder_behind() -> None:
    task = FakeTask()
    for prompt in (prompts.implement_prompt(task),
                   prompts.fix_prompt(task, "review", "nope"),
                   prompts.review_prompt(task)):
        for stage in PIPELINE_STAGES:
            for name in prompts.REQUIRED_PLACEHOLDERS[stage]:
                assert name not in prompt


def test_body_missing_a_required_placeholder_raises() -> None:
    task = FakeTask()

    # fix loses its failure log.
    broken_fix = "Fix task {task_id}: {title} at iteration {iteration}."
    try:
        prompts.render_template("fix", broken_fix, _values(task))
    except SlopChurnerError as exc:
        assert "{error}" in str(exc) and "fix" in str(exc)
    else:
        raise AssertionError("fix body without {error} did not raise")

    # review loses its diff baseline.
    broken_review = "{task_id}: {title}\n{description}\n{test_output}"
    try:
        prompts.render_template("review", broken_review, _values(task))
    except SlopChurnerError as exc:
        assert "{base}" in str(exc) and "review" in str(exc)
    else:
        raise AssertionError("review body without {base} did not raise")

    # implement loses the task text it is supposed to implement.
    broken_impl = "Implement it.\n{description}"
    try:
        prompts.render_template("implement", broken_impl, _values(task))
    except SlopChurnerError as exc:
        assert "{title}" in str(exc)
    else:
        raise AssertionError("implement body without {title} did not raise")

    # A stage with no required placeholders accepts an empty body.
    assert prompts.render_template("test", "", {}) == ""
    assert prompts.render_template("pr", "", {}) == ""


def test_unknown_stage_key_raises() -> None:
    task = FakeTask()
    for key in ("done", "plan", "implement ", "IMPL", ""):
        try:
            prompts.render_template(key, prompts.DEFAULT_TEMPLATES["fix"],
                                    _values(task))
        except SlopChurnerError as exc:
            assert "unknown stage key" in str(exc)
        else:
            raise AssertionError(f"unknown stage key {key!r} did not raise")


def test_stray_and_markdown_braces_render_without_raising() -> None:
    task = FakeTask()
    body = (
        "## Task {task_id} — {title}\n"
        "Stray brace: { and } then an unmatched close } and a doubled {{brace}}.\n"
        "Markdown-ish {section} heading, JSON-ish {\"key\": \"value\"}.\n"
        "{description}\n"
        "PROBLEM: {stage} ITERATION: {iteration}\n{error}\n"
    )
    out = prompts.render_template("fix", body, _values(task))

    assert "## Task 7 — Add feature X" in out
    assert "Do Y and Z, with acceptance criteria." in out
    assert "PROBLEM: implement" in out and "ITERATION: 2" in out
    assert "boom" in out
    # Braces that are not placeholder-shaped are text: kept, and not an error.
    assert "Stray brace: { and }" in out
    assert "unmatched close }" in out
    assert "{\"key\": \"value\"}" in out
    # A token the body invented is dropped rather than shown to the agent.
    assert "{section}" not in out and "Markdown-ish" in out
    for name in prompts.REQUIRED_PLACEHOLDERS["fix"]:
        assert name not in out


def test_body_may_reorder_repeat_or_extend_the_placeholders() -> None:
    task = FakeTask()
    body = (
        "{title} (task {task_id}) failed {stage}.\n"
        "Round {iteration}: {error}\nAgain: {task_id}\n"
        "Extra context: {repo_name} on {branch}\n"
    )
    out = prompts.render_template("fix", body, _values(task))

    assert "Add feature X (task 7) failed implement." in out
    assert "Round 2: boom" in out
    assert "Again: 7" in out
    # Tokens this stage does not supply are dropped, not shown raw and not fatal.
    assert "{repo_name}" not in out and "{branch}" not in out
    assert "Extra context:" in out


def test_braces_inside_values_survive() -> None:
    task = FakeTask()
    # A test log printing a dict literal must reach the reviewer intact.
    out = prompts.render_template(
        "review", prompts.DEFAULT_TEMPLATES["review"],
        {"{task_id}": task.id, "{title}": task.title,
         "{description}": task.description,
         "{base}": prompts._review_base_block(None),
         "{test_output}": "assert {'a': 1} == {'a': 2}"})
    assert "assert {'a': 1} == {'a': 2}" in out

    # A title quoting a placeholder is inserted as text and never re-read as
    # template — byte for byte what the str.format builders did.
    titled = FakeTask()
    titled.title = "keep {test_output} in the prompt"
    titled.description = "the {base} token stays literal here too"
    rendered = prompts.review_prompt(titled)
    assert "keep {test_output} in the prompt" in rendered
    assert "the {base} token stays literal here too" in rendered

    # ...and the substitution markers never reach the prompt.
    assert "\x00" not in prompts.render_template(
        "fix", prompts.DEFAULT_TEMPLATES["fix"], _values(task))


def test_placeholders_the_stage_does_not_supply_are_stripped() -> None:
    """No required placeholder survives rendering, whatever the caller passes."""
    task = FakeTask()
    out = prompts.render_template(
        "review", prompts.DEFAULT_TEMPLATES["review"],
        {"{task_id}": task.id, "{title}": task.title,
         "{description}": task.description, "{base}": "BASE"})
    # {test_output} is required and in the body, but no value was supplied for
    # it: the token is dropped rather than raising and rather than shown raw.
    assert "{test_output}" not in out
    assert "TEST RESULTS:" in out
    assert "BASE" in out
    for name in prompts.REQUIRED_PLACEHOLDERS["review"]:
        assert name not in out


def test_non_string_values_are_rendered_as_text() -> None:
    task = FakeTask()
    out = prompts.render_template("implement", prompts.DEFAULT_TEMPLATES["implement"],
                                  {"{task_id}": task.id, "{title}": task.title,
                                   "{description}": task.description})
    assert "TASK 7:" in out  # task.id is an int


def test_renderer_does_not_use_str_format() -> None:
    src = inspect.getsource(prompts.render_template)
    assert ".format(" not in src
    assert ".replace(" in src
    # The planner/discuss templates keep their own str.format: they are not
    # stage templates.
    assert "{max_tasks}" in prompts.PLANNER_SYSTEM
    assert prompts.DISCUSS not in prompts.DEFAULT_TEMPLATES.values()


def main() -> int:
    tests = [fn for name, fn in sorted(globals().items())
             if name.startswith("test_") and callable(fn)]
    for fn in tests:
        fn()
        print(f"ok - {fn.__name__}")
    print(f"\nTEMPLATES TEST PASSED ({len(tests)} tests)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
