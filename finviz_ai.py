#!/usr/bin/env python3
import argparse
import asyncio
import re
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo
from playwright.async_api import async_playwright

from tools.io_utils import ensure_out_dir, now_et_iso, write_json

FINVIZ_HOME = "https://finviz.com/"
NY_TZ = ZoneInfo("America/New_York")


def _safe_run_id(date_str: str, asof_iso: str, script_name: str) -> str:
    # sanitize iso for filenames/ids
    safe = re.sub(r"[^0-9A-Za-z]+", "", asof_iso)
    return f"{date_str}_{safe}_{script_name}"


def build_payload(*, args, out_dir: Path, data, screenshot_path: Path, error: str = ""):
    script_name = Path(__file__).name
    meta_date = args.date.strip() or datetime.now(NY_TZ).strftime("%Y-%m-%d")
    asof_et = now_et_iso()

    bullets = (data or {}).get("bullets") or []
    title = (data or {}).get("title") or "DAILY DIGEST"
    text = "\n".join(bullets).strip()

    payload = {
        "meta": {
            "source_script": script_name,
            "generated_at_et": asof_et,
            "date": meta_date,
            "asof_et": asof_et,
            "run_id": _safe_run_id(meta_date, asof_et, script_name),
        },
        "source": "finviz",
        "url": FINVIZ_HOME,
        "type": "daily_digest",
        "scope": "MACRO",
        "tags": [],

        "title": title,
        "bullets": bullets,
        "bullet_count": len(bullets),
        "text": text,

        "artifacts": {
            "screenshot": str(screenshot_path),
        },

        "success": bool(bullets),
        "error": error or ("" if bullets else "Clicked, but could not extract Daily Digest bullets."),
    }
    return payload


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--headless", type=int, default=0)
    ap.add_argument("--out_dir", type=str, default="out", help="Output directory (default: out)")
    ap.add_argument("--out_json", type=str, default=None, help="Write digest JSON to a path")
    ap.add_argument("--date", type=str, default="", help="Override date YYYY-MM-DD for metadata")
    args = ap.parse_args()

    out_dir = ensure_out_dir(args.out_dir)

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=bool(args.headless))
        context = await browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/120.0.0.0 Safari/537.36"
            )
        )
        page = await context.new_page()

        data = None
        err = ""

        try:
            # 1) Load
            print(f"Loading {FINVIZ_HOME}...")
            await page.goto(FINVIZ_HOME, wait_until="domcontentloaded")
            await page.wait_for_selector(".js-why-stock-moving-root", timeout=30000)

            # 2) Kill common overlays if they exist
            for txt in ["Accept", "I Agree", "Agree", "OK", "Got it"]:
                loc = page.get_by_role("button", name=re.compile(txt, re.I))
                if await loc.count():
                    try:
                        await loc.first.click(timeout=1500)
                        print(f"Dismissed overlay: {txt}")
                    except:
                        pass

            # 3) Click More
            print("Looking for 'More' button...")
            root = page.locator(".js-why-stock-moving-root")
            more_btn = root.locator("button", has_text=re.compile(r"^\s*More", re.I)).first

            if not await more_btn.count():
                more_btn = page.locator("button", has_text=re.compile(r"^\s*More", re.I)).first

            if await more_btn.count():
                await more_btn.click(timeout=5000)
                print("Clicked 'More' button.")
            else:
                print("Could not find 'More' button. Clicking root container as fallback.")
                await root.click(timeout=5000)

            # 4) Wait for Daily Digest
            print("Waiting for 'Daily Digest' text...")
            try:
                await page.wait_for_selector("text=Daily Digest", timeout=15000)
            except Exception:
                err = "Timed out waiting for 'Daily Digest' text."

            # 5) Screenshot proof (always)
            screenshot_path = out_dir / "finviz_after_click.png"
            await page.screenshot(path=str(screenshot_path), full_page=True)
            print(f"Saved screenshot to {screenshot_path}")

            # 6) Extract from the live DOM
            data = await page.evaluate(r"""
() => {
  const hasText = (node, re) => node && node.textContent && re.test(node.textContent);

  const all = Array.from(document.querySelectorAll("*"));
  const dd = all.find(n => hasText(n, /\bDaily Digest\b/i));
  if (!dd) return null;

  let c = dd;
  for (let i = 0; i < 12; i++) {
    if (!c) break;
    const lis = c.querySelectorAll("ul li");
    if (lis && lis.length) {
      const h = c.querySelector("h1,h2,h3,h4");
      const title = h ? h.textContent.trim() : "";
      const bullets = Array.from(lis).map(li => li.textContent.trim()).filter(Boolean);
      return { title, bullets };
    }
    c = c.parentElement;
  }
  return { title: "", bullets: [] };
}
""")

            if data and data.get("bullets"):
                print("\nDAILY DIGEST")
                print("-----------")
                if data.get("title"):
                    print(data["title"])
                for b in data["bullets"]:
                    print("-", b)

        except Exception as e:
            err = err or f"Unhandled exception: {type(e).__name__}: {e}"
            screenshot_path = out_dir / "finviz_error.png"
            try:
                await page.screenshot(path=str(screenshot_path), full_page=True)
                print(f"Saved error screenshot to {screenshot_path}")
            except:
                pass

        finally:
            # Always write one “main thing” JSON if requested
            if args.out_json:
                # ensure screenshot_path exists in scope
                if "screenshot_path" not in locals():
                    screenshot_path = out_dir / "finviz_no_screenshot.png"

                payload = build_payload(
                    args=args,
                    out_dir=out_dir,
                    data=data,
                    screenshot_path=screenshot_path,
                    error=err,
                )
                write_json(args.out_json, payload)
                print(f"[JSON] Wrote: {args.out_json}")

            await browser.close()


if __name__ == "__main__":
    asyncio.run(main())
