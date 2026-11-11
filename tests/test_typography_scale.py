"""Regression guard: every font size in the UI comes from the shared type scale tokens."""

from __future__ import annotations

from pathlib import Path
import re

UI_DIR = Path(__file__).resolve().parents[1] / "app" / "ui"
FILES = sorted(UI_DIR.glob("templates/**/*.html")) + sorted(UI_DIR.glob("static/*.css"))

SIZE_DECL = re.compile(r"font-size\s*:\s*([^;}\"']+)", re.IGNORECASE)
SHORTHAND_SIZE = re.compile(r"(?<![\w-])font\s*:\s*(?:\d{3}\s+)?(-?[\d.]+(?:px|rem|em|pt|%))", re.IGNORECASE)
ALLOWED_TOKEN = re.compile(r"^var\(--fs-(2xs|xs|sm|base|md|lg|xl)\)(\s*!important)?$")
ROOT_TOKEN = re.compile(r"--fs-(2xs|xs|sm|base|md|lg|xl)\s*:\s*([\d.]+)px\s*;")


def _strip_comments(text: str) -> str:
    return re.sub(r"/\*.*?\*/", "", text, flags=re.S)


def test_scale_tokens_defined_and_not_tiny() -> None:
    css = _strip_comments((UI_DIR / "static" / "cockpit.css").read_text(encoding="utf-8"))
    root = re.search(r":root\s*\{(.*?)\}", css, flags=re.S)
    assert root, "cockpit.css must define :root tokens"
    tokens = {m.group(1): float(m.group(2)) for m in ROOT_TOKEN.finditer(root.group(1))}
    assert set(tokens) == {"2xs", "xs", "sm", "base", "md", "lg", "xl"}
    assert all(v >= 11 for v in tokens.values()), tokens
    assert list(tokens.values()) == sorted(tokens.values())


def test_no_hardcoded_font_sizes_outside_scale() -> None:
    offenders: list[str] = []
    for path in FILES:
        text = path.read_text(encoding="utf-8")
        if path.suffix == ".css":
            text = _strip_comments(text)
        for m in SIZE_DECL.finditer(text):
            value = m.group(1).strip()
            if value.lower() == "inherit" or ALLOWED_TOKEN.match(value):
                continue
            line = text.count("\n", 0, m.start()) + 1
            offenders.append(f"{path.relative_to(UI_DIR)}:{line}: font-size: {value}")
        if path.suffix == ".css":
            for m in SHORTHAND_SIZE.finditer(text):
                line = text.count("\n", 0, m.start()) + 1
                offenders.append(f"{path.relative_to(UI_DIR)}:{line}: font: {m.group(1)}")
    assert not offenders, "Hard-coded font sizes (use var(--fs-*)):\n" + "\n".join(offenders[:40])
