#!/usr/bin/env python3
"""
forex_calendar.py

Fetch ForexFactory "Up Next" events for the same range shown in the UI:
  Start = "today" in your chosen timezone
  End   = start + N days (default 7)  -> matches Jan 30, 2026 - Feb 6, 2026 style range

Filter settings (matching your screenshot):
  - Currency: USD only
  - Expected Impact: High + Medium + Non-Economic (grey/white)  (exclude Low/yellow)
  - Event Types: ALL (no filtering)

Fixes (based on your debug output):
  - ForexFactory encodes impact using icon classes like:
      icon--ff-impact-red (High), icon--ff-impact-ora (Medium), icon--ff-impact-yel (Low)
    We now map these explicitly. This prevents:
      * Medium events being missed (e.g., ISM Manufacturing Prices with "-ora")
      * Low (yellow) events being mislabeled as Non-Economic

Install:
  pip install requests beautifulsoup4 lxml pytz

Run:
  python forex_calendar.py --tz America/New_York
  python forex_calendar.py --days 7
  python forex_calendar.py --out_json out/ff_upnext.json
  python forex_calendar.py --debug_html out/ff_debug --debug_missing 1

Notes:
  - Keep request rate low. ForexFactory rate-limits calendar scraping.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time as time_mod
from dataclasses import dataclass, asdict
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import List, Set, Tuple
from urllib.parse import urljoin

import pytz
import requests
from bs4 import BeautifulSoup


BASE_URL = "https://www.forexfactory.com"
CAL_URL = f"{BASE_URL}/calendar"

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)


@dataclass
class FFEvent:
    dt_local: str
    date: str
    time: str
    currency: str
    impact: str
    event: str
    actual: str
    forecast: str
    previous: str
    url: str


_MONTH_ABBR = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]


def ff_day_param(d: date) -> str:
    """Format date to ForexFactory day param like 'jan30.2026' (no leading zero)."""
    return f"{_MONTH_ABBR[d.month - 1]}{d.day}.{d.year}"


def parse_impacts_csv(s: str) -> Set[str]:
    out: Set[str] = set()
    for tok in [t.strip().lower() for t in s.split(",") if t.strip()]:
        if tok in ("high", "h"):
            out.add("High")
        elif tok in ("medium", "med", "m"):
            out.add("Medium")
        elif tok in ("low", "l"):
            out.add("Low")
        elif tok in ("non", "nonecon", "non-economic", "noneconomic", "holiday", "grey", "gray", "white"):
            out.add("Non-Economic")
        else:
            raise ValueError(f"Unknown impact token: {tok!r}")
    return out


def clean_text(x: str) -> str:
    return re.sub(r"\s+", " ", (x or "").strip())


def _wrap_request_timeout(fn, timeout: int):
    def wrapped(method, url, **kwargs):
        kwargs.setdefault("timeout", timeout)
        return fn(method, url, **kwargs)
    return wrapped


def make_session(timeout: int) -> requests.Session:
    s = requests.Session()
    s.headers.update(
        {
            "User-Agent": UA,
            "Accept-Language": "en-US,en;q=0.9",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Connection": "keep-alive",
        }
    )
    s.request = _wrap_request_timeout(s.request, timeout)  # type: ignore
    return s


def _collect_attr_tokens(el) -> List[str]:
    toks: List[str] = []
    if el is None:
        return toks
    toks += [str(c) for c in el.get("class", [])]
    for k in ("title", "aria-label", "alt", "data-title", "data-tooltip", "data-original-title", "data-impact", "style"):
        v = el.get(k)
        if v:
            toks.append(str(v))
    return toks


def _impact_from_text_blob(blob: str) -> str:
    """
    ForexFactory encodes impact primarily via icon classes.
    Your debug output shows these exact suffixes:

      icon--ff-impact-red  -> High
      icon--ff-impact-ora  -> Medium
      icon--ff-impact-yel  -> Low

    Some non-economic/holiday rows may appear as wht/gra/gry/hol.
    """
    b = blob.lower()

    # 1) Strongest signal: ff-impact-* icon suffix
    m = re.search(r"ff-impact-(red|ora|yel|wht|gra|gry|hol)\b", b)
    if m:
        code = m.group(1)
        if code == "red":
            return "High"
        if code == "ora":
            return "Medium"
        if code == "yel":
            return "Low"
        return "Non-Economic"

    # 2) Numeric hint (sometimes present): 1=low, 2=medium, 3=high
    m = re.search(r'data-impact\s*=\s*["\']?(\d)', b)
    if m:
        n = int(m.group(1))
        if n == 3:
            return "High"
        if n == 2:
            return "Medium"
        if n == 1:
            return "Low"

    # 3) Conservative keyword fallback (avoid misclassifying normal text)
    if "high impact" in b or "impact--high" in b:
        return "High"
    if "medium impact" in b or "impact--medium" in b or "impact--med" in b:
        return "Medium"
    if "low impact" in b or "impact--low" in b:
        return "Low"
    if "non-economic" in b or "noneconomic" in b or "holiday" in b:
        return "Non-Economic"

    return "Unknown"


def parse_impact(tr, impact_td) -> Tuple[str, str]:
    toks: List[str] = []

    if impact_td is not None:
        toks += _collect_attr_tokens(impact_td)
        for el in impact_td.find_all(True):
            toks += _collect_attr_tokens(el)
        toks.append(impact_td.get_text(" ", strip=True))
        toks.append(str(impact_td))

    toks += _collect_attr_tokens(tr)
    for el in tr.find_all(True):
        toks += _collect_attr_tokens(el)

    toks.append(str(tr))

    blob = " ".join([t for t in toks if t])
    return _impact_from_text_blob(blob), blob


def pick_cell_text(tr, class_re: str) -> str:
    td = tr.find("td", class_=re.compile(class_re))
    return clean_text(td.get_text(" ", strip=True)) if td else ""


def pick_event_title_and_url(tr) -> Tuple[str, str]:
    td = tr.find("td", class_=re.compile(r"calendar__event|event"))
    if not td:
        return "", ""
    a = td.find("a", href=True)
    title = clean_text(a.get_text(" ", strip=True)) if a else clean_text(td.get_text(" ", strip=True))
    url = urljoin(BASE_URL, a["href"]) if a else ""
    return title, url


def parse_calendar_day(html: str, day: date, tz: pytz.BaseTzInfo, debug_missing: bool = False) -> List[FFEvent]:
    soup = BeautifulSoup(html, "lxml")
    table = soup.find("table", class_=re.compile(r"calendar__table|calendar"))
    if table is None:
        raise RuntimeError("Could not find calendar table (possible block/structure change).")

    events: List[FFEvent] = []
    last_time = ""

    for tr in table.find_all("tr"):
        if tr.find("th"):
            continue

        time_txt = pick_cell_text(tr, r"calendar__time|time")
        if time_txt:
            last_time = time_txt
        time_txt = last_time or time_txt or ""

        currency = pick_cell_text(tr, r"calendar__currency|currency")
        if not currency:
            for td in tr.find_all("td"):
                txt = clean_text(td.get_text(" ", strip=True))
                if re.fullmatch(r"[A-Z]{3}", txt):
                    currency = txt
                    break
        if not currency:
            continue

        impact_td = tr.find("td", class_=re.compile(r"calendar__impact|impact"))
        impact, blob = parse_impact(tr, impact_td)

        event_title, event_url = pick_event_title_and_url(tr)
        if not event_title:
            continue

        actual = pick_cell_text(tr, r"calendar__actual|actual")
        forecast = pick_cell_text(tr, r"calendar__forecast|forecast")
        previous = pick_cell_text(tr, r"calendar__previous|previous")

        dstr = day.isoformat()
        dt_local = f"{dstr} {time_txt}" if time_txt else dstr

        if debug_missing and impact == "Unknown" and currency.upper() == "USD":
            short = re.sub(r"\s+", " ", blob)[:350]
            print(f"[DEBUG] Unknown impact row: {dstr} {time_txt} {currency} | {event_title} | blob~ {short}", file=sys.stderr)

        events.append(
            FFEvent(
                dt_local=dt_local,
                date=dstr,
                time=time_txt,
                currency=currency,
                impact=impact,
                event=event_title,
                actual=actual,
                forecast=forecast,
                previous=previous,
                url=event_url,
            )
        )

    return events


def print_table(rows: List[FFEvent]) -> None:
    headers = ["Date", "Time", "CCY", "Impact", "Event", "Actual", "Forecast", "Previous"]
    data = [[r.date, r.time, r.currency, r.impact, r.event, r.actual, r.forecast, r.previous] for r in rows]

    widths = [len(h) for h in headers]
    for row in data:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(str(cell)))

    def fmt_row(row):
        return "| " + " | ".join(str(c).ljust(widths[i]) for i, c in enumerate(row)) + " |"

    sep = "|-" + "-|-".join("-" * w for w in widths) + "-|"

    print(fmt_row(headers))
    print(sep)
    for row in data:
        print(fmt_row(row))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tz", default="America/New_York")
    ap.add_argument("--days", type=int, default=7, help="Days after start (inclusive). Use 14 if your UI shows 2 weeks.")
    ap.add_argument("--currency", default="USD", help="3-letter code or ALL")
    ap.add_argument("--impacts", default="high,medium,non", help="Comma list: high,medium,non,low")
    ap.add_argument("--out_json", default="")
    ap.add_argument("--debug_html", default="", help="Folder to save raw HTML per day")
    ap.add_argument("--debug_missing", type=int, default=0, help="1 = log USD rows with Unknown impact")
    ap.add_argument("--sleep", type=float, default=0.25)
    ap.add_argument("--timeout", type=int, default=20)
    args = ap.parse_args()

    try:
        tz = pytz.timezone(args.tz)
    except Exception as e:
        print(f"[ERROR] Invalid timezone: {args.tz!r}: {e}", file=sys.stderr)
        return 2

    impacts = parse_impacts_csv(args.impacts)
    currency_filter = args.currency.upper().strip()

    start = datetime.now(tz).date()
    end = start + timedelta(days=args.days)

    print(f"[INFO] Range: {start.isoformat()} -> {end.isoformat()} (inclusive)")
    print(f"[INFO] Filters: currency={currency_filter}, impacts={sorted(impacts)}")

    session = make_session(args.timeout)

    debug_dir = Path(args.debug_html).expanduser() if args.debug_html else None
    if debug_dir:
        debug_dir.mkdir(parents=True, exist_ok=True)

    all_rows: List[FFEvent] = []
    d = start
    while d <= end:
        url = f"{CAL_URL}?day={ff_day_param(d)}"
        r = session.get(url)
        if r.status_code != 200:
            print(f"[ERROR] HTTP {r.status_code} for {url}", file=sys.stderr)
            return 3

        html = r.text
        if debug_dir:
            out = debug_dir / f"ff_{d.isoformat()}.html"
            out.write_text(html, encoding="utf-8")
            print(f"[DEBUG] Saved {out}", file=sys.stderr)

        rows = parse_calendar_day(html, d, tz, debug_missing=bool(args.debug_missing))

        for ev in rows:
            if currency_filter != "ALL" and ev.currency.upper() != currency_filter:
                continue
            if ev.impact not in impacts:
                continue
            all_rows.append(ev)

        time_mod.sleep(args.sleep)
        d += timedelta(days=1)

    def sort_key(ev: FFEvent):
        t = (ev.time or "").lower()
        if t == "all day":
            return (ev.date, 0, 0, 0)
        if t == "tentative":
            return (ev.date, 2, 0, 0)
        m = re.match(r"(\d{1,2}):(\d{2})(am|pm)", t)
        if m:
            hh = int(m.group(1)) % 12
            mm = int(m.group(2))
            if m.group(3) == "pm":
                hh += 12
            return (ev.date, 1, hh, mm)
        return (ev.date, 1, 99, 99)

    all_rows.sort(key=sort_key)

    if not all_rows:
        print("[WARN] No events matched your filters in that range.")
    else:
        print_table(all_rows)

    if args.out_json:
        outp = Path(args.out_json).expanduser()
        outp.parent.mkdir(parents=True, exist_ok=True)
        outp.write_text(json.dumps([asdict(x) for x in all_rows], indent=2), encoding="utf-8")
        print(f"[INFO] Wrote {len(all_rows)} events to {outp}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
