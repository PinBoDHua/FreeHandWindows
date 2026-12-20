"""Keep product code within the repository line limit and skip generated data and packaged dependencies."""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_product_source_lines_fit_120_characters():
    source = ROOT / "src" / "freehand"
    desktop = ROOT / "desktop"
    # Bundled skills are vendored upstream files kept as shipped, not product source.
    files = [p for p in source.rglob("*.py") if "builtin_skills" not in p.relative_to(source).parts]
    files += [*desktop.glob("*.py"), *desktop.glob("*.js"), *desktop.glob("scripts/*.js")]
    files += [p for p in (source / "web").rglob("*") if p.suffix in {".js", ".css", ".html"}]
    violations = [f"{p.relative_to(ROOT)}:{n} ({len(line)})" for p in sorted(files)
                  for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1) if len(line) > 120]
    assert not violations, "\n".join(violations)
