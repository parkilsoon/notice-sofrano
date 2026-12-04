# notice-sofrano

Sofrano Mall attendance check notifier via Telegram.
Runs daily on Linux via cron and sends a Telegram alert if you have not checked in yet.

## Files

| File | Description |
|------|-------------|
| `attend.py` | Main script: login, check attendance, send Telegram alert |
| `.env.example` | Template for your credentials (copy to `.env`) |
| `requirements.txt` | Python dependencies |
| `.gitignore` | Ignores `.env` and other local files |
| `session_state.json` | Saved login cookies (created at runtime, never commit) |

## Setup

### 1. Clone & install

```bash
git clone https://github.com/parkilsoon/notice-sofrano.git
cd notice-sofrano
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
playwright install chromium     # one-time browser download (~115 MB)
```

Login runs through a real Chromium browser, because the plain HTTP POST to
`/exec/front/Member/login/` is now answered with `403`.

### 2. Configure .env

```bash
cp .env.example .env
nano .env   # fill in your credentials
```

### 3. Test run

```bash
python3 attend.py
```

### 4. Register cron job (daily at 9:00 AM)

```bash
crontab -e
```

Add this line (replace USERNAME with your Linux username):

```
0 9 * * * /home/USERNAME/notice-sofrano/venv/bin/python3 /home/USERNAME/notice-sofrano/attend.py >> /home/USERNAME/notice-sofrano/log.txt 2>&1
```

## How it works

1. Opens the attendance page in a headless Chromium browser, reusing the saved
   session from `session_state.json` when there is one
2. If that session is gone or expired, fills the real login form at
   `/member/login.html` and submits it — the site's own JavaScript fills the
   dynamic hidden fields (`checkoutToken`, ...) — then saves the new session
3. Confirms it is really authenticated by looking for a logout link, not by
   trusting the HTTP status code
4. Reads today's cell in the calendar: an `<img>` whose `src` contains
   `attendOn` means attended; anything else (no image, `attendOff`, ...) means
   not attended
5. If not attended: sends a Telegram message with a direct link
6. If already attended: exits silently
7. On any failure (HTTP 401/403, login rejected, calendar unreadable): logs the
   reason and sends a separate Telegram error alert, exit code `1`

### Options

```bash
python3 attend.py --fresh-login   # ignore the saved session and log in again
python3 attend.py --headful       # show the browser window (debugging)
python3 attend.py -v              # debug logging
```

Optional `.env` overrides: `SOFRANO_STATE_FILE` (session file path),
`SOFRANO_HEADLESS=0` (always show the browser).

## Troubleshooting

| Symptom | Fix |
|---------|-----|
| `could not start chromium` | `venv/bin/playwright install chromium` |
| Missing system libraries | `sudo venv/bin/playwright install-deps chromium` |
| `login rejected: ...` alert | Check `SOFRANO_ID` / `SOFRANO_PW` in `.env` |
| `navigation ... interrupted by another navigation` | Fixed: a rejected saved session is now discarded and the login runs in a clean browser context |
| `unrecognised stamp image` warning | The mall changed its calendar icons; check the logged `src` and update the matching in `parse_attendance()` |

## Telegram Bot Setup

1. Search `@BotFather` on Telegram
2. Send `/newbot` and follow instructions to get your `TELEGRAM_TOKEN`
3. Send any message to your new bot
4. Visit `https://api.telegram.org/bot[TOKEN]/getUpdates` to find your `TELEGRAM_CHAT_ID`
