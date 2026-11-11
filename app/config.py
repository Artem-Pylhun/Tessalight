"""Configuration, environment loading, and portable path expansion for Tessella."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath
import re


class ConfigError(ValueError):
    """Raised when configuration or path expansion is invalid."""


ALLOWED_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost"})
_ROOT_VAR_PATTERN = re.compile(r"\$\{?(CODE_ROOT|VAULT_ROOT)\}?")


def validate_loopback_host(host: str) -> str:
    """Ensure the server host is strictly loopback-bound."""
    normalized = host.strip().lower()
    if normalized not in ALLOWED_LOOPBACK_HOSTS:
        raise ConfigError(
            f"Refusing to bind UI to non-loopback host {host!r}; "
            "allowed hosts are '127.0.0.1' and 'localhost'."
        )
    return normalized


def normalize_working_directory(raw_dir: str) -> str:
    """Canonicalize a working directory path to prevent path-aliasing lock bypasses."""
    cleaned = raw_dir.strip()
    if not cleaned:
        return ""
    resolved = Path(cleaned).expanduser().resolve()
    canonical = os.path.normcase(str(resolved)).replace("\\", "/")
    if len(canonical) > 3 and canonical.endswith("/"):
        canonical = canonical.rstrip("/")
    return canonical


def is_machine_specific_path(raw_path: str) -> bool:
    """Return True if path is an absolute path that does not use $CODE_ROOT or $VAULT_ROOT."""
    cleaned = raw_path.strip()
    if not cleaned:
        return False
    if (
        "$CODE_ROOT" in cleaned
        or "${CODE_ROOT}" in cleaned
        or "$VAULT_ROOT" in cleaned
        or "${VAULT_ROOT}" in cleaned
    ):
        return False
    if (
        cleaned.startswith(("/", "\\"))
        or ":" in cleaned
        or PureWindowsPath(cleaned).is_absolute()
        or PurePosixPath(cleaned).is_absolute()
    ):
        return True
    return False



def expand_configured_path(
    raw_path: str,
    *,
    code_root: Path | None = None,
    vault_root: Path | None = None,
) -> Path:
    """Deterministically expand $CODE_ROOT / $VAULT_ROOT and ~ without shell evaluation."""
    if not raw_path or not raw_path.strip():
        raise ConfigError("Path cannot be empty.")

    def _replace_var(match: re.Match[str]) -> str:
        var_name = match.group(1)
        if var_name == "CODE_ROOT":
            if code_root is None:
                raise ConfigError(
                    f"Path {raw_path!r} references $CODE_ROOT, but CODE_ROOT is not configured."
                )
            return str(code_root)
        if var_name == "VAULT_ROOT":
            if vault_root is None:
                raise ConfigError(
                    f"Path {raw_path!r} references $VAULT_ROOT, but VAULT_ROOT is not configured."
                )
            return str(vault_root)
        raise ConfigError(f"Unsupported path variable: {var_name}")

    expanded = _ROOT_VAR_PATTERN.sub(_replace_var, raw_path.strip())
    return Path(expanded).expanduser().resolve()


def load_dotenv(path: Path | None = None) -> None:
    """Lightweight .env loader (standard library only) that does not overwrite existing os.environ."""
    candidates = (
        [path]
        if path is not None
        else [
            Path.cwd() / ".env",
            Path(__file__).resolve().parent.parent / ".env",
            Path.home() / ".tessella" / ".env",
        ]
    )
    for candidate in candidates:
        if candidate and candidate.exists() and candidate.is_file():
            try:
                for line in candidate.read_text(encoding="utf-8").splitlines():
                    trimmed = line.strip()
                    if not trimmed or trimmed.startswith("#") or "=" not in trimmed:
                        continue
                    key, val = trimmed.split("=", 1)
                    key = key.strip()
                    val = val.strip().strip("'\"")
                    if key and key not in os.environ:
                        os.environ[key] = val
            except Exception:
                pass


def update_env_file(updates: dict[str, str], path: Path | None = None) -> Path:
    """Deterministically update or append environment variables to .env and os.environ."""
    target_path = path or (Path.cwd() / ".env")
    lines: list[str] = []
    existing_keys: set[str] = set()

    if target_path.exists() and target_path.is_file():
        for line in target_path.read_text(encoding="utf-8").splitlines():
            trimmed = line.strip()
            if trimmed and not trimmed.startswith("#") and "=" in trimmed:
                k, _ = trimmed.split("=", 1)
                k = k.strip()
                if k in updates:
                    lines.append(f"{k}={updates[k]}")
                    existing_keys.add(k)
                    continue
            lines.append(line)

    for k, v in updates.items():
        if k not in existing_keys:
            lines.append(f"{k}={v}")
        os.environ[k] = v

    content = "\n".join(lines).strip() + "\n"
    target_path.write_text(content, encoding="utf-8")
    return target_path



# Antigravity has its own model catalogue; never reuse the Hermes/local LLM model name for it.
DEFAULT_AGY_MODEL = "Gemini 3.8 Flash (Medium)"

@dataclass(frozen=True, slots=True)
class Settings:
    """Application settings resolved from environment or explicit overrides."""

    data_dir: Path
    db_path: Path
    worktrees_dir: Path
    code_root: Path | None = None
    vault_root: Path | None = None
    host: str = "127.0.0.1"
    port: int = 8780
    trace_payload_max_bytes: int = 16_384
    llm_base_url: str | None = None
    llm_model: str = "default"
    llm_api_key: str | None = None
    hermes_bin: str = "hermes"
    agy_bin: str = "agy"
    agy_effort: str = ""
    agy_model: str = DEFAULT_AGY_MODEL
    claude_bin: str = "claude"
    claude_model: str = "haiku"
    claude_max_budget_usd: float | None = None
    max_concurrent_runs: int = 2
    run_timeout_seconds: int = 600
    apply_text_tool_calls: bool = True

    def __post_init__(self) -> None:
        validate_loopback_host(self.host)
        if not (1 <= self.port <= 65535):
            raise ConfigError(f"Invalid port: {self.port}")
        if self.trace_payload_max_bytes < 256:
            raise ConfigError("trace_payload_max_bytes must be at least 256 bytes.")
        if self.max_concurrent_runs < 1:
            raise ConfigError("max_concurrent_runs must be at least 1.")
        if self.agy_effort and self.agy_effort not in ("low", "medium", "high", "xhigh", "max"):
            raise ConfigError(
                f"Invalid agy_effort {self.agy_effort!r}; expected low, medium, high, xhigh, or max."
            )

    @classmethod
    def from_env(
        cls,
        *,
        data_dir: Path | None = None,
        db_path: Path | None = None,
        worktrees_dir: Path | None = None,
        code_root: Path | None = None,
        vault_root: Path | None = None,
        host: str | None = None,
        port: int | None = None,
        llm_base_url: str | None = None,
        llm_model: str | None = None,
        llm_api_key: str | None = None,
        hermes_bin: str | None = None,
        agy_bin: str | None = None,
        claude_bin: str | None = None,
        claude_model: str | None = None,
        agy_effort: str | None = None,
        agy_model: str | None = None,
        max_concurrent_runs: int | None = None,
        run_timeout_seconds: int | None = None,
        apply_text_tool_calls: bool | None = None,
    ) -> Settings:
        load_dotenv()

        env_data = os.environ.get("TESSELLA_DATA_DIR")
        resolved_data_dir = (
            data_dir
            if data_dir is not None
            else (Path(env_data).expanduser().resolve() if env_data else (Path.home() / ".tessella").resolve())
        )

        env_db = os.environ.get("TESSELLA_DB_PATH")
        resolved_db_path = (
            db_path
            if db_path is not None
            else (Path(env_db).expanduser().resolve() if env_db else (resolved_data_dir / "tessella.db"))
        )

        env_wt = os.environ.get("TESSELLA_WORKTREES_DIR")
        resolved_worktrees = (
            worktrees_dir
            if worktrees_dir is not None
            else (Path(env_wt).expanduser().resolve() if env_wt else (resolved_data_dir / "worktrees"))
        )

        env_code = os.environ.get("CODE_ROOT") or os.environ.get("TESSELLA_CODE_ROOT")
        resolved_code_root = (
            code_root.expanduser().resolve()
            if code_root is not None
            else (Path(env_code).expanduser().resolve() if env_code else None)
        )
        if resolved_code_root is None:
            cwd_parent = Path.cwd().parent
            if (cwd_parent / "Tessalight").exists():
                resolved_code_root = cwd_parent.resolve()

        env_vault = os.environ.get("VAULT_ROOT") or os.environ.get("TESSELLA_VAULT_ROOT")
        resolved_vault_root = (
            vault_root.expanduser().resolve()
            if vault_root is not None
            else (Path(env_vault).expanduser().resolve() if env_vault else None)
        )
        if resolved_vault_root is None:
            fallback_vault = Path(r"S:\Coding")
            if fallback_vault.exists():
                resolved_vault_root = fallback_vault.resolve()

        resolved_host = host if host is not None else os.environ.get("TESSELLA_HOST", "127.0.0.1")
        resolved_port = port if port is not None else int(os.environ.get("TESSELLA_PORT", "8780"))

        resolved_llm_base = (
            llm_base_url
            if llm_base_url is not None
            else os.environ.get("TESSELLA_LLM_BASE_URL")
        )
        resolved_llm_model = (
            llm_model
            if llm_model is not None
            else os.environ.get("TESSELLA_LLM_MODEL", "default")
        )
        resolved_llm_key = (
            llm_api_key
            if llm_api_key is not None
            else os.environ.get("TESSELLA_LLM_API_KEY")
        )
        resolved_hermes_bin = (
            hermes_bin
            if hermes_bin is not None
            else os.environ.get("TESSELLA_HERMES_BIN", "hermes")
        )
        resolved_agy_bin = (
            agy_bin
            if agy_bin is not None
            else os.environ.get("TESSELLA_AGY_BIN", "agy")
        )
        resolved_agy_effort = (
            agy_effort
            if agy_effort is not None
            else os.environ.get("TESSELLA_AGY_EFFORT", "").strip().lower()
        )
        resolved_agy_model = (
            agy_model
            if agy_model is not None
            else os.environ.get("TESSELLA_AGY_MODEL", "")
        ).strip() or DEFAULT_AGY_MODEL
        resolved_claude_bin = (
            claude_bin if claude_bin is not None else os.environ.get("TESSELLA_CLAUDE_BIN", "claude")
        )
        resolved_claude_model = (
            claude_model
            if claude_model is not None
            else os.environ.get("TESSELLA_CLAUDE_MODEL", "haiku")
        ).strip() or "haiku"
        resolved_apply_text = (
            apply_text_tool_calls
            if apply_text_tool_calls is not None
            else os.environ.get("TESSELLA_APPLY_TEXT_TOOL_CALLS", "1").strip().lower()
            not in ("0", "false", "no", "off")
        )
        raw_budget = os.environ.get("TESSELLA_CLAUDE_MAX_BUDGET_USD", "").strip()
        try:
            resolved_claude_budget = float(raw_budget) if raw_budget else None
        except ValueError as exc:
            raise ConfigError(f"Invalid TESSELLA_CLAUDE_MAX_BUDGET_USD: {raw_budget!r}") from exc
        raw_max_concurrent = (
            max_concurrent_runs
            if max_concurrent_runs is not None
            else os.environ.get("TESSELLA_MAX_CONCURRENT_RUNS")
        )
        resolved_max_concurrent = (
            int(raw_max_concurrent) if raw_max_concurrent is not None else 2
        )
        raw_timeout = (
            run_timeout_seconds
            if run_timeout_seconds is not None
            else os.environ.get("TESSELLA_RUN_TIMEOUT_SECONDS")
        )
        resolved_timeout = int(raw_timeout) if raw_timeout is not None else 600

        return cls(
            data_dir=resolved_data_dir,
            db_path=resolved_db_path,
            worktrees_dir=resolved_worktrees,
            code_root=resolved_code_root,
            vault_root=resolved_vault_root,
            host=resolved_host,
            port=resolved_port,
            llm_base_url=resolved_llm_base,
            llm_model=resolved_llm_model,
            llm_api_key=resolved_llm_key,
            hermes_bin=resolved_hermes_bin,
            agy_bin=resolved_agy_bin,
            agy_effort=resolved_agy_effort,
            agy_model=resolved_agy_model,
            claude_bin=resolved_claude_bin,
            claude_model=resolved_claude_model,
            claude_max_budget_usd=resolved_claude_budget,
            max_concurrent_runs=resolved_max_concurrent,
            run_timeout_seconds=resolved_timeout,
            apply_text_tool_calls=resolved_apply_text,
        )

    def resolve_repo_path(self, raw_repo_path: str) -> Path:
        """Expand a project repository path ($CODE_ROOT/... or literal path)."""
        return expand_configured_path(
            raw_repo_path,
            code_root=self.code_root,
            vault_root=self.vault_root,
        )

    def resolve_obsidian_folder(self, raw_obsidian_path: str) -> Path | None:
        """Resolve a project's folder inside the configured Obsidian vault."""
        cleaned = raw_obsidian_path.strip()
        if not cleaned:
            return self.vault_root
        if "$VAULT_ROOT" in cleaned or "${VAULT_ROOT}" in cleaned:
            return expand_configured_path(
                cleaned,
                code_root=self.code_root,
                vault_root=self.vault_root,
            )
        if self.vault_root is None:
            raise ConfigError("VAULT_ROOT is not configured; cannot resolve Obsidian folder.")
        return (self.vault_root / cleaned).resolve()
