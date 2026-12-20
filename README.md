# YouTube Shorts Clips Autopilot

Автономний бессерверний конвеєр на **GitHub Actions + Python + Gemini API + FFmpeg** для автоматичної нарізки, вертикального 9:16 оформлення та публікації YouTube Shorts зі свіжих записів стрімів (VOD) і звичайних відео популярних блогерів — із вбудованою підготовкою під партнерську монетизацію (Affiliate Marketing).

## Основні можливості

1. **Економний моніторинг (`src/scout.py`)**: перевіряє вкладки `/videos` та `/streams` каналів із `channels.json` через `yt-dlp` та YouTube RSS (0 одиниць денної квоти YouTube Data API), фільтрує активні стріми, старі ролики (`max_age_days: 7`) та вже оброблені ID (`processed_ids.json`).
2. **Пошук вірусних моментів без скачування 5-годинних VOD (`src/finder.py`)**: завантажує **лише субтитри** (+ опціональний легкий аналіз піків гучності аудіо для відео коротше 40 хв), передає у **Gemini Interactions API (`gemini-4-hydrogen`)** зі строгою JSON-схемою та повертає 1–2 моменти по 20–50 секунд, хук і метадані.
3. **Мовна політика**: для англомовних / US-каналів заголовок, опис, теги, субтитри та хук генеруються **строго англійською (`en-US`)**; усі логи, інтерфейс та звіти у `ntfy.sh` — **строго українською**.
4. **Швидкий 9:16 монтаж (`src/editor.py`)**: скачує через `yt-dlp --download-sections` **тільки потрібний фрагмент**, рендерить 1080×1920 (`blur_bg` або `split` у `config.json`), додає легкий динамічний рух/зум, покращення кольору, нормалізацію гучності (`-14 LUFS`), верхній хук, динамічні субтитри та плашку Affiliate CTA у фіналі.
5. **Надійна публікація + Self-Healing (`src/uploader.py`)**: YouTube Data API v3 через OAuth 2.0 (`refresh_token`, без Playwright і куків), автоматичні повтори на тимчасові помилки (`429/500/502/503/504`), миттєвий критичний алерт українською у `ntfy.sh` на `quotaExceeded` / `invalid_grant`, а також режим `DRY_RUN=true`.
6. **Готова сторінка-візитка для партнерок (`link_hub/index.html`)**: статичний темний лендинг, готовий до публікації на GitHub Pages через `.github/workflows/pages_link_hub.yml`.

---

## Структура проєкту

```text
clips-shorts-autopilot/
├── .github/workflows/
│   ├── clips_autopilot.yml    # Основний cron + ручний workflow (Node 24 / actions @v6)
│   └── pages_link_hub.yml     # Автодеплой link_hub/ на GitHub Pages
├── src/
│   ├── scout.py               # Моніторинг відео та VOD-стрімів
│   ├── finder.py              # Субтитри + аудіо-піки + Gemini API
│   ├── editor.py              # Точкова вирізка + FFmpeg 9:16 + ASS субтитри/хук/CTA
│   ├── uploader.py            # YouTube Data API v3 + OAuth 2.0 + Self-Healing
│   ├── notifier.py            # Звіти та критичні алерти українською у ntfy.sh
│   ├── config_loader.py       # Конфіги, env та processed_ids.json
│   ├── models.py              # Pydantic-схеми даних
│   └── main.py                # Оркестратор конвеєра
├── scripts/
│   └── get_youtube_token.py   # Локальний скрипт для прив'язки YouTube-каналу (OAuth 2.0)
├── link_hub/
│   └── index.html             # Сторінка-візитка для партнерських посилань (GitHub Pages)
├── tests/
│   └── test_pipeline.py       # Автотести + перевірка реального FFmpeg рендеру
├── channels.json              # Список блогерів/стрімерів + шаблони
├── config.json                # Налаштування монтажу, Gemini та Affiliate
├── processed_ids.json         # База оброблених відео
└── requirements.txt
```

---

## Покрокове налаштування (GitHub Secrets + YouTube OAuth 2.0)

### Крок 1. Створіть репозиторій на GitHub і запуште код

```bash
git remote add origin https://github.com/<ВАШ_ЛОГІН>/clips-shorts-autopilot.git
git push -u origin main
```

### Крок 2. Додайте 5 секретів у GitHub

Перейдіть у репозиторій → **Settings → Secrets and variables → Actions → New repository secret** і додайте:

| Назва секрету | Де взяти |
|---|---|
| `GEMINI_API_KEY` | [Google AI Studio](https://aistudio.google.com/apikey) → Create API Key |
| `NTFY_TOPIC` | Придумайте унікальну назву теми (напр. `my-shorts-bot-9482`) та підпишіться на неї у додатку **ntfy** (iOS/Android/Web) |
| `YOUTUBE_CLIENT_ID` | Google Cloud Console (див. Крок 3) |
| `YOUTUBE_CLIENT_SECRET` | Google Cloud Console (див. Крок 3) |
| `YOUTUBE_REFRESH_TOKEN` | Генерується одноразово скриптом `scripts/get_youtube_token.py` (див. Крок 3) |

### Крок 3. Як прив'язати новий YouTube-канал через OAuth 2.0

1. Відкрийте [Google Cloud Console](https://console.cloud.google.com/) та створіть новий проєкт (напр. `Shorts-Autopilot`).
2. Увімкніть API: **APIs & Services → Library → YouTube Data API v3 → Enable**.
3. Налаштуйте **OAuth consent screen**:
   - User Type: **External**.
   - Додайте scope `https://www.googleapis.com/auth/youtube.upload`.
   - У розділі **Test users** додайте Gmail-адресу власника YouTube-каналу (або переведіть додаток у статус **In Production**, щоб `refresh_token` не протухав через 7 днів!).
   > ⚠️ **Важливо:** якщо додаток залишається у статусі *Testing*, Google анулює `refresh_token` кожні 7 днів (`invalid_grant`). Переведення в *In Production* робить токен довгостроковим.
4. Створіть облікові дані: **APIs & Services → Credentials → Create Credentials → OAuth client ID → Application type: Desktop app**.
5. Завантажте JSON-файл і збережіть його локально як `client_secret.json` (він уже в `.gitignore`).
6. Запустіть локально:
   ```bash
   pip install -r requirements.txt
   python scripts/get_youtube_token.py --client-secrets client_secret.json
   ```
7. У браузері оберіть Google-акаунт і саме той YouTube-канал (або Brand Account), куди мають публікуватися Shorts.
8. Скопіюйте `YOUTUBE_CLIENT_ID`, `YOUTUBE_CLIENT_SECRET` та `YOUTUBE_REFRESH_TOKEN` із консолі в GitHub Secrets.

### Крок 4. Налаштуйте партнерську сторінку-візитку (`link_hub`)

1. Відкрийте `link_hub/index.html` і заповніть масив `AFFILIATE_LINKS` своїми партнерськими посиланнями (геймерські девайси, AI-інструменти, VPN тощо).
2. У репозиторії GitHub перейдіть у **Settings → Pages → Source: GitHub Actions**.
3. Запустіть workflow **Deploy Affiliate Link Hub to GitHub Pages** (або просто запуште зміну у `link_hub/index.html`).
4. Скопіюйте отримане посилання `https://<ВАШ_ЛОГІН>.github.io/clips-shorts-autopilot/` у:
   - `config.json` → `affiliate.bio_url`
   - Розділ **Links** у профілі вашого YouTube-каналу (YouTube Studio → Customization → Basic info).

### Крок 5. Перший тестовий запуск у режимі `DRY_RUN`

- **Через GitHub Actions**: вкладка **Actions → YouTube Shorts Clips Autopilot → Run workflow** → залиште `dry_run: true` → після завершення скачайте готовий `.mp4` із секції **Artifacts** і перевірте звіт українською у `ntfy.sh`.
- **Локально**:
  ```bash
  DRY_RUN=true python -m src.main --dry-run --max-videos 1
  ```

### Керування каналами (`channels.json`)

Щоб додати нового блогера/стрімера (наприклад, Vamos, Gamos, Reznik чи будь-якого іншого), додайте об'єкт у `channels.json` або змініть `"enabled": true` у готових шаблонах:

```json
{
  "name": "Reznik",
  "handle": "@ExactHandleHere",
  "url": "https://www.youtube.com/@ExactHandleHere",
  "channel_id": "",
  "language": "auto",
  "target_region": "EU",
  "content_types": ["videos", "streams"],
  "enabled": true
}
```
