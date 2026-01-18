"""Synthetic load test for the predictive strategy stack.

The script submits concurrent training jobs to the AI Model Ops API and
sends batched prediction requests to the news service in order to surface
throughput and latency characteristics before production rollout.
"""

from __future__ import annotations

import argparse
import json
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Iterable, Sequence

DEFAULT_AI_BASE = "http://localhost:8000/ai-model-ops"
DEFAULT_NEWS_BASE = "http://localhost:8102/news-service"


@dataclass(frozen=True)
class RequestStat:
    """Capture execution metadata for a single HTTP request."""

    endpoint: str
    duration: float
    status: int


def _post(url: str, payload: dict[str, object]) -> RequestStat:
    start = time.perf_counter()
    data = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request) as response:
            status = response.getcode() or 0
    except urllib.error.HTTPError as exc:  # pragma: no cover - best effort utility script
        status = exc.code
    except urllib.error.URLError:  # pragma: no cover - best effort utility script
        status = 0
    duration = time.perf_counter() - start
    return RequestStat(endpoint=url, duration=duration, status=status)


def _submit_training_jobs(base_url: str, total: int) -> Sequence[RequestStat]:
    if total <= 0:
        return []
    now = datetime.now(UTC)
    payloads = []
    for index in range(total):
        offset = timedelta(minutes=index)
        payloads.append(
            {
                "symbol": "BTC-USDT",
                "timeframe": "1h",
                "start_at": (now - offset).isoformat(),
                "end_at": (now - offset + timedelta(hours=1)).isoformat(),
                "features": ["ohlcv", "news"],
                "fusion": {"enable_news_features": True},
            }
        )
    with ThreadPoolExecutor(max_workers=min(8, total)) as executor:
        futures = [executor.submit(_post, f"{base_url}/train_jobs", payload) for payload in payloads]
        return [future.result() for future in as_completed(futures)]


def _send_news_predictions(base_url: str, batches: int, batch_size: int) -> Sequence[RequestStat]:
    if batches <= 0 or batch_size <= 0:
        return []
    payloads = []
    now = datetime.now(UTC)
    for batch in range(batches):
        items = []
        for index in range(batch_size):
            items.append(
                {
                    "id": f"load-{batch}-{index}",
                    "text": "Synthetic market update triggers sentiment recalculation.",
                    "symbols": ["BTC-USDT"],
                    "published_at": (now - timedelta(minutes=index)).isoformat(),
                }
            )
        payloads.append({"publish": True, "items": items})
    with ThreadPoolExecutor(max_workers=min(8, batches)) as executor:
        futures = [executor.submit(_post, f"{base_url}/news/predict", payload) for payload in payloads]
        return [future.result() for future in as_completed(futures)]


def _summarise(label: str, stats: Iterable[RequestStat]) -> None:
    stats = list(stats)
    if not stats:
        print(f"[SKIP] {label}: no requests issued")
        return
    durations = [stat.duration for stat in stats]
    statuses = [stat.status for stat in stats]
    avg = sum(durations) / len(durations)
    p95 = sorted(durations)[int(0.95 * (len(durations) - 1))]
    success = sum(1 for code in statuses if 200 <= code < 300)
    print(f"[SUMMARY] {label}")
    print(f"  requests: {len(stats)} | success: {success}")
    print(f"  avg latency: {avg:.3f}s | p95 latency: {p95:.3f}s")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Synthetic load tester for predictive services")
    parser.add_argument("--ai-base-url", default=DEFAULT_AI_BASE, help="AI Model Ops base URL")
    parser.add_argument("--news-base-url", default=DEFAULT_NEWS_BASE, help="News service base URL")
    parser.add_argument("--train-jobs", type=int, default=3, help="Number of concurrent training jobs to submit")
    parser.add_argument("--news-batches", type=int, default=5, help="Number of news prediction batches to trigger")
    parser.add_argument("--batch-size", type=int, default=10, help="Number of items per prediction batch")
    args = parser.parse_args(argv)

    print("[INFO] starting synthetic load generation…")
    train_stats = _submit_training_jobs(args.ai_base_url, args.train_jobs)
    prediction_stats = _send_news_predictions(args.news_base_url, args.news_batches, args.batch_size)

    _summarise("AI Model Ops training submissions", train_stats)
    _summarise("News prediction batches", prediction_stats)
    print("[INFO] load test complete")
    return 0


if __name__ == "__main__":  # pragma: no cover - script entry point
    raise SystemExit(main())
