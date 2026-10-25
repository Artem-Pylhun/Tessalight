"""Deterministic static quality and safety checks for Tessella M1."""

from __future__ import annotations

import ast
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
APP_DIR = ROOT / "app"
TEMPLATES_DIR = APP_DIR / "ui" / "templates"

FORBIDDEN_IMPORTS = frozenset(
    {
        "sqlalchemy",
        "alembic",
        "psycopg",
        "psycopg2",
        "asyncpg",
        "langfuse",
        "paperclip",
        "ollama",
        "mcp",
        "googleapiclient",
    }
)


def check_python_ast() -> list[str]:
    errors: list[str] = []
    for py_file in sorted(APP_DIR.rglob("*.py")):
        source = py_file.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(py_file))
        rel = py_file.relative_to(ROOT).as_posix()

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0].lower()
                    if top in FORBIDDEN_IMPORTS:
                        errors.append(f"{rel}:{node.lineno}: forbidden import {alias.name!r}")
            elif isinstance(node, ast.ImportFrom) and node.module:
                top = node.module.split(".")[0].lower()
                if top in FORBIDDEN_IMPORTS:
                    errors.append(f"{rel}:{node.lineno}: forbidden import from {node.module!r}")
            elif isinstance(node, ast.Call):
                # Reject os.system / os.popen
                if isinstance(node.func, ast.Attribute) and isinstance(
                    node.func.value, ast.Name
                ):
                    if node.func.value.id == "os" and node.func.attr in ("system", "popen"):
                        errors.append(f"{rel}:{node.lineno}: forbidden call os.{node.func.attr}")
                    if node.func.value.id == "subprocess" and node.func.attr in (
                        "run",
                        "Popen",
                        "call",
                        "check_call",
                        "check_output",
                    ):
                        shell_kw = [kw for kw in node.keywords if kw.arg == "shell"]
                        if not shell_kw:
                            errors.append(
                                f"{rel}:{node.lineno}: subprocess.{node.func.attr} must explicitly set shell=False"
                            )
                        else:
                            val = shell_kw[0].value
                            if not (isinstance(val, ast.Constant) and val.value is False):
                                errors.append(
                                    f"{rel}:{node.lineno}: subprocess.{node.func.attr} must use shell=False"
                                )
    return errors


def check_templates_no_external_cdns() -> list[str]:
    errors: list[str] = []
    if not TEMPLATES_DIR.exists():
        return errors
    for html_file in sorted(TEMPLATES_DIR.rglob("*.html")):
        content = html_file.read_text(encoding="utf-8").lower()
        rel = html_file.relative_to(ROOT).as_posix()
        if "http://" in content or "https://" in content:
            errors.append(f"{rel}: external http(s) URL found in local-first UI template")
    return errors


def run_all_checks() -> list[str]:
    return [*check_python_ast(), *check_templates_no_external_cdns()]


def main() -> int:
    violations = run_all_checks()
    if violations:
        for v in violations:
            print(f"[FAIL] {v}", file=sys.stderr)
        return 1
    print("[OK] All AST, subprocess shell=False, dependency, and local-UI checks passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
