from __future__ import annotations

import argparse
import logging
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from src.config_loader import (
    ROOT_DIR,
    load_channels,
    load_config,
    load_env,
    load_processed_db,
    parse_bool_env,
    save_processed_db,
    setup_logging,
)
from src.editor import cut_and_render_clip
from src.finder import (
    analyze_audio_peaks_lightweight,
    download_subtitles_only,
    find_viral_clips,
)
from src.models import UploadResult, VideoCandidate
from src.notifier import NtfyNotifier
from src.scout import _enrich_candidate_metadata, scout_fresh_videos
from src.uploader import PERMANENT_ERROR_REASONS, upload_short

logger = logging.getLogger("clips_autopilot.main")


def _build_single_video_candidate(video_url: str, timeout_sec: int) -> VideoCandidate:
    vid = video_url.split("v=")[-1].split("&")[0].split("/")[-1][:11]
    base = VideoCandidate(
        video_id=vid,
        url=video_url,
        title="Manual URL Target",
        channel_name="Manual",
        channel_language="en",
        target_region="US",
        content_type="video",
        source_method="manual",
    )
    enriched, reason = _enrich_candidate_metadata(base, timeout_sec)
    if enriched is None:
        raise RuntimeError(f"Не вдалося отримати метадані для {video_url}: {reason}")
    return enriched


def _record_processed(
    db: dict[str, Any],
    video: VideoCandidate,
    status: str,
    results: list[UploadResult],
) -> None:
    db["processed"][video.video_id] = {
        "channel": video.channel_name,
        "title": video.title,
        "url": video.url,
        "content_type": video.content_type,
        "processed_at": datetime.now(timezone.utc).isoformat(),
        "status": status,
        "clips": [
            {
                "clip_index": r.clip_index,
                "start": r.start_sec,
                "end": r.end_sec,
                "hook_text": r.hook_text,
                "title": r.clip_title,
                "status": r.status,
                "youtube_video_id": r.youtube_video_id,
                "shorts_url": r.shorts_url,
            }
            for r in results
        ],
    }


def run_pipeline(
    dry_run: bool = False,
    max_videos: int | None = None,
    channel_filter: str | None = None,
    single_video_url: str | None = None,
    mock_gemini: bool = False,
) -> int:
    load_env()
    setup_logging()
    config = load_config()
    notifier = NtfyNotifier()

    pipeline_cfg = config.get("pipeline", {})
    max_videos_run = max_videos or int(pipeline_cfg.get("max_videos_per_run", 1))
    work_dir = ROOT_DIR / str(pipeline_cfg.get("work_dir", "output/tmp"))
    output_dir = ROOT_DIR / str(pipeline_cfg.get("output_dir", "output/rendered"))
    work_dir.mkdir(parents=True, exist_ok=True)
    output_dir.mkdir(parents=True, exist_ok=True)

    processed_db = load_processed_db()
    channels = load_channels(channel_filter=channel_filter)

    logger.info(
        "🚀 Старт Clips Autopilot | Режим: %s | Макс. відео за запуск: %d",
        "DRY_RUN (тест без публікації)" if dry_run else "ПРОДАКШН",
        max_videos_run,
    )

    if single_video_url:
        candidates = [
            _build_single_video_candidate(
                single_video_url,
                timeout_sec=int(config.get("timeouts", {}).get("scout_cmd_sec", 45)),
            )
        ]
        scanned_channels = 1
    else:
        if not channels:
            logger.warning("У channels.json не знайдено активних каналів.")
            return 0
        candidates = scout_fresh_videos(channels, processed_db, config)
        scanned_channels = len(channels)

    logger.info("📋 Загалом знайдено свіжих кандидатів: %d", len(candidates))

    all_results: list[UploadResult] = []
    videos_processed_successfully = 0
    fatal_abort = False

    for candidate in candidates:
        if videos_processed_successfully >= max_videos_run or fatal_abort:
            break

        logger.info(
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "🎯 Обробка: [%s] %s (%s)",
            candidate.channel_name,
            candidate.title,
            candidate.video_id,
        )

        cues, detected_lang = download_subtitles_only(
            candidate,
            work_dir=work_dir,
            timeout_sec=int(config.get("timeouts", {}).get("subtitles_cmd_sec", 90)),
            config=config,
        )
        if not cues:
            logger.warning("⏭️ Пропуск %s: субтитри відсутні.", candidate.video_id)
            if not dry_run:
                _record_processed(processed_db, candidate, "skipped_no_subs", [])
                save_processed_db(processed_db)
            continue

        audio_peaks = analyze_audio_peaks_lightweight(candidate, work_dir, config)

        try:
            clip_plans = find_viral_clips(
                video=candidate,
                cues=cues,
                detected_sub_lang=detected_lang,
                audio_peaks=audio_peaks,
                config=config,
                use_mock=mock_gemini,
            )
        except Exception as exc:  # noqa: BLE001
            logger.error("❌ Помилка етапу пошуку моментів (Gemini): %s", exc)
            notifier.send_critical_alert("gemini_error", str(exc)[:350])
            fatal_abort = True
            break

        if not clip_plans:
            logger.warning("⏭️ Gemini не знайшов гідних кліпів у %s.", candidate.video_id)
            if not dry_run:
                _record_processed(processed_db, candidate, "skipped_no_clips", [])
                save_processed_db(processed_db)
            continue

        video_results: list[UploadResult] = []
        for idx, plan in enumerate(clip_plans, start=1):
            try:
                rendered = cut_and_render_clip(
                    video=candidate,
                    clip_plan=plan,
                    cues=cues,
                    clip_index=idx,
                    work_dir=work_dir,
                    output_dir=output_dir,
                    config=config,
                )
            except Exception as exc:  # noqa: BLE001
                logger.error("❌ Помилка монтажу кліпу #%d (%s): %s", idx, candidate.video_id, exc)
                video_results.append(
                    UploadResult(
                        video_id=candidate.video_id,
                        channel_name=candidate.channel_name,
                        source_title=candidate.title,
                        clip_index=idx,
                        status="failed",
                        hook_text=plan.hook_text,
                        clip_title=plan.title,
                        start_sec=plan.start,
                        end_sec=plan.end,
                        error_code="render_error",
                        error_message=str(exc)[:280],
                        dry_run=dry_run,
                    )
                )
                continue

            upload_res = upload_short(
                clip=rendered,
                config=config,
                notifier=notifier,
                dry_run=dry_run,
            )
            video_results.append(upload_res)

            if upload_res.error_code in PERMANENT_ERROR_REASONS or upload_res.error_code == "missing_secrets":
                fatal_abort = True
                break

        all_results.extend(video_results)
        has_success = any(r.status in {"uploaded", "dry_run"} for r in video_results)
        if has_success:
            videos_processed_successfully += 1

        should_save = (not dry_run) or bool(pipeline_cfg.get("save_processed_on_dry_run", False))
        if should_save and not fatal_abort:
            final_status = "uploaded" if any(r.status == "uploaded" for r in video_results) else (
                "dry_run" if dry_run else "failed"
            )
            _record_processed(processed_db, candidate, final_status, video_results)
            save_processed_db(processed_db)

    # Прибираємо тимчасові сегменти/субтитри, залишаючи фінальні рендери в output/rendered
    shutil.rmtree(work_dir, ignore_errors=True)

    notifier.send_run_report(
        results=all_results,
        dry_run=dry_run,
        scanned_channels=scanned_channels,
        found_candidates=len(candidates),
    )

    logger.info(
        "🏁 Завершено. Створено/оброблено кліпів: %d | Фатальна зупинка: %s",
        len(all_results),
        "Так" if fatal_abort else "Ні",
    )
    return 1 if fatal_abort else 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Автономний пайплайн нарізки та публікації YouTube Shorts."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=parse_bool_env("DRY_RUN", False),
        help="Рендерити кліпи і надіслати звіт у ntfy.sh без виклику YouTube videos.insert.",
    )
    parser.add_argument(
        "--max-videos",
        type=int,
        default=None,
        help="Максимальна кількість вихідних відео за один запуск.",
    )
    parser.add_argument(
        "--channel",
        type=str,
        default=None,
        help="Фільтр за назвою або handle каналу (напр. IShowSpeed).",
    )
    parser.add_argument(
        "--video-url",
        type=str,
        default=None,
        help="Примусово обробити конкретне відео за URL (зручно для тестів).",
    )
    parser.add_argument(
        "--mock-gemini",
        action="store_true",
        default=False,
        help="Використовувати локальну заглушку замість Gemini API (для офлайн DRY_RUN тестів).",
    )
    return parser.parse_args(argv)


if __name__ == "__main__":
    args = parse_args()
    sys.exit(
        run_pipeline(
            dry_run=args.dry_run,
            max_videos=args.max_videos,
            channel_filter=args.channel,
            single_video_url=args.video_url,
            mock_gemini=args.mock_gemini,
        )
    )
