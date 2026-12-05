"""Получение данных ДТЕК по адресу (Одесса, oem) для Node-RED.

Запускается ТОЛЬКО вручную/из Node-RED (workflow_dispatch), расписания нет.
Уровни:
  0) защита от частых обращений и пауза после блокировки (к сайту не ходим);
  1) обычный запрос библиотекой dtek-blackout-client (одна попытка);
  2) если сайт вернул анти-бот страницу: открыть страницу в headless-браузере (Playwright),
     взять cookie и повторить запрос библиотекой с этими cookie и тем же User-Agent.
Результат - data/outage.json (формат прежний + блок "fetch"), история - data/history.jsonl.
В логи данные по адресу не печатаются (репозиторий публичный).
"""
import asyncio
import datetime as dt
import json
import os
import subprocess
import sys
from pathlib import Path

from dtek_client import DtekClient
from dtek_client.exceptions import DtekBlockedError, DtekClientError

CITY = os.environ["DTEK_CITY"]
STREET = os.environ["DTEK_STREET"]
HOUSE = os.environ["DTEK_HOUSE"]
REASON = (os.environ.get("TRIGGER_REASON") or "manual").strip() or "manual"

MIN_GAP_MIN = int(os.environ.get("MIN_GAP_MIN", "8"))          # не чаще одного обращения к сайту раз в N минут
COOLDOWN_HOURS = [3, 6, 12]                                       # пауза после блокировки: 1-й, 2-й, 3-й и далее раз подряд
PAGE_URL = "https://www.dtek-oem.com.ua/ua/shutdowns"
SITE_URL = "https://www.dtek-oem.com.ua"

OUT = Path("data/outage.json")
HIST = Path("data/history.jsonl")

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)


def now_utc() -> dt.datetime:
    fake = os.environ.get("DTEK_FAKE_NOW")                         # только для тестов
    return dt.datetime.fromisoformat(fake) if fake else dt.datetime.now(dt.timezone.utc)


def parse_iso(s):
    if not s:
        return None
    try:
        v = dt.datetime.fromisoformat(s)
        return v if v.tzinfo else v.replace(tzinfo=dt.timezone.utc)
    except ValueError:
        return None


def log(msg: str) -> None:
    print(f"[dtek] {msg}", flush=True)


# ---------------------------------------------------------------- получение данных
async def layer_plain():
    async with DtekClient("oem", user_agent=BROWSER_UA, discover_ajax_url=True, retry_attempts=1, timeout=20) as client:
        return await client.get_home_num(CITY, STREET)


def ensure_chromium() -> None:
    try:
        subprocess.run([sys.executable, "-m", "playwright", "install", "chromium"], check=True, timeout=240)
    except Exception as exc:                                          # браузер мог быть установлен заранее
        log(f"playwright install: {type(exc).__name__}")


async def harvest_cookies() -> list:
    from playwright.async_api import async_playwright
    ensure_chromium()
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        try:
            ctx = await browser.new_context(user_agent=BROWSER_UA, locale="uk-UA")
            page = await ctx.new_page()
            await page.goto(PAGE_URL, wait_until="domcontentloaded", timeout=30000)
            await page.wait_for_timeout(5000)
            return await ctx.cookies()
        finally:
            await browser.close()


async def layer_cookies():
    import aiohttp
    from http.cookies import SimpleCookie
    from yarl import URL

    cookies = await harvest_cookies()
    log(f"layer2: cookies from browser: {len(cookies)}")
    jar = aiohttp.CookieJar(unsafe=True)
    for c in cookies:
        sc = SimpleCookie()
        sc[c["name"]] = c["value"]
        sc[c["name"]]["domain"] = c.get("domain") or "www.dtek-oem.com.ua"
        sc[c["name"]]["path"] = c.get("path") or "/"
        if c.get("secure"):
            sc[c["name"]]["secure"] = True
        jar.update_cookies(sc, URL(SITE_URL))
    async with aiohttp.ClientSession(cookie_jar=jar) as session:
        async with DtekClient("oem", session=session, user_agent=BROWSER_UA, discover_ajax_url=True, retry_attempts=1, timeout=20) as client:
            return await client.get_home_num(CITY, STREET)


async def get_response():
    """Возвращает (response, layer, error). error: None | 'blocked' | 'error:<Тип>'."""
    try:
        resp = await layer_plain()
        log("layer1: ok")
        return resp, 1, None
    except DtekBlockedError:
        log("layer1: blocked by anti-bot, trying browser cookies")
    except DtekClientError as exc:
        log(f"layer1: error {type(exc).__name__}")
        return None, 0, f"error:{type(exc).__name__}"
    try:
        resp = await asyncio.wait_for(layer_cookies(), timeout=200)
        log("layer2: ok")
        return resp, 2, None
    except DtekBlockedError:
        log("layer2: still blocked")
        return None, 0, "blocked"
    except Exception as exc:
        log(f"layer2: error {type(exc).__name__}")
        return None, 0, f"error:{type(exc).__name__}"


# ---------------------------------------------------------------- состояние
def load_prev() -> dict:
    try:
        return json.loads(OUT.read_text(encoding="utf-8")) if OUT.exists() else {}
    except (ValueError, OSError):
        return {}


def build_state(response) -> dict:
    entry = response.houses.get(HOUSE)
    if entry is None:
        sys.exit("house not found")
    dump = response.model_dump()
    e = entry.model_dump()
    return {
        "site_updated": dump.get("update_timestamp"),
        "groups": sorted(e.get("group_ids") or []),
        "outage": {k: e.get(k) for k in ("sub_type", "start_date", "end_date", "outage_type", "voluntarily")},
        "show_cur_outage_param": dump.get("show_cur_outage_param"),
    }


def write_state(state: dict, prev: dict) -> None:
    new_text = json.dumps(state, ensure_ascii=False, indent=2, default=str)
    OUT.parent.mkdir(exist_ok=True)
    old_outage = prev.get("outage") if prev else None
    if prev and old_outage != state.get("outage"):
        with HIST.open("a", encoding="utf-8") as f:
            f.write(json.dumps({k: v for k, v in state.items() if k != "fetch"}, ensure_ascii=False, default=str) + "\n")
    elif not prev and state.get("outage") and any(v not in (None, "") for v in state["outage"].values()):
        with HIST.open("a", encoding="utf-8") as f:
            f.write(json.dumps({k: v for k, v in state.items() if k != "fetch"}, ensure_ascii=False, default=str) + "\n")
    OUT.write_text(new_text, encoding="utf-8")


async def main() -> int:
    now = now_utc()
    force = REASON == "force" or os.environ.get("FORCE") == "1"
    prev = load_prev()
    pf = dict(prev.get("fetch") or {})

    base = {"at": now.isoformat(), "reason": REASON, "attempt_at": pf.get("attempt_at"), "blocked_until": pf.get("blocked_until"),
            "blocked_count": pf.get("blocked_count", 0), "layer": pf.get("layer"), "error": None}

    # --- уровень 0: защита ---
    if not force:
        bu = parse_iso(pf.get("blocked_until"))
        if bu and now < bu:
            log(f"skip: cooldown until {bu.isoformat()}")
            state = dict(prev) if prev else {"site_updated": None, "groups": [], "outage": {}, "show_cur_outage_param": None}
            state["fetch"] = dict(base, result="skipped", error="cooldown")
            write_state(state, prev)
            return 0
        ap = parse_iso(pf.get("attempt_at"))
        if ap and now - ap < dt.timedelta(minutes=MIN_GAP_MIN):
            log("skip: too soon after the previous request")
            state = dict(prev) if prev else {"site_updated": None, "groups": [], "outage": {}, "show_cur_outage_param": None}
            state["fetch"] = dict(base, result="skipped", error="min_gap")
            write_state(state, prev)
            return 0

    response, layer, err = await get_response()
    fetch = dict(base, attempt_at=now.isoformat())

    if response is not None:
        state = build_state(response)
        state["fetch"] = dict(fetch, result="ok", layer=layer, blocked_until=None, blocked_count=0)
        write_state(state, prev)
        log(f"result=ok layer={layer}")
        return 0

    state = dict(prev) if prev else {"site_updated": None, "groups": [], "outage": {}, "show_cur_outage_param": None}
    if err == "blocked":
        count = int(pf.get("blocked_count") or 0) + 1
        hours = COOLDOWN_HOURS[min(count - 1, len(COOLDOWN_HOURS) - 1)]
        state["fetch"] = dict(fetch, result="blocked", error="blocked", blocked_count=count,
                              blocked_until=(now + dt.timedelta(hours=hours)).isoformat())
        write_state(state, prev)
        log(f"result=blocked, pause {hours} h")
        return 0
    state["fetch"] = dict(fetch, result="error", error=err)
    write_state(state, prev)
    log(f"result=error {err}")
    return 1


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except SystemExit:
        raise
    except Exception as exc:
        print(f"[dtek] unexpected error: {type(exc).__name__}", file=sys.stderr)
        sys.exit(1)
