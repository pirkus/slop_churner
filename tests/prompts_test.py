"""Offline test for slop_churner.prompts builders.

Run:  python3 tests/prompts_test.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import slop_churner.prompts as prompts  # noqa: E402
from slop_churner.errors import SlopChurnerError  # noqa: E402


class FakeTask:
    id = 7
    title = "Add feature X"
    description = "Do Y and Z, with acceptance criteria."
    iterations = 2


class FakeConfig:
    max_tasks = 5


def check(name: str, cond: bool, detail: object = "") -> None:
    if not cond:
        raise AssertionError(f"{name}: {detail}")
    print(f"ok - {name}")


def main() -> None:
    task = FakeTask()

    # plan_system is unchanged and still substitutes max_tasks.
    plan = prompts.plan_system(FakeConfig())
    check("plan_system contains max_tasks", "5" in plan)
    check("plan_system is str", isinstance(plan, str))

    # implement_prompt is unchanged.
    impl = prompts.implement_prompt(task)
    check("implement_prompt has id", "TASK 7:" in impl)
    check("implement_prompt has title", "Add feature X" in impl)
    check("implement_prompt has description", "Do Y and Z" in impl)

    # fix_prompt is unchanged.
    fix = prompts.fix_prompt(task, "implement", "boom")
    check("fix_prompt has error", "boom" in fix)
    check("fix_prompt has iteration", "ITERATION: 2" in fix)

    # review_prompt is the new builder.
    review = prompts.review_prompt(task)
    check("review_prompt is str", isinstance(review, str))
    check("review_prompt has task id", "7" in review)
    check("review_prompt has title", "Add feature X" in review)
    check("review_prompt has description", "Do Y and Z, with acceptance criteria." in review)
    check("review_prompt mentions APPROVE", "APPROVE" in review)
    check("review_prompt mentions REJECT", "REJECT" in review)
    check("review_prompt is self-review stage", "self-review stage" in review)
    check("review_prompt forbids commits", "Do NOT create git commits or branches" in review)
    check("review_prompt has no leftover format placeholders",
          "{" not in review.replace("{task_id}", "").replace("{title}", "")
          .replace("{description}", ""))
    # Without a baseline the prompt still points at a usable one.
    check("review_prompt falls back to the starting commit",
          "the task's starting commit (see `git log --oneline`)" in review)
    check("review_prompt demands per-criterion checks",
          "met / not met / partial" in review)

    # review_prompt with real evidence: the pre-task baseline + the test stage.
    evidenced = prompts.review_prompt(task, "abc1234", "42 passed")
    check("review_prompt names the base commit", "abc1234" in evidenced)
    check("review_prompt has a TEST RESULTS section", "TEST RESULTS:" in evidenced)
    check("review_prompt carries the test output", "42 passed" in evidenced)
    check("review_prompt forbids issues with an APPROVE",
          "MUST emit REJECT" in evidenced)
    check("review_prompt spells out the diff to review",
          "git diff abc1234..HEAD" in evidenced
          and "git log --oneline abc1234..HEAD" in evidenced)
    check("evidenced review_prompt forbids commits",
          "Do NOT create git commits or branches" in evidenced)
    check("evidenced review_prompt is self-review stage", "self-review stage" in evidenced)
    check("evidenced review_prompt has no leftover format placeholders",
          "{" not in evidenced)

    # Long test output keeps its newest part.
    long = prompts.review_prompt(task, "abc1234",
                                 "OLDESTDISTINCTIVE\n" + "x" * 5000 + "NEWESTDISTINCTIVE")
    check("review_prompt keeps the newest test output",
          "NEWESTDISTINCTIVE" in long and "OLDESTDISTINCTIVE" not in long)
    check("review_prompt truncates the test output",
          "...[truncated]..." in long and "x" * 4001 not in long)

    # Every builder takes the body *this run* saved, and falls back to the shipped one.
    check("stage_body with no saved body gives the shipped body",
          prompts.stage_body("review") == prompts.DEFAULT_TEMPLATES["review"])
    check("stage_body prefers the run's own saved body",
          prompts.stage_body("review", "RUN BODY {task_id}") == "RUN BODY {task_id}")
    check("a saved body that is only whitespace counts as none",
          prompts.stage_body("review", "   \n ") == prompts.DEFAULT_TEMPLATES["review"])
    check("stage_body is None for a stage that sends no prompt",
          prompts.stage_body("test") is None and prompts.stage_body("pr") is None)
    check("stage_body is None for a contract nothing ships",
          prompts.stage_body("lint") is None)
    check("not even when a run saved a body for that contract: render_template "
          "could not fill a contract it does not know",
          prompts.stage_body("lint", "a body against no contract") is None)

    impl_edited = prompts.implement_prompt(
        task, "RUN IMPL {task_id} {title} {description}")
    check("implement_prompt sends the run's body when it has one",
          impl_edited.startswith("RUN IMPL") and "TASK 7:" not in impl_edited,
          impl_edited[:40])
    check("implement_prompt still fills the task into it",
          "Add feature X" in impl_edited and "Do Y and Z" in impl_edited, impl_edited)
    check("an empty saved body means no saved body",
          prompts.implement_prompt(task, "") == prompts.implement_prompt(task))

    fix_edited = prompts.fix_prompt(
        task, "lint", "the lint gate failed", "RUN FIX {task_id} {title} {stage} "
                                                 "{iteration} {error}")
    check("fix_prompt sends the run's body when it has one",
          fix_edited.startswith("RUN FIX") and "the lint gate failed" in fix_edited,
          fix_edited[:60])
    check("fix_prompt still names the failed stage and the attempt",
          "lint" in fix_edited and str(task.iterations) in fix_edited, fix_edited)

    review_edited = prompts.review_prompt(
        task, "abc1234", "42 passed",
        "RUN REVIEW {task_id} {title} {description} {base} {test_output}")
    check("review_prompt sends the run's body when it has one",
          review_edited.startswith("RUN REVIEW"), review_edited[:40])
    check("review_prompt still hands the reviewer its evidence",
          "abc1234" in review_edited and "42 passed" in review_edited, review_edited)

    def _refuses(builder, *args, needles: tuple[str, ...]) -> None:
        try:
            builder(*args)
        except SlopChurnerError as exc:
            for needle in needles:
                check(f"{builder.__name__} refuses a body missing a placeholder",
                      needle in str(exc), str(exc))
            return
        raise AssertionError(f"{builder.__name__} accepted a body that drops a "
                             "required placeholder")

    _refuses(prompts.implement_prompt, task, "RUN IMPL {title}",
             needles=("implement", "{task_id}"))
    _refuses(prompts.fix_prompt, task, "test", "boom",
             "RUN FIX {task_id} {title} {stage} {error}",
             needles=("fix", "{iteration}"))
    _refuses(prompts.review_prompt, task, "abc1234", "42 passed",
             "RUN REVIEW {task_id} {title} {description} {test_output}",
             needles=("review", "{base}"))

    # discuss_prompt is the new builder.
    task2 = FakeTask()
    task2.id = 8
    task2.title = "Add feature Y"
    task2.description = "Do Q, with acceptance criteria."
    discuss = prompts.discuss_prompt(
        "add a subtract function", [task, task2], 1, task, "why split this?")
    check("discuss_prompt mentions discuss stage", "discuss stage" in discuss)
    check("discuss_prompt has the request", "add a subtract function" in discuss)
    check("discuss_prompt lists every planned task", "Add feature Y" in discuss)
    check("discuss_prompt names the discussed task", "task 1" in discuss)
    check("discuss_prompt has the task title", "Add feature X" in discuss)
    check("discuss_prompt has the user message", "why split this?" in discuss)
    check("discuss_prompt asks for prose advice", "plain prose" in discuss)
    check("discuss_prompt covers neighbours", "neighbours" in discuss)

    print("All prompts tests passed.")


if __name__ == "__main__":
    main()
