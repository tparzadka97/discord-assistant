from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
SECRETS = ("DISCORD_TOKEN", "ANTHROPIC_API_KEY", "YOUTUBE_API_KEY", "GEMINI_API_KEY")


def redact(text: object) -> str:
    """Blank out our keys. Error text can quote a whole request, key included (Google's does), so this
    runs on anything about to be logged, posted or saved. Do it before cutting text short, not after."""
    text = str(text)
    for name in SECRETS:
        value = os.environ.get(name, "").strip()
        if len(value) > 8:
            text = text.replace(value, f"[{name}]")
    return text


class RedactingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))


@dataclass
class Config:
    raw: dict
    tz: ZoneInfo
    discord_token: str = ""
    owner_id: int = 0
    guild_id: int = 0
    db_path: Path = field(default_factory=lambda: ROOT / "data" / "assistant.db")

    @property
    def main_model(self) -> str:
        return self.raw["models"]["main"]

    @property
    def fast_model(self) -> str:
        return self.raw["models"]["fast"]

    @property
    def channels(self) -> dict:
        return self.raw["channels"]

    @property
    def schedule(self) -> dict:
        return self.raw["schedule"]

    @property
    def defaults(self) -> dict:
        return self.raw["defaults"]


def load_config(path: Path | None = None) -> Config:
    load_dotenv(ROOT / ".env")
    raw = yaml.safe_load((path or ROOT / "config.yaml").read_text())
    return Config(
        raw=raw,
        tz=ZoneInfo(raw.get("timezone", "America/New_York")),
        discord_token=os.environ.get("DISCORD_TOKEN", ""),
        owner_id=int(os.environ.get("DISCORD_OWNER_ID") or 0),
        guild_id=int(os.environ.get("DISCORD_GUILD_ID") or 0),
    )
