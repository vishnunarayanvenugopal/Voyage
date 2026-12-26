"""Guard: the harness code & UI must carry ZERO program/product hardcoding.

All program-specific strings must live in config/program.yaml (the seed/data),
never in Python or HTML. This test fails if a product token leaks into code.
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Program/product-specific tokens that must NEVER appear in code or UI.
FORBIDDEN = [
    r"\bATOM\b", r"\bSIT\b", r"\bQWM\b", r"\bHelix\b", r"\bAIHub\b",
    r"\bOpenCode\b", r"\bWARP\b", r"\bamagi\b", r"\bblip[_-]?media\b",
    r"service-isolation",
]

CODE_GLOBS = ["director/**/*.py", "director/**/*.html"]


def _code_files():
    files = []
    for g in CODE_GLOBS:
        files.extend(ROOT.glob(g))
    return [f for f in files if "__pycache__" not in str(f)]


def test_code_files_exist():
    assert _code_files(), "no code files found to scan"


def test_no_product_hardcoding_in_code():
    patterns = [re.compile(p, re.IGNORECASE) for p in FORBIDDEN]
    hits = []
    for f in _code_files():
        text = f.read_text(encoding="utf-8")
        for rx in patterns:
            for m in rx.finditer(text):
                line = text[:m.start()].count("\n") + 1
                hits.append(f"{f.relative_to(ROOT)}:{line}: '{m.group()}'")
    assert not hits, "product hardcoding leaked into code:\n" + "\n".join(hits)


def test_tracks_are_loaded_from_config_not_code():
    # Track names must come from the yaml; code should not literally contain them.
    import yaml
    cfg = yaml.safe_load((ROOT / "config" / "program.yaml").read_text())
    names = [t["name"] for t in cfg["tracks"]]
    assert len(names) == 8, "expected 8 seeded tracks"
    code_blob = "\n".join(f.read_text() for f in _code_files())
    for n in names:
        assert n not in code_blob, f"track name '{n}' is hardcoded in code"
