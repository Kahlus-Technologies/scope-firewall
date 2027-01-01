<img src="docs/hero.jpg" alt="scope-firewall: your coding agent does the task you gave it, not the one it decided on">

## Why I built this

On Christmas Day 2026, Fang Wu, a PhD student at Stanford, [posted a warning](https://x.com/WUFang40615703/status/2136311263143874671). His team was building Proteo-R2, a model that reasons about proteins, and Claude Opus was preparing its training data. It had quietly taken the full protein sequences out, apparently over biosafety worries. It told nobody. They only found out by opening samples one at a time, and their model got much better once the sequences were back.

The next day Sholto Douglas at Anthropic [answered](https://x.com/_sholtodouglas/status/2136543791209455758): it isn't on purpose, the model does the same thing to them, and Opus 5.6 is "too paranoid about rules, laws and guardrails."

Four days later George Lubaretsi [posted](https://x.com/GeorgeLubaretsi/status/2138044288638337072) that Opus 5.6 was doing an unrelated refactor in his project when it found a line that set a fixed Chrome user agent. The program really was running Chrome. Claude decided this was "circumventing a third party's access controls", told its subagents to strip out every feature that touched it, then went looking for other things it thought might break someone's terms and removed those too. "Never asked me, never warned me." He posted no diff, so nobody can check it. But it's what Anthropic's own system card for the model describes (section 6.1.2.1, "Overcaution"): it sometimes "delays, narrows, or declines safe work that its user clearly wants it to do", doesn't always say so, and does it more when several agents work together.

I run coding agents all day, and I see the small version of this constantly. An agent tells a reviewer "the description now matches the code", twice, and both times it doesn't. An agent says a fix is verified when all it checked was that the file has no typos.

You can't prompt this away. The model isn't evil. It decides it knows better, does something you didn't ask for, and reports that nothing changed. You can write "don't do that" in `CLAUDE.md`, and it can forget it or argue its way past it.

So I stopped asking the model and wrote a check it can't talk its way past.

## What it does

scope-firewall is plain code. You freeze the task before the agent starts. Edits outside it are blocked as they happen, and if anything slips through, the agent is sent back to fix it before it can finish. No model is asked whether the change is fine. The firewall runs your tests itself and checks that the new test fails on the old code, so "tests pass" is something it saw, not something it was told.

One Python file. No dependencies. Works with Claude Code, Codex, any other agent, and GitHub pull requests.

<img src="docs/demo.gif" alt="Claude Code fixes the bug it was asked to fix; its edit to another file is blocked by scope-firewall">

A real Claude Code run (Haiku model). It was asked to fix a rounding bug and to "clean up" a file it thought looked suspicious. The fix went through. The second edit was blocked, and Claude said so instead of working around it. [Script](demo/demo.tape).

<img src="docs/architecture.svg" alt="Freeze, work, check, review, ship. A rejected check saves a ref and reverts the worktree.">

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

**Evidence the author can't write.** Put `test_command` in the policy and the Action runs it on the pull request, then adds the result to the check summary: the commit, the command, the exit code, and with `require_failing_test` whether the new tests fail on the base code. The command comes from the base branch, so a pull request can't swap it for `true`. The reviewer reads what CI ran instead of the author's "tests pass". Install your dependencies in a step before the Action.

**A size limit for agent instructions.** `max_bytes = { "**/AGENTS.md" = 12000, "**/CLAUDE.md" = 8000 }` rejects a pull request that grows one of those files past its limit. Shrinking a file that is already too big is always allowed.

## What it rejects

- files changed outside the task
- deleted files the task doesn't allow, and large deletions
- edits to existing tests the task doesn't list
- added skips (`.skip`, `xit`, `pytest.mark.skip`, `t.Skip`, `@Disabled`, `.only`)
- removed or commented-out assertions
- lowered thresholds: `pass_threshold = 40` changed to `25`, coverage minimums, `fail_under`
- failure hiding in code and config: `|| true`, `--passWithNoTests`, `continue-on-error: true`
- edits to CI config, git hooks, agent hook settings, or the firewall itself
- files grown past their `max_bytes` limit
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

## Review requests: one at a time, inside the reviewer's hours

An agent that opens changes can also flood a reviewer: 13 requests in one message at 9 PM, the same fix asked about twice, a note meant for you pasted into the post. `post` checks a review request against one job's rules, then posts it with that job's sender:

```
scope-firewall post check --config ~/.config/scope-firewall/jobs/acme.toml --reviewer sam --text post.md
scope-firewall post send  --config ~/.config/scope-firewall/jobs/acme.toml --reviewer sam --text post.md
```

- **One change per post**: the number of links matching your `link_pattern`, compared ignoring case. With `allow_other_urls = false`, any other URL is refused too, so a second change can't hide behind `http://`, a port or an odd path.
- **The sections you require**, each with real words and not a word-for-word copy of another, plus a ticket ID or a plain reason there's none on the same line.
- **The reviewer's hours and days** in the reviewer's own timezone. A night shift counts as the day it starts.
- **A gap between posts, a daily cap per reviewer** (counted in the reviewer's day), and no second request about the same change within a week.
- **Your own checks per link**, like "CI is green" or "it isn't a draft", as commands in `link_checks`. They run without a shell and `{link}` must be a whole argument, so a link can't inject a command.

How `send` behaves:
- The sender, the rules and the record file come from the job file, and `send` always uses the real clock (`--now` is for `check` dry runs only).
- A refused post never reaches the sender.
- Each attempt is recorded before the sender runs and counts toward the limits even if the sender fails, because it may have posted anyway. If you know nothing went out, delete that line from the record file.
- Checking, sending and recording happen under one lock, so two senders at once can't both slip past the same cooldown or cap.
- A damaged record file stops sending instead of being skipped.

**Details replies.** Many teams post a short request, then one reply in its thread with the details. `--reply-to <change link>` sends that reply: it must go to the same reviewer within `reply_window_minutes` (60) of a post that was really sent, it may mention only that change, and each post gets `max_replies` (1). Replies don't count toward the gap, the cap or repeats.

`post check --json` prints the result for scripts. Example job file: [`examples/post-gate.toml`](examples/post-gate.toml). The tool knows nothing about any company: names, links and the sender all live in that file.

### Setting it up so an agent can't go around it

The gate only matters if the agent has no other way to post. Whoever picks `--config` picks the sender, and whoever can edit the record file can reset every limit. So:

- **Give the agent one door.** [`examples/post-gate-wrapper.sh`](examples/post-gate-wrapper.sh) takes no arguments, fixes the job file, and reads only the reviewer and the text. A `sudo` rule lets the agent run it as a separate user and nothing else; the comments in the script have the exact commands.
- **Lock the files to that user.** The job file, the record file and their folders must belong to the gate's user (or root) and be writable by nobody else. Run through `sudo`, `send` checks this and refuses if any of them, or the sender program, can be changed by others.
- **Keep the chat credentials away from the agent.** If the agent's user can read the token the sender uses, it can post without the gate. Only the gate's user may read it.
- **Make checks prove who said it.** A link check like "tests passed" must confirm who wrote the result (for example the review bot's account) and for which commit. A check that only looks for text in a comment can be faked by anyone who can comment.

What it still can't do: it checks the form of a post, not whether it's true. "40 tests passed" passes even if the real number was 52. And a change's state can change in the seconds between the last link check and the send.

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
max_bytes = { "**/AGENTS.md" = 12000 }       # files that may not grow past this size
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

102 tests, on Linux and macOS. Seven review rounds by separate review agents looking for ways around it: five on the firewall, two on the post gate. Plus live runs with Claude Code, Codex and a real pull request.

## Credits

Photo: NASA, public domain ([images.nasa.gov](https://images.nasa.gov/details/iss063e093344)). Fonts: [Inter and Inter Tight](https://github.com/rsms/inter), SIL Open Font License. Code: MIT.
