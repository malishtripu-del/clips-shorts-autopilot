from __future__ import annotations

import json
import logging
import os
import random
import time
from typing import Any

from src.models import RenderedClip, UploadResult
from src.notifier import NtfyNotifier

logger = logging.getLogger("clips_autopilot.uploader")

YOUTUBE_UPLOAD_SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]
OAUTH_TOKEN_URI = "https://oauth2.googleapis.com/token"
PERMANENT_ERROR_REASONS = {
    "quotaExceeded",
    "uploadLimitExceeded",
    "invalid_grant",
    "unauthorized_client",
    "access_denied",
    "accountSuspended",
    "youtubeSignupRequired",
}


class PermanentUploadError(RuntimeError):
    """Постійна помилка, яку не можна виправити повторною спробою."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def build_final_metadata(clip: RenderedClip, config: dict[str, Any]) -> dict[str, Any]:
    """Збирає фінальні метадані Shorts + додає ненав'язливий affiliate-футер."""
    yt_cfg = config.get("youtube", {})
    aff_cfg = config.get("affiliate", {})

    title = clip.plan.title.strip()
    if "#shorts" not in title.lower():
        title = f"{title[:90].rstrip()} #Shorts"
    title = title[:100]

    description = clip.plan.description.strip()
    if "#shorts" not in description.lower():
        description = f"{description}\n#Shorts"

    if aff_cfg.get("enabled", False):
        bio_url = str(aff_cfg.get("bio_url", "")).strip()
        footer_tpl = str(aff_cfg.get("description_footer", ""))
        if footer_tpl:
            footer = footer_tpl.format(bio_url=bio_url)
            description = f"{description}{footer}"

    description = description[:4950]

    merged_tags: list[str] = []
    seen: set[str] = set()
    for tag in [*clip.plan.tags, *yt_cfg.get("default_tags", [])]:
        clean = str(tag).strip().lstrip("#")
        if clean and clean.lower() not in seen:
            seen.add(clean.lower())
            merged_tags.append(clean)

    # YouTube обмежує сумарну довжину тегів ~500 символами
    final_tags: list[str] = []
    total_chars = 0
    for tag in merged_tags:
        if total_chars + len(tag) + 2 > 460:
            break
        final_tags.append(tag)
        total_chars += len(tag) + 2

    lang_code = clip.plan.language.split("-")[0] if clip.plan.language else "en"

    return {
        "snippet": {
            "title": title,
            "description": description,
            "tags": final_tags,
            "categoryId": str(yt_cfg.get("category_id", "24")),
            "defaultLanguage": lang_code,
            "defaultAudioLanguage": clip.plan.language or "en-US",
        },
        "status": {
            "privacyStatus": str(yt_cfg.get("privacy_status", "public")),
            "selfDeclaredMadeForKids": bool(yt_cfg.get("made_for_kids", False)),
        },
    }


def _classify_upload_exception(exc: Exception, transient_codes: set[int]) -> tuple[bool, str, str]:
    """
    Класифікує помилку YouTube API / OAuth:
    Повертає (is_transient, error_code, human_details).
    """
    err_text = str(exc)

    # Помилки OAuth refresh (google.auth.exceptions.RefreshError)
    for perm in PERMANENT_ERROR_REASONS:
        if perm.lower() in err_text.lower():
            return False, perm, err_text

    # Помилки googleapiclient.errors.HttpError
    resp = getattr(exc, "resp", None)
    status_code = getattr(resp, "status", None)
    content = getattr(exc, "content", b"")

    reason = ""
    if content:
        try:
            decoded = content.decode("utf-8", errors="replace") if isinstance(content, bytes) else str(content)
            payload = json.loads(decoded)
            errors = payload.get("error", {}).get("errors", [])
            if errors:
                reason = str(errors[0].get("reason") or "")
            if not reason:
                reason = str(payload.get("error", {}).get("status") or "")
        except Exception:  # noqa: BLE001
            pass

    if reason in PERMANENT_ERROR_REASONS:
        return False, reason, err_text

    if status_code in transient_codes:
        return True, f"HTTP_{status_code}", err_text

    if status_code in {400, 401, 403, 404}:
        return False, reason or f"HTTP_{status_code}", err_text

    if isinstance(exc, (TimeoutError, ConnectionError, BrokenPipeError, OSError)):
        return True, type(exc).__name__, err_text

    return False, reason or type(exc).__name__, err_text


def _build_youtube_service():
    """Створює клієнт YouTube Data API v3 через OAuth 2.0 refresh_token (без Playwright і куків)."""
    client_id = os.getenv("YOUTUBE_CLIENT_ID", "").strip()
    client_secret = os.getenv("YOUTUBE_CLIENT_SECRET", "").strip()
    refresh_token = os.getenv("YOUTUBE_REFRESH_TOKEN", "").strip()

    missing = [
        name
        for name, val in (
            ("YOUTUBE_CLIENT_ID", client_id),
            ("YOUTUBE_CLIENT_SECRET", client_secret),
            ("YOUTUBE_REFRESH_TOKEN", refresh_token),
        )
        if not val
    ]
    if missing:
        raise PermanentUploadError(
            "missing_secrets",
            f"Відсутні змінні середовища для YouTube OAuth 2.0: {', '.join(missing)}",
        )

    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build

    creds = Credentials(
        token=None,
        refresh_token=refresh_token,
        token_uri=OAUTH_TOKEN_URI,
        client_id=client_id,
        client_secret=client_secret,
        scopes=YOUTUBE_UPLOAD_SCOPES,
    )
    creds.refresh(Request())
    return build("youtube", "v3", credentials=creds, cache_discovery=False)


def upload_short(
    clip: RenderedClip,
    config: dict[str, Any],
    notifier: NtfyNotifier,
    dry_run: bool = False,
) -> UploadResult:
    """
    Завантажує зрендерений Short через YouTube Data API v3 із Self-Healing ретраями.
    У режимі DRY_RUN=true ролик залишається локально, а videos.insert не викликається.
    """
    body = build_final_metadata(clip, config)

    if dry_run:
        logger.info(
            "🧪 [DRY RUN] Пропуск videos.insert для '%s' (%s).",
            body["snippet"]["title"],
            clip.file_path.name,
        )
        return UploadResult(
            video_id=clip.video_id,
            channel_name=clip.channel_name,
            source_title=clip.source_title,
            clip_index=clip.clip_index,
            status="dry_run",
            local_file=str(clip.file_path),
            hook_text=clip.plan.hook_text,
            clip_title=body["snippet"]["title"],
            start_sec=clip.plan.start,
            end_sec=clip.plan.end,
            dry_run=True,
        )

    retries_cfg = config.get("retries", {})
    max_attempts = int(retries_cfg.get("max_attempts", 3))
    base_delay = float(retries_cfg.get("base_delay_sec", 5))
    max_delay = float(retries_cfg.get("max_delay_sec", 60))
    transient_codes = set(int(c) for c in retries_cfg.get("transient_http_codes", [429, 500, 502, 503, 504]))

    from googleapiclient.http import MediaFileUpload

    for attempt in range(1, max_attempts + 1):
        try:
            logger.info(
                "📤 Завантаження на YouTube (спроба %d/%d): %s",
                attempt,
                max_attempts,
                body["snippet"]["title"],
            )
            youtube = _build_youtube_service()
            media = MediaFileUpload(
                str(clip.file_path),
                mimetype="video/mp4",
                chunksize=8 * 1024 * 1024,
                resumable=True,
            )
            request = youtube.videos().insert(
                part="snippet,status",
                body=body,
                media_body=media,
            )

            response = None
            while response is None:
                status, response = request.next_chunk()
                if status:
                    logger.info("   Прогрес завантаження: %d%%", int(status.progress() * 100))

            yt_video_id = str(response["id"])
            shorts_url = f"https://youtube.com/shorts/{yt_video_id}"
            logger.info("✅ Успішно опубліковано: %s", shorts_url)
            return UploadResult(
                video_id=clip.video_id,
                channel_name=clip.channel_name,
                source_title=clip.source_title,
                clip_index=clip.clip_index,
                status="uploaded",
                youtube_video_id=yt_video_id,
                shorts_url=shorts_url,
                local_file=str(clip.file_path),
                hook_text=clip.plan.hook_text,
                clip_title=body["snippet"]["title"],
                start_sec=clip.plan.start,
                end_sec=clip.plan.end,
                dry_run=False,
            )

        except PermanentUploadError as perm_exc:
            logger.error("🚨 Постійна помилка завантаження [%s]: %s", perm_exc.code, perm_exc)
            notifier.send_critical_alert(perm_exc.code, str(perm_exc))
            return UploadResult(
                video_id=clip.video_id,
                channel_name=clip.channel_name,
                source_title=clip.source_title,
                clip_index=clip.clip_index,
                status="failed",
                local_file=str(clip.file_path),
                hook_text=clip.plan.hook_text,
                clip_title=body["snippet"]["title"],
                start_sec=clip.plan.start,
                end_sec=clip.plan.end,
                error_code=perm_exc.code,
                error_message=str(perm_exc),
                dry_run=False,
            )

        except Exception as exc:  # noqa: BLE001
            is_transient, err_code, details = _classify_upload_exception(exc, transient_codes)
            if is_transient and attempt < max_attempts:
                delay = min(max_delay, base_delay * (2 ** (attempt - 1))) + random.uniform(0.5, 2.5)
                logger.warning(
                    "♻️ Self-Healing: тимчасова помилка (%s). Повтор через %.1fс...",
                    err_code,
                    delay,
                )
                time.sleep(delay)
                continue

            logger.error("🚨 Завантаження провалено (%s): %s", err_code, details[:300])
            if not is_transient:
                notifier.send_critical_alert(err_code, details[:400])
            return UploadResult(
                video_id=clip.video_id,
                channel_name=clip.channel_name,
                source_title=clip.source_title,
                clip_index=clip.clip_index,
                status="failed",
                local_file=str(clip.file_path),
                hook_text=clip.plan.hook_text,
                clip_title=body["snippet"]["title"],
                start_sec=clip.plan.start,
                end_sec=clip.plan.end,
                error_code=err_code,
                error_message=details[:300],
                dry_run=False,
            )

    return UploadResult(
        video_id=clip.video_id,
        channel_name=clip.channel_name,
        source_title=clip.source_title,
        clip_index=clip.clip_index,
        status="failed",
        error_code="max_retries_exceeded",
        error_message="Вичерпано всі спроби завантаження.",
        dry_run=False,
    )
