#!/usr/bin/env python3
"""Build a merged market/NVDA packet JSON from existing outputs."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional
from zoneinfo import ZoneInfo

NY_TZ = ZoneInfo("America/New_York")
OUT_DIR = Path("out")


def load_json(path: Path) -> Optional[Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except json.JSONDecodeError:
        return None


def load_jsonl(path: Path) -> List[Any]:
    if not path.exists():
        return []
    items: List[Any] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            items.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return items


def find_files(out_dir: Path, patterns: Iterable[str]) -> List[Path]:
    matches: List[Path] = []
    for pattern in patterns:
        matches.extend(out_dir.glob(pattern))
    return [p for p in matches if p.is_file()]


def dedupe_headlines(items: List[Dict[str, Any]], limit: int = 20) -> List[Dict[str, Any]]:
    seen = set()
    deduped: List[Dict[str, Any]] = []
    for item in items:
        headline = item.get("headline") or item.get("title") or item.get("text") or ""
        key = headline.strip().lower()
        if not key or key in seen:
            continue
        seen.add(key)
        deduped.append(item)
        if len(deduped) >= limit:
            break
    return deduped


def run_crawl_news(date: str, asof: str, out_json: Path) -> bool:
    cmd = [
        sys.executable,
        "crawl_news.py",
        "--date",
        date,
        "--asof",
        asof,
        "--out_json",
        str(out_json),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    return result.returncode == 0 and out_json.exists()


def get_help(script: str) -> str:
    cp = subprocess.run([sys.executable, script, "-h"], capture_output=True, text=True)
    return (cp.stdout or "") + "\n" + (cp.stderr or "")


def supports(help_text: str, flag: str) -> bool:
    return flag in help_text


def asof_tag(asof: str) -> str:
    return asof.replace(":", "")


def utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _to_text(x: Any) -> str:
    if x is None:
        return ""
    if isinstance(x, bytes):
        return x.decode("utf-8", errors="replace")
    return str(x)


def run_job(
    job_id: str,
    cmd: List[str],
    raw_dir: Path,
    tag: str,
    timeout_s: int = 180,
    cwd: Optional[Path] = None,
) -> Dict[str, Any]:
    raw_dir.mkdir(parents=True, exist_ok=True)
    out_path = raw_dir / f"{job_id}_{tag}.out.txt"
    err_path = raw_dir / f"{job_id}_{tag}.err.txt"

    started = utc_iso()
    t0 = time.time()

    status = "fail"
    code = 1
    stdout = ""
    stderr = ""
    timed_out = False

    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s, cwd=str(cwd) if cwd else None)
        stdout = r.stdout or ""
        stderr = r.stderr or ""
        code = r.returncode
        status = "ok" if code == 0 else "fail"
    except subprocess.TimeoutExpired as e:
        timed_out = True
        stdout = _to_text(e.stdout)
        stderr = _to_text(e.stderr) + "\n[TIMEOUT]\n"
        code = -1
        status = "timeout"

    out_path.write_text(stdout or "", encoding="utf-8")
    err_path.write_text(stderr or "", encoding="utf-8")

    ended = utc_iso()
    duration_s = round(time.time() - t0, 3)
    error_type = ""
    if status == "fail" and code == 2:
        error_type = "cli_mismatch"

    return {
        "id": job_id,
        "cmd": cmd,
        "status": status,
        "returncode": code,
        "timed_out": timed_out,
        "started_utc": started,
        "ended_utc": ended,
        "duration_s": duration_s,
        "seconds": duration_s,
        "error_type": error_type,
        "stdout_path": str(out_path),
        "stderr_path": str(err_path),
    }


def load_market_headlines(out_dir: Path, script_runs: Optional[List[Dict[str, Any]]] = None) -> List[Any]:
    if script_runs:
        for run in script_runs:
            if run.get("id") == "US_News_fj_fast":
                jsonl_path = run.get("out_jsonl")
                if jsonl_path:
                    p = Path(jsonl_path)
                    if p.exists():
                        return load_jsonl(p)

    candidates = find_files(out_dir, ["*headline*.json", "*headline*.jsonl", "*regime_log*.jsonl"])
    items: List[Any] = []
    for path in candidates:
        if path.suffix == ".jsonl":
            items.extend(load_jsonl(path))
        else:
            data = load_json(path)
            if data is None:
                continue
            if isinstance(data, list):
                items.extend(data)
            else:
                items.append(data)
    return items


def load_nvda_headlines(out_dir: Path) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    log_path = out_dir / "news_log.jsonl"
    for entry in load_jsonl(log_path):
        if isinstance(entry, dict):
            items.append(entry)

    nvda_files = find_files(out_dir, ["*nvda*.json", "*nvda*.jsonl"])
    for path in nvda_files:
        if path == log_path:
            continue
        if path.suffix == ".jsonl":
            for entry in load_jsonl(path):
                if isinstance(entry, dict):
                    items.append(entry)
        else:
            data = load_json(path)
            if isinstance(data, list):
                items.extend([d for d in data if isinstance(d, dict)])
            elif isinstance(data, dict):
                items.append(data)
    return dedupe_headlines(items, limit=20)


def load_calendar(out_dir: Path, calendar_json: Optional[str]) -> List[Any]:
    if calendar_json:
        path = Path(calendar_json)
        data = load_json(path)
        if data is None:
            return []
        if isinstance(data, list):
            return data
        return [data]

    candidates = find_files(out_dir, ["*calendar*.json", "*calender*.json", "*calendar*.jsonl", "*calender*.jsonl"])
    for path in candidates:
        if path.suffix == ".jsonl":
            return load_jsonl(path)
        data = load_json(path)
        if data is None:
            continue
        if isinstance(data, list):
            return data
        return [data]
    return []


def load_nvda_snapshot(out_dir: Path) -> Optional[Any]:
    candidates = find_files(out_dir, ["*nvda*snapshot*.json", "*nvda*qqq*.json"]) + list(out_dir.glob("*nvda*dominance*.json"))
    for path in candidates:
        data = load_json(path)
        if data is not None:
            return data
    return None


def load_article_sources(out_dir: Path) -> List[str]:
    patterns = [
        "*apnews*.html",
        "*apnews*.json",
        "*cnbc*.html",
        "*cnbc*.json",
        "*fid*.html",
        "*fid*.json",
        "*invest*.html",
        "*invest*.json",
    ]
    sources = find_files(out_dir, patterns)
    return [str(p) for p in sources]


def parse_time_local(time_local: str, tz: str) -> Optional[datetime]:
    try:
        dt = datetime.strptime(time_local, "%Y-%m-%d %I:%M%p")
        return dt.replace(tzinfo=ZoneInfo(tz))
    except Exception:
        return None


def main() -> int:
    ap = argparse.ArgumentParser(description="Build merged market packet")
    ap.add_argument("--date", required=True, help="Date YYYY-MM-DD")
    ap.add_argument("--asof", required=True, help="As-of time HH:MM")
    ap.add_argument("--out", required=True, help="Output packet path")
    ap.add_argument("--calendar_json", default=None, help="Optional calendar JSON path")
    ap.add_argument("--run_all", action="store_true", help="Run core producers before building packet")
    ap.add_argument("--run-all", dest="run_all", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--audit_jobs", action="store_true", help="Print wired vs. unwired scripts and exit")
    args = ap.parse_args()

    repo_root = Path(__file__).resolve().parents[1]
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    if args.audit_jobs:
        repo_scripts = sorted(
            p.name
            for p in repo_root.glob("*.py")
            if p.is_file() and p.name != "__init__.py"
        )
        wired_scripts = sorted({
            "crawl_news.py",
            "US_News.py",
            "forex_calendar.py",
            "econ_calender.py",
        })
        unwired = sorted(set(repo_scripts) - set(wired_scripts))

        print("WIRED SCRIPTS:")
        for name in wired_scripts:
            print(f"- {name}")
        print("\nNOT WIRED YET:")
        for name in unwired:
            print(f"- {name}")
        return 0
    script_runs: List[Dict[str, Any]] = []
    out_path = Path(args.out)
    out_dir = out_path.parent
    raw_dir = out_dir / "raw"
    tag = asof_tag(args.asof)
    market_snapshot_path = out_dir / f"market_snapshot_{args.date}_{tag}.json"
    fj_risk_path = out_dir / f"fj_risk_{args.date}_{tag}.json"
    forex_calendar_path = out_dir / f"forex_calendar_{args.date}_{tag}.json"
    forex_calendar_window_path = out_dir / f"forex_calendar_window_{args.date}_{tag}.json"
    econ_calendar_path = out_dir / f"econ_calendar_{args.date}_{tag}.json"
    macro_digits_path = out_dir / f"macro_digits_{args.date}_{tag}.json"
    ai_summary_path = out_dir / f"ai_summary_{args.date}_{tag}.json"
    finviz_digest_path = out_dir / f"finviz_digest_{args.date}_{tag}.json"
    tmp_market_snapshot = OUT_DIR / "tmp_market_snapshot.json"
    market_snapshot: Optional[Any] = None
    missing_inputs: List[str] = []

    if args.run_all:
        cmd = [sys.executable, str(repo_root / "crawl_news.py")]
        help_text = get_help(str(repo_root / "crawl_news.py"))
        if supports(help_text, "--date"):
            cmd += ["--date", args.date]
        if supports(help_text, "--asof"):
            cmd += ["--asof", args.asof]
        if supports(help_text, "--out_json"):
            cmd += ["--out_json", str(market_snapshot_path)]
        run = run_job("crawl_news", cmd, raw_dir, f"{args.date}_{tag}", timeout_s=240, cwd=repo_root)
        run["out_json"] = str(market_snapshot_path)
        script_runs.append(run)
        market_snapshot = load_json(market_snapshot_path)

        cmd = [
            sys.executable,
            str(repo_root / "US_News.py"),
            "--mode",
            "live",
            "--fj_tab",
            "My News",
            "--max_items",
            "200",
            "--out_jsonl",
            str(out_dir / f"us_news_fj_fast_{args.date}_{tag}.jsonl"),
            "--raw_only",
        ]
        run = run_job("US_News_fj_fast", cmd, raw_dir, f"{args.date}_{tag}", timeout_s=120, cwd=repo_root)
        run["out_jsonl"] = str(out_dir / f"us_news_fj_fast_{args.date}_{tag}.jsonl")
        script_runs.append(run)

        forex_script = repo_root / "forex_calendar.py"
        if not forex_script.exists():
            script_runs.append({
                "id": "forex_calendar",
                "cmd": [sys.executable, str(forex_script)],
                "status": "missing_script",
                "returncode": 2,
                "timed_out": False,
                "started_utc": utc_iso(),
                "ended_utc": utc_iso(),
                "duration_s": 0.0,
                "seconds": 0.0,
                "error_type": "missing_script",
                "stdout_path": "",
                "stderr_path": "",
                "out_json": str(forex_calendar_window_path),
            })
        else:
            cmd = [
                sys.executable,
                str(forex_script),
                "--tz",
                "America/New_York",
                "--days",
                "14",
                "--currency",
                "USD",
                "--impacts",
                "high,medium,non",
                "--timeout",
                "20",
                "--sleep",
                "0.25",
                "--out_json",
                str(forex_calendar_window_path),
            ]
            run = run_job("forex_calendar", cmd, raw_dir, f"{args.date}_{tag}", timeout_s=120, cwd=repo_root)
            run["out_json"] = str(forex_calendar_window_path)
            script_runs.append(run)

        econ_script = repo_root / "econ_calender.py"
        if not econ_script.exists():
            script_runs.append({
                "id": "econ_calender",
                "cmd": [sys.executable, str(econ_script)],
                "status": "missing_script",
                "returncode": 2,
                "timed_out": False,
                "started_utc": utc_iso(),
                "ended_utc": utc_iso(),
                "duration_s": 0.0,
                "seconds": 0.0,
                "error_type": "missing_script",
                "stdout_path": "",
                "stderr_path": "",
                "out_json": str(econ_calendar_path),
            })
        else:
            cmd = [
                sys.executable,
                str(econ_script),
                "--days",
                "14",
                "--out_json",
                str(econ_calendar_path),
            ]
            run = run_job("econ_calender", cmd, raw_dir, f"{args.date}_{tag}", timeout_s=180, cwd=repo_root)
            run["out_json"] = str(econ_calendar_path)
            script_runs.append(run)

        cmd = [
            sys.executable,
            str(repo_root / "macro_digits.py"),
            "--date",
            args.date,
            "--asof",
            args.asof,
            "--out_json",
            str(macro_digits_path),
        ]
        run = run_job("macro_digits", cmd, raw_dir, f"{args.date}_{tag}", timeout_s=180, cwd=repo_root)
        run["out_json"] = str(macro_digits_path)
        script_runs.append(run)

        cmd = [
            sys.executable,
            str(repo_root / "fj_ai.py"),
            "--headless",
            "1",
            "--date",
            args.date,
            "--out_json",
            str(fj_risk_path),
            "--debug_html",
            str(raw_dir / f"fj_ai_{args.date}_{tag}.html"),
        ]
        run = run_job("fj_ai", cmd, raw_dir, f"{args.date}_{tag}", timeout_s=120, cwd=repo_root)
        run["out_json"] = str(fj_risk_path)
        script_runs.append(run)

        cmd = [
            sys.executable,
            str(repo_root / "gemini_web.py"),
            "--date",
            args.date,
            "--out_json",
            str(ai_summary_path),
        ]
        run = run_job("gemini_web", cmd, raw_dir, f"{args.date}_{tag}", timeout_s=180, cwd=repo_root)
        run["out_json"] = str(ai_summary_path)
        script_runs.append(run)

        cmd = [
            sys.executable,
            str(repo_root / "finviz_ai.py"),
            "--headless",
            "1",
            "--out_dir",
            str(raw_dir / f"finviz_{args.date}_{tag}"),
            "--date",
            args.date,
            "--out_json",
            str(finviz_digest_path),
        ]
        run = run_job("finviz_ai", cmd, raw_dir, f"{args.date}_{tag}", timeout_s=180, cwd=repo_root)
        run["out_json"] = str(finviz_digest_path)
        script_runs.append(run)
    else:
        if run_crawl_news(args.date, args.asof, tmp_market_snapshot):
            market_snapshot = load_json(tmp_market_snapshot)
    if market_snapshot is None:
        missing_inputs.append("market_snapshot")

    finviz_digest = load_json(finviz_digest_path)
    if finviz_digest is None and fj_risk_path.exists():
        fj_risk = load_json(fj_risk_path)
        if fj_risk is not None:
            finviz_digest = {
                "digest_source": "financialjuice",
                "data": fj_risk,
            }
    if finviz_digest is None:
        missing_inputs.append("market_summaries.finviz_digest")

    calendar_items = load_calendar(OUT_DIR, args.calendar_json)
    if not calendar_items:
        missing_inputs.append("calendar_next_24h")

    forex_calendar_window = load_json(forex_calendar_window_path)
    if forex_calendar_window is None:
        missing_inputs.append("forex_calendar_window")
    forex_calendar = forex_calendar_window
    if forex_calendar is None:
        missing_inputs.append("forex_calendar")
    macro_digits = load_json(macro_digits_path)
    if macro_digits is None:
        missing_inputs.append("macro_digits")
    econ_calendar = load_json(econ_calendar_path)
    if econ_calendar is None:
        missing_inputs.append("econ_calendar")
    ai_summary = load_json(ai_summary_path)
    fj_risk = load_json(fj_risk_path)
    if finviz_digest and isinstance(finviz_digest, dict) and finviz_digest.get("success") is False:
        for run in script_runs:
            if run.get("id") == "finviz_ai":
                run["status"] = "fail"
                run["error_type"] = run.get("error_type") or "payload_error"

    calendar_next_7d = {}
    if forex_calendar_window is not None and isinstance(forex_calendar_window, dict):
        events = forex_calendar_window.get("events") or []
        if events:
            calendar_next_7d["forex_usd"] = events
    elif forex_calendar and isinstance(forex_calendar, dict):
        events = forex_calendar.get("events") or []
        if events:
            tz = (forex_calendar.get("meta") or {}).get("tz_display", "America/New_York")
            try:
                asof_dt = datetime.strptime(f"{args.date} {args.asof}", "%Y-%m-%d %H:%M").replace(tzinfo=ZoneInfo(tz))
            except Exception:
                asof_dt = None
            if asof_dt:
                end_dt = asof_dt + timedelta(days=7)
                fx_up_next = []
                for ev in events:
                    t = parse_time_local(ev.get("time_local", ""), tz)
                    if t and asof_dt <= t <= end_dt:
                        fx_up_next.append(ev)
                calendar_next_7d["forex_usd"] = fx_up_next

    market_headlines = load_market_headlines(OUT_DIR, script_runs=script_runs)
    if not market_headlines:
        missing_inputs.append("market_headlines")

    nvda_headlines = load_nvda_headlines(OUT_DIR)
    if not nvda_headlines:
        missing_inputs.append("nvda_headlines")

    nvda_snapshot = load_nvda_snapshot(OUT_DIR)
    if nvda_snapshot is None:
        missing_inputs.append("nvda_snapshot")

    article_sources = load_article_sources(OUT_DIR)
    market_articles = {
        "digests": [],
        "raw_sources": article_sources,
    }
    if not market_articles["digests"] and not market_articles["raw_sources"]:
        missing_inputs.append("market_articles")

    ai_summary_1 = None
    ai_summary_2 = None
    if ai_summary_1 is None:
        missing_inputs.append("market_summaries.ai_summary_1")
    if ai_summary_2 is None:
        missing_inputs.append("market_summaries.ai_summary_2")

    generated_at = datetime.now(NY_TZ).isoformat()
    packet = {
        "meta": {
            "date": args.date,
            "asof_et": args.asof,
            "generated_at_et": generated_at,
            "repo": "news_crawler",
        },
        "market_snapshot": market_snapshot,
        "calendar_next_24h": calendar_items,
        "forex_calendar": forex_calendar,
        "forex_calendar_window": forex_calendar_window,
        "econ_calendar": econ_calendar,
        "macro_digits": macro_digits,
        "fj_risk": fj_risk,
        "ai_summary": ai_summary,
        "calendar_next_7d": calendar_next_7d,
        "market_summaries": {
            "finviz_digest": finviz_digest,
            "ai_summary_1": ai_summary_1,
            "ai_summary_2": ai_summary_2,
        },
        "market_headlines": market_headlines,
        "market_articles": market_articles,
        "nvda_snapshot": nvda_snapshot,
        "nvda_headlines": nvda_headlines,
        "script_runs": script_runs,
        "missing_inputs": missing_inputs,
    }

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(packet, indent=2), encoding="utf-8")

    runs_path = OUT_DIR / "packets" / "runs.jsonl"
    runs_path.parent.mkdir(parents=True, exist_ok=True)
    with runs_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(packet, ensure_ascii=False) + "\n")

    if not out_path.exists():
        return 1
    try:
        json.loads(out_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
