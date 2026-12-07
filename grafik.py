#!/usr/bin/env python3
"""
Актуальна таблиця графіків відключень ДТЕК Одеські електромережі по всіх групах.

Що робить:
  1. Відкриває https://www.dtek-oem.com.ua/ua/shutdowns у справжньому Chromium (Playwright),
     бо сайт закритий антиботом Incapsula.
  2. Дістає з коду сторінки DisconSchedule.fact (усі групи GPV1.1–GPV6.2 по годинах).
  3. Якщо графік на якийсь день змінився або з'явився новий день — малює PNG-таблицю
     і відправляє її в Telegram (канал/чат).

Запуск:
  python grafik.py            # працює постійно, перевіряє кожні INTERVAL_MIN хвилин
  python grafik.py --once     # одна перевірка (для cron)
  python grafik.py --render-only  # тільки намалювати PNG в out/, нічого не відправляти
  python grafik.py --from-json sample.json --render-only   # намалювати з готових даних
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from playwright.sync_api import sync_playwright

try:
    from zoneinfo import ZoneInfo
    KYIV = ZoneInfo("Europe/Kyiv")
except Exception:  # pragma: no cover
    KYIV = timezone(timedelta(hours=2))

BASE = Path(__file__).resolve().parent


# ---------------------------------------------------------------- config
def load_env(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


load_env(BASE / ".env")

DTEK_URL = os.getenv("DTEK_URL", "https://www.dtek-oem.com.ua/ua/shutdowns")
BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")
WATERMARK = os.getenv("WATERMARK", "@odessa_hello")
LANG = os.getenv("LANG_TABLE", "uk")  # uk | ru
INTERVAL_MIN = float(os.getenv("INTERVAL_MIN", "5"))
HEADLESS = os.getenv("HEADLESS", "1") != "0"
SEND_ON_START = os.getenv("SEND_ON_START", "0") == "1"
OUT_DIR = BASE / "out"
STATE_FILE = BASE / "state.json"
PROFILE_DIR = BASE / ".browser-profile"

log = logging.getLogger("grafik")

# ---------------------------------------------------------------- texts
MONTHS = {
    "ru": ["января", "февраля", "марта", "апреля", "мая", "июня", "июля",
           "августа", "сентября", "октября", "ноября", "декабря"],
    "uk": ["січня", "лютого", "березня", "квітня", "травня", "червня", "липня",
           "серпня", "вересня", "жовтня", "листопада", "грудня"],
}
T = {
    "ru": dict(title="График отключений света по группам", time="Время", group="Группа",
               yes="Свет есть.", no="Света нет.", first="Света не будет первые 30 мин.",
               second="Света не будет вторые 30 мин.", maybe="Возможно отключение.",
               updated="Обновлено", caption_new="⚡️ График отключений на {date}",
               caption_upd="🔄 Обновлён график на {date}", changed="Изменения в группах: {groups}"),
    "uk": dict(title="Графік відключень світла по групах", time="Час", group="Група",
               yes="Світло є.", no="Світла немає.", first="Світла не буде перші 30 хв.",
               second="Світла не буде другі 30 хв.", maybe="Можливе відключення.",
               updated="Оновлено", caption_new="⚡️ Графік відключень на {date}",
               caption_upd="🔄 Оновлено графік на {date}", changed="Зміни в групах: {groups}"),
}


def tr(key: str) -> str:
    return T.get(LANG, T["ru"])[key]


def human_date(dt: datetime) -> str:
    return f"{dt.day} {MONTHS.get(LANG, MONTHS['ru'])[dt.month - 1]}"


# ---------------------------------------------------------------- fetch & parse
def extract_fact(html: str) -> dict | None:
    """Дістає JSON з `DisconSchedule.fact = {...}` у тексті сторінки."""
    m = re.search(r"DisconSchedule\.fact\s*=\s*", html)
    if not m:
        return None
    i = m.end()
    if i >= len(html) or html[i] != "{":
        return None
    depth, in_str, esc = 0, False, False
    for k in range(i, len(html)):
        c = html[k]
        if in_str:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
            continue
        if c == '"':
            in_str = True
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return json.loads(html[i:k + 1])
    return None


def fetch_fact(ctx) -> dict:
    page = ctx.new_page()
    try:
        page.goto(DTEK_URL, wait_until="domcontentloaded", timeout=90_000)
        deadline = time.time() + 60
        while time.time() < deadline:
            html = page.content()
            fact = extract_fact(html)
            if fact and fact.get("data"):
                return fact
            # Incapsula може показати проміжну сторінку і перезавантажити — чекаємо
            page.wait_for_timeout(3000)
        raise RuntimeError("Не знайшов DisconSchedule.fact на сторінці (антибот або змінився сайт)")
    finally:
        page.close()


def day_hash(groups: dict) -> str:
    return hashlib.sha256(json.dumps(groups, sort_keys=True).encode()).hexdigest()


def group_sort_key(g: str):
    num = g.replace("GPV", "")
    a, _, b = num.partition(".")
    return (int(a) if a.isdigit() else 99, int(b) if b.isdigit() else 0)


# ---------------------------------------------------------------- render
ICON_OFF = (
    '<svg viewBox="0 0 24 24" class="ic"><path d="M13 2 5 13h6l-1 9 8-11h-6l1-9z" '
    'fill="none" stroke="#28324e" stroke-width="2" stroke-linejoin="round"/>'
    '<path d="M4 4l16 16" stroke="#28324e" stroke-width="2.2" stroke-linecap="round"/></svg>'
)
ICON_BOLT = (
    '<svg viewBox="0 0 24 24" class="bolt"><path d="M13 2 5 13h6l-1 9 8-11h-6l1-9z" '
    'fill="#f5c400"/></svg>'
)

CSS = """
*{box-sizing:border-box;margin:0;padding:0}
body{font-family:Inter,Roboto,'DejaVu Sans',Arial,sans-serif;background:#fff;color:#111}
.wrap{width:1280px;padding:22px 14px 18px;position:relative}
h1{text-align:center;font-weight:500;font-size:34px;margin-bottom:18px}
h1 b{font-weight:800}
table{border-collapse:separate;border-spacing:0;width:100%;table-layout:fixed;
      border:2px solid #c9cdd3;border-radius:10px;overflow:hidden}
th,td{border-right:1px solid #d5d8dd;border-bottom:1px solid #d5d8dd;height:41px;text-align:center}
tr>*:last-child{border-right:none}
tbody tr:last-child td{border-bottom:none}
th.corner{width:142px;height:78px;position:relative;font-weight:400;font-size:17px;
          background:linear-gradient(to top right,#fff calc(50% - 1px),#c9cdd3 50%,#fff calc(50% + 1px))}
th.corner .t{position:absolute;top:10px;right:16px}
th.corner .g{position:absolute;bottom:10px;left:12px}
th.h{font-weight:400;font-size:17px;height:78px}
th.h span{display:inline-block;transform:rotate(-90deg);white-space:nowrap}
td.g{font-weight:700;font-size:19px}
td.c{position:relative;padding:0}
td.no{background:#d6d9de}
td.first{background:linear-gradient(to right,#d6d9de 50%,#fff 50%)}
td.second{background:linear-gradient(to right,#fff 50%,#d6d9de 50%)}
td.maybe{background:repeating-linear-gradient(45deg,#fff 0 5px,#eceef1 5px 10px)}
.ic{width:22px;height:22px;vertical-align:middle}
.bolt{width:14px;height:20px;position:absolute;top:50%;transform:translateY(-50%)}
td.first .bolt{left:calc(50% - 3px)}
td.second .bolt{left:calc(50% - 11px)}
td.first .ic{position:absolute;left:25%;top:50%;transform:translate(-50%,-50%)}
td.second .ic{position:absolute;left:75%;top:50%;transform:translate(-50%,-50%)}
.legend{display:flex;align-items:center;gap:14px;margin-top:20px;font-size:16px;padding:0 4px}
.legend .box{width:30px;height:36px;border:1px solid #c9cdd3;border-radius:3px;position:relative;flex:none}
.legend .item{display:flex;align-items:center;gap:10px}
.legend .upd{margin-left:auto;white-space:nowrap}
.wmlayer{position:absolute;inset:0;overflow:hidden;pointer-events:none;z-index:5}
.wm-big{position:absolute;left:50%;top:50%;transform:translate(-50%,-50%) rotate(-12deg);
    font-weight:900;font-size:150px;letter-spacing:-2px;white-space:nowrap;
    color:rgba(20,30,60,.13);-webkit-text-stroke:2px rgba(255,255,255,.35)}
.wm-tile{position:absolute;inset:-200px;display:flex;flex-wrap:wrap;gap:60px 110px;
    transform:rotate(-12deg);align-content:flex-start}
.wm-tile span{font-weight:800;font-size:26px;color:rgba(20,30,60,.10);white-space:nowrap}
"""


def cell_html(v: str) -> str:
    if v == "yes":
        return '<td class="c"></td>'
    if v in ("no",):
        return f'<td class="c no">{ICON_OFF}</td>'
    if v in ("first", "mfirst"):
        return f'<td class="c first">{ICON_OFF}{ICON_BOLT}</td>'
    if v in ("second", "msecond"):
        return f'<td class="c second">{ICON_OFF}{ICON_BOLT}</td>'
    # maybe / невідомий статус
    return '<td class="c maybe"></td>'


def legend_box(cls: str, inner: str = "") -> str:
    bg = {"yes": "#fff", "no": "#d6d9de",
          "first": "linear-gradient(to right,#d6d9de 50%,#fff 50%)",
          "second": "linear-gradient(to right,#fff 50%,#d6d9de 50%)"}[cls]
    pos = {"first": "left:25%", "second": "left:75%", "no": "left:50%", "yes": ""}[cls]
    ic = (f'<svg viewBox="0 0 24 24" style="position:absolute;{pos};top:50%;'
          f'transform:translate(-50%,-50%);width:16px;height:16px">'
          '<path d="M13 2 5 13h6l-1 9 8-11h-6l1-9z" fill="none" stroke="#28324e" stroke-width="2"/>'
          '<path d="M4 4l16 16" stroke="#28324e" stroke-width="2.2"/></svg>') if cls != "yes" else ""
    return f'<span class="box" style="background:{bg}">{ic}{inner}</span>'


def build_html(day: datetime, groups: dict, updated: str) -> str:
    hours = "".join(
        f'<th class="h"><span>{h - 1:02d}-{h:02d}</span></th>' for h in range(1, 25)
    )
    rows = []
    for g in sorted(groups, key=group_sort_key):
        vals = groups[g]
        cells = "".join(cell_html(vals.get(str(h), "yes")) for h in range(1, 25))
        rows.append(f'<tr><td class="g">{g.replace("GPV", "")}</td>{cells}</tr>')

    upd_txt = updated
    try:
        u = datetime.strptime(updated, "%d.%m.%Y %H:%M")
        upd_txt = f"{human_date(u)} <b>{u:%H:%M}</b>"
    except Exception:
        pass

    wm = ""
    if WATERMARK:
        tiles = "".join(f"<span>{WATERMARK}</span>" for _ in range(60))
        wm = (f'<div class="wmlayer"><div class="wm-tile">{tiles}</div>'
              '</div>')
    return f"""<!doctype html><html><head><meta charset="utf-8"><style>{CSS}</style></head>
<body><div class="wrap" id="card">
<h1>{tr('title')} <b>{human_date(day)}</b></h1>
<div style="position:relative">
<table><thead><tr><th class="corner"><span class="t">{tr('time')}</span>
<span class="g">{tr('group')}</span></th>{hours}</tr></thead>
<tbody>{''.join(rows)}</tbody></table></div>
<div class="legend">
 <span class="item">{legend_box('yes')}{tr('yes')}</span>
 <span class="item">{legend_box('no')}{tr('no')}</span>
 <span class="item">{legend_box('first')}{tr('first')}</span>
 <span class="item">{legend_box('second')}{tr('second')}</span>
 <span class="upd">↻ {tr('updated')} {upd_txt}</span>
</div>{wm}</div></body></html>"""


def render_png(browser_ctx, day: datetime, groups: dict, updated: str, out: Path) -> Path:
    page = browser_ctx.new_page()
    try:
        page.set_viewport_size({"width": 1280, "height": 800})
        page.set_content(build_html(day, groups, updated), wait_until="load")
        out.parent.mkdir(parents=True, exist_ok=True)
        page.locator("#card").screenshot(path=str(out))
    finally:
        page.close()
    return out


# ---------------------------------------------------------------- telegram
def tg_send_photo(path: Path, caption: str) -> None:
    if not BOT_TOKEN or not CHAT_ID:
        log.warning("TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID не задані — не відправляю (%s)", path.name)
        return
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendDocument" if os.getenv("SEND_AS_FILE") == "1" \
        else f"https://api.telegram.org/bot{BOT_TOKEN}/sendPhoto"
    field = "document" if "sendDocument" in url else "photo"
    with path.open("rb") as f:
        r = requests.post(url, data={"chat_id": CHAT_ID, "caption": caption, "parse_mode": "HTML"},
                          files={field: (path.name, f, "image/png")}, timeout=60)
    if not r.ok:
        raise RuntimeError(f"Telegram: {r.status_code} {r.text[:300]}")
    log.info("Відправлено в Telegram: %s", caption.splitlines()[0])


# ---------------------------------------------------------------- state
def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_state(st: dict) -> None:
    STATE_FILE.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")


# ---------------------------------------------------------------- main logic
def process(ctx, fact: dict, render_only: bool, first_run: bool) -> None:
    state = load_state()
    days_state = state.setdefault("days", {})
    updated = fact.get("update", "")
    today_ts = int(fact.get("today") or 0)

    for ts_str, groups in sorted(fact["data"].items(), key=lambda kv: int(kv[0])):
        ts = int(ts_str)
        if today_ts and ts < today_ts:
            continue
        day = datetime.fromtimestamp(ts, KYIV)
        h = day_hash(groups)
        prev = days_state.get(ts_str)
        out = OUT_DIR / f"grafik_{day:%Y-%m-%d}.png"

        if prev and prev.get("hash") == h and not render_only:
            continue

        render_png(ctx, day, groups, updated, out)
        log.info("Намальовано %s", out)
        (OUT_DIR / ("latest.png" if ts == today_ts else "latest_tomorrow.png")).write_bytes(out.read_bytes())

        if not render_only and (not first_run or SEND_ON_START or prev is not None):
            if prev:
                changed = [g.replace("GPV", "") for g in sorted(groups, key=group_sort_key)
                           if prev.get("groups", {}).get(g) != groups[g]]
                caption = tr("caption_upd").format(date=human_date(day))
                if changed:
                    caption += "\n" + tr("changed").format(groups=", ".join(changed))
            else:
                caption = tr("caption_new").format(date=human_date(day))
            tg_send_photo(out, caption)

        days_state[ts_str] = {"hash": h, "groups": groups, "update": updated}

    # прибираємо старі дні зі стану
    if today_ts:
        for k in list(days_state):
            if int(k) < today_ts - 86400:
                days_state.pop(k)
    if not render_only:
        save_state(state)


def run(args) -> None:
    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            str(PROFILE_DIR), headless=HEADLESS, locale="uk-UA", timezone_id="Europe/Kyiv",
            viewport={"width": 1280, "height": 900}, device_scale_factor=2,
            user_agent=("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"),
            args=["--disable-blink-features=AutomationControlled"],
        )
        try:
            if args.from_json:
                fact = json.loads(Path(args.from_json).read_text(encoding="utf-8"))
                process(ctx, fact, render_only=True, first_run=True)
                return

            first_run = not STATE_FILE.exists()
            while True:
                try:
                    fact = fetch_fact(ctx)
                    process(ctx, fact, render_only=args.render_only, first_run=first_run)
                    first_run = False
                except Exception as e:
                    log.error("Помилка: %s", e)
                    if args.once or args.render_only:
                        raise
                if args.once or args.render_only:
                    break
                time.sleep(INTERVAL_MIN * 60)
        finally:
            ctx.close()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="одна перевірка і вихід")
    ap.add_argument("--render-only", action="store_true", help="тільки PNG, без Telegram")
    ap.add_argument("--from-json", help="намалювати з файлу з DisconSchedule.fact")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    run(args)


if __name__ == "__main__":
    main()
