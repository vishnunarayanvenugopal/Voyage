"""Guard: the harness code & UI must carry ZERO program/product hardcoding.

All program-specific strings must live in config/program.yaml (the seed/data),
never in Python or HTML. This test fails if a product token leaks into code.
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Program/product-specific tokens that must NEVER appear in code or UI.
FORBIDDEN = [
    r"\bA" r"TOM\b", r"\bSIT\b", r"\bQWM\b", r"\bHelix\b", r"\bAIHub\b",
    r"\bOpenCode\b", r"\bWARP\b", r"\bam" r"agi\b", r"\bblip[_-]?media\b",
    r"service-" r"isolation",
]

CODE_GLOBS = ["director/**/*.py", "director/**/*.html"]

# User-facing UI must never expose internal role words or legacy labels.
FORBIDDEN_UI = [r"\bdirector\b", r"\bcaptain\b", r"\bnavigator\b"]
UI_GLOBS = ["director/static/**/*.html", "director/static/**/*.js",
            "director/static/**/*.css"]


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


def test_no_legacy_role_words_in_ui():
    patterns = [re.compile(p, re.IGNORECASE) for p in FORBIDDEN_UI]
    hits = []
    for g in UI_GLOBS:
        for f in ROOT.glob(g):
            if "__pycache__" in str(f):
                continue
            text = f.read_text(encoding="utf-8")
            for rx in patterns:
                for m in rx.finditer(text):
                    line = text[:m.start()].count("\n") + 1
                    hits.append(f"{f.relative_to(ROOT)}:{line}: '{m.group()}'")
    assert not hits, "legacy role words leaked into UI:\n" + "\n".join(hits)


def test_default_configs_are_portable():
    defaults = ROOT / "config" / "defaults"
    assert (defaults / "governance.yaml").exists()
    assert (defaults / "org.yaml").exists()
    for p in defaults.glob("*.yaml"):
        txt = p.read_text(encoding="utf-8")
        assert "/Users/" not in txt and "/home/" not in txt, p.name


def test_workspace_templates_have_required_keys():
    import yaml
    tpl_dir = ROOT / "config" / "workspaces"
    files = list(tpl_dir.glob("*.yaml"))
    assert len(files) >= 4
    for p in files:
        t = yaml.safe_load(p.read_text())["template"]
        for key in ("id", "name", "terminology", "stages", "resources", "artifacts"):
            assert key in t, f"{p.name} missing {key}"


def test_tracks_are_loaded_from_config_not_code():
    # Track names must come from the yaml; code should not literally contain them.
    import yaml
    cfg = yaml.safe_load((ROOT / "config" / "program.yaml").read_text())
    names = [t["name"] for t in cfg["tracks"]]
    assert len(names) >= 1, "expected seeded tracks"
    code_blob = "\n".join(f.read_text() for f in _code_files())
    for n in names:
        assert n not in code_blob, f"track name '{n}' is hardcoded in code"
