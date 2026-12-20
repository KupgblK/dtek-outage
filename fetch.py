"""Данные ДТЕК по адресу (Одесса, oem) для Node-RED. Версия 3: настоящий браузер (Playwright), без библиотеки dtek-blackout-client.

Запускается ТОЛЬКО вручную/из Node-RED (workflow_dispatch), расписания нет.
Почему браузер: защита сайта отклоняет обычные HTTP-клиенты (даже с cookie), но пропускает настоящий браузер.
Поэтому страница открывается в Chromium и запрос по адресу выполняется ИЗНУТРИ страницы (fetch), как это делает сам сайт.
Результат: data/outage.json (формат прежний + блок "lines" с графиком по линиям + блок "fetch"), история data/history.jsonl.
Режим reason=probe (или force) обходит защиту от частых обращений; в логи данные по адресу не печатаются (репозиторий публичный).
"""
import asyncio
import base64
import datetime as dt
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import unquote, urlencode

CITY = os.environ["DTEK_CITY"]
STREET = os.environ["DTEK_STREET"]
HOUSE = os.environ["DTEK_HOUSE"]
REASON = (os.environ.get("TRIGGER_REASON") or "manual").strip() or "manual"

MIN_GAP_MIN = int(os.environ.get("MIN_GAP_MIN", "8"))     # не чаще одного обращения к сайту раз в N минут
COOLDOWN_MIN = [30, 120, 360]                              # пауза после блокировки: 1-й, 2-й, 3-й и далее раз подряд
SITE = "https://www.dtek-oem.com.ua"
PAGE_URL = SITE + "/ua/shutdowns"
AJAX_URL = SITE + "/ua/ajax"
OUT = Path("data/outage.json")
HIST = Path("data/history.jsonl")
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
WAF_MARKERS = ["incapsula", "_incapsula_resource", "imperva", "captcha", "access denied", "just a moment", "verify you are human", "ddos-guard"]

JS_INFO = """() => {
  const t = document.querySelector('meta[name="csrf-token"]'), p = document.querySelector('meta[name="csrf-param"]');
  return { token: t ? t.content : '', param: p ? p.content : '', metas: Array.from(document.querySelectorAll('meta[name]')).map(x => x.name).slice(0, 25) };
}"""
JS_POST = """async ({url, body, token}) => {
  const h = {'Content-Type': 'application/x-www-form-urlencoded; charset=UTF-8', 'X-Requested-With': 'XMLHttpRequest', 'Accept': 'application/json, text/javascript, */*; q=0.01'};
  if (token) h['X-CSRF-Token'] = token;
  const r = await fetch(url, {method: 'POST', credentials: 'same-origin', headers: h, body: body});
  const text = await r.text();
  return {status: r.status, text: text.slice(0, 4000000)};
}"""


def now_utc() -> dt.datetime:
    fake = os.environ.get("DTEK_FAKE_NOW")                     # только для тестов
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


class Blocked(Exception):
    pass


def kyiv_str(ts: dt.datetime, fmt: str) -> str:
    from zoneinfo import ZoneInfo
    return ts.astimezone(ZoneInfo("Europe/Kyiv")).strftime(fmt)


def masked_token(cookie_value: str) -> str:
    """Yii2: cookie = HMAC(64 hex) + serialize([name, token]); маскированный токен = base64url(mask + (mask XOR token))."""
    data = unquote(cookie_value)[64:]
    m = re.findall(r's:\d+:"([^"]+)";', data)
    if not m:
        raise ValueError("csrf cookie format")
    token = m[-1].encode()
    mask = os.urandom(len(token))
    xor = bytes(a ^ b for a, b in zip(mask, token))
    return base64.b64encode(mask + xor).decode().replace("+", "-").replace("/", "_")


def form_body(update_fact: str) -> str:
    return urlencode([("method", "getHomeNum"), ("data[0][name]", "city"), ("data[0][value]", CITY), ("data[1][name]", "street"),
                      ("data[1][value]", STREET), ("data[2][name]", "updateFact"), ("data[2][value]", update_fact)])


def waf_text(s: str) -> bool:
    low = (s or "")[:6000].lower()
    return any(m in low for m in WAF_MARKERS)


def ensure_chromium() -> None:
    try:
        subprocess.run([sys.executable, "-m", "playwright", "install", "chromium"], check=True, timeout=300)
    except Exception as exc:
        log(f"playwright install: {type(exc).__name__}")


# ---------------------------------------------------------------- браузер
async def browser_fetch(probe: bool) -> dict:
    """Возвращает сырой JSON ответа по адресу. Бросает Blocked при защите."""
    from playwright.async_api import async_playwright
    ensure_chromium()
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, args=["--disable-blink-features=AutomationControlled"])
        try:
            ctx = await browser.new_context(user_agent=UA, locale="uk-UA", timezone_id="Europe/Kyiv", viewport={"width": 1366, "height": 768})
            page = await ctx.new_page()
            resp = await page.goto(PAGE_URL, wait_until="domcontentloaded", timeout=45000)
            status = resp.status if resp else None
            try:
                await page.wait_for_load_state("networkidle", timeout=15000)
            except Exception:
                pass
            await page.wait_for_timeout(3000)
            title = await page.title()
            body_text = ""
            try:
                body_text = (await page.inner_text("body")) or ""
            except Exception:
                pass
            info = await page.evaluate(JS_INFO)
            cookies = await ctx.cookies()
            log(f"page: status={status} title_len={len(title)} metas={info.get('metas')} token_meta={'yes' if info.get('token') else 'no'} cookies={[c['name'] for c in cookies]}")
            if status != 200 or waf_text(title + " " + body_text):
                raise Blocked(f"page status={status}")
            token = info.get("token") or ""
            upd = kyiv_str(now_utc(), "%d.%m.%Y %H:%M")

            async def post(token_value, update_fact):
                res = await page.evaluate(JS_POST, {"url": AJAX_URL, "body": form_body(update_fact), "token": token_value})
                return res["status"], res["text"]

            if not token:                                           # токена на странице нет: берём из cookie, как это делает сайт
                st, tx = await post("", upd)
                log(f"ajax without token: status={st}")
                cookies = await ctx.cookies()
                ck = next((c for c in cookies if c["name"].startswith("_csrf")), None)
                if ck is None:
                    if st in (403, 429) or waf_text(tx):
                        raise Blocked(f"ajax status={st}")
                    raise RuntimeError("no csrf cookie")
                token = masked_token(ck["value"])
            st, tx = await post(token, upd)
            log(f"ajax: status={st} bytes={len(tx)}")
            if st in (403, 429) or waf_text(tx):
                raise Blocked(f"ajax status={st}")
            try:
                raw = json.loads(tx)
            except ValueError:
                raise RuntimeError("ajax not json")
            if isinstance(raw, dict) and not raw.get("fact"):       # графика нет: повторить со «старой» отметкой updateFact
                st, tx = await post(token, "01.01.2000 00:00")
                log(f"ajax retry (no fact): status={st}")
                try:
                    raw2 = json.loads(tx)
                    if isinstance(raw2, dict) and raw2.get("fact"):
                        raw = raw2
                except ValueError:
                    pass
            return raw
        finally:
            await browser.close()


# ---------------------------------------------------------------- разбор ответа
def pick(d: dict, *names):
    for n in names:
        if n in d and d[n] is not None:
            return d[n]
    return None


def parse_raw(raw: dict, probe: bool) -> dict:
    if not isinstance(raw, dict):
        raise RuntimeError("answer is not an object")
    houses = raw.get("data") or raw.get("houses") or {}
    want = HOUSE.strip().lower()
    key = next((k for k in houses if str(k).strip().lower() == want), None)
    fact = raw.get("fact") if isinstance(raw.get("fact"), dict) else {}
    log(f"answer: keys={sorted(raw.keys())[:15]} houses={len(houses)} fact_keys={sorted(fact.keys())[:8]}")
    if key is None:
        raise LookupError("house not found")
    e = houses[key] or {}
    groups = e.get("sub_type_reason") or e.get("group_ids") or []
    groups = sorted(str(g) for g in groups)
    log(f"house: entry_keys={sorted(e.keys())} groups={len(groups)} multi={len(groups) > 1}")
    lines = []
    fdata = fact.get("data") if isinstance(fact.get("data"), dict) else {}
    for g in groups:
        days = {}
        for ep, byg in fdata.items():
            try:
                date = kyiv_str(dt.datetime.fromtimestamp(float(ep), dt.timezone.utc), "%Y-%m-%d")
            except (ValueError, OverflowError):
                continue
            day = (byg or {}).get(g)
            if isinstance(day, dict):
                days[date] = [str(day.get(str(h), day.get(h, "unknown"))) for h in range(1, 25)]
        lines.append({"group": g, "days": days})
    log(f"lines: {len(lines)} days_per_line={[len(l['days']) for l in lines]}")
    return {
        "site_updated": pick(raw, "updateTimestamp", "update_timestamp", "lastUpdate"),
        "groups": groups,
        "outage": {"sub_type": e.get("sub_type"), "start_date": e.get("start_date"), "end_date": e.get("end_date"),
                   "outage_type": e.get("type", e.get("outage_type")), "voluntarily": e.get("voluntarily")},
        "show_cur_outage_param": pick(raw, "showCurOutageParam", "show_cur_outage_param"),
        "lines": lines,
        "fact_updated": pick(fact, "update", "updated"),
    }


# ---------------------------------------------------------------- состояние
def load_prev() -> dict:
    try:
        return json.loads(OUT.read_text(encoding="utf-8")) if OUT.exists() else {}
    except (ValueError, OSError):
        return {}


def empty_state() -> dict:
    return {"site_updated": None, "groups": [], "outage": {}, "show_cur_outage_param": None}


def write_state(state: dict, prev: dict) -> None:
    new_text = json.dumps(state, ensure_ascii=False, indent=2, default=str)
    OUT.parent.mkdir(exist_ok=True)
    old_outage = prev.get("outage") if prev else None
    changed = (prev and old_outage != state.get("outage")) or (not prev and any(v not in (None, "") for v in (state.get("outage") or {}).values()))
    if changed:
        with HIST.open("a", encoding="utf-8") as f:
            f.write(json.dumps({k: v for k, v in state.items() if k not in ("fetch", "lines")}, ensure_ascii=False, default=str) + "\n")
    OUT.write_text(new_text, encoding="utf-8")


async def main() -> int:
    now = now_utc()
    probe = REASON == "probe"
    force = REASON in ("force", "probe") or os.environ.get("FORCE") == "1"
    prev = load_prev()
    pf = dict(prev.get("fetch") or {})
    base = {"at": now.isoformat(), "reason": REASON, "attempt_at": pf.get("attempt_at"), "blocked_until": pf.get("blocked_until"),
            "blocked_count": pf.get("blocked_count", 0), "layer": "browser", "error": None}

    if not force:                                               # уровень 0: защита от частых обращений и пауза после блока
        bu = parse_iso(pf.get("blocked_until"))
        ap = parse_iso(pf.get("attempt_at"))
        why = None
        if bu and now < bu:
            why = "cooldown"
        elif ap and now - ap < dt.timedelta(minutes=MIN_GAP_MIN):
            why = "min_gap"
        if why:
            log(f"skip: {why}")
            state = dict(prev) if prev else empty_state()
            state["fetch"] = dict(base, result="skipped", error=why)
            write_state(state, prev)
            return 0

    fetch = dict(base, attempt_at=now.isoformat())
    state = dict(prev) if prev else empty_state()
    try:
        raw = await asyncio.wait_for(browser_fetch(probe), timeout=240)
        parsed = parse_raw(raw, probe)
        state = dict(parsed)
        state["fetch"] = dict(fetch, result="ok", blocked_until=None, blocked_count=0)
        write_state(state, prev)
        log("result=ok")
        return 0
    except Blocked as exc:
        count = int(pf.get("blocked_count") or 0) + 1
        minutes = COOLDOWN_MIN[min(count - 1, len(COOLDOWN_MIN) - 1)]
        state["fetch"] = dict(fetch, result="blocked", error="blocked", blocked_count=count, blocked_until=(now + dt.timedelta(minutes=minutes)).isoformat())
        write_state(state, prev)
        log(f"result=blocked ({exc}), pause {minutes} min")
        return 0
    except LookupError:
        state["fetch"] = dict(fetch, result="error", error="house_not_found")
        write_state(state, prev)
        log("result=error house_not_found")
        return 1
    except Exception as exc:
        state["fetch"] = dict(fetch, result="error", error=f"{type(exc).__name__}")
        write_state(state, prev)
        log(f"result=error {type(exc).__name__}")
        return 1


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except SystemExit:
        raise
    except Exception as exc:
        print(f"[dtek] unexpected error: {type(exc).__name__}", file=sys.stderr)
        sys.exit(1)
