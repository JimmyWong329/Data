#!/usr/bin/env bash
set -euo pipefail
PACKET="${1:-out/packet.json}"

python - "$PACKET" <<'PY'
import json, sys
from pathlib import Path

pkt = json.load(open(sys.argv[1], "r", encoding="utf-8"))
ms = pkt.get("market_snapshot", None)
if ms in (None, {}, [], ""):
    raise SystemExit("FAIL: packet.market_snapshot missing/empty")

runs = pkt.get("script_runs", [])
by_id = {}
for r in runs:
    if isinstance(r, dict) and r.get("id"):
        by_id.setdefault(r["id"], []).append(r)

def _is_ok(run):
    return isinstance(run, dict) and run.get("status") == "ok"

def _check_artifact(path: str):
    if not path:
        return
    p = Path(path)
    if not p.exists():
        raise SystemExit(f"FAIL: artifact missing on disk: {path}")
    if p.suffix == ".json":
        try:
            json.load(p.open("r", encoding="utf-8"))
        except Exception as e:
            raise SystemExit(f"FAIL: invalid JSON artifact {path}: {e}")
    elif p.suffix == ".jsonl":
        ok_line = False
        with p.open("r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                json.loads(line)
                ok_line = True
                break
        if not ok_line:
            raise SystemExit(f"FAIL: JSONL artifact empty: {path}")

def _require_ok(ids, label):
    for rid in ids:
        for run in by_id.get(rid, []):
            if _is_ok(run):
                _check_artifact(run.get("out_json", ""))
                _check_artifact(run.get("out_jsonl", ""))
                return True
    raise SystemExit(f"FAIL: required job not ok: {label}")

_require_ok(["crawl_news"], "crawl_news")

# calendar: forex_calendar OR econ_calendar
_require_ok(["forex_calendar", "econ_calendar"], "calendar (forex or econ)")

# macro_digits required
_require_ok(["macro_digits"], "macro_digits")

# at least one news source
news_ids = ["apnews", "cnbc", "fid", "invest", "US_News", "US_News_fj_fast"]
_require_ok(news_ids, "news source (any)")

print("OK: market_snapshot present")
print("OK: required jobs ok")
PY
