"""Tests for .github/workflows/routing-eval.yml, read as text (no YAML dependency).

The workflow spends API credit with a secret, so the properties that keep the secret in one place are checked
here rather than left to review: where the key is, which jobs can write, that every action is a pinned commit,
and that nothing from the eval or from an input reaches a shell through `${{ }}`.
"""

from __future__ import annotations

import re
from pathlib import Path

WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "routing-eval.yml"
TEXT = WORKFLOW.read_text(encoding="utf-8")
LINES = TEXT.splitlines()

JOB = re.compile(r"^  ([a-z][a-z-]*):\s*$")


def jobs() -> dict[str, list[str]]:
    """Each job's lines, by name (everything under `jobs:`, split at the two-space keys)."""
    start = LINES.index("jobs:")
    found: dict[str, list[str]] = {}
    current: list[str] | None = None
    for line in LINES[start + 1 :]:
        if m := JOB.match(line):
            current = found.setdefault(m.group(1), [])
        elif current is not None:
            current.append(line)
    return found


def indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def run_bodies() -> list[str]:
    """The shell text of every `run:` step, in file order."""
    bodies = []
    for i, line in enumerate(LINES):
        m = re.match(r"^(\s*)(?:- )?run:\s*(.*)$", line)
        if not m:
            continue
        key_indent = len(m.group(1)) + (2 if line.lstrip().startswith("- ") else 0)
        if m.group(2) not in ("|", ">", "|-", ">-"):
            bodies.append(m.group(2))
            continue
        body = []
        for follow in LINES[i + 1 :]:
            if follow.strip() and indent(follow) <= key_indent:
                break
            body.append(follow)
        bodies.append("\n".join(body))
    return bodies


def test_the_jobs_are_dry_run_eval_and_report() -> None:
    assert list(jobs()) == ["dry-run", "eval", "report"]


def test_top_level_permissions_are_contents_read_only() -> None:
    top = LINES.index("permissions:")
    assert LINES[top + 1] == "  contents: read"
    assert not LINES[top + 2].strip() or not LINES[top + 2].startswith(" ")  # nothing else under it
    assert [line for line in LINES if re.match(r"^permissions:", line)] == ["permissions:"]


def test_issues_write_appears_once_under_the_report_job() -> None:
    assert sum(line.strip() == "issues: write" for line in LINES) == 1
    assert "issues: write" in "\n".join(jobs()["report"])
    assert not re.search(r"(write-all|contents: write|pull-requests: write|actions: write)", TEXT)
    assert sum(line.strip() == "permissions:" for line in LINES) == 2  # the top level and the report job


def test_the_api_key_appears_once_in_a_step_env_of_the_eval_job() -> None:
    hits = [(i, line) for i, line in enumerate(LINES) if "ANTHROPIC_API_KEY" in line]
    assert len(hits) == 1, "the key's name must appear on one line only, comments included"
    (index, line) = hits[0]
    assert line.strip() == "ANTHROPIC_API_KEY: ${{ secrets.ANTHROPIC_API_KEY }}"
    # it is a key of an `env:` mapping that belongs to a step (not the workflow or the job) of the eval job
    env_line = max(i for i in range(index) if LINES[i].strip() == "env:")
    assert indent(LINES[env_line]) == indent(line) - 2 == 8
    assert indent(LINES[env_line]) > 6 and "ANTHROPIC_API_KEY" in "\n".join(jobs()["eval"])
    step_start = max(i for i in range(env_line) if LINES[i].startswith("      - "))
    assert "id: eval" in "\n".join(LINES[step_start:env_line])
    assert "python -m evals.routing_eval" in "\n".join(LINES[env_line:])


def test_no_other_secret_is_used_and_nothing_inherits() -> None:
    assert TEXT.count("secrets.") == 1
    assert "secrets: inherit" not in TEXT
    assert "toJSON(secrets)" not in TEXT


def test_the_report_and_dry_run_jobs_never_see_the_secret() -> None:
    for name in ("dry-run", "report"):
        text = "\n".join(jobs()[name])
        assert "secrets." not in text
        assert "ANTHROPIC" not in text
        assert "environment:" not in text


def test_every_action_is_pinned_to_a_commit_with_its_version_in_a_comment() -> None:
    uses = [line.strip() for line in LINES if re.match(r"^\s*(- )?uses:", line)]
    assert len(uses) == 6
    for line in uses:
        assert re.fullmatch(r"(- )?uses: actions/[a-z-]+@[0-9a-f]{40} # v\d+\.\d+\.\d+", line), line


def test_the_pins_for_checkout_and_setup_python_match_ci() -> None:
    ci = (WORKFLOW.parent / "ci.yml").read_text(encoding="utf-8")
    for name in ("checkout", "setup-python"):
        pin = re.search(rf"actions/{name}@[0-9a-f]{{40}} # v[\d.]+", ci)
        assert pin is not None
        assert pin.group(0) in TEXT


def test_every_checkout_drops_the_token() -> None:
    checkouts = [i for i, line in enumerate(LINES) if "actions/checkout@" in line]
    assert len(checkouts) == 2
    for i in checkouts:
        assert LINES[i + 1].strip() == "with:"
        assert LINES[i + 2].strip() == "persist-credentials: false"


def test_no_pull_request_target() -> None:
    assert "pull_request_target" not in TEXT


def test_the_only_cases_value_is_the_example_home() -> None:
    values = re.findall(r"--cases[ =]+(\S+)", TEXT)
    assert values == ["evals/cases/example-home", "evals/cases/example-home"]


def test_no_expression_is_interpolated_into_a_shell_command() -> None:
    assert len(run_bodies()) >= 4
    for body in run_bodies():
        assert "${{" not in body, body


def test_inputs_reach_the_shell_through_env_and_are_quoted() -> None:
    eval_text = "\n".join(jobs()["eval"])
    for name, expression in (
        ("MODELS", "inputs.models"),
        ("TRIALS", "inputs.trials"),
        ("MAX_COST_USD", "inputs.max_cost_usd"),
    ):
        assert re.search(rf"^\s+{name}: \${{{{ {re.escape(expression)} \|\| '[^']+' }}}}$", eval_text, re.MULTILINE)
    assert re.findall(r"\$[{]?(?:MODELS|TRIALS|MAX_COST_USD)", eval_text) == ["$MODELS", "$TRIALS", "$MAX_COST_USD"]
    assert '--trials "$TRIALS" --max-cost-usd "$MAX_COST_USD"' in eval_text
    assert '<<< "$MODELS"' in eval_text


def test_triggers() -> None:
    # One schedule, monthly: a day of the month, every month, any weekday.
    assert len(re.findall(r"^    - cron: ", TEXT, re.MULTILINE)) == 1
    cron = re.search(r'^    - cron: "(\d+) (\d+) (\d+) \* \*"$', TEXT, re.MULTILINE)
    assert cron is not None
    assert cron.group(1) != "0"  # off the hour
    assert 1 <= int(cron.group(3)) <= 28  # a day every month has
    assert "  workflow_dispatch:" in LINES
    for name, default in (
        ("models", '"claude-haiku-5-5 claude-sonnet-5-5"'),
        ("trials", '"5"'),
        ("max_cost_usd", '"10"'),
        ("dry_run", "false"),
    ):
        at = LINES.index(f"      {name}:")
        block = []
        for line in LINES[at + 1 :]:
            if indent(line) <= 6:
                break
            block.append(line.strip())
        assert f"default: {default}" in block
    push = TEXT.split("  push:\n", 1)[1].split("  pull_request:", 1)[0]
    assert "branches: [main]" in push
    assert '"evals/snapshots/**"' in push
    assert '"evals/cases/example-home/**"' in push
    pull = TEXT.split("  pull_request:\n", 1)[1].split("\n\n", 1)[0]
    assert '".github/workflows/routing-eval.yml"' in pull
    assert '"evals/**"' in pull


def test_the_eval_job_is_gated_and_bounded() -> None:
    text = "\n".join(jobs()["eval"])
    assert "needs: dry-run" in text
    assert "github.repository == 'SDNick484/mcp-server-shared'" in text
    assert "github.event_name != 'pull_request'" in text
    assert "inputs.dry_run" in text
    assert "timeout-minutes: 20" in text
    assert "environment: routing-eval" in text
    assert "group: routing-eval" in text
    assert "cancel-in-progress: false" in text
    assert "cancel-in-progress: true" not in TEXT
    assert "--fail-on-injected" in text
    assert "--min-routing-rate 0.8" in text
    assert "--max-cost-usd" in text
    assert "--write-baseline" in text
    assert "--dry-run" not in text
    assert "--baseline evals/baselines/example-home.json" in text
    assert "-f evals/baselines/example-home.json" in text  # only once the file exists
    assert "set -o pipefail" in text
    assert '>> "$GITHUB_STEP_SUMMARY"' in text


def test_the_environment_is_named_once() -> None:
    assert TEXT.count("environment:") == 1


def test_the_dry_run_job_runs_on_every_event_without_a_secret() -> None:
    text = "\n".join(jobs()["dry-run"])
    assert not re.search(r"^    if:", text, re.MULTILINE)
    assert "--dry-run" in text
    assert "--fail-on-injected" in text
    assert "--min-routing-rate 0.8" in text
    assert "--max-cost-usd 10" in text
    assert "--write-baseline" not in text
    assert 'pip install -e ".[dev,eval]"' in text
    assert '>> "$GITHUB_STEP_SUMMARY"' in text


def test_the_artifact_is_uploaded_on_failure_too_and_kept_30_days() -> None:
    text = "\n".join(jobs()["eval"])
    upload = text.split("actions/upload-artifact@", 1)[1]
    assert "if: always()" in upload
    assert "retention-days: 30" in upload
    assert "path: results/" in upload


def test_the_report_job_is_for_scheduled_and_push_runs_and_only_for_a_pass_or_a_regression() -> None:
    text = "\n".join(jobs()["report"])
    assert "needs: eval" in text
    assert "always()" in text
    assert "github.event_name == 'schedule' || github.event_name == 'push'" in text
    assert "needs.eval.outputs.exit_code == '0' || needs.eval.outputs.exit_code == '1'" in text  # exit 2 does nothing
    assert "actions/checkout" not in text
    assert 'gh issue create --title "Routing eval regression" --label routing-eval --body-file' in text
    assert "gh issue comment" in text
    assert "gh issue close" in text
    assert "--label routing-eval --state open" in text


def test_the_eval_job_exposes_its_exit_code() -> None:
    text = "\n".join(jobs()["eval"])
    assert "exit_code: ${{ steps.eval.outputs.exit_code }}" in text
    assert 'echo "exit_code=$status" >> "$GITHUB_OUTPUT"' in text
    assert 'exit "$status"' in text


def test_no_tabs() -> None:
    assert "\t" not in TEXT
