Read docs/codex/grokbot-host/BUILD.md first (Pre-cleared block applies) and follow it. You are lane 6 (mechanical). Ponytail, full.

Goal: four daycare writers still call Claude directly (`review_agent._claude`). Route them through `daycare_llm.draft`, which has the
SAME signature shape and in mode `claude` calls the same function with the same arguments (so default behaviour is identical).
`daycare_llm.draft(system, user, max_tokens=900, effort=None, model=None, bot="parents", key=None)` returns the raw text.

Edit exactly these call sites (read each one first; keep the surrounding try/except and parsing):
- `daycare_revive.py` ~L145: `review_agent._claude(key, daycare_replies._system(), <user>, max_tokens=500, model=daycare_replies.MODEL)`
  -> `daycare_llm.draft(daycare_replies._system(), <user>, max_tokens=500, model=daycare_replies.MODEL, bot="revive", key=key)`.
- `daycare_director.py` ~L892 (growth brief) -> `bot="brief"`; ~L1044 (playbook learning) -> `bot="brief"`. Keep `effort="medium"` and `model=review_agent.SMART_MODEL`.
- `daycare_ads_autopilot.py` ~L844 -> `bot="ads"`; `daycare_ads_studio.py` ~L311 -> `bot="ads"`. Keep max_tokens/model/effort.
Add `import daycare_llm` (top-level, next to the other imports) in each file that lacks it. Check for an import cycle: `daycare_llm` imports
`review_agent` and lazily `daycare_director`; if a top-level import in daycare_director/daycare_replies would cycle, import lazily inside the function.

Also: owner rule (2026-11-29) says NEVER add a "Reply STOP" line to any parent text. `daycare_revive.py` still does: remove
`STOP_LINE` from the prompt (~L57 "End with exactly: ..."), from the fallback draft (~L130), and the append at ~L151-152; delete the
constant. Update `test_daycare_revive.py` (~L59, ~L117) so it asserts the draft does NOT contain "STOP". Revive drafts stay owner-tap.

New `forge rei/test_daycare_grok_routes.py` (standalone, `ok ...` lines): for each of the 5 call sites, with `daycare_llm.draft` mocked,
trigger the function the existing tests already use and assert `draft` was called with the right `bot` and that `review_agent._claude`
was NOT called directly. If a site is too tangled to trigger cheaply, assert by reading the source text (`"review_agent._claude(" not in source`
for that function) and say so in your report.
Done when `test_daycare_revive.py`, `test_daycare_replies.py`, `test_daycare_ads_auto.py`, `test_daycare_ads_build.py`, `test_daycare_ads_honesty.py`,
`test_daycare_grok_routes.py`, `test_model_policy.py` pass from `forge rei/`. Run each before your edit too; report any that already failed.
