# Checkpoints — how Claude and Codex hand work to each other

When Claude runs out of limit, Codex (or a fresh Claude) must be able to pick up cold, from files alone.
One living file per workstream lives in this folder. **Read it first, before touching code.**

| Workstream | File |
|---|---|
| Daycare agents on Grokbots | [grokbot.md](grokbot.md) |

## Rules (Claude and Codex both)

1. **Read the checkpoint before anything else.** Then `git log --oneline -5` and compare with "Last commit" in the file.
   If they differ, the file is stale: trust git, then fix the file.
2. **Update the checkpoint** (a) after every pushed commit, (b) after every live test, pass or fail,
   (c) before starting anything long, (d) the moment you learn a gotcha. Two minutes, not a novel.
3. **Overwrite, don't append.** The file shows the current state. History is git. Keep it under ~150 lines.
4. **Say verified vs not verified.** "Ran it, saw X" is verified. "Should work" goes under Unknown.
5. **The one next step goes first.** Whoever opens the file must know what to do in 10 seconds.
6. **No secrets.** No keys, tokens, passwords, parent names, phone numbers. Names of env vars are fine, values never.
7. Standing rules still apply (see "Rules that never change" in each file). A checkpoint never grants permission
   for an outward action: no texts, spend, deletes or deploys without the owner's yes.

## Shape of a checkpoint (copy this)

```
# <workstream> checkpoint
Updated: <date time> by <Claude|Codex> | Last commit: <sha> | Branch: <branch>
## NEXT STEP (do this first)
## State: done and verified / done not verified / broken / not started
## Open question for the owner
## How to verify (exact commands)
## Gotchas
## Rules that never change
```
