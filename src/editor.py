from __future__ import annotations

import logging
import subprocess
from pathlib import Path
from typing import Any

from src.config_loader import yt_dlp_common_args
from src.models import ClipPlan, RenderedClip, SubtitleCue, VideoCandidate

logger = logging.getLogger("clips_autopilot.editor")


def _format_ass_time(seconds: float) -> str:
    """Форматує секунди у формат ASS (H:MM:SS.cc)."""
    total_cs = max(0, int(round(seconds * 100)))
    hours, rem = divmod(total_cs, 360000)
    minutes, rem = divmod(rem, 6000)
    secs, cs = divmod(rem, 100)
    return f"{hours}:{minutes:02d}:{secs:02d}.{cs:02d}"


def _escape_ass_text(text: str) -> str:
    cleaned = text.replace("\\", "\\\\").replace("{", "(").replace("}", ")")
    cleaned = cleaned.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\\N")
    return cleaned.strip()


def _wrap_hook_lines(text: str, max_line_chars: int = 24) -> str:
    words = text.split()
    if not words:
        return ""
    lines: list[str] = []
    cur = words[0]
    for word in words[1:]:
        if len(cur) + 1 + len(word) <= max_line_chars:
            cur = f"{cur} {word}"
        else:
            lines.append(cur)
            cur = word
    lines.append(cur)
    return "\\N".join(lines[:2])


def build_clip_subtitle_chunks(
    cues: list[SubtitleCue],
    clip_start: float,
    clip_end: float,
    max_words: int = 4,
) -> list[SubtitleCue]:
    """
    Вирізає субтитри в межах [clip_start, clip_end], зміщує до 0.0с
    та розбиває довгі репліки на динамічні блоки по 2–4 слова для Shorts.
    """
    chunks: list[SubtitleCue] = []
    clip_dur = max(0.1, clip_end - clip_start)

    for cue in cues:
        if cue.end <= clip_start or cue.start >= clip_end:
            continue
        rel_start = max(0.0, cue.start - clip_start)
        rel_end = min(clip_dur, cue.end - clip_start)
        if rel_end - rel_start < 0.15:
            continue

        words = cue.text.split()
        if not words:
            continue

        if len(words) <= max_words:
            chunks.append(SubtitleCue(start=round(rel_start, 2), end=round(rel_end, 2), text=" ".join(words)))
            continue

        num_groups = (len(words) + max_words - 1) // max_words
        span = (rel_end - rel_start) / num_groups
        for idx in range(num_groups):
            g_words = words[idx * max_words : (idx + 1) * max_words]
            g_start = rel_start + idx * span
            g_end = min(clip_dur, g_start + span)
            if g_end - g_start >= 0.12:
                chunks.append(
                    SubtitleCue(
                        start=round(g_start, 2),
                        end=round(g_end, 2),
                        text=" ".join(g_words),
                    )
                )

    return chunks


def generate_ass_overlays(
    ass_path: Path,
    clip_duration: float,
    hook_text: str,
    caption_chunks: list[SubtitleCue],
    config: dict[str, Any],
) -> Path:
    """
    Генерує ASS-файл з:
    1) верхнім хуком (Hook),
    2) динамічними субтитрами по центру/знизу (Caption),
    3) ненав'язливою партнерською плашкою в кінці ролика (AffiliateCTA), якщо affiliate.enabled = true.
    """
    ed = config.get("editor", {})
    aff = config.get("affiliate", {})

    width = int(ed.get("width", 1080))
    height = int(ed.get("height", 1920))
    font_name = str(ed.get("font_name", "DejaVu Sans"))
    hook_size = int(ed.get("hook_font_size", 58))
    caption_size = int(ed.get("caption_font_size", 64))

    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {width}
PlayResY: {height}
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Hook,{font_name},{hook_size},&H00FFFFFF,&H0000FFFF,&H00141026,&H96141026,-1,0,0,0,100,100,0,0,3,16,0,8,65,65,160,1
Style: Caption,{font_name},{caption_size},&H0000F2FF,&H00FFFFFF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,6,3,2,70,70,420,1
Style: AffiliateCTA,{font_name},38,&H00FFFFFF,&H00FFFFFF,&H001E1633,&HA81E1633,-1,0,0,0,100,100,0,0,3,14,0,2,70,70,225,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""

    events: list[str] = []

    # 1. Верхній хук протягом усього ролика (із плавною появою)
    if hook_text:
        wrapped_hook = _wrap_hook_lines(_escape_ass_text(hook_text))
        events.append(
            f"Dialogue: 2,{_format_ass_time(0.0)},{_format_ass_time(clip_duration)},"
            f"Hook,,0,0,0,,{{\\fad(180,250)}}{wrapped_hook}"
        )

    # 2. Динамічні субтитри (поп-ефект масштабу на кожен короткий блок)
    for chunk in caption_chunks:
        text = _escape_ass_text(chunk.text.upper())
        if not text:
            continue
        events.append(
            f"Dialogue: 1,{_format_ass_time(chunk.start)},{_format_ass_time(chunk.end)},"
            f"Caption,,0,0,0,,{{\\t(0,70,\\fscx108\\fscy108)\\t(70,150,\\fscx100\\fscy100)}}{text}"
        )

    # 3. Ненав'язлива партнерська плашка на останні N секунд
    if aff.get("enabled", False) and str(aff.get("cta_text", "")).strip():
        cta_dur = min(float(aff.get("cta_duration_sec", 5)), max(2.0, clip_duration * 0.35))
        cta_start = max(0.0, clip_duration - cta_dur)
        cta_text = _escape_ass_text(str(aff["cta_text"]).strip())
        events.append(
            f"Dialogue: 3,{_format_ass_time(cta_start)},{_format_ass_time(clip_duration)},"
            f"AffiliateCTA,,0,0,0,,{{\\fad(250,200)}}{cta_text}"
        )

    ass_path.write_text(header + "\n".join(events) + "\n", encoding="utf-8")
    return ass_path


def download_video_segment(
    video: VideoCandidate,
    start_sec: float,
    end_sec: float,
    dest_dir: Path,
    clip_index: int,
    timeout_sec: int = 180,
    config: dict[str, Any] | None = None,
) -> Path:
    """
    Скачує через yt-dlp + FFmpeg ТІЛЬКИ потрібний фрагмент відео за таймкодами,
    щоб не завантажувати 5-годинні стріми цілком.
    """
    dest_dir.mkdir(parents=True, exist_ok=True)
    out_template = str(dest_dir / f"raw_{video.video_id}_clip{clip_index}.%(ext)s")
    section = f"*{start_sec:.2f}-{end_sec:.2f}"

    format_candidates = [
        "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/best[height<=1080][ext=mp4]/best",
        "best[height<=720][ext=mp4]/best[height<=720]/best",
    ]
    last_stderr = ""
    for fmt_idx, fmt in enumerate(format_candidates, start=1):
        cmd = [
            "yt-dlp",
            *yt_dlp_common_args(config),
            "--download-sections",
            section,
            "--force-keyframes-at-cuts",
            "-f",
            fmt,
            "--merge-output-format",
            "mp4",
            "-o",
            out_template,
            video.url,
        ]
        logger.info(
            "✂️ Завантаження лише фрагмента %s (%.1fс–%.1fс, профіль %d/%d)...",
            video.video_id,
            start_sec,
            end_sec,
            fmt_idx,
            len(format_candidates),
        )
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_sec,
            check=False,
        )
        if proc.returncode == 0:
            break
        last_stderr = proc.stderr[-300:]
        logger.warning("Повтор завантаження фрагмента іншим форматом: %s", last_stderr.splitlines()[-1] if last_stderr else "error")
    else:
        raise RuntimeError(
            f"yt-dlp не зміг завантажити фрагмент {section}: {last_stderr}"
        )

    candidates = sorted(dest_dir.glob(f"raw_{video.video_id}_clip{clip_index}.*"))
    media = [p for p in candidates if p.suffix.lower() in {".mp4", ".mkv", ".webm", ".mov"}]
    if not media:
        raise RuntimeError(f"Завантажений фрагмент не знайдено у {dest_dir}.")
    return media[0]


def probe_media_duration(media_path: Path) -> float:
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        str(media_path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False)
    try:
        return round(float(proc.stdout.strip()), 2)
    except ValueError:
        return 0.0


def _build_filter_complex(ass_filename: str, config: dict[str, Any]) -> str:
    ed = config.get("editor", {})
    width = int(ed.get("width", 1080))
    height = int(ed.get("height", 1920))
    layout = str(ed.get("layout_mode", "blur_bg")).lower()
    blur_sigma = int(ed.get("blur_sigma", 28))
    dynamic_zoom = bool(ed.get("dynamic_zoom_enabled", True))
    zoom_strength = float(ed.get("dynamic_zoom_strength", 0.06))
    color_enhance = bool(ed.get("color_enhance", True))

    color_fx = ",eq=contrast=1.04:saturation=1.10" if color_enhance else ""

    if layout == "split":
        half_h = (height - 8) // 2
        bottom_crop = str(ed.get("split_bottom_crop", "bottom_right")).lower()
        if bottom_crop == "bottom_right":
            b_x = "iw-ow"
            b_y = "ih-oh"
        elif bottom_crop == "bottom_left":
            b_x = "0"
            b_y = "ih-oh"
        else:
            b_x = "(iw-ow)/2"
            b_y = "(ih-oh)/2"

        return (
            f"[0:v]split=2[top_src][bot_src];"
            f"[top_src]scale={width}:{half_h}:force_original_aspect_ratio=increase,"
            f"crop={width}:{half_h}{color_fx}[top];"
            f"[bot_src]scale=iw*1.35:ih*1.35,scale={width}:{half_h}:force_original_aspect_ratio=increase,"
            f"crop={width}:{half_h}:{b_x}:{b_y}{color_fx}[bot];"
            f"color=c=#141026:s={width}x8[sep];"
            f"[top][sep][bot]vstack=inputs=3,setsar=1,ass={ass_filename}[vout]"
        )

    # Стандартний режим blur_bg: розмитий фон 9:16 + чіткий основний кадр по центру з легкою динамікою
    # Розмиваємо фон у 1/4 роздільної здатності і масштабуємо назад — візуально ідентично, але в 5-8x швидше на CPU GitHub Actions
    bg_w = max(180, (width // 4) - ((width // 4) % 2))
    bg_h = max(320, (height // 4) - ((height // 4) % 2))
    scaled_sigma = max(4.0, round(blur_sigma / 3.5, 1))

    if dynamic_zoom:
        scale_w = int(round(width * (1.0 + max(0.02, zoom_strength))))
        # Робимо ширину парною для кодека H.264
        scale_w += scale_w % 2
        fg_chain = (
            f"scale={scale_w}:-2:flags=lanczos,"
            f"crop={width}:ih:'(iw-ow)/2 + sin(t*0.75)*((iw-ow)/2.5)':0"
            f"{color_fx}"
        )
    else:
        fg_chain = f"scale={width}:-2:flags=lanczos{color_fx}"

    return (
        f"[0:v]split=2[bg_src][fg_src];"
        f"[bg_src]scale={bg_w}:{bg_h}:force_original_aspect_ratio=increase,"
        f"crop={bg_w}:{bg_h},gblur=sigma={scaled_sigma},"
        f"scale={width}:{height}:flags=bilinear,eq=brightness=-0.12:saturation=1.12[bg];"
        f"[fg_src]{fg_chain}[fg];"
        f"[bg][fg]overlay=(W-w)/2:(H-h)/2:shortest=1,setsar=1,ass={ass_filename}[vout]"
    )


def render_vertical_short(
    source_clip_path: Path,
    video: VideoCandidate,
    clip_plan: ClipPlan,
    cues: list[SubtitleCue],
    clip_index: int,
    work_dir: Path,
    output_dir: Path,
    config: dict[str, Any],
    actual_segment_start: float | None = None,
) -> RenderedClip:
    """
    Монтує вертикальний YouTube Short 9:16 (1080x1920) з розмитим фоном/сплітом,
    динамічними субтитрами, хуком зверху, легким зумом і партнерським CTA.
    """
    ed = config.get("editor", {})
    timeout_sec = int(config.get("timeouts", {}).get("ffmpeg_render_sec", 240))

    clip_work_dir = work_dir / f"render_{video.video_id}_clip{clip_index}"
    clip_work_dir.mkdir(parents=True, exist_ok=True)
    output_dir.mkdir(parents=True, exist_ok=True)

    probed_dur = probe_media_duration(source_clip_path)
    target_dur = clip_plan.duration_sec
    effective_dur = min(probed_dur, target_dur) if probed_dur > 1.0 else target_dur

    sub_start = clip_plan.start if actual_segment_start is None else actual_segment_start
    sub_end = sub_start + effective_dur
    chunks = build_clip_subtitle_chunks(
        cues=cues,
        clip_start=sub_start,
        clip_end=sub_end,
        max_words=int(ed.get("caption_max_words", 4)),
    )

    ass_filename = "overlays.ass"
    ass_path = clip_work_dir / ass_filename
    generate_ass_overlays(
        ass_path=ass_path,
        clip_duration=effective_dur,
        hook_text=clip_plan.hook_text,
        caption_chunks=chunks,
        config=config,
    )

    safe_channel = "".join(ch if ch.isalnum() else "_" for ch in video.channel_name)[:24].strip("_")
    out_file = output_dir / f"{safe_channel}_{video.video_id}_clip{clip_index}.mp4"

    filter_complex = _build_filter_complex(ass_filename, config)
    fps = int(ed.get("fps", 30))
    crf = str(ed.get("video_crf", 22))
    preset = str(ed.get("video_preset", "fast"))
    audio_bitrate = str(ed.get("audio_bitrate", "192k"))
    normalize_audio = bool(ed.get("normalize_audio", True))

    cmd = [
        "ffmpeg",
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(source_clip_path.resolve()),
        "-t",
        f"{effective_dur:.2f}",
        "-filter_complex",
        filter_complex,
        "-map",
        "[vout]",
        "-map",
        "0:a?",
        "-r",
        str(fps),
        "-c:v",
        "libx264",
        "-preset",
        preset,
        "-crf",
        crf,
        "-pix_fmt",
        "yuv420p",
    ]
    if normalize_audio:
        cmd.extend(["-af", "loudnorm=I=-14:TP=-1.5:LRA=11"])
    cmd.extend(
        [
            "-c:a",
            "aac",
            "-b:a",
            audio_bitrate,
            "-movflags",
            "+faststart",
            str(out_file.resolve()),
        ]
    )

    logger.info(
        "🎬 Рендеринг вертикального Short 9:16 (%s, режим=%s, тривалість=%.1fс)...",
        out_file.name,
        ed.get("layout_mode", "blur_bg"),
        effective_dur,
    )
    # Запускаємо з cwd=clip_work_dir, щоб відносний шлях ass=overlays.ass бездоганно працював на Windows та Linux
    proc = subprocess.run(
        cmd,
        cwd=str(clip_work_dir),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_sec,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"Помилка FFmpeg під час рендерингу: {proc.stderr[-500:]}")

    if not out_file.exists() or out_file.stat().st_size < 10_000:
        raise RuntimeError(f"Зрендерений файл занадто малий або відсутній: {out_file}")

    final_dur = probe_media_duration(out_file) or effective_dur
    logger.info(
        "   Готово: %s (%.1f МБ, %.1fс).",
        out_file.name,
        out_file.stat().st_size / (1024 * 1024),
        final_dur,
    )
    return RenderedClip(
        video_id=video.video_id,
        channel_name=video.channel_name,
        source_title=video.title,
        clip_index=clip_index,
        file_path=out_file,
        duration_sec=final_dur,
        plan=clip_plan,
    )


def cut_and_render_clip(
    video: VideoCandidate,
    clip_plan: ClipPlan,
    cues: list[SubtitleCue],
    clip_index: int,
    work_dir: Path,
    output_dir: Path,
    config: dict[str, Any],
) -> RenderedClip:
    """Повний цикл для одного кліпу: точкове завантаження фрагмента + вертикальний монтаж 9:16."""
    pad = float(config.get("pipeline", {}).get("clip_padding_sec", 0.5))
    dl_timeout = int(config.get("timeouts", {}).get("download_clip_sec", 180))

    dl_start = max(0.0, clip_plan.start - pad)
    dl_end = clip_plan.end + pad
    if video.duration_sec:
        dl_end = min(dl_end, float(video.duration_sec))

    seg_dir = work_dir / f"seg_{video.video_id}_clip{clip_index}"
    raw_segment = download_video_segment(
        video=video,
        start_sec=dl_start,
        end_sec=dl_end,
        dest_dir=seg_dir,
        clip_index=clip_index,
        timeout_sec=dl_timeout,
        config=config,
    )
    return render_vertical_short(
        source_clip_path=raw_segment,
        video=video,
        clip_plan=clip_plan,
        cues=cues,
        clip_index=clip_index,
        work_dir=work_dir,
        output_dir=output_dir,
        config=config,
        actual_segment_start=dl_start,
    )
