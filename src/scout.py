from __future__ import annotations

import json
import logging
import subprocess
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from typing import Any

import requests

from src.config_loader import yt_dlp_common_args
from src.models import ChannelConfig, VideoCandidate

logger = logging.getLogger("clips_autopilot.scout")

YOUTUBE_RSS_NS = {
    "atom": "http://www.w3.org/2005/Atom",
    "yt": "http://www.youtube.com/xml/schemas/2015",
}


def _parse_upload_date(raw: str | None) -> datetime | None:
    if not raw:
        return None
    raw = raw.strip()
    try:
        if len(raw) == 8 and raw.isdigit():
            return datetime.strptime(raw, "%Y%m%d").replace(tzinfo=timezone.utc)
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None


def _run_yt_dlp_json_lines(
    args: list[str],
    timeout_sec: int,
    config: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    cmd = ["yt-dlp", *yt_dlp_common_args(config), "--ignore-errors", *args]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_sec,
            check=False,
        )
    except subprocess.TimeoutExpired:
        logger.warning("Перевищено таймаут (%dс) для команди yt-dlp: %s", timeout_sec, " ".join(args))
        return []
    except FileNotFoundError:
        logger.error("Утиліту yt-dlp не знайдено в PATH.")
        return []

    records: list[dict[str, Any]] = []
    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError:
            continue

    if not records and proc.stderr.strip():
        last_err = proc.stderr.strip().splitlines()[-1][:220]
        logger.warning("yt-dlp не повернув даних (%s): %s", args[-1], last_err)
    return records


def _fetch_channel_rss(channel: ChannelConfig, timeout_sec: int = 20) -> list[VideoCandidate]:
    """Швидкий моніторинг через офіційну RSS-стрічку YouTube (0 одиниць квоти API)."""
    if not channel.channel_id:
        return []

    rss_url = f"https://www.youtube.com/feeds/videos.xml?channel_id={channel.channel_id}"
    try:
        resp = requests.get(rss_url, timeout=timeout_sec)
        resp.raise_for_status()
        root = ET.fromstring(resp.text)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Не вдалося прочитати RSS для %s: %s", channel.name, exc)
        return []

    items: list[VideoCandidate] = []
    for entry in root.findall("atom:entry", YOUTUBE_RSS_NS):
        vid_el = entry.find("yt:videoId", YOUTUBE_RSS_NS)
        title_el = entry.find("atom:title", YOUTUBE_RSS_NS)
        pub_el = entry.find("atom:published", YOUTUBE_RSS_NS)
        link_el = entry.find("atom:link", YOUTUBE_RSS_NS)
        if vid_el is None or not vid_el.text:
            continue
        href = (link_el.attrib.get("href", "") if link_el is not None else "").lower()
        if "/shorts/" in href:
            continue
        video_id = vid_el.text.strip()
        items.append(
            VideoCandidate(
                video_id=video_id,
                url=f"https://www.youtube.com/watch?v={video_id}",
                title=(title_el.text or "Untitled").strip() if title_el is not None else "Untitled",
                channel_name=channel.name,
                channel_language=channel.language,
                target_region=channel.target_region,
                published_at=_parse_upload_date(pub_el.text if pub_el is not None else None),
                duration_sec=None,
                content_type="video",
                source_method="rss",
            )
        )
    return items


def _fetch_channel_tab_yt_dlp(
    channel: ChannelConfig,
    tab: str,
    limit: int,
    timeout_sec: int,
    config: dict[str, Any] | None = None,
) -> list[VideoCandidate]:
    """Зчитує останні відео або записи стрімів (VOD) через yt-dlp --flat-playlist."""
    tab_url = f"{channel.base_url}/{tab}"
    entries = _run_yt_dlp_json_lines(
        [
            "--flat-playlist",
            "--dump-json",
            "--playlist-end",
            str(limit),
            tab_url,
        ],
        timeout_sec=timeout_sec,
        config=config,
    )

    candidates: list[VideoCandidate] = []
    for entry in entries:
        video_id = str(entry.get("id") or "").strip()
        if not video_id or len(video_id) != 11:
            continue

        live_status = str(entry.get("live_status") or "").lower()
        if live_status in {"is_live", "is_upcoming"}:
            logger.debug("Пропуск активного/запланованого стріму %s (%s)", video_id, live_status)
            continue

        duration = entry.get("duration")
        duration_sec = int(duration) if isinstance(duration, (int, float)) else None
        published_at = None
        if entry.get("timestamp"):
            published_at = datetime.fromtimestamp(float(entry["timestamp"]), tz=timezone.utc)
        elif entry.get("upload_date"):
            published_at = _parse_upload_date(str(entry["upload_date"]))

        content_type = "stream_vod" if (tab == "streams" or live_status == "was_live") else "video"
        candidates.append(
            VideoCandidate(
                video_id=video_id,
                url=f"https://www.youtube.com/watch?v={video_id}",
                title=str(entry.get("title") or "Untitled").strip(),
                channel_name=channel.name,
                channel_language=channel.language,
                target_region=channel.target_region,
                published_at=published_at,
                duration_sec=duration_sec,
                content_type=content_type,
                source_method=f"yt-dlp:{tab}",
            )
        )
    return candidates


def _enrich_candidate_metadata(
    candidate: VideoCandidate,
    timeout_sec: int,
    config: dict[str, Any] | None = None,
) -> tuple[VideoCandidate | None, str]:
    """Дотягує точну тривалість, дату публікації та live_status без завантаження відео."""
    records = _run_yt_dlp_json_lines(
        ["--dump-json", "--skip-download", "--no-playlist", candidate.url],
        timeout_sec=timeout_sec,
        config=config,
    )
    if not records:
        return None, "не вдалося отримати метадані відео"

    meta = records[0]
    live_status = str(meta.get("live_status") or "").lower()
    if live_status in {"is_live", "is_upcoming"}:
        return None, f"стрім ще триває або запланований ({live_status})"

    duration = meta.get("duration")
    if isinstance(duration, (int, float)):
        candidate.duration_sec = int(duration)

    if meta.get("timestamp"):
        candidate.published_at = datetime.fromtimestamp(float(meta["timestamp"]), tz=timezone.utc)
    elif meta.get("upload_date"):
        candidate.published_at = _parse_upload_date(str(meta["upload_date"]))

    if meta.get("title"):
        candidate.title = str(meta["title"]).strip()

    if live_status == "was_live":
        candidate.content_type = "stream_vod"

    return candidate, "ok"


def scout_fresh_videos(
    channels: list[ChannelConfig],
    processed_db: dict[str, Any],
    config: dict[str, Any],
) -> list[VideoCandidate]:
    """
    Сканує всі активні канали, фільтрує вже оброблені, занадто старі або занадто короткі відео,
    та повертає збалансований список свіжих кандидатів (звичайні відео + VOD-стріми).
    """
    pipeline_cfg = config.get("pipeline", {})
    timeouts_cfg = config.get("timeouts", {})

    max_age_days = int(pipeline_cfg.get("max_age_days", 7))
    min_duration = int(pipeline_cfg.get("min_source_duration_sec", 90))
    max_duration = int(pipeline_cfg.get("max_source_duration_sec", 28800))
    scan_limit = int(pipeline_cfg.get("scan_items_per_tab", 8))
    scout_timeout = int(timeouts_cfg.get("scout_cmd_sec", 45))

    processed_ids = set(processed_db.get("processed", {}).keys())
    cutoff_dt = datetime.now(timezone.utc) - timedelta(days=max_age_days)

    per_channel_valid: list[list[VideoCandidate]] = []

    for channel in channels:
        logger.info("🔍 Сканування каналу: %s (%s)", channel.name, channel.handle or channel.url)
        raw_map: dict[str, VideoCandidate] = {}

        rss_loaded = False
        if channel.channel_id:
            rss_items = _fetch_channel_rss(channel)
            if rss_items:
                rss_loaded = True
                for item in rss_items:
                    raw_map[item.video_id] = item

        for tab in channel.content_types:
            # Якщо RSS уже завантажив свіжі відео — не дублюємо повільний --flat-playlist для вкладки videos
            if rss_loaded and tab == "videos":
                continue
            for item in _fetch_channel_tab_yt_dlp(channel, tab, scan_limit, scout_timeout, config):
                raw_map.setdefault(item.video_id, item)

        valid_for_channel: list[VideoCandidate] = []
        enriched_count = 0

        for video_id, cand in raw_map.items():
            if video_id in processed_ids:
                continue

            # Швидка перевірка тривалості до повного збагачення метаданих
            if cand.duration_sec is not None:
                if cand.duration_sec < min_duration:
                    logger.debug("Пропуск %s: занадто коротке (%dс < %dс)", video_id, cand.duration_sec, min_duration)
                    continue
                if cand.duration_sec > max_duration:
                    logger.debug("Пропуск %s: перевищує ліміт тривалості (%dс)", video_id, cand.duration_sec)
                    continue

            if cand.published_at is not None and cand.published_at < cutoff_dt:
                logger.debug("Пропуск %s: старіше %d днів", video_id, max_age_days)
                continue

            # Якщо не вистачає дати або тривалості (типово для RSS / --flat-playlist) — робимо точковий запит
            if cand.duration_sec is None or cand.published_at is None:
                if enriched_count < 2:
                    enriched_count += 1
                    enriched, reason = _enrich_candidate_metadata(cand, scout_timeout, config)
                    if enriched is not None:
                        cand = enriched
                    elif cand.source_method == "rss" and cand.published_at is not None:
                        # Якщо RSS уже дав свіжу дату, не відкидаємо відео через тимчасове обмеження dump-json
                        logger.warning(
                            "Метадані %s не збагачено (%s), але відео свіже з RSS — залишаємо кандидатом.",
                            video_id,
                            reason,
                        )
                    else:
                        logger.debug("Пропуск %s: %s", video_id, reason)
                        continue
                elif cand.source_method != "rss" or cand.published_at is None:
                    continue

            if cand.duration_sec is not None and not (min_duration <= cand.duration_sec <= max_duration):
                logger.debug(
                    "Пропуск %s після перевірки тривалості (%dс)", video_id, cand.duration_sec
                )
                continue

            if cand.published_at is not None and cand.published_at < cutoff_dt:
                logger.debug("Пропуск %s після перевірки дати (%s)", video_id, cand.published_at.date())
                continue

            valid_for_channel.append(cand)

        valid_for_channel.sort(
            key=lambda c: c.published_at or datetime.min.replace(tzinfo=timezone.utc),
            reverse=True,
        )
        logger.info(
            "   Канал %s: знайдено %d свіжих кандидатів (після фільтрів).",
            channel.name,
            len(valid_for_channel),
        )
        if valid_for_channel:
            per_channel_valid.append(valid_for_channel)

    # Round-robin перемішування каналів, щоб усі блогери отримували чергу
    interleaved: list[VideoCandidate] = []
    idx = 0
    while True:
        added_any = False
        for bucket in per_channel_valid:
            if idx < len(bucket):
                interleaved.append(bucket[idx])
                added_any = True
        if not added_any:
            break
        idx += 1

    return interleaved
