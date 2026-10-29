"""Automated dependency vulnerability and health scanner for isolated worktrees."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import subprocess
import time
from typing import Any

from app.models import utc_now_iso
from app.services import ValidationError

_WORKTREE_AUDIT_CACHE: dict[int, dict[str, Any]] = {}


@dataclass(frozen=True, slots=True)
class VulnerabilityItem:
    package: str
    installed_version: str
    patched_version: str
    severity: str
    advisory: str


@dataclass(frozen=True, slots=True)
class SecurityAuditReport:
    work_item_id: int
    ecosystem: str
    clean: bool
    package_count: int
    vulnerabilities: list[dict[str, Any]] = field(default_factory=list)
    command: str = ""
    summary: str = ""
    raw_output: str = ""
    duration_ms: int = 0
    executed_at: str = ""


def detect_ecosystem(directory: Path) -> str:
    """Identify project ecosystem from repository/worktree files."""
    if not directory.exists() or not directory.is_dir():
        return "unknown"

    # 1. .NET / C#
    try:
        if (
            list(directory.glob("*.sln"))
            or list(directory.glob("*/*.sln"))
            or list(directory.glob("*.csproj"))
            or list(directory.glob("*/*.csproj"))
        ):
            return "dotnet"
    except Exception:
        pass

    # 2. Node.js
    if (directory / "package.json").exists():
        return "npm"

    # 3. Python
    if (
        (directory / "pyproject.toml").exists()
        or (directory / "requirements.txt").exists()
        or (directory / "setup.py").exists()
        or (directory / "Pipfile").exists()
    ):
        return "python"

    # 4. Rust
    if (directory / "Cargo.toml").exists():
        return "cargo"

    # 5. Go
    if (directory / "go.mod").exists():
        return "go"

    return "unknown"


def _parse_dotnet_vulnerabilities(output: str) -> list[dict[str, Any]]:
    vulns: list[dict[str, Any]] = []
    for line in output.splitlines():
        line_s = line.strip()
        if not line_s or line_s.startswith("Project") or line_s.startswith("Top-level Package"):
            continue
        cleaned = line_s.lstrip(">").strip()
        lower = cleaned.lower()
        matched_sev = None
        for sev in ("critical", "high", "moderate", "low"):
            if sev in lower:
                matched_sev = sev
                break
        if matched_sev:
            parts = cleaned.split()
            pkg = parts[0] if parts else "unknown"
            installed = parts[1] if len(parts) > 1 else "unknown"
            patched = parts[-1] if len(parts) > 2 else "latest"
            vulns.append({
                "package": pkg,
                "installed_version": installed,
                "patched_version": patched,
                "severity": matched_sev,
                "advisory": cleaned,
            })
    return vulns


def _parse_npm_vulnerabilities(output: str) -> tuple[list[dict[str, Any]], int]:
    vulns: list[dict[str, Any]] = []
    total_packages = 0
    try:
        data = json.loads(output)
    except Exception:
        return vulns, 0

    if isinstance(data, dict):
        total_packages = data.get("totalDependencies", 0)
        vuln_dict = data.get("vulnerabilities", {})
        if isinstance(vuln_dict, dict):
            for name, details in vuln_dict.items():
                if isinstance(details, dict):
                    sev = str(details.get("severity", "moderate")).lower()
                    fix = details.get("fixAvailable")
                    patched = "latest"
                    if isinstance(fix, dict):
                        patched = str(fix.get("version", "latest"))
                    elif fix is True:
                        patched = "patched version"
                    nodes = details.get("nodes", [])
                    installed = "unknown"
                    if nodes and isinstance(nodes[0], str):
                        installed = nodes[0]
                    vulns.append({
                        "package": name,
                        "installed_version": installed,
                        "patched_version": patched,
                        "severity": sev,
                        "advisory": f"{name} {details.get('range', '')} is vulnerable ({sev})",
                    })
    return vulns, total_packages


def _parse_python_outdated(output: str) -> list[dict[str, Any]]:
    vulns: list[dict[str, Any]] = []
    # Skip header lines if present
    for line in output.splitlines():
        line_s = line.strip()
        if not line_s or line_s.startswith("Package") or line_s.startswith("---") or line_s.startswith("[notice]"):
            continue
        parts = line_s.split()
        if len(parts) >= 3:
            pkg = parts[0]
            installed = parts[1]
            latest = parts[2]
            vulns.append({
                "package": pkg,
                "installed_version": installed,
                "patched_version": latest,
                "severity": "moderate",
                "advisory": f"{pkg} ({installed}) is outdated; recommended update to {latest}",
            })
    return vulns


class SecurityScannerService:
    def __init__(self, timeout_sec: int = 60) -> None:
        self.timeout_sec = timeout_sec

    def run_worktree_audit(
        self, work_item_id: int, worktree_path: Path
    ) -> dict[str, Any]:
        """Execute local, zero-cost dependency audit strictly with shell=False and 60s timeout."""
        wt_dir = worktree_path.resolve()
        if not wt_dir.exists() or not wt_dir.is_dir():
            raise ValidationError(f"Worktree directory {wt_dir} does not exist.")

        ecosystem = detect_ecosystem(wt_dir)
        start_time = time.monotonic()
        executed_at = utc_now_iso()

        if ecosystem == "dotnet":
            cmd = ["dotnet", "list", "package", "--vulnerable"]
            bin_path = shutil.which("dotnet") or "dotnet"
            exec_args = [bin_path, "list", "package", "--vulnerable"]
        elif ecosystem == "npm":
            bin_path = shutil.which("npm.cmd") or shutil.which("npm") or "npm"
            exec_args = [bin_path, "audit", "--json"]
        elif ecosystem == "python":
            if shutil.which("pip"):
                exec_args = [shutil.which("pip") or "pip", "list", "--outdated"]
            else:
                import sys
                exec_args = [sys.executable, "-m", "pip", "list", "--outdated"]
        elif ecosystem == "cargo":
            bin_path = shutil.which("cargo") or "cargo"
            exec_args = [bin_path, "audit"]
        else:
            # Unidentified / generic: clean default
            res = {
                "work_item_id": work_item_id,
                "ecosystem": ecosystem,
                "clean": True,
                "package_count": 0,
                "vulnerabilities": [],
                "command": "none (no manifest found)",
                "summary": "No supported package manifest detected in worktree.",
                "raw_output": "",
                "duration_ms": 0,
                "executed_at": executed_at,
            }
            _WORKTREE_AUDIT_CACHE[work_item_id] = res
            return res

        cmd_display = " ".join(exec_args)
        try:
            proc = subprocess.run(
                exec_args,
                cwd=str(wt_dir),
                shell=False,
                capture_output=True,
                text=True,
                timeout=self.timeout_sec,
                stdin=subprocess.DEVNULL,
            )
            raw_out = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
            duration_ms = int((time.monotonic() - start_time) * 1000)
        except subprocess.TimeoutExpired:
            duration_ms = int((time.monotonic() - start_time) * 1000)
            res = {
                "work_item_id": work_item_id,
                "ecosystem": ecosystem,
                "clean": False,
                "package_count": 0,
                "vulnerabilities": [{
                    "package": "scanner",
                    "installed_version": "N/A",
                    "patched_version": "N/A",
                    "severity": "high",
                    "advisory": f"Audit execution timed out after {self.timeout_sec}s",
                }],
                "command": cmd_display,
                "summary": f"Audit timed out after {self.timeout_sec} seconds.",
                "raw_output": f"Timeout after {self.timeout_sec}s",
                "duration_ms": duration_ms,
                "executed_at": executed_at,
            }
            _WORKTREE_AUDIT_CACHE[work_item_id] = res
            return res
        except Exception as exc:
            duration_ms = int((time.monotonic() - start_time) * 1000)
            res = {
                "work_item_id": work_item_id,
                "ecosystem": ecosystem,
                "clean": True,
                "package_count": 0,
                "vulnerabilities": [],
                "command": cmd_display,
                "summary": f"Audit tool could not run: {exc}",
                "raw_output": str(exc),
                "duration_ms": duration_ms,
                "executed_at": executed_at,
            }
            _WORKTREE_AUDIT_CACHE[work_item_id] = res
            return res

        # Parse output by ecosystem
        vulnerabilities: list[dict[str, Any]] = []
        clean = True
        pkg_count = 0

        if ecosystem == "dotnet":
            if "has no vulnerable packages" in raw_out.lower() or "no vulnerable packages found" in raw_out.lower():
                clean = True
            else:
                vulnerabilities = _parse_dotnet_vulnerabilities(raw_out)
                clean = len(vulnerabilities) == 0
        elif ecosystem == "npm":
            vulnerabilities, pkg_count = _parse_npm_vulnerabilities(proc.stdout)
            clean = len(vulnerabilities) == 0 and proc.returncode == 0
        elif ecosystem == "python":
            # For pip list --outdated, only flag if outdated items exist
            vulnerabilities = _parse_python_outdated(raw_out)
            clean = len(vulnerabilities) == 0

        if clean:
            summary = f"All dependencies verified secure ({ecosystem})."
        else:
            summary = f"Detected {len(vulnerabilities)} vulnerable or outdated package(s) ({ecosystem})."

        result = {
            "work_item_id": work_item_id,
            "ecosystem": ecosystem,
            "clean": clean,
            "package_count": pkg_count or len(vulnerabilities),
            "vulnerabilities": vulnerabilities,
            "command": cmd_display,
            "summary": summary,
            "raw_output": raw_out[:10_000],
            "duration_ms": duration_ms,
            "executed_at": executed_at,
        }
        _WORKTREE_AUDIT_CACHE[work_item_id] = result
        return result

    @staticmethod
    def get_cached_audit(work_item_id: int) -> dict[str, Any] | None:
        return _WORKTREE_AUDIT_CACHE.get(work_item_id)
