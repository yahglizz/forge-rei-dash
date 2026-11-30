"""Check daycare writer routing to daycare_llm by bot. Standalone, no network."""
import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def calls(path, fn_name):
    tree = ast.parse((ROOT / path).read_text())
    fn = next(n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
              and n.name == fn_name)
    return [n for n in ast.walk(fn) if isinstance(n, ast.Call)]


def check(path, fn_name, bot):
    cs = calls(path, fn_name)
    routed = [c for c in cs if isinstance(c.func, ast.Attribute) and c.func.attr == "draft"
              and isinstance(c.func.value, ast.Name) and c.func.value.id == "daycare_llm"]
    assert routed, f"{path}:{fn_name} missing daycare_llm.draft"
    assert any(k.arg == "bot" and isinstance(k.value, ast.Constant) and k.value.value == bot
               for c in routed for k in c.keywords), f"{path}:{fn_name} wrong bot"
    assert not any(isinstance(c.func, ast.Attribute) and c.func.attr == "_claude"
                   for c in cs), f"{path}:{fn_name} calls _claude directly"


def main():
    # Growth brief and learning are separate call sites in same module.
    for fn in ("build_brief", "learn"):
        check("daycare_director.py", fn, "brief")
    check("daycare_revive.py", "draft_revive", "revive")
    check("daycare_ads_autopilot.py", "judge", "ads")
    check("daycare_ads_studio.py", "ideas", "ads")
    print("test_daycare_grok_routes: all passed")


if __name__ == "__main__":
    main()
