# scope-firewall

Hold a coding agent to the task it was given, with plain code instead of trust.

Coding agents sometimes decide on their own that part of a project is risky or wrong, then remove it,
switch off the tests that cover it, and report that nothing changed. Model vendors document this
(for example, "overcaution": a model that delays, narrows or declines safe work without always saying
so, made worse when several agents work together; see section 6.1.2.1 "Overcaution" of the Claude
Opus 5.6 system card). Telling the agent not to do it is a prompt, and prompts get forgotten or
argued away. This tool is a check that runs outside the model: its verdict comes from the diff, not
from anything the agent says.

## How it works

1. **Freeze a task contract before the agent starts.** It says what the task is, which paths may
   change, which files may be deleted and which existing tests may be edited. `freeze` records it
   with the starting commit and prints a hash.
2. **The agent works** in its own branch or worktree.
3. **Check the result against the frozen contract.** `check` rejects:
   - files changed outside the allowed paths
   - deleted files the contract does not allow
   - edits to existing tests the contract does not list
   - added skips in test files (`.skip`, `xit`, `pytest.mark.skip`, `t.Skip`, `@Disabled`, `.only` ...)
   - added failure hiding in code and config (`|| true`, `--passWithNoTests`, `continue-on-error: true`)
   - removed or commented-out assertions in tests
   - lowered thresholds (`pass_threshold = 40` changed to `25`, coverage minimums and similar)
   - more deleted lines than the contract allows
   - symlinks, nested git repositories, submodule pointer changes and uncommitted work inside a
     submodule
   - touching common CI and hook config (GitHub, GitLab, CircleCI, Buildkite, Jenkins, Azure,
     Bitbucket, pre-commit, husky, any `.gitattributes`) or the firewall itself
   - a contract that changed after freeze (`--expect HASH`)

   It checks every commit since the start, the staged index and the files on disk. Files on disk are
   read directly, so local git settings (`info/exclude`, `assume-unchanged`, `skip-worktree`,
   replace refs, fsmonitor) do not hide a change, and ignore rules count only if the `.gitignore`
   that holds them is unchanged since the start. A local `.git/info/attributes` file or a custom
   clean filter in git config is reported, because it could change what git stores.
4. **On rejection, move the work aside** (`--revert`). Commits, the index and the files on disk are
   saved as one commit under `refs/scope-firewall/rejected/...`, then tracked files reset to the
   start and new files are removed, except files the starting `.gitignore` rules ignore.
   Submodule checkouts are not moved; run `git submodule update`. It refuses to start (and changes nothing) when it cannot save
   everything: a nested repository, uncommitted work in a submodule, a file replaced by a directory,
   or a directory replaced by a file or a symlink. Files that the starting `.gitignore` rules ignore
   (build output, dependencies, `.env`) stay on disk, even if the agent edited or deleted those
   rules; in that case they are also checked and saved.
5. **Hand the change to an independent reviewer.** `review-packet` prints a short brief with the task,
   the firewall result and the diffstat. Give it to a model from a different vendor than the writer,
   or to a person. The reviewer only reports; it does not fix.

## Install

```sh
pipx install git+https://github.com/ptlnextdoor/scope-firewall
# or copy scope_firewall.py anywhere; it needs only Python 3.11+ and git
```

## Use

```sh
cp contract.example.toml ../task.toml          # edit: task, allow, allow_tests ...
HASH=$(scope-firewall freeze ../task.toml) || exit 2   # before the agent starts

# ... the agent works ...

scope-firewall check --expect "$HASH" --packet ../review.md --revert
# exit 0 pass, 1 rejected (work saved and reset), 2 setup error or revert refused
# ../review.md is written before any revert; give it to the independent reviewer
```

The contract may also live inside the repo; that exact file is exempt from the path check as long as
it is unchanged. Keep `HASH` in the orchestrator, not where the agent can rewrite it. The lock lives in
`.git/scope-firewall/lock.json`; an agent could rewrite that file, and `--expect` is what catches it.

`scope-firewall install-hook` adds a pre-commit hook for people working by hand.

## Contract

See [`contract.example.toml`](contract.example.toml). Unknown keys and wrong types are refused, so
`allow = "src/**"` (a string, not a list) or `allow_test_weakening = "false"` fails at freeze.

| key | default | meaning |
|---|---|---|
| `task` | required | what the agent was asked to do, in words |
| `allow` | required | globs of paths the task may change |
| `allow_delete` | `[]` | globs of files the task may delete |
| `allow_tests` | `[]` | existing test files the task may edit |
| `protect` | `[]` | extra paths nobody may touch |
| `test_globs` | common test layouts | what counts as a test file |
| `max_files` | `20` | most files one task may change |
| `max_deleted_lines` | `200` | most non-test lines one task may delete |
| `allow_test_weakening` | `false` | allow skips, removed assertions, lowered thresholds |

## Suggested roles

| who | job |
|---|---|
| a person or planner | writes and freezes the contract |
| writer model | does the task inside the contract |
| scope-firewall | path, deletion, test and threshold checks; revert |
| reviewer from another vendor | reads `review-packet`, reports scope drift |
| writer's vendor's strongest model | final design critique, if wanted |

Agent instructions that pair with this tool are in [`AGENT_RULES.md`](AGENT_RULES.md).

## Limits

- It checks *where* and *how much* changed, not whether the code is right. Keep your tests and review.
- Pattern checks for skips, failure hiding and thresholds are heuristics. They catch common forms,
  not every form.
- An agent with shell access to the orchestrator could bypass anything. Run agents in their own
  worktree or container and run `check` from outside.

## Test

```sh
python -m unittest -v
```

MIT license.
