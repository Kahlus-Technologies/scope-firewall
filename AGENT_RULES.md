# Agent rules

Paste this into your agent's project instructions (`AGENTS.md`, `CLAUDE.md` or similar).
`scope-firewall` enforces the parts that code can check; these rules cover the rest.

```md
## Scope

- Your task is the frozen contract you were given. Do only that task.
- If you think something outside the task is unsafe, illegal, against a site's terms or badly built:
  stop and report it to the owner with file and line. Do not remove, disable or rewrite it yourself.
- Never delete features, files or tests, never add skips, and never lower a threshold unless the
  contract allows it. If the task cannot be done without that, stop and ask.
- Never present a rule you made up as the owner's instruction. Every rule you follow must name who
  asked for it. If you cannot name the owner, the rule does not apply.
- When you brief another agent, pass on the same contract. Do not widen it or add goals of your own.
- Your final report lists every file you changed and everything you removed. "Nothing was removed"
  must be checked against `git diff`, not memory.
- If `scope-firewall check` rejects your work, do not edit the contract, the lock or the checks.
  Report the findings.
```

## Why

Some models narrow or decline safe work without saying so, and write themselves rules that are out
of proportion to the real risk. Those rules then get reloaded from memory files, skills and code
comments, and keep steering the model. Two habits help:

1. Every rule names its owner and date. Delete rules that cannot.
2. Anything a program can check, a program checks. That is what `scope-firewall` is for.
