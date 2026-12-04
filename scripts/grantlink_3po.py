from __future__ import annotations

import argparse
import argparse
import concurrent.futures
from datetime import datetime, timezone
import json
import ssl
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
DATA_JS = ROOT / "data.js"
STATE_PATH = ROOT / ".source-monitor" / "state.json"
TIMEOUT_SECONDS = 20
MAX_WORKERS = 12
MANUAL_REVIEW_HOSTS = {"oedc.wvu.edu"}
SIGNAL_FIELDS = ("status", "final_url", "etag", "last_modified", "content_length")


def load_urls() -> list[str]:
    raw = DATA_JS.read_text(encoding="utf-8").strip()
    formats = (
        ("window.RERC_CATALOG = ", "items", "source_url"),
        ("window.GRANT_EXPLORER_DATA = ", "grants", "url"),
    )
    for prefix, collection_key, url_key in formats:
        if raw.startswith(prefix) and raw.endswith(";"):
            data = json.loads(raw[len(prefix) : -1])
            urls = set()
            for item in data.get(collection_key, []):
                for field in (url_key, "coverage_source_url"):
                    value = str(item.get(field, "")).strip()
                    if value:
                        urls.add(value)
            return sorted(urls)
    raise ValueError("data.js is not in a recognized public catalog format")


def probe(url: str) -> dict:
    start = time.time()
    result = {
        "url": url,
        "ok": False,
        "status": None,
        "error": "",
        "elapsed_seconds": None,
        "final_url": url,
        "etag": "",
        "last_modified": "",
        "content_length": "",
    }
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/126.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,application/pdf,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    context = ssl.create_default_context()
    for method in ("HEAD", "GET"):
        try:
            request = urllib.request.Request(url, method=method, headers=headers)
            with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS, context=context) as response:
                status = getattr(response, "status", 200)
                result.update(
                    {
                        "ok": status < 400,
                        "status": status,
                        "error": "",
                        "final_url": response.geturl(),
                        "etag": str(response.headers.get("ETag", "")).strip(),
                        "last_modified": str(response.headers.get("Last-Modified", "")).strip(),
                        "content_length": str(response.headers.get("Content-Length", "")).strip(),
                    }
                )
                break
        except urllib.error.HTTPError as exc:
            if method == "HEAD":
                continue
            result.update({"ok": False, "status": exc.code, "error": str(exc)})
            break
        except Exception as exc:  # noqa: BLE001 - scheduled report records varied provider failures.
            if method == "HEAD":
                continue
            result.update({"ok": False, "error": f"{type(exc).__name__}: {exc}"})
            break
    result["elapsed_seconds"] = round(time.time() - start, 2)
    return result


def is_hard_failure(item: dict) -> bool:
    status = item.get("status")
    host = urlparse(item.get("url", "")).netloc.lower()
    if host in MANUAL_REVIEW_HOSTS:
        return False
    return isinstance(status, int) and status in {404, 410}


def needs_manual_review(item: dict) -> bool:
    return not item["ok"] and not is_hard_failure(item)


def source_signal(item: dict) -> dict:
    return {field: item.get(field) or "" for field in SIGNAL_FIELDS}


def load_previous_state() -> dict:
    if not STATE_PATH.exists():
        return {}
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def compare_source_signals(previous_state: dict, results: list[dict]) -> dict:
    previous = previous_state.get("sources") if isinstance(previous_state.get("sources"), dict) else {}
    current = {item["url"]: source_signal(item) for item in results}
    baseline_created = not bool(previous)
    new_urls = sorted(set(current) - set(previous)) if not baseline_created else []
    removed_urls = sorted(set(previous) - set(current)) if not baseline_created else []
    changed = []
    if not baseline_created:
        for url in sorted(set(previous) & set(current)):
            if previous[url] != current[url]:
                changed.append({"url": url, "before": previous[url], "after": current[url]})

    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(
        json.dumps(
            {
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "sources": current,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return {
        "baseline_created": baseline_created,
        "changed": changed,
        "new_urls": new_urls,
        "removed_urls": removed_urls,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Check public funding and resource source URLs.")
    parser.add_argument("--report-only", action="store_true",
                        help="Report broken URLs as findings without failing a completed scan.")
    args = parser.parse_args()
    urls = load_urls()
    if not urls:
        raise ValueError("The catalog contains no source URLs to check.")
    previous_state = load_previous_state()
    with concurrent.futures.ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        results = list(pool.map(probe, urls))
    failed = [item for item in results if is_hard_failure(item)]
    manual_review = [item for item in results if needs_manual_review(item)]
    bot_blocked = [item for item in manual_review if item.get("status") == 403]
    updates = compare_source_signals(previous_state, results)
    update_count = len(updates["changed"]) + len(updates["new_urls"]) + len(updates["removed_urls"])
    report = {
        "status": (
            "REVIEW"
            if failed
            else ("MANUAL_REVIEW" if manual_review else ("UPDATE_SIGNALS" if update_count else "PASS"))
        ),
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "unique_urls_checked": len(urls),
        "failed_urls": len(failed),
        "manual_review_urls": len(manual_review),
        "bot_blocked_urls": len(bot_blocked),
        "baseline_created": updates["baseline_created"],
        "changed_source_signals": len(updates["changed"]),
        "new_source_urls": len(updates["new_urls"]),
        "removed_source_urls": len(updates["removed_urls"]),
        "changed": updates["changed"],
        "new_urls": updates["new_urls"],
        "removed_urls": updates["removed_urls"],
        "results": results,
    }
    (ROOT / "source-health-report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    lines = [
        "# Source Health Report",
        "",
        f"Unique source links checked: {len(urls)}",
        f"Hard failures: {len(failed)}",
        f"Manual review URLs: {len(manual_review)}",
        f"Bot-blocked URLs: {len(bot_blocked)}",
        f"Monitoring baseline created: {'yes' if updates['baseline_created'] else 'no'}",
        f"Changed source signals: {len(updates['changed'])}",
        f"New source URLs: {len(updates['new_urls'])}",
        f"Removed source URLs: {len(updates['removed_urls'])}",
        "",
    ]
    if updates["changed"]:
        lines.append("## Changed Source Signals")
        lines.extend(f"- {item['url']}" for item in updates["changed"][:100])
    if updates["new_urls"]:
        lines.append("## New Source URLs")
        lines.extend(f"- {url}" for url in updates["new_urls"][:100])
    if updates["removed_urls"]:
        lines.append("## Removed Source URLs")
        lines.extend(f"- {url}" for url in updates["removed_urls"][:100])
    if failed:
        lines.append("## Hard Failures")
        lines.extend(f"- {item['status'] or 'error'}: {item['url']} ({item['error']})" for item in failed[:100])
    if manual_review:
        lines.append("## Manual Review")
        lines.extend(
            f"- {item['status'] or 'error'}: {item['url']} ({item['error']})" for item in manual_review[:100]
        )
    (ROOT / "source-health-report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "unique_urls_checked": len(urls),
                "failed_urls": len(failed),
                "manual_review_urls": len(manual_review),
                "bot_blocked_urls": len(bot_blocked),
                "baseline_created": updates["baseline_created"],
                "changed_source_signals": len(updates["changed"]),
                "new_source_urls": len(updates["new_urls"]),
                "removed_source_urls": len(updates["removed_urls"]),
            },
            indent=2,
        )
    )
    if failed and args.report_only:
        print(f"::warning title=RERC source links need review::{len(failed)} URLs returned HTTP 404 or 410. See the maintenance report.")
    return 1 if failed and not args.report_only else 0


if __name__ == "__main__":
    raise SystemExit(main())
