from __future__ import annotations

import array
import html
import json
import logging
import math
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any

from src.config_loader import format_mmss, yt_dlp_common_args
from src.models import ClipPlan, SubtitleCue, VideoCandidate

logger = logging.getLogger("clips_autopilot.finder")

CLIPS_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["clips"],
    "properties": {
        "clips": {
            "type": "array",
            "minItems": 1,
            "maxItems": 2,
            "items": {
                "type": "object",
                "required": [
                    "start",
                    "end",
                    "hook_text",
                    "title",
                    "description",
                    "tags",
                    "viral_score",
                    "reason",
                ],
                "properties": {
                    "start": {
                        "type": "number",
                        "description": "Clip start time in seconds.",
                    },
                    "end": {
                        "type": "number",
                        "description": "Clip end time in seconds (20 to 50 seconds after start).",
                    },
                    "hook_text": {
                        "type": "string",
                        "description": "Short punchy on-screen hook (max 45 chars), e.g. 'Wait for his reaction...'",
                    },
                    "title": {
                        "type": "string",
                        "description": "Viral YouTube Shorts title (max 85 chars) including #Shorts.",
                    },
                    "description": {
                        "type": "string",
                        "description": "Short engaging Shorts description with 3-5 relevant hashtags.",
                    },
                    "tags": {
                        "type": "array",
                        "items": {"type": "string"},
                        "minItems": 4,
                        "maxItems": 12,
                    },
                    "viral_score": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 10,
                    },
                    "reason": {
                        "type": "string",
                        "description": "Brief note why this moment is funny or viral.",
                    },
                },
            },
        }
    },
}

_VTT_TIME_RE = re.compile(
    r"(?P<start>(?:\d{2}:)?\d{2}:\d{2}[.,]\d{3})\s*-->\s*(?P<end>(?:\d{2}:)?\d{2}:\d{2}[.,]\d{3})"
)
_TAG_RE = re.compile(r"<[^>]+>")
_WHITESPACE_RE = re.compile(r"\s+")


def _timestamp_to_seconds(ts: str) -> float:
    ts = ts.replace(",", ".").strip()
    parts = ts.split(":")
    if len(parts) == 3:
        return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
    if len(parts) == 2:
        return int(parts[0]) * 60 + float(parts[1])
    return float(parts[0])


def _clean_caption_text(raw: str) -> str:
    text = html.unescape(_TAG_RE.sub("", raw))
    text = text.replace("\u200b", "").replace("\ufeff", "")
    text = _WHITESPACE_RE.sub(" ", text).strip()
    return text


def parse_json3_subtitles(path: Path) -> list[SubtitleCue]:
    """Парсить YouTube json3 субтитри у чистий список реплік із таймкодами."""
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        data = json.load(fh)

    cues: list[SubtitleCue] = []
    for event in data.get("events", []):
        segs = event.get("segs")
        if not segs:
            continue
        start_ms = event.get("tStartMs")
        if start_ms is None:
            continue
        dur_ms = event.get("dDurationMs") or 2000
        raw_text = "".join(str(seg.get("utf8", "")) for seg in segs)
        text = _clean_caption_text(raw_text)
        if not text:
            continue

        start = round(float(start_ms) / 1000.0, 2)
        end = round(float(start_ms + dur_ms) / 1000.0, 2)
        if end <= start:
            end = round(start + 1.2, 2)

        # Усуваємо повтори авто-субтитрів
        if cues and cues[-1].text.lower() == text.lower() and start - cues[-1].end < 1.5:
            cues[-1].end = max(cues[-1].end, end)
            continue
        cues.append(SubtitleCue(start=start, end=end, text=text))

    return _deduplicate_rolling_cues(cues)


def parse_vtt_subtitles(path: Path) -> list[SubtitleCue]:
    """Парсить WebVTT субтитри з очищенням від дублікатів рядків авто-субтитрів."""
    content = path.read_text(encoding="utf-8", errors="replace")
    lines = content.splitlines()
    cues: list[SubtitleCue] = []
    idx = 0
    while idx < len(lines):
        match = _VTT_TIME_RE.search(lines[idx])
        if not match:
            idx += 1
            continue
        start = round(_timestamp_to_seconds(match.group("start")), 2)
        end = round(_timestamp_to_seconds(match.group("end")), 2)
        idx += 1
        text_lines: list[str] = []
        while idx < len(lines) and lines[idx].strip():
            text_lines.append(lines[idx].strip())
            idx += 1
        text = _clean_caption_text(" ".join(text_lines))
        if text and end > start:
            cues.append(SubtitleCue(start=start, end=end, text=text))
    return _deduplicate_rolling_cues(cues)


def _deduplicate_rolling_cues(cues: list[SubtitleCue]) -> list[SubtitleCue]:
    """Прибирає перекриття у 2-рядкових авто-субтитрах YouTube."""
    cleaned: list[SubtitleCue] = []
    for cue in cues:
        if not cue.text or cue.text in {"[Music]", "[Applause]", "[Музыка]", "[Аплодисменты]"}:
            continue
        if cleaned:
            prev = cleaned[-1]
            if cue.text == prev.text:
                prev.end = max(prev.end, cue.end)
                continue
            if cue.text.startswith(prev.text) and (cue.start - prev.start) < 4.0:
                delta = cue.text[len(prev.text):].strip()
                if not delta:
                    prev.end = max(prev.end, cue.end)
                    continue
                cue = SubtitleCue(start=cue.start, end=cue.end, text=delta)
            elif prev.end > cue.start:
                prev.end = max(prev.start + 0.2, round(cue.start, 2))
        cleaned.append(cue)
    return cleaned


def download_subtitles_only(
    video: VideoCandidate,
    work_dir: Path,
    timeout_sec: int = 90,
    config: dict[str, Any] | None = None,
) -> tuple[list[SubtitleCue], str]:
    """
    Завантажує через yt-dlp ТІЛЬКИ субтитри (без відео), повертає список реплік і код мови.
    """
    sub_dir = work_dir / f"subs_{video.video_id}"
    sub_dir.mkdir(parents=True, exist_ok=True)
    out_template = str(sub_dir / f"{video.video_id}.%(ext)s")

    lang_priority = "en-US,en,en-GB,ru,uk"
    if video.channel_language.lower().startswith("ru"):
        lang_priority = "ru,uk,en-US,en"
    elif video.channel_language.lower().startswith("uk"):
        lang_priority = "uk,ru,en-US,en"

    cmd = [
        "yt-dlp",
        *yt_dlp_common_args(config),
        "--skip-download",
        "--write-sub",
        "--write-auto-sub",
        "--sub-format",
        "json3/vtt/best",
        "--sub-langs",
        lang_priority,
        "-o",
        out_template,
        video.url,
    ]

    logger.info("📝 Завантаження субтитрів (без відео) для %s...", video.video_id)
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
        if proc.returncode != 0 and proc.stderr.strip():
            logger.warning("Попередження yt-dlp (субтитри %s): %s", video.video_id, proc.stderr.strip().splitlines()[-1][:220])
    except subprocess.TimeoutExpired:
        logger.warning("Таймаут завантаження субтитрів для %s (%dс).", video.video_id, timeout_sec)
        return [], "unknown"

    candidates = sorted(
        list(sub_dir.glob("*.json3")) + list(sub_dir.glob("*.vtt")),
        key=lambda p: (0 if p.suffix == ".json3" else 1, len(p.name)),
    )
    if not candidates:
        logger.warning("Субтитри для %s не знайдено.", video.video_id)
        return [], "unknown"

    # Обираємо файл, що найкраще відповідає пріоритету мови
    chosen = candidates[0]
    preferred_prefixes = [p.strip().lower() for p in lang_priority.split(",")]
    for pref in preferred_prefixes:
        for path in candidates:
            parts = path.name.lower().split(".")
            if len(parts) >= 3 and parts[-2].startswith(pref):
                chosen = path
                break
        else:
            continue
        break

    name_parts = chosen.name.split(".")
    detected_lang = name_parts[-2] if len(name_parts) >= 3 else "en"

    try:
        if chosen.suffix == ".json3":
            cues = parse_json3_subtitles(chosen)
        else:
            cues = parse_vtt_subtitles(chosen)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Помилка парсингу субтитрів %s: %s", chosen.name, exc)
        return [], detected_lang

    logger.info(
        "   Отримано %d реплік субтитрів (мова треку: %s, файл: %s).",
        len(cues),
        detected_lang,
        chosen.name,
    )
    return cues, detected_lang


def analyze_audio_peaks_lightweight(
    video: VideoCandidate,
    work_dir: Path,
    config: dict[str, Any],
) -> list[dict[str, Any]]:
    """
    Опціональний пошук піків гучності/емоцій (сміх, крики, хайп) через легку аудіодоріжку.
    Автоматично пропускається для дуже довгих стрімів (> max_source_duration_sec), щоб не гальмувати CI.
    """
    audio_cfg = config.get("audio_peak_analysis", {})
    if not audio_cfg.get("enabled", True):
        return []

    max_audio_dur = int(audio_cfg.get("max_source_duration_sec", 2400))
    if video.duration_sec and video.duration_sec > max_audio_dur:
        logger.info(
            "⏭️ Пропуск аудіо-аналізу для %s (тривалість %dс > ліміту %dс — аналізуємо лише субтитри).",
            video.video_id,
            video.duration_sec,
            max_audio_dur,
        )
        return []

    audio_timeout = int(config.get("timeouts", {}).get("audio_cmd_sec", 120))
    top_n = int(audio_cfg.get("top_peaks_count", 12))
    window_sec = max(2, int(audio_cfg.get("window_sec", 4)))

    audio_dir = work_dir / f"audio_{video.video_id}"
    audio_dir.mkdir(parents=True, exist_ok=True)
    audio_out = str(audio_dir / f"{video.video_id}.%(ext)s")

    cmd = [
        "yt-dlp",
        *yt_dlp_common_args(config),
        "-f",
        "worstaudio[abr<=64]/worstaudio",
        "-o",
        audio_out,
        video.url,
    ]
    logger.info("🔊 Завантаження легкої аудіодоріжки для пошуку піків гучності (%s)...", video.video_id)
    try:
        subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=audio_timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        logger.warning("Таймаут завантаження аудіо для %s — працюємо лише по субтитрах.", video.video_id)
        return []

    audio_files = [p for p in audio_dir.iterdir() if p.is_file() and not p.name.endswith(".part")]
    if not audio_files:
        return []
    audio_file = audio_files[0]

    # Декодуємо в 4kHz mono 16-bit PCM і рахуємо RMS по вікнах без numpy
    sample_rate = 4000
    ff_cmd = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(audio_file),
        "-ac",
        "1",
        "-ar",
        str(sample_rate),
        "-f",
        "s16le",
        "pipe:1",
    ]
    try:
        proc = subprocess.run(
            ff_cmd,
            capture_output=True,
            timeout=audio_timeout,
            check=False,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return []
    finally:
        try:
            audio_file.unlink(missing_ok=True)
        except OSError:
            pass

    if proc.returncode != 0 or not proc.stdout:
        return []

    samples = array.array("h")
    usable_len = len(proc.stdout) - (len(proc.stdout) % 2)
    samples.frombytes(proc.stdout[:usable_len])
    if not samples:
        return []

    win_samples = sample_rate * window_sec
    windows: list[tuple[float, float]] = []
    for offset in range(0, len(samples), win_samples):
        chunk = samples[offset : offset + win_samples]
        if len(chunk) < sample_rate:
            continue
        mean_sq = sum(s * s for s in chunk) / len(chunk)
        rms = math.sqrt(mean_sq) / 32768.0
        db = 20.0 * math.log10(max(rms, 1e-6))
        windows.append((offset / sample_rate, round(db, 1)))

    if not windows:
        return []

    # Обираємо топ-N непересічних гучних моментів (мін. 25с між піками)
    windows.sort(key=lambda item: item[1], reverse=True)
    selected: list[dict[str, Any]] = []
    for ts, db in windows:
        if all(abs(ts - p["time_sec"]) >= 25 for p in selected):
            selected.append({"time_sec": round(ts, 1), "mmss": format_mmss(ts), "rms_db": db})
        if len(selected) >= top_n:
            break

    selected.sort(key=lambda item: item["time_sec"])
    logger.info("   Виявлено %d аудіо-піків емоцій/гучності.", len(selected))
    return selected


def resolve_output_language(
    video: VideoCandidate,
    detected_sub_lang: str,
    config: dict[str, Any],
) -> str:
    """
    Визначає мову метаданих Shorts:
    - якщо відео англійською або ціль US -> строго 'en-US'
    - інакше -> мова джерела ('uk-UA', 'ru-RU' або 'en-US')
    """
    policy = config.get("language_policy", {})
    force_en_us = bool(policy.get("force_english_for_us_targets", True))
    en_locale = str(policy.get("default_en_locale", "en-US"))

    chan_lang = (video.channel_language or "auto").lower()
    sub_lang = (detected_sub_lang or "").lower()
    region = (video.target_region or "").upper()

    if chan_lang.startswith("en") or sub_lang.startswith("en"):
        return en_locale
    if force_en_us and region == "US":
        return en_locale
    if chan_lang.startswith("uk") or sub_lang.startswith("uk"):
        return "uk-UA"
    if chan_lang.startswith("ru") or sub_lang.startswith("ru"):
        return "ru-RU"
    return en_locale


def compact_transcript_for_llm(
    cues: list[SubtitleCue],
    max_chars: int = 180000,
) -> str:
    """Об'єднує дрібні репліки в компактні 6-секундні блоки [MM:SS] для ефективного аналізу Gemini."""
    if not cues:
        return ""

    blocks: list[tuple[float, str]] = []
    cur_start = cues[0].start
    cur_texts: list[str] = []

    for cue in cues:
        if cur_texts and (cue.start - cur_start >= 6.0 or sum(len(t) for t in cur_texts) > 220):
            blocks.append((cur_start, " ".join(cur_texts)))
            cur_start = cue.start
            cur_texts = [cue.text]
        else:
            cur_texts.append(cue.text)
    if cur_texts:
        blocks.append((cur_start, " ".join(cur_texts)))

    lines = [f"[{format_mmss(ts)}] ({int(ts)}s) {txt}" for ts, txt in blocks]
    full_text = "\n".join(lines)
    if len(full_text) <= max_chars:
        return full_text

    # Якщо 5-годинний стрім перевищує ліміт символів — рівномірно стискаємо, зберігаючи початок/середину/фінал
    step = max(2, math.ceil(len(lines) / max(1, (max_chars // 110))))
    sampled = lines[::step]
    return "\n".join(sampled)[:max_chars]


def _validate_and_normalize_clips(
    raw_clips: list[dict[str, Any]],
    video: VideoCandidate,
    output_lang: str,
    config: dict[str, Any],
) -> list[ClipPlan]:
    pipeline_cfg = config.get("pipeline", {})
    min_dur = float(pipeline_cfg.get("min_clip_duration_sec", 20))
    max_dur = float(pipeline_cfg.get("max_clip_duration_sec", 50))
    max_clips = int(pipeline_cfg.get("max_clips_per_video", 2))
    video_dur = float(video.duration_sec or 0)

    valid: list[ClipPlan] = []
    for item in raw_clips:
        try:
            start = max(0.0, float(item["start"]))
            end = float(item["end"])
        except (KeyError, TypeError, ValueError):
            continue

        if video_dur > 0:
            end = min(end, video_dur)
        dur = end - start
        if dur < min_dur:
            # Допустимо розширити до min_dur, якщо не виходимо за межі відео
            end = start + min_dur
            if video_dur > 0 and end > video_dur:
                end = video_dur
                start = max(0.0, end - min_dur)
            dur = end - start
        if dur > max_dur:
            end = start + max_dur
            dur = end - start

        if dur < max(12.0, min_dur - 3.0):
            continue

        # Перевірка на перетин із вже обраними кліпами
        overlaps = any(not (end <= prev.start or start >= prev.end) for prev in valid)
        if overlaps:
            continue

        title = str(item.get("title") or "").strip()[:92]
        if "#shorts" not in title.lower():
            title = f"{title[:84].rstrip()} #Shorts"

        hook = str(item.get("hook_text") or "").strip()[:60]
        if not hook:
            hook = "Wait for the ending..." if output_lang.startswith("en") else "Додивись до кінця..."

        try:
            clip = ClipPlan(
                start=round(start, 2),
                end=round(end, 2),
                hook_text=hook,
                title=title,
                description=str(item.get("description") or title).strip(),
                tags=item.get("tags") or [],
                viral_score=int(item.get("viral_score", 8)),
                reason=str(item.get("reason") or "").strip(),
                language=output_lang,
            )
            valid.append(clip)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Відхилено невалідний кліп від Gemini: %s", exc)

        if len(valid) >= max_clips:
            break

    valid.sort(key=lambda c: c.viral_score, reverse=True)
    return valid


def _find_clips_mock(
    video: VideoCandidate,
    cues: list[SubtitleCue],
    output_lang: str,
    config: dict[str, Any],
) -> list[ClipPlan]:
    """Детермінований офлайн-режим для тестів без витрати токенів Gemini API."""
    min_dur = float(config.get("pipeline", {}).get("min_clip_duration_sec", 20))
    target_dur = min(30.0, float(config.get("pipeline", {}).get("max_clip_duration_sec", 50)))
    target_dur = max(min_dur, target_dur)

    start = cues[0].start if cues else 0.0
    if video.duration_sec and video.duration_sec > target_dur + 10:
        start = min(start, max(0.0, video.duration_sec - target_dur - 1))
    end = start + target_dur
    if video.duration_sec:
        end = min(end, float(video.duration_sec))

    if output_lang.startswith("en"):
        hook = "Wait for his reaction..."
        title = f"{video.channel_name}'s wildest moment caught on stream #Shorts"
        desc = (
            f"Insane viral highlight from {video.channel_name}!\n"
            f"#Shorts #{video.channel_name.replace(' ', '')} #ViralClips #FunnyMoments"
        )
        tags = ["Shorts", video.channel_name, "FunnyMoments", "StreamHighlights", "ViralClips"]
    else:
        hook = "Додивись до кінця — це розрив..."
        title = f"Найсмішніший момент зі стріму {video.channel_name} #Shorts"
        desc = f"Топ-хайлайт каналу {video.channel_name}! #Shorts #Clips #Highlights"
        tags = ["Shorts", video.channel_name, "Highlights", "Funny", "Stream"]

    return [
        ClipPlan(
            start=round(start, 2),
            end=round(end, 2),
            hook_text=hook,
            title=title[:95],
            description=desc,
            tags=tags,
            viral_score=9,
            reason="Mock viral highlight for dry-run verification",
            language=output_lang,
        )
    ]


def find_viral_clips(
    video: VideoCandidate,
    cues: list[SubtitleCue],
    detected_sub_lang: str,
    audio_peaks: list[dict[str, Any]],
    config: dict[str, Any],
    use_mock: bool = False,
) -> list[ClipPlan]:
    """
    Аналізує транскрипт субтитрів (та аудіо-піки) через Gemini Interactions API
    і повертає 1–2 найкращих вірусних фрагменти тривалістю 20–50 секунд.
    """
    output_lang = resolve_output_language(video, detected_sub_lang, config)

    if use_mock:
        logger.info("🧪 Використовується mock-режим пошуку моментів (без виклику Gemini API).")
        return _find_clips_mock(video, cues, output_lang, config)

    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("Не задано змінну середовища GEMINI_API_KEY.")

    if not cues:
        logger.warning("Немає субтитрів для аналізу відео %s.", video.video_id)
        return []

    from google import genai  # Імпортуємо ліниво, щоб mock/unit-тести працювали без ключа

    gemini_cfg = config.get("gemini", {})
    pipeline_cfg = config.get("pipeline", {})
    retries_cfg = config.get("retries", {})

    primary_model = str(gemini_cfg.get("model", "gemini-3.5-flash-lite"))
    fallback_model = str(gemini_cfg.get("fallback_model", "gemini-4-hydrogen"))
    max_chars = int(gemini_cfg.get("max_transcript_chars", 180000))
    temperature = float(gemini_cfg.get("temperature", 0.4))
    timeout_sec = int(gemini_cfg.get("timeout_sec", 60))
    max_clips = int(pipeline_cfg.get("max_clips_per_video", 2))
    min_dur = int(pipeline_cfg.get("min_clip_duration_sec", 20))
    max_dur = int(pipeline_cfg.get("max_clip_duration_sec", 50))
    max_attempts = min(2, int(retries_cfg.get("max_attempts", 2)))
    base_delay = int(retries_cfg.get("base_delay_sec", 5))

    transcript_text = compact_transcript_for_llm(cues, max_chars=max_chars)
    peaks_section = (
        json.dumps(audio_peaks, ensure_ascii=False)
        if audio_peaks
        else "No audio peaks provided (rely purely on transcript energy, punchlines, and reactions)."
    )

    if output_lang.startswith("en"):
        lang_instruction = (
            "STRICT LANGUAGE RULE: The output language is American English (en-US). "
            "Every single field (hook_text, title, description, tags) MUST be written strictly in natural, "
            "high-retention US English suitable for American YouTube Shorts viewers."
        )
    else:
        lang_instruction = (
            f"LANGUAGE RULE: Write hook_text, title, description, and tags in '{output_lang}' "
            "matching the creator's original audience language."
        )

    system_instruction = (
        "You are an elite YouTube Shorts viral producer and stream clipper. "
        "Your job is to scan timestamped video/stream transcripts and pick the 1 to 2 funniest, "
        "most emotional, chaotic, or high-retention standalone moments.\n"
        f"- Each clip MUST be between {min_dur} and {max_dur} seconds long.\n"
        "- Pick complete narrative arcs: setup -> escalation -> punchline/reaction (never cut mid-sentence).\n"
        "- Avoid sponsor reads, slow intros, or dead silence.\n"
        "- hook_text: ultra-short curiosity hook for the top of the video (3-7 words, max 45 chars).\n"
        "- title: punchy Shorts title under 85 chars with #Shorts.\n"
        f"- {lang_instruction}"
    )

    user_prompt = (
        f"Creator: {video.channel_name}\n"
        f"Source Title: {video.title}\n"
        f"Content Type: {video.content_type}\n"
        f"Total Duration (sec): {video.duration_sec or 'unknown'}\n"
        f"Max Clips To Return: {max_clips}\n"
        f"Loudest Audio / Hype Peaks: {peaks_section}\n\n"
        f"TIMESTAMPED TRANSCRIPT:\n{transcript_text}"
    )

    client = genai.Client(api_key=api_key, http_options={"timeout": timeout_sec * 1000})
    models_to_try = [primary_model]
    if fallback_model and fallback_model != primary_model:
        models_to_try.append(fallback_model)

    last_error: Exception | None = None
    for model_name in models_to_try:
        for attempt in range(1, max_attempts + 1):
            try:
                logger.info(
                    "🤖 Аналіз субтитрів через Gemini (%s, спроба %d/%d)...",
                    model_name,
                    attempt,
                    max_attempts,
                )
                interaction = client.interactions.create(
                    model=model_name,
                    system_instruction=system_instruction,
                    input=user_prompt,
                    generation_config={"temperature": temperature},
                    response_format={
                        "type": "text",
                        "mime_type": "application/json",
                        "schema": CLIPS_RESPONSE_SCHEMA,
                    },
                    store=False,
                )
                raw_text = (interaction.output_text or "").strip()
                if not raw_text:
                    raise ValueError("Gemini повернув порожню відповідь.")

                parsed = json.loads(raw_text)
                raw_clips = parsed.get("clips", [])
                clips = _validate_and_normalize_clips(raw_clips, video, output_lang, config)
                logger.info(
                    "   Gemini обрав %d валідних вірусних кліпів (мова метаданих: %s).",
                    len(clips),
                    output_lang,
                )
                for idx_c, c in enumerate(clips, start=1):
                    logger.info(
                        "   Кліп #%d: %s–%s | Хук: «%s» | Заголовок: %s",
                        idx_c,
                        format_mmss(c.start),
                        format_mmss(c.end),
                        c.hook_text,
                        c.title,
                    )
                return clips
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                err_str = str(exc)
                # На 503/429 швидко перемикаємося на резервну модель після 1 короткої паузи
                transient = any(code in err_str for code in ("429", "500", "502", "503", "504", "RESOURCE_EXHAUSTED", "UNAVAILABLE", "Timeout"))
                if transient and attempt < max_attempts:
                    delay = min(15, base_delay * attempt)
                    logger.warning(
                        "Тимчасова помилка Gemini (%s). Повтор через %dс...",
                        err_str[:160],
                        delay,
                    )
                    time.sleep(delay)
                    continue
                logger.warning("Помилка моделі %s: %s", model_name, err_str[:220])
                break

    raise RuntimeError(f"Не вдалося проаналізувати транскрипт через Gemini API: {last_error}")
