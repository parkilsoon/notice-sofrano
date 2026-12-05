"""Sofrano Mall attendance checker.

Logs in with a real browser (Playwright/Chromium) so that the site's own
JavaScript fills the dynamic hidden fields of the login form, reads the
attendance calendar, and sends a Telegram alert when today is not stamped yet.
"""

import argparse
import asyncio
import logging
import os
import re
import sys
from datetime import datetime
from pathlib import Path

from bs4 import BeautifulSoup
from dotenv import load_dotenv
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright
from telegram import Bot

BASE_DIR = Path(__file__).resolve().parent

load_dotenv(BASE_DIR / '.env')

SOFRANO_ID       = os.getenv('SOFRANO_ID')
SOFRANO_PW       = os.getenv('SOFRANO_PW')
TELEGRAM_TOKEN   = os.getenv('TELEGRAM_TOKEN')
TELEGRAM_CHAT_ID = os.getenv('TELEGRAM_CHAT_ID')

# Saved cookies / localStorage, so we do not log in on every single run.
STATE_FILE = Path(os.getenv('SOFRANO_STATE_FILE', BASE_DIR / 'session_state.json'))
HEADLESS   = os.getenv('SOFRANO_HEADLESS', '1') not in ('0', 'false', 'False')

LOGIN_URL  = 'https://sofrano.com/member/login.html'
STAMP_URL  = 'https://sofrano.com/attend/stamp.html'
USER_AGENT = ('Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 '
              '(KHTML, like Gecko) Chrome/151.0.0.0 Safari/537.36')
NAV_TIMEOUT = 45_000  # ms
NAV_RETRIES = 3

# Playwright's wording when our goto() is killed by the page's own redirect.
INTERRUPTED_NAV = re.compile('interrupted by another navigation', re.IGNORECASE)

# Signals that the browser is really authenticated, not just that a page loaded.
LOGGED_IN_SELECTOR = ('a[href*="logout"], a[href*="Logout"], a[href*="LogOut"], '
                      'a[href*="LOGOUT"]')

ATTENDED     = 'attended'
NOT_ATTENDED = 'not_attended'

log = logging.getLogger('attend')


class AttendanceError(Exception):
    """Anything that stops us from reading a trustworthy attendance status."""


# --------------------------------------------------------------------------- #
# browser session
# --------------------------------------------------------------------------- #

def _new_context(browser):
    """Build a browser context, reusing the saved session when there is one."""
    options = dict(
        user_agent=USER_AGENT,
        locale='ko-KR',
        timezone_id='Asia/Seoul',
        viewport={'width': 1440, 'height': 900},
    )
    if STATE_FILE.exists():
        log.info('reusing saved session: %s', STATE_FILE)
        try:
            context = browser.new_context(storage_state=str(STATE_FILE), **options)
        except (PlaywrightError, ValueError, OSError) as exc:
            # ValueError covers a truncated/corrupt JSON state file.
            log.warning('saved session unreadable (%s), starting fresh', exc)
            STATE_FILE.unlink(missing_ok=True)
            context = browser.new_context(**options)
    else:
        log.info('no saved session, will log in')
        context = browser.new_context(**options)

    context.set_default_timeout(NAV_TIMEOUT)
    # Trim the most obvious automation fingerprint.
    context.add_init_script(
        "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
    )
    return context


def _save_state(context):
    try:
        context.storage_state(path=str(STATE_FILE))
        STATE_FILE.chmod(0o600)  # it holds live session cookies
        log.info('session saved: %s', STATE_FILE)
    except (PlaywrightError, OSError) as exc:
        log.warning('could not save session: %s', exc)


def _new_page(context, dialogs):
    """A page that records and dismisses the site's alert() popups."""
    page = context.new_page()
    page.on('dialog', lambda d: (dialogs.append(d.message), d.dismiss()))
    return page


def _goto(page, url, attempts=NAV_RETRIES):
    """Navigate and fail loudly on 4xx/5xx instead of parsing an error page.

    The mall answers a rejected session with its own redirect chain
    (/exec/front/Member/logout?err_code=... -> /), which keeps running after
    domcontentloaded. A navigation started while that is in flight is killed
    with "interrupted by another navigation", so wait it out and retry.
    """
    for attempt in range(1, attempts + 1):
        try:
            response = page.goto(url, wait_until='domcontentloaded',
                                 timeout=NAV_TIMEOUT)
        except PlaywrightTimeoutError as exc:
            raise AttendanceError(f'timeout while loading {url}') from exc
        except PlaywrightError as exc:
            if attempt < attempts and INTERRUPTED_NAV.search(str(exc)):
                log.info('navigation to %s interrupted by the page\'s own '
                         'redirect, retrying (%d/%d)', url, attempt, attempts)
                _settle(page)
                continue
            raise AttendanceError(f'navigation failed for {url}: {exc}') from exc

        status = response.status if response else 0
        log.info('GET %s -> %s', url, status)
        if status >= 400:
            raise AttendanceError(f'HTTP {status} from {url}')
        return response


def _settle(page):
    """Let any in-flight redirect chain finish before touching the page again."""
    for state in ('domcontentloaded', 'load'):
        try:
            page.wait_for_load_state(state, timeout=NAV_TIMEOUT)
        except (PlaywrightTimeoutError, PlaywrightError) as exc:
            log.debug('wait_for_load_state(%s) failed: %s', state, exc)


def _is_logged_in(page):
    try:
        return page.locator(LOGGED_IN_SELECTOR).count() > 0
    except PlaywrightError as exc:
        # Raised when the page is mid-redirect, which means logged out anyway.
        log.debug('login check failed (%s), treating as logged out', exc)
        return False


def _fill_credentials(page):
    """Fill the login form and confirm the values actually stuck.

    The login page's own scripts can still reset or re-render the form after
    domcontentloaded; a value wiped that way submits an empty ID and the site
    answers with "아이디 항목은 필수 입력값입니다." instead of navigating.
    """
    _settle(page)
    for attempt in range(1, NAV_RETRIES + 1):
        page.fill('#member_id', SOFRANO_ID)
        page.fill('#member_passwd', SOFRANO_PW)
        page.wait_for_timeout(300)  # give a late form reset a chance to show
        if (page.input_value('#member_id') == SOFRANO_ID
                and page.input_value('#member_passwd') == SOFRANO_PW):
            return
        log.info('login form was reset after filling, refilling (%d/%d)',
                 attempt, NAV_RETRIES)
        _settle(page)
    raise AttendanceError('login form keeps clearing the filled credentials')


def _submit_login(page, dialogs):
    """Click login and wait for either a navigation or an alert() popup.

    Returns None on navigation, or the alert text when the site refused the
    form (no navigation will follow, so there is no point waiting it out).
    """
    start_url = page.url
    # The button calls MemberAction.login(), which is what fills checkoutToken
    # and the other dynamic hidden fields before submitting.
    page.click('a.loginBtn', no_wait_after=True)

    deadline = NAV_TIMEOUT / 1000
    waited = 0.0
    while waited < deadline:
        if dialogs:
            return ' / '.join(dialogs)
        if page.url != start_url:
            _settle(page)
            return None
        page.wait_for_timeout(250)
        waited += 0.25
    raise AttendanceError('login form did not submit: no navigation after submit')


def _login(page, dialogs, attempts=2):
    """Fill and submit the real login form, then verify we are authenticated."""
    log.info('logging in as %s', SOFRANO_ID)
    for attempt in range(1, attempts + 1):
        _goto(page, LOGIN_URL)
        _fill_credentials(page)

        # Drop alerts raised while getting here (the attendance page pops
        # "로그인 후 이용하세요." when logged out) so only login errors remain.
        dialogs.clear()

        alert = _submit_login(page, dialogs)
        if alert is None:
            log.info('login submitted, landed on %s', page.url)
            return

        # "필수 입력값" means the form went out empty: a page-side race, not
        # bad credentials, so reload the login page and try once more.
        if '필수' in alert and attempt < attempts:
            log.warning('login form submitted empty (%s), retrying (%d/%d)',
                        alert, attempt, attempts)
            dialogs.clear()
            continue
        raise AttendanceError(f'login rejected: {alert}')


def fetch_calendar_html(now):
    """Return the attendance page HTML for an authenticated session."""
    stamp_url = f'{STAMP_URL}?year={now.year}&month={now.month}'
    dialogs = []

    with sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch(
                headless=HEADLESS,
                args=['--disable-blink-features=AutomationControlled',
                      '--disable-dev-shm-usage'],
            )
        except PlaywrightError as exc:
            raise AttendanceError(
                f'could not start chromium ({exc}). '
                'Run: venv/bin/playwright install chromium'
            ) from exc

        try:
            context = _new_context(browser)
            page = _new_page(context, dialogs)

            _goto(page, stamp_url)

            if not _is_logged_in(page):
                if STATE_FILE.exists():
                    # The server has already started tearing this session down;
                    # logging in on top of it races its redirects, so throw the
                    # whole context away and start from clean cookies.
                    log.info('saved session rejected (landed on %s), '
                             'discarding it and logging in again', page.url)
                    STATE_FILE.unlink(missing_ok=True)
                    context.close()
                    context = _new_context(browser)
                    page = _new_page(context, dialogs)
                _login(page, dialogs)
                _goto(page, stamp_url)
                if not _is_logged_in(page):
                    detail = ' / '.join(dialogs) if dialogs else 'no logout link on page'
                    raise AttendanceError(f'still not authenticated after login ({detail})')

            log.info('authenticated')
            _save_state(context)
            return page.content()
        finally:
            browser.close()


# --------------------------------------------------------------------------- #
# parsing
# --------------------------------------------------------------------------- #

def _find_day_cell(table, day):
    """Return the calendar <td> whose leading number is `day`."""
    for td in table.find_all('td'):
        match = re.match(r'\s*(\d{1,2})\b', td.get_text(' ', strip=True))
        if match and int(match.group(1)) == day:
            return td
    return None


def parse_attendance(html, now):
    """Classify today's calendar cell as attended / not_attended."""
    soup = BeautifulSoup(html, 'html.parser')
    table = soup.select_one('table.xans-attend-calendar') or soup.find('table')
    if table is None:
        raise AttendanceError('attendance calendar table not found')

    cell = _find_day_cell(table, now.day)
    if cell is None:
        raise AttendanceError(f'day {now.day} not found in the calendar table')

    img = cell.find('img')
    if img is None:
        log.info('day %d: no stamp image -> not attended', now.day)
        return NOT_ATTENDED

    src = img.get('src', '')
    alt = img.get('alt', '')
    log.info('day %d: img src=%s alt=%s', now.day, src, alt)

    # Normalise so attendOn / attend_on / ATTEND-ON all match.
    normalised = re.sub(r'[^a-z0-9]', '', src.lower())
    if 'attendon' in normalised:
        return ATTENDED
    if 'attendoff' in normalised:
        return NOT_ATTENDED

    # Unrecognised image: fall back to the alt text so a skin change does not
    # turn into a daily false alarm, and make the surprise visible in the log.
    log.warning('unrecognised stamp image for day %d (src=%s alt=%s)', now.day, src, alt)
    if '출석' in alt and '미출석' not in alt:
        return ATTENDED
    return NOT_ATTENDED


# --------------------------------------------------------------------------- #
# telegram
# --------------------------------------------------------------------------- #

async def _send(message):
    bot = Bot(token=TELEGRAM_TOKEN)
    await bot.send_message(chat_id=TELEGRAM_CHAT_ID, text=message)


def notify(message):
    try:
        asyncio.run(_send(message))
        log.info('telegram sent')
    except Exception as exc:  # noqa: BLE001 - never let the notifier kill the run
        log.error('telegram send failed: %s', exc)


# --------------------------------------------------------------------------- #
# entry point
# --------------------------------------------------------------------------- #

def _setup_logging(verbose):
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format='[%(asctime)s] [%(levelname)s] %(message)s',
        datefmt='%Y-%m-%d %H:%M:%S',
        stream=sys.stdout,
    )
    # The telegram client logs the bot token in its request URLs at INFO level.
    logging.getLogger('httpx').setLevel(logging.WARNING)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--headful', action='store_true',
                        help='show the browser window (debugging)')
    parser.add_argument('--fresh-login', action='store_true',
                        help='ignore the saved session and log in again')
    parser.add_argument('-v', '--verbose', action='store_true')
    args = parser.parse_args()

    _setup_logging(args.verbose)

    global HEADLESS
    if args.headful:
        HEADLESS = False
    if args.fresh_login and STATE_FILE.exists():
        STATE_FILE.unlink()
        log.info('discarded saved session (--fresh-login)')

    missing = [name for name, value in (
        ('SOFRANO_ID', SOFRANO_ID), ('SOFRANO_PW', SOFRANO_PW),
        ('TELEGRAM_TOKEN', TELEGRAM_TOKEN), ('TELEGRAM_CHAT_ID', TELEGRAM_CHAT_ID),
    ) if not value]
    if missing:
        log.error('missing .env values: %s', ', '.join(missing))
        return 2

    now = datetime.now()
    today_str = now.strftime('%Y-%m-%d')
    log.info('sofrano attend check start')

    try:
        status = parse_attendance(fetch_calendar_html(now), now)
    except AttendanceError as exc:
        log.error('check failed: %s', exc)
        notify(f'[{today_str}]\n'
               f'Sofrano attendance check FAILED.\n'
               f'{exc}\n'
               f'{STAMP_URL}')
        return 1
    except Exception as exc:  # noqa: BLE001 - report, do not die silently in cron
        log.exception('unexpected error')
        notify(f'[{today_str}]\n'
               f'Sofrano attendance check crashed.\n'
               f'{type(exc).__name__}: {exc}\n'
               f'{STAMP_URL}')
        return 1

    if status == ATTENDED:
        log.info('already attended, no alert')
        return 0

    log.info('not attended yet, sending alert')
    notify(f'[{today_str}]\n'
           f'Sofrano attendance check not done!\n'
           f'{STAMP_URL}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
