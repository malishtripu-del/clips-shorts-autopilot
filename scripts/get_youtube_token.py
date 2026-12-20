#!/usr/bin/env python3
"""
Одноразовий локальний скрипт для отримання YOUTUBE_REFRESH_TOKEN через OAuth 2.0.
Не використовує Playwright чи куки — лише офіційний Google OAuth 2.0 Desktop flow.

Використання:
  1. Завантажте OAuth 2.0 Client ID (Desktop app) JSON з Google Cloud Console як `client_secret.json`.
  2. Запустіть: python scripts/get_youtube_token.py --client-secrets client_secret.json
  3. Увійдіть у браузері в обліковий запис, якому належить цільовий YouTube-канал.
  4. Скопіюйте виведені YOUTUBE_CLIENT_ID, YOUTUBE_CLIENT_SECRET та YOUTUBE_REFRESH_TOKEN у GitHub Secrets.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Отримання OAuth 2.0 refresh_token для YouTube Data API v3."
    )
    parser.add_argument(
        "--client-secrets",
        type=Path,
        default=None,
        help="Шлях до JSON-файлу OAuth Client ID (Desktop app) з Google Cloud Console.",
    )
    parser.add_argument(
        "--client-id",
        type=str,
        default="",
        help="OAuth Client ID (якщо запускаєте без JSON-файлу — Client Secret буде запитано в консолі).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8080,
        help="Локальний порт для OAuth callback (за замовчуванням 8080).",
    )
    args = parser.parse_args()

    try:
        from google_auth_oauthlib.flow import InstalledAppFlow
    except ImportError:
        print(
            "❌ Встановіть залежності: pip install -r requirements.txt",
            file=sys.stderr,
        )
        return 1

    if args.client_id:
        client_id = args.client_id.strip()
        client_secret = input("🔑 Вставте Client Secret з Google Cloud і натисніть Enter: ").strip()
        if not client_secret:
            print("❌ Client Secret не може бути порожнім.", file=sys.stderr)
            return 1
        client_config = {
            "installed": {
                "client_id": client_id,
                "client_secret": client_secret,
                "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                "token_uri": "https://oauth2.googleapis.com/token",
                "redirect_uris": ["http://localhost"],
            }
        }
        flow = InstalledAppFlow.from_client_config(client_config, SCOPES)
    else:
        secrets_path = args.client_secrets or Path("client_secret.json")
        if not secrets_path.exists():
            print(
                f"❌ Файл не знайдено: {secrets_path}\n"
                "Завантажте Desktop OAuth Client JSON у Google Cloud Console або запустіть із --client-id <ID>.",
                file=sys.stderr,
            )
            return 1
        flow = InstalledAppFlow.from_client_secrets_file(str(secrets_path), SCOPES)

    print("🔐 Відкривається вікно авторизації Google OAuth 2.0...")
    print("👉 Оберіть саме той Google-акаунт і YouTube-канал (Brand Account), куди потрібно заливати Shorts.\n")

    creds = flow.run_local_server(
        port=args.port,
        access_type="offline",
        prompt="consent",
    )

    if not creds.refresh_token:
        print(
            "⚠️ Google не повернув refresh_token. Відкличте доступ у https://myaccount.google.com/permissions "
            "і запустіть скрипт повторно.",
            file=sys.stderr,
        )
        return 1

    print("\n✅ Авторизація успішна! Додайте ці 3 секрети в GitHub → Settings → Secrets → Actions:\n")
    print(f"YOUTUBE_CLIENT_ID     = {creds.client_id}")
    print(f"YOUTUBE_CLIENT_SECRET = {creds.client_secret}")
    print(f"YOUTUBE_REFRESH_TOKEN = {creds.refresh_token}")
    print("\n⚠️ Не комітьте client_secret.json та ці значення у репозиторій!")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
