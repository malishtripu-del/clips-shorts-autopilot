from __future__ import annotations

import json
import logging
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from src.models import ChannelConfig

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover - optional in minimal test env
    load_dotenv = None


ROOT_DIR = Path(__file__).resolve().parent.parent


def setup_logging(level: str = "INFO") -> logging.Logger:
    """Налаштовує зрозуміле логування українською у stdout."""
    numeric_level = getattr(logging, level.upper(), logging.INFO)
    logging.basicConfig(
        level=numeric_level,
        format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
        force=True,
    )
    return logging.getLogger("clips_autopilot")


def load_env(root_dir: Path = ROOT_DIR) -> None:
    env_file = root_dir / ".env"
    if load_dotenv is not None and env_file.exists():
        load_dotenv(env_file)


def parse_bool_env(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on", "y"}


def load_config(config_path: Path | None = None) -> dict[str, Any]:
    path = config_path or (ROOT_DIR / "config.json")
    with path.open("r", encoding="utf-8") as fh:
        config: dict[str, Any] = json.load(fh)

    # Перевизначення через змінні середовища (для GitHub Actions workflow_dispatch)
    max_videos_env = os.getenv("MAX_VIDEOS")
    if max_videos_env and max_videos_env.strip().isdigit():
        config["pipeline"]["max_videos_per_run"] = max(1, int(max_videos_env.strip()))

    bio_url_env = os.getenv("AFFILIATE_BIO_URL")
    if bio_url_env and bio_url_env.strip():
        config["affiliate"]["bio_url"] = bio_url_env.strip()

    return config


def load_channels(
    channels_path: Path | None = None,
    channel_filter: str | None = None,
) -> list[ChannelConfig]:
    path = channels_path or (ROOT_DIR / "channels.json")
    with path.open("r", encoding="utf-8") as fh:
        payload = json.load(fh)

    raw_channels = payload.get("channels", [])
    channels: list[ChannelConfig] = []
    filter_norm = (channel_filter or os.getenv("CHANNEL_FILTER") or "").strip().lower()

    for entry in raw_channels:
        channel = ChannelConfig.model_validate(entry)
        if not channel.enabled:
            continue
        if filter_norm:
            haystack = f"{channel.name} {channel.handle} {channel.url}".lower()
            if filter_norm not in haystack:
                continue
        channels.append(channel)
    return channels


def load_processed_db(db_path: Path | None = None) -> dict[str, Any]:
    path = db_path or (ROOT_DIR / "processed_ids.json")
    if not path.exists():
        return {"version": 1, "updated_at": None, "processed": {}}
    with path.open("r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        return {"version": 1, "updated_at": None, "processed": {}}
    data.setdefault("version", 1)
    data.setdefault("processed", {})
    return data


def save_processed_db(db: dict[str, Any], db_path: Path | None = None) -> None:
    path = db_path or (ROOT_DIR / "processed_ids.json")
    db["updated_at"] = datetime.now(timezone.utc).isoformat()
    tmp_path = path.with_suffix(".json.tmp")
    with tmp_path.open("w", encoding="utf-8") as fh:
        json.dump(db, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    tmp_path.replace(path)


def format_mmss(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def yt_dlp_common_args(config: dict[str, Any] | None = None) -> list[str]:
    """Базові аргументи yt-dlp для стабільної роботи на хмарних IP (GitHub Actions)."""
    yt_cfg = (config or {}).get("yt_dlp", {})
    clients = str(yt_cfg.get("player_clients", "tv,android_vr,web_safari,web")).strip()
    args = ["--no-warnings", "--geo-bypass"]
    if clients:
        args.extend(["--extractor-args", f"youtube:player_client={clients}"])
    extra = yt_cfg.get("extra_args") or []
    for item in extra:
        if str(item).strip():
            args.append(str(item).strip())
    return args
