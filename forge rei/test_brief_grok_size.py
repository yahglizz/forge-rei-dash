"""Grok brief prompt fits under daycare_llm's 60,000-char cap; non-Grok prompt is unchanged.

Run: cd "forge rei" && python3 test_brief_grok_size.py   (exit 1 on failure). Hermetic: no network, no
writes (outside TMPDIR), no Grok/Claude call. Safe to run on the box against the real vault: any socket
connect, urlopen, or write helper reached by the brief path is recorded in VIOLATIONS and fails the test,
and marcus_state is snapshotted before/after. Reads only local files (vault Skills/, NORTH_STAR, creed, context).
"""
import importlib.util
import os
import subprocess
import sys
from pathlib import Path

os.environ["FORGE_UNDER_TEST"] = "1"
os.environ.setdefault("FORGE_MARCUS", "0")
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

# --- hermetic guard: installed BEFORE any project import so import-time connects trip too ---
import socket  # noqa: E402
import urllib.request  # noqa: E402

VIOLATIONS = []


def _trip(name):
    def f(*a, **k):
        VIOLATIONS.append(name)
        raise AssertionError(f"hermetic test: forbidden live call {name}")
    return f


socket.socket.connect = _trip("socket.connect")
socket.socket.connect_ex = _trip("socket.connect_ex")
urllib.request.urlopen = _trip("urllib.request.urlopen")


def _snap(d):
    return {str(p.relative_to(d)): (p.stat().st_mtime_ns, p.stat().st_size)
            for p in d.rglob("*") if p.is_file()} if d.is_dir() else None


MS_DIR = HERE / "marcus_state"
MS_BEFORE = _snap(MS_DIR)

import daycare_director as dd  # noqa: E402
import daycare_llm  # noqa: E402
import brain_io  # noqa: E402

# Every write/outbound helper the brief path could reach (build_brief -> _save/_broadcast_brief/
# _write_brief_note are also stubbed in run()); here a hit is recorded, not just raised, because the code
# under test swallows exceptions.
import forge_atomic  # noqa: E402
forge_atomic.atomic_write_json = _trip("forge_atomic.atomic_write_json")
brain_io.write_note = _trip("brain_io.write_note")
brain_io.undo_note = _trip("brain_io.undo_note")
for _mod, _fn in (("agent_bus", "send"), ("daycare_supabase", "behavior_week_summary"),
                  ("grok_actions", "run"), ("agent_coach", "broadcast")):
    try:  # live Supabase GET / bus post / owner-card queue / coach post
        setattr(__import__(_mod), _fn, _trip(f"{_mod}.{_fn}"))
    except (ImportError, AttributeError):
        pass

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
_a = gs.find("=== YOUR TOP SKILLS")
_b = gs.find("=== YOUR PLAYBOOK (excerpt)")
print(f"grok skills block in system={0 if _a < 0 else len(gs[_a:_b if _b > _a else len(gs)])} chars")
print(f"vault={brain_io.VAULT} exists={brain_io.VAULT.is_dir()} FORGE_VAULT={'set' if os.environ.get('FORGE_VAULT') else 'unset'}")
for _n in dd.SolomonEngine.GROK_BRIEF_SKILLS:
    for _p in (brain_io.VAULT / "Skills" / _n, dd.SOLOMON_DIR / "skills" / _n):
        if _p.is_file():
            print(f"  skill {_n}: {_p} raw={_p.stat().st_size} used<={dd.SolomonEngine.GROK_SYSTEM_SKILL_CAP}")
            break
    else:
        print(f"  skill {_n}: MISSING in vault and seed")
print("note: playbook/peer/brain-context/live data are synthetic (clipped to their caps); "
      "north-star, creed, context, skills are the real local files")
assert gres["ok"], gres
assert len(gs) < 32000, len(gs)
assert total < 52000, total
assert "[trimmed" in gu, "data cut without a marker"
assert gres["brief"]["promptTrim"]["dataChars"] < gres["brief"]["promptTrim"]["dataFullChars"]

# trim wording: the bot is told to say Unknown and never mention trimming; leaked jargon is scrubbed (grok path only).
assert 'is simply Unknown: write "Unknown"' in gu and "NEVER mention trimming" in gu
assert dd._scrub_trim({"a": ["It was trimmed, so it's Unknown", "[trimmed 3 rows] x", "Cut For Length"], "n": 2}) == \
    {"a": ["It was Unknown, so it's Unknown", "Unknown x", "Unknown"], "n": 2}
assert dd._scrub_trim("Normal text, 3 open seats.") == "Normal text, 3 open seats."
_real_draft = daycare_llm.draft
daycare_llm.draft = lambda *a, **k: '{"headline": "Seats was trimmed", "priorities": ["[trimmed 2 rows]"]}'
try:
    for _m, _want in (("grok", "Seats was Unknown"), ("claude", "Seats was trimmed")):
        os.environ["FORGE_DAYCARE_LLM"] = _m
        _E = dd.SolomonEngine.__new__(dd.SolomonEngine)
        import threading as _t
        _E.lock, _E.learn_state, _E.brief_count, _E._sk_mtime, _E._sk_text = _t.Lock(), {}, 0, None, ""
        assert _E.build_brief()["brief"]["headline"] == _want, _m
finally:
    daycare_llm.draft = _real_draft
print("ok — trim wording + scrub (grok only)")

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

# hermetic proof: nothing live was touched, marcus_state untouched
assert not VIOLATIONS, f"live calls attempted: {VIOLATIONS}"
_after = _snap(MS_DIR)
_changed = sorted(k for k in set(MS_BEFORE or {}) | set(_after or {}) if (MS_BEFORE or {}).get(k) != (_after or {}).get(k))
if os.environ.get("FORGE_TEST_ON_LIVE_BOX") == "1":
    # ponytail: on the live box background loops rewrite state files every minute, so the snapshot can't prove
    # anything there; VIOLATIONS (every write helper trapped above) is the proof. Changed names are printed only.
    print(f"info: marcus_state files changed during run (live loops expected): {_changed}")
else:
    assert not _changed, f"marcus_state changed during the test: {_changed} (on a live box a running loop may be the writer)"
print(f"ok — hermetic: 0 live calls, marcus_state {'absent' if _after is None else f'{len(_after)} files'}")
print("ok — grok brief fits the cap")
