"""Deterministic Local AI / LLM configuration and model detector."""

from __future__ import annotations

import json
from pathlib import Path
import re

from app.services.scanner.detectors.base import BaseDetector
from app.services.scanner.models import ComponentType, ScannedComponent

_LLM_URL_PATTERN = re.compile(r"https?://(?:localhost|127\.0\.0\.1|0\.0\.0\.0):(\d+)")
_KNOWN_AI_PORTS = {
    11434: "Ollama",
    1234: "LM Studio",
    8000: "vLLM / FastChat",
    8080: "LocalAI",
    5000: "Text Generation WebUI",
}


class LocalAiDetector(BaseDetector):
    @property
    def name(self) -> str:
        return "local_ai"

    @property
    def priority(self) -> int:
        return 10

    def can_detect(self, repo_path: Path) -> bool:
        if not repo_path.exists() or not repo_path.is_dir():
            return False
        return (
            (repo_path / "Modelfile").exists()
            or any(repo_path.glob("*.Modelfile"))
            or (repo_path / "appsettings.json").exists()
            or (repo_path / ".env.example").exists()
            or any(repo_path.glob("**/appsettings.json"))
        )

    def scan(self, repo_path: Path) -> list[ScannedComponent]:
        components: list[ScannedComponent] = []
        detected_models: list[str] = []
        detected_ports: list[int] = []
        provider_name = "Local LLM"

        # 1. Modelfile check (Ollama)
        modelfiles = list(repo_path.glob("Modelfile*"))
        for mf in modelfiles:
            try:
                for line in mf.read_text(encoding="utf-8").splitlines():
                    trimmed = line.strip()
                    if trimmed.upper().startswith("FROM "):
                        model_name = trimmed[5:].strip()
                        detected_models.append(model_name)
                        provider_name = "Ollama"
                        if 11434 not in detected_ports:
                            detected_ports.append(11434)
            except Exception:
                pass

        # 2. appsettings.json scan (C# / ASP.NET configurations)
        appsettings_files = list(repo_path.glob("**/appsettings*.json"))
        for as_file in appsettings_files:
            try:
                content = as_file.read_text(encoding="utf-8")
                data = json.loads(content)

                # Scan for URLs in text
                for port_str in _LLM_URL_PATTERN.findall(content):
                    p = int(port_str)
                    if p in _KNOWN_AI_PORTS and p not in detected_ports:
                        detected_ports.append(p)
                        provider_name = _KNOWN_AI_PORTS[p]

                # Look for common LLM config sections
                for sec_key in ("Ollama", "Grok", "OpenAI", "LocalLlm", "AiSettings", "LlmConfig"):
                    if sec_key in data:
                        sec = data[sec_key]
                        if isinstance(sec, dict):
                            m = sec.get("Model") or sec.get("ModelName") or sec.get("DefaultModel")
                            if m and str(m) not in detected_models:
                                detected_models.append(str(m))
                            url = sec.get("BaseUrl") or sec.get("Endpoint") or sec.get("Url")
                            if url:
                                for port_str in _LLM_URL_PATTERN.findall(str(url)):
                                    p = int(port_str)
                                    if p not in detected_ports:
                                        detected_ports.append(p)
            except Exception:
                pass

        # 3. .env.example scan
        env_files = [repo_path / ".env.example", repo_path / ".env.template"]
        for env_file in env_files:
            if env_file.exists():
                try:
                    for line in env_file.read_text(encoding="utf-8").splitlines():
                        if "=" in line:
                            k, v = line.split("=", 1)
                            k = k.strip().upper()
                            v = v.strip()
                            if any(term in k for term in ("MODEL", "LLM", "GROK", "OLLAMA")):
                                if v and not v.startswith("http") and v not in detected_models:
                                    detected_models.append(v)
                            for port_str in _LLM_URL_PATTERN.findall(v):
                                p = int(port_str)
                                if p not in detected_ports:
                                    detected_ports.append(p)
                except Exception:
                    pass

        if detected_models or detected_ports:
            model_summary = ", ".join(detected_models) if detected_models else "Default Model"
            components.append(
                ScannedComponent(
                    name=f"{provider_name} Integration",
                    component_type=ComponentType.AI_MODEL,
                    language="Inference API",
                    framework=provider_name,
                    root_dir="",
                    entry_point=None,
                    ports=tuple(detected_ports),
                    start_command=f"ollama run {detected_models[0]}" if (provider_name == "Ollama" and detected_models) else None,
                    build_command=None,
                    details={
                        "models": detected_models,
                        "provider": provider_name,
                        "detected_inference_ports": detected_ports,
                    },
                )
            )

        return components
