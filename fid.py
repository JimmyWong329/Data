#!/usr/bin/env python3
"""
fid.py

Scrape ONE article from Fidelity "US Markets" and output a pipeline-friendly JSON / JSONL payload.

Run:
  python fid.py --headless 1 --out_json out/fid_article.json
  python fid.py --headless 1 --out_jsonl out/fid_article.jsonl
  python fid.py --headless 0 --debug_html out_listing.html --debug_article_html out_article.html
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Dict, Optional
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup

from crawl4ai import AsyncWebCrawler, BrowserConfig, CrawlerRunConfig, CacheMode

from tools.io_utils import append_jsonl, ensure_out_dir, now_et_iso, write_json


LISTING_URL = "https://www.fidelity.com/news/us-markets"
BASE_URL = "https://www.fidelity.com"
NY_TZ = ZoneInfo("America/New_York")

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)


def _best_html(result) -> str:
    # Crawl4AI returns multiple HTML variants; cleaned_html is usually best for parsing.
    return (getattr(result, "cleaned_html", None) or getattr(result, "html", None) or "").strip()


def _safe_run_id(date_str: str, asof_iso: str, script_name: str) -> str:
    safe = re.sub(r"[^0-9A-Za-z]+", "", asof_iso)
    return f"{date_str}_{safe}_{script_name}"


def extract_first_article_url(listing_html: str) -> str:
    soup = BeautifulSoup(listing_html, "lxml")

    a = soup.select_one("td[data-title='Title'] a[href^='/news/article/']")
    if not a:
        a = soup.select_one("a[href^='/news/article/']")

    if not a or not a.get("href"):
        m = re.search(r'href="(/news/article/[^"]+)"', listing_html)
        if not m:
            raise RuntimeError("Could not find an article link on the listing page.")
        href = m.group(1)
    else:
        href = a["href"]

    return urljoin(BASE_URL, href)


def _extract_published_at(soup: BeautifulSoup) -> str:
    """
    Best-effort:
      1) meta tags like article:published_time
      2) <time datetime="...">
      3) regex in visible byline/meta text
    Returns a string (ISO if available), else "".
    """
    # 1) meta tags
    for sel in [
        "meta[property='article:published_time']",
        "meta[name='article:published_time']",
        "meta[name='pubdate']",
        "meta[name='publish-date']",
        "meta[name='date']",
    ]:
        m = soup.select_one(sel)
        if m and m.get("content"):
            return m["content"].strip()

    # 2) time tag
    t = soup.find("time")
    if t:
        if t.get("datetime"):
            return t["datetime"].strip()
        txt = t.get_text(" ", strip=True)
        if txt:
            return txt

    # 3) regex scan of any likely meta block
    text = soup.get_text(" ", strip=True)
    # Examples: "Jan 30, 2026", "January 30, 2026", maybe includes time.
    m = re.search(
        r"\b(Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|"
        r"Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\s+\d{1,2},\s+\d{4}\b",
        text,
        flags=re.I,
    )
    return m.group(0).strip() if m else ""


def extract_article_fields(article_html: str) -> Dict[str, str]:
    soup = BeautifulSoup(article_html, "lxml")

    root = soup.select_one("#scl-news-article") or soup.select_one("div.scl-news-article") or soup

    title_el = root.select_one("h1.scl-news-article--heading") or root.find("h1")
    title = title_el.get_text(" ", strip=True) if title_el else ""

    # Byline/author/meta area varies; keep best effort
    byline_el = root.select_one("p.scl-news-article--author") or root.find("p")
    byline = byline_el.get_text(" ", strip=True) if byline_el else ""

    published_at = _extract_published_at(root if isinstance(root, BeautifulSoup) else soup)

    body_block = root.select_one("div.scl-news-article--description")
    chunks = []
    if body_block:
        for el in body_block.select("p, h2, h3, li"):
            t = el.get_text(" ", strip=True)
            if t:
                chunks.append(t)
    body = "\n\n".join(chunks).strip()

    # Full text (title + byline + body, but keep fields separate too)
    parts = [p for p in [title, byline, body] if p]
    text = "\n\n".join(parts).strip()

    return {
        "title": title,
        "byline": byline,
        "published_at": published_at,
        "body": body,
        "text": text,
    }


def build_payload(
    *,
    args,
    article_url: str,
    fields: Dict[str, str],
    raw_html_path: str,
    success: bool,
    error: str,
) -> Dict:
    script_name = Path(__file__).name
    asof_et = now_et_iso()
    meta_date = args.date.strip() or datetime.now(NY_TZ).strftime("%Y-%m-%d")

    title = fields.get("title") or ""
    byline = fields.get("byline") or ""
    published_at = fields.get("published_at") or ""
    text = fields.get("text") or ""
    body = fields.get("body") or ""

    payload = {
        "meta": {
            "source_script": script_name,
            "generated_at_et": asof_et,
            "date": meta_date,
            "asof_et": asof_et,
            "run_id": _safe_run_id(meta_date, asof_et, script_name),
        },
        "source": "fidelity",
        "url": article_url,
        "type": "article",
        "scope": "MARKETS",
        "tags": [],

        "title": title,
        "byline": byline,
        "published_at": published_at,  # best-effort string (often ISO from meta tags)
        "body": body,
        "text": text,
        "text_len": len(text),
        "text_excerpt": text[:700],

        "tickers_mentioned": [],
        "key_points": [],

        "raw_html_path": raw_html_path,

        "success": bool(success and text),
        "error": error or ("" if (success and text) else "No article text extracted."),
    }
    return payload


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default=LISTING_URL)
    ap.add_argument("--headless", type=int, default=1)
    ap.add_argument("--debug_html", default="")
    ap.add_argument("--debug_article_html", default="")
    ap.add_argument("--out_dir", type=str, default="out", help="Output directory (default: out)")
    ap.add_argument("--out_json", type=str, default=None, help="Write JSON output to a path")
    ap.add_argument("--out_jsonl", type=str, default=None, help="Write JSONL output to a path")
    ap.add_argument("--out_raw_html", type=str, default="", help="Write raw HTML to a path")
    ap.add_argument("--date", type=str, default="", help="Override date YYYY-MM-DD for metadata")
    args = ap.parse_args()

    out_dir = ensure_out_dir(args.out_dir)

    browser_cfg = BrowserConfig(
        headless=bool(args.headless),
        browser_type="chromium",
        viewport_width=1400,
        viewport_height=900,
        user_agent=UA,
        text_mode=True,
        enable_stealth=True,
    )

    listing_run_cfg = CrawlerRunConfig(
        cache_mode=CacheMode.BYPASS,
        wait_until="domcontentloaded",
        page_timeout=90000,
        wait_for="css:a[href^='/news/article/']",
        wait_for_timeout=90000,
        remove_overlay_elements=True,
        scan_full_page=True,
        scroll_delay=0.2,
        excluded_tags=["nav", "footer", "header"],
        delay_before_return_html=0.2,
    )

    article_run_cfg = CrawlerRunConfig(
        cache_mode=CacheMode.BYPASS,
        wait_until="domcontentloaded",
        page_timeout=90000,
        wait_for="css:div.scl-news-article--description",
        wait_for_timeout=90000,
        remove_overlay_elements=True,
        excluded_tags=["nav", "footer", "header"],
        delay_before_return_html=0.2,
    )

    # Defaults for error-path payloads
    article_url = ""
    raw_html_path = ""
    fields: Dict[str, str] = {"title": "", "byline": "", "published_at": "", "body": "", "text": ""}
    success = False
    err = ""

    try:
        async with AsyncWebCrawler(config=browser_cfg) as crawler:
            # 1) Listing
            listing_res = await crawler.arun(args.url, config=listing_run_cfg)
            if not listing_res.success:
                raise RuntimeError(f"Listing crawl failed: {listing_res.error_message}")

            listing_html = _best_html(listing_res)
            if args.debug_html:
                Path(args.debug_html).write_text(listing_html, encoding="utf-8")

            article_url = extract_first_article_url(listing_html)

            # 2) Article
            article_res = await crawler.arun(article_url, config=article_run_cfg)
            if not article_res.success:
                raise RuntimeError(f"Article crawl failed: {article_res.error_message}")

            # Use raw HTML because cleaned_html can strip JS-rendered containers on Fidelity.
            article_html = (getattr(article_res, "html", None) or "").strip()
            success = True

            if args.debug_article_html:
                Path(args.debug_article_html).write_text(article_html, encoding="utf-8")

            # Extract fields
            fields = extract_article_fields(article_html)

            # Print (optional terminal output)
            print("=" * 100)
            print("Fidelity | US Markets | Article")
            print(article_url)
            print("=" * 100)
            print(fields["text"] if fields["text"] else "[No article text extracted -- inspect HTML with --debug_article_html]")
            print("=" * 100)

            # Save raw HTML
            if args.out_raw_html:
                raw_path = Path(args.out_raw_html)
                raw_path.parent.mkdir(parents=True, exist_ok=True)
                raw_path.write_text(article_html, encoding="utf-8")
                raw_html_path = str(raw_path)
            elif args.out_json or args.out_jsonl:
                meta_date = args.date.strip() or datetime.now(NY_TZ).strftime("%Y-%m-%d")
                raw_path = out_dir / "raw" / f"fid_{meta_date}_0000.html"
                raw_path.parent.mkdir(parents=True, exist_ok=True)
                raw_path.write_text(article_html, encoding="utf-8")
                raw_html_path = str(raw_path)

    except Exception as e:
        err = f"{type(e).__name__}: {e}"

    # Write JSON/JSONL if requested (ALWAYS, even on failure)
    if args.out_json or args.out_jsonl:
        payload = build_payload(
            args=args,
            article_url=article_url or LISTING_URL,
            fields=fields,
            raw_html_path=raw_html_path,
            success=success,
            error=err,
        )
        if args.out_json:
            write_json(Path(args.out_json), payload)
        if args.out_jsonl:
            append_jsonl(Path(args.out_jsonl), payload)


if __name__ == "__main__":
    asyncio.run(main())
