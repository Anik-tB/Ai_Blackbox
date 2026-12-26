"""Settings, from AIDBG_* variables, a .env file, or .aidbg/config.yaml of the project."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml

FOLDER = ".aidbg"


def read_config(project: Path) -> dict:
    try:
        data = yaml.safe_load((project / FOLDER / "config.yaml").read_text())
    except (OSError, yaml.YAMLError):
        return {}
    return data if isinstance(data, dict) else {}


def _dotenv(path: Path) -> dict:
    result = {}
    try:
        for line in path.read_text().splitlines():
            name, sign, value = line.strip().removeprefix("export ").partition("=")
            if sign and not name.startswith("#"):
                result[name.strip()] = value.strip().strip("'\"")
    except (OSError, UnicodeDecodeError):
        pass
    return result


@dataclass
class Settings:
    project: Path
    host: str = "127.0.0.1"
    port: int = 8765
    token: str = ""
    database_url: str = ""
    ai_provider: str = ""
    ai_model: str = ""
    ai_key: str = field(default="", repr=False)
    ai_url: str = ""
    ai_auto: bool = False

    @property
    def folder(self) -> Path:
        return self.project / FOLDER

    @classmethod
    def load(cls, project: Path | None = None) -> "Settings":
        project = Path(project or os.environ.get("AIDBG_PROJECT") or ".").resolve()
        config, dotenv = read_config(project), _dotenv(project / FOLDER / "env")
        ai = config.get("ai") if isinstance(config.get("ai"), dict) else {}

        def get(name: str, default: object = "") -> str:
            return str(os.environ.get(name) or dotenv.get(name) or default or "")
        provider = get("AIDBG_AI_PROVIDER", ai.get("provider")).lower()
        key_name = {"anthropic": "ANTHROPIC_API_KEY", "openai": "OPENAI_API_KEY", "gemini": "GEMINI_API_KEY"}.get(provider, "")
        database = get("AIDBG_DATABASE_URL", config.get("database_url")) or f"sqlite:///{project / FOLDER / 'aidbg.db'}"
        for old in ("postgres://", "postgresql://", "postgresql+asyncpg://"):
            if database.startswith(old):
                database = "postgresql+psycopg://" + database.removeprefix(old)
        return cls(project, get("AIDBG_HOST", "127.0.0.1"), int(get("AIDBG_PORT", config.get("port") or 8765)), get("AIDBG_TOKEN"), database,
                   provider if provider not in ("none", "fallback") else "", get("AIDBG_AI_MODEL", ai.get("model")), get(key_name) if key_name else "",
                   get("AIDBG_AI_URL", ai.get("url")), get("AIDBG_AI_AUTO", ai.get("auto")).lower() in ("1", "true", "yes"))
