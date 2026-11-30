"""Grok brief prompt fits under daycare_llm's 60,000-char cap; non-Grok prompt is unchanged.

Run: cd "forge rei" && python3 test_brief_grok_size.py   (exit 1 on failure). No network.
"""
import importlib.util
import os
import subprocess
import sys
from pathlib import Path

os.environ["FORGE_UNDER_TEST"] = "1"
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import daycare_director as dd  # noqa: E402
import daycare_llm  # noqa: E402

HUGE_FEED = {"configured": True, "windows": {w: {"rows": [
    {"ad": "Ad name " * 40, "spend": i, "leads": i % 7, "series": list(range(90))}
    for i in range(400)]} for w in ("7d", "30d", "90d", "maximum")},
    "held": ["held ad " * 30] * 200, "learning": [{"n": "x" * 500}] * 200}
SKILLS = "\n\n---\n\n".join(f"# Skill {i}\n" + "rule line. " * 600 for i in range(40))


def run(mod, mode):
    """Build the brief with every gatherer stubbed; return (system, user, result)."""
    os.environ["FORGE_DAYCARE_LLM"] = mode
    cap = {}
    E = mod.SolomonEngine
    eng = E.__new__(E)
    import threading
    eng.lock, eng.learn_state, eng.brief_count, eng._sk_mtime, eng._sk_text = threading.Lock(), {}, 0, None, ""
    stubs = {
        "_gather": lambda s, x: ({"enrolled": 5}, [], None),
        "_gather_roster": lambda s, x: ({"center": "921", "classrooms": [{"n": i} for i in range(80)]}, None),
        "_gather_blasts": lambda s: ([{"msg": "m" * 900}] * 30, []),
        "_gather_campaign": lambda s: ({"connected": True, "via": "pipeboard", "feed": HUGE_FEED}, None),
        "_gather_competitor": lambda s, k: {"status": "ok", "summary": "c" * 3000},
        "_read_bus_inbox": lambda s: [],
        "_gather_leads": lambda s: {"needsHuman": [{"name": "n" * 200}] * 15},
        "_load_skills": lambda s: SKILLS,
        "_playbook_only": lambda s: "playbook rule. " * 600,
        "_recent_brain_context": lambda s: "brain " * 500,
        "_save": lambda s: None, "_log": lambda s, *a: None,
        "_write_brief_note": lambda s, b: False, "_broadcast_brief": lambda s, b: None,
    }
    for k, v in stubs.items():
        setattr(E, k, v)
    mod._solomon_key = lambda: "k"
    mod.connected_systems = lambda: [{"name": "ghl", "connected": True}]
    mod.reply_desk_state = lambda: {}
    mod.starts_desk_state = lambda: {}
    mod.board_state = lambda: {"board": {"items": [{"t": "b" * 400}] * 60}, "mailDesk": {}}
    mod._peer_coaching = lambda: "peer " * 300

    def fake_draft(system, user, **kw):
        cap["system"], cap["user"] = system, user
        return '{"headline": "h"}'
    real = daycare_llm.draft
    daycare_llm.draft = fake_draft
    try:
        res = eng.build_brief()
    finally:
        daycare_llm.draft = real
    return cap["system"], cap["user"], res


# (a) grok: total < 52,000 and system < 32,000; (d) truncation markers present.
gs, gu, gres = run(dd, "grok")
total = len(gs) + len(gu)
print(f"grok system={len(gs)} user={len(gu)} total={total}")
assert gres["ok"], gres
assert len(gs) < 32000, len(gs)
assert total < 52000, total
assert "[trimmed" in gu, "data cut without a marker"
assert gres["brief"]["promptTrim"]["dataChars"] < gres["brief"]["promptTrim"]["dataFullChars"]

# (c) the brief's instructions + JSON schema + triage order survive in the compact system.
for key in ("headline", "priorities", "enrollment", "money", "people", "roster", "followUps",
            "campaignHealth", "competitorRead", "creativeRecommendations", "delegations",
            "families waiting on us", "the leaking stage → sellable seats → reactivate before you buy "
            "→ keep who you have → make demand → the offer clock", "EVIDENCE DISCIPLINE",
            "Output ONLY valid JSON"):
    assert key in gs, f"compact system lost: {key}"
assert "THE OWNER'S AD METHOD" not in gs and "Skill 39" not in gs

# (b) non-grok (claude + shadow) system string is byte-identical to the pre-change build_brief (2bd76a7).
legacy_src = subprocess.run(["git", "show", "2bd76a7:forge rei/daycare_director.py"], cwd=HERE,
                            capture_output=True, text=True)
if legacy_src.returncode == 0:
    legacy_path = Path(os.environ.get("TMPDIR", "/tmp")) / "daycare_director_legacy.py"
    legacy_path.write_text(legacy_src.stdout)
    spec = importlib.util.spec_from_file_location("daycare_director_legacy", legacy_path)
    legacy = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(legacy)
    for mode in ("claude", "shadow"):
        ns, nu, _ = run(dd, mode)
        ls, lu, _ = run(legacy, mode)
        assert ns == ls, f"{mode}: system string changed"
        assert nu == lu, f"{mode}: user string changed"
    legacy_path.unlink()
    print("ok — claude/shadow prompt byte-identical to 2bd76a7")
else:
    print("skip (b): commit 2bd76a7 not in this checkout")
print("ok — grok brief fits the cap")
