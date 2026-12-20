from __future__ import annotations

import logging
import os
import time
from typing import Iterable

import requests

from src.config_loader import format_mmss
from src.models import UploadResult

logger = logging.getLogger("clips_autopilot.notifier")


class NtfyNotifier:
    """Надсилає звіти та критичні сповіщення українською у ntfy.sh."""

    def __init__(
        self,
        topic: str | None = None,
        server_url: str = "https://ntfy.sh",
        timeout_sec: int = 15,
    ) -> None:
        self.topic = (topic if topic is not None else os.getenv("NTFY_TOPIC", "")).strip()
        self.server_url = server_url.rstrip("/")
        self.timeout_sec = timeout_sec

    @property
    def enabled(self) -> bool:
        return bool(self.topic)

    def send(
        self,
        title: str,
        message: str,
        priority: int = 3,
        tags: Iterable[str] | None = None,
        click_url: str | None = None,
    ) -> bool:
        if not self.enabled:
            logger.warning(
                "NTFY_TOPIC не задано — сповіщення пропущено. Заголовок: %s", title
            )
            return False

        # JSON-ендпоінт ntfy.sh нативно підтримує UTF-8/кирилицю в заголовках без помилок Latin-1
        payload: dict[str, object] = {
            "topic": self.topic,
            "title": title,
            "message": message,
            "priority": max(1, min(5, int(priority))),
        }
        if tags:
            payload["tags"] = list(tags)
        if click_url:
            payload["click"] = click_url

        last_err: Exception | None = None
        for attempt in range(1, 4):
            try:
                resp = requests.post(
                    self.server_url,
                    json=payload,
                    timeout=self.timeout_sec,
                )
                if resp.status_code in {429, 500, 502, 503, 504}:
                    raise requests.HTTPError(
                        f"Тимчасова помилка ntfy HTTP {resp.status_code}", response=resp
                    )
                resp.raise_for_status()
                logger.info("Сповіщення ntfy.sh успішно надіслано: %s", title)
                return True
            except Exception as exc:  # noqa: BLE001
                last_err = exc
                if attempt < 3:
                    delay = 2 * attempt
                    logger.warning(
                        "Повторна спроба надсилання в ntfy.sh (%d/3) через %dс: %s",
                        attempt,
                        delay,
                        exc,
                    )
                    time.sleep(delay)

        logger.error("Не вдалося надіслати сповіщення в ntfy.sh: %s", last_err)
        return False

    def send_critical_alert(self, error_code: str, details: str) -> bool:
        """Миттєвий алерт українською про постійні/критичні помилки (quotaExceeded, invalid_grant тощо)."""
        hints = {
            "quotaExceeded": (
                "Вичерпано денну квоту YouTube Data API v3. "
                "Квота автоматично оновлюється опівночі за тихоокеанським часом (PT)."
            ),
            "uploadLimitExceeded": (
                "Досягнуто добового ліміту завантажень на YouTube-каналі. "
                "Зменшіть частоту cron або зачекайте 24 години."
            ),
            "invalid_grant": (
                "OAuth-токен (YOUTUBE_REFRESH_TOKEN) став недійсним або відкликаним. "
                "Перегенеруйте токен локально через scripts/get_youtube_token.py та оновіть GitHub Secret."
            ),
            "unauthorized_client": (
                "Помилка OAuth-клієнта. Перевірте YOUTUBE_CLIENT_ID та YOUTUBE_CLIENT_SECRET у GitHub Secrets."
            ),
            "missing_secrets": (
                "Не задано обов'язкові змінні середовища або GitHub Secrets."
            ),
        }
        recommendation = hints.get(
            error_code,
            "Перевірте логи GitHub Actions та налаштування секретів репозиторію.",
        )
        title = f"🚨 Критична помилка Clips Autopilot ({error_code})"
        body = (
            f"Код помилки: {error_code}\n"
            f"Деталі: {details}\n\n"
            f"Що робити: {recommendation}"
        )
        return self.send(
            title=title,
            message=body,
            priority=5,
            tags=["rotating_light", "warning"],
        )

    def send_run_report(
        self,
        results: list[UploadResult],
        dry_run: bool,
        scanned_channels: int,
        found_candidates: int,
    ) -> bool:
        """Формує лаконічний звіт українською про результати запуску пайплайну."""
        mode_badge = "🧪 DRY RUN" if dry_run else "🚀 ПРОДАКШН"

        if not results:
            title = f"{mode_badge} | Нових кліпів не створено"
            message = (
                f"Перевірено каналів: {scanned_channels}\n"
                f"Знайдено нових відео/стрімів: {found_candidates}\n"
                f"Статус: відповідних вірусних моментів поки немає."
            )
            return self.send(title=title, message=message, priority=2, tags=["zzz"])

        uploaded_count = sum(1 for r in results if r.status == "uploaded")
        dry_count = sum(1 for r in results if r.status == "dry_run")
        failed_count = sum(1 for r in results if r.status == "failed")

        if failed_count and not (uploaded_count or dry_count):
            priority = 4
            tags = ["x", "clapper"]
        else:
            priority = 3
            tags = ["white_check_mark", "clapper"]

        lines: list[str] = [
            f"Режим: {mode_badge}",
            f"Каналів перевірено: {scanned_channels} | Кандидатів: {found_candidates}",
            f"Опубліковано: {uploaded_count} | Тестово (dry-run): {dry_count} | Помилок: {failed_count}",
            "",
        ]

        first_shorts_url: str | None = None
        for idx, res in enumerate(results, start=1):
            time_range = f"{format_mmss(res.start_sec)}–{format_mmss(res.end_sec)}"
            status_ua = {
                "uploaded": "✅ Опубліковано",
                "dry_run": "🧪 Зрендерено (DRY_RUN, без заливки)",
                "failed": f"❌ Помилка ({res.error_code or 'unknown'})",
                "skipped": "⏭️ Пропущено",
            }.get(res.status, res.status)

            lines.append(f"{idx}. Канал: {res.channel_name}")
            lines.append(f"   Джерело: {res.source_title[:80]}")
            lines.append(f"   Момент: {time_range} | Хук: «{res.hook_text}»")
            lines.append(f"   Заголовок Shorts: {res.clip_title[:85]}")
            lines.append(f"   Статус: {status_ua}")
            if res.shorts_url:
                lines.append(f"   Посилання: {res.shorts_url}")
                if not first_shorts_url:
                    first_shorts_url = res.shorts_url
            elif res.local_file and res.dry_run:
                lines.append(f"   Файл: {res.local_file}")
            if res.error_message:
                lines.append(f"   Причина: {res.error_message[:180]}")
            lines.append("")

        title = (
            f"{mode_badge} | Готово кліпів: {uploaded_count + dry_count}/{len(results)}"
        )
        return self.send(
            title=title,
            message="\n".join(lines).strip(),
            priority=priority,
            tags=tags,
            click_url=first_shorts_url,
        )


if __name__ == "__main__":
    notifier = NtfyNotifier()
    server = os.getenv("GITHUB_SERVER_URL", "https://github.com")
    repo = os.getenv("GITHUB_REPOSITORY", "")
    run_id = os.getenv("GITHUB_RUN_ID", "")
    run_num = os.getenv("GITHUB_RUN_NUMBER", "?")
    run_url = f"{server}/{repo}/actions/runs/{run_id}" if (repo and run_id) else None
    notifier.send(
        title="⚠️ Збій GitHub Actions: Clips Autopilot",
        message=(
            f"Запуск #{run_num} завершився з помилкою.\n"
            f"Переглянути логи: {run_url or 'GitHub Actions'}"
        ),
        priority=4,
        tags=["warning", "octagonal_sign"],
        click_url=run_url,
    )
