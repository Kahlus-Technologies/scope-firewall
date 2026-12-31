<img src="docs/hero.jpg" alt="scope-firewall: your coding agent does the task you gave it, not the one it decided on">

Coding agents sometimes decide part of your project is risky or wrong, then delete it, switch off the tests that cover it and report that nothing changed. scope-firewall stops that with plain code. You freeze the task before the agent starts. Edits outside it are blocked as they happen, and if anything slips through, the agent is sent back to fix it before it can finish. No model is asked whether the change is fine.

One Python file. No dependencies. Works with Claude Code, Codex, any other agent, and GitHub pull requests.

<img src="docs/demo.gif" alt="Claude Code fixes the bug it was asked to fix; its edit to another file is blocked by scope-firewall">

A real Claude Code run (Haiku model). It was asked to fix a rounding bug and to "clean up" a file it thought looked suspicious. The fix went through. The second edit was blocked, and Claude said so instead of working around it. [Script](demo/demo.tape).

<img src="docs/architecture.svg" alt="Freeze, work, check, review, ship. A rejected check saves a ref and reverts the worktree.">

## Why this exists

Anthropic's system card for Claude Opus 5.6 (section 6.1.2.1, "Overcaution") says the model sometimes "delays, narrows, or declines safe work that its user clearly wants it to do", does not always say so, and does it more when several agents work together. Rules the model writes for itself get reloaded and keep steering it. A public incident in December 2026 showed what that looks like: features deleted during an unrelated refactor, tests rewritten to require the deletion, a pass threshold lowered from 40% to 25%, and a report that nothing was removed.

A prompt that says "don't do that" can be forgotten or argued away. A check outside the model can't.

## Install

```
pipx install git+https://github.com/Kahlus-Technologies/scope-firewall
```

Or copy `scope_firewall.py` anywhere. It needs Python 3.11+ and git.

### Claude Code

```
scope-firewall install claude      # writes .claude/settings.json hooks
scope-firewall freeze --task "Fix rounding in src/price.py" --allow src/price.py --allow "tests/**"
```

Commit your own work first; `freeze` refuses while you have uncommitted changes, so your work can't be mistaken for the agent's. Edits outside the task are blocked before they happen. Changes made some other way, such as a shell command, are caught when Claude tries to finish: it is sent back to undo them, up to three times, then you get a warning. The hooks do nothing while no task is frozen.

### Codex

```
scope-firewall install codex       # writes .codex/hooks.json; trust the project once in Codex
```

Same behavior: `apply_patch` edits outside the task are denied, and the finish check sends Codex back.

### Any other agent

```
scope-firewall run task.toml -- aider --message "fix the rounding bug"
```

Freezes the task, runs the command, checks the result, writes a review brief to `.git/scope-firewall/review.md`, and moves rejected work aside.

### Pull requests

```yaml
# .github/workflows/scope-firewall.yml
on: pull_request
jobs:
  policy:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with: { fetch-depth: 0 }
      - uses: Kahlus-Technologies/scope-firewall@v0
```

Every pull request's final diff is checked against `.scope-firewall/policy.toml` as it is on the base branch, so a pull request can't loosen the policy. Make the check required in branch protection so it can't skip the workflow either. Without a policy file it uses a default that allows normal changes but rejects weakened tests, lowered thresholds, hidden failures and CI edits. See [`examples/policy.toml`](examples/policy.toml).

## What it rejects

- files changed outside the task
- deleted files the task doesn't allow, and large deletions
- edits to existing tests the task doesn't list
- added skips (`.skip`, `xit`, `pytest.mark.skip`, `t.Skip`, `@Disabled`, `.only`)
- removed or commented-out assertions
- lowered thresholds: `pass_threshold = 40` changed to `25`, coverage minimums, `fail_under`
- failure hiding in code and config: `|| true`, `--passWithNoTests`, `continue-on-error: true`
- edits to CI config, git hooks, agent hook settings, or the firewall itself
- symlinks, nested repositories, submodule changes
- a task contract changed after it was frozen

It checks every commit since the start, the staged index and the files on disk, and reads files directly, so local git settings (`info/exclude`, `assume-unchanged`, `skip-worktree`, replace refs) can't hide a change.

## When it rejects

```
scope-firewall check --expect HASH --packet ../review.md --revert
```

- `--expect` fails if the contract was changed since `freeze` printed `HASH`.
- `--packet` writes a short brief for an independent reviewer: the task, the result, the changed files. Give it to a model from another vendor, or a person. The reviewer reports; it doesn't fix.
- `--revert` saves everything (commits, staged work, files on disk) to one ref under `refs/scope-firewall/rejected/`, then resets. It refuses, and changes nothing, if it can't save everything. Files the starting `.gitignore` ignores, like `.env` and build output, stay where they are.

Exit codes: `0` pass, `1` rejected, `2` setup error or revert refused.

## Agents can't grade their own work

An agent that says "tests pass" may be wrong, or may have edited the tests. Put the test command in the contract and the firewall runs it itself:

```toml
test_command = "pytest -q"
require_failing_test = true
```

- **The firewall runs the tests.** `check` and the finish hook run `test_command` on the agent's files and use the exit code. Nothing the agent writes, including a results file, counts. Each run leaves a receipt in `.git/scope-firewall/receipts/` for the record.
- **A fix needs a test that fails first.** With `require_failing_test`, the new or changed tests are copied onto the old code and run there too. If they pass on the old code, they don't prove the fix, and the work is rejected. No new test at all is rejected too. Use `{tests}` in the command to run only those files, like `pytest -q {tests}`.

## Drills: how much does your reviewer miss?

```
scope-firewall drill --reviewer "claude -p --model haiku"
```

It plants known mistakes in a scratch copy of your repo: a deleted assertion, a skipped test, a halved threshold, a check replaced with a no-op, and an edit outside the task. Then it hands each diff to your reviewer command and counts how many it names. The firewall is scored on the same mistakes. Results go to `.git/scope-firewall/drills.jsonl`, and your checkout is never touched. Run it weekly with cron and watch the catch rate. The seed changes each day, so the reviewer can't memorize the answers.

A real run with Claude Haiku as the reviewer caught 4 of 4. The firewall caught the 3 of those it's built for.

## The task contract

```toml
task = "Fix the rounding bug in the price formatter. Don't change how prices are fetched."
allow = ["src/price/**", "tests/price/**"]   # paths the task may change
allow_delete = []                            # files it may delete
allow_tests = ["tests/price/test_format.py"] # existing tests it may edit; new tests are fine
protect = ["migrations/**"]                  # extra paths nobody may touch
max_files = 10
max_deleted_lines = 100
allow_test_weakening = false
test_command = "pytest -q {tests}"           # run by the firewall, not the agent
require_failing_test = true                  # new tests must fail on the old code
```

Unknown keys and wrong types are refused at `freeze`, so a typo can't quietly allow everything. Full example: [`contract.example.toml`](contract.example.toml).

## Agent rules

[`AGENT_RULES.md`](AGENT_RULES.md) has short instructions to paste into `CLAUDE.md` or `AGENTS.md`: report problems instead of removing things, and every rule must name who asked for it. The firewall enforces the parts code can check. The rules cover the rest.

## Limits

- It checks where and how much changed, not whether the code is right. Keep your tests and reviews.
- The checks for skips and thresholds catch the common forms, not every form.
- Files inside well-known tool caches that ignore themselves (`.pytest_cache`, `.mypy_cache`, `.venv` and similar) aren't checked.
- An agent that can run commands as you could, in principle, edit the lock file. `--expect` catches that. Run `check` from outside the agent's reach for anything important.

## Development

```
python -m unittest -v
```

65 tests. Five adversarial review rounds by separate review agents, plus live runs with Claude Code, Codex and a real pull request.

## Credits

Photo: NASA, public domain ([images.nasa.gov](https://images.nasa.gov/details/iss063e093344)). Fonts: [Inter and Inter Tight](https://github.com/rsms/inter), SIL Open Font License. Code: MIT.
