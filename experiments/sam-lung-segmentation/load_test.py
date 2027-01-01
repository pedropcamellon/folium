# /// script
# requires-python = ">=3.12"
# dependencies = ["pillow>=11"]
# ///
"""Concurrent load test against sam_server.py. Runs on the host; stdlib HTTP + Pillow for boxes.

Usage:
    uv run load_test.py --tag cpus2 --container folium-sam-server
"""

import argparse
import json
import logging
import statistics
import subprocess
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from PIL import Image

logger = logging.getLogger("load_test")

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
RESULTS_DIR = ROOT / "results"
UNITS = {"B": 1 / 1024 / 1024, "KiB": 1 / 1024, "MiB": 1.0, "GiB": 1024.0}


def load_requests() -> list[tuple[bytes, tuple[int, int, int, int]]]:
    """(image bytes, reference-lung box) for every sample image and both masks."""
    items = []
    for path in sorted((DATA_DIR / "CXR_png").glob("*.png")):
        body = path.read_bytes()
        for folder in ("leftMask", "rightMask"):
            box = Image.open(DATA_DIR / "ManualMask" / folder / path.name).convert("L").getbbox()
            if box:
                items.append((body, box))
    return items


def post(url: str, body: bytes, box: tuple[int, int, int, int]) -> tuple[float, dict[str, Any]]:
    x0, y0, x1, y1 = box
    req = urllib.request.Request(
        f"{url}/segment?x0={x0}&y0={y0}&x1={x1 - 1}&y1={y1 - 1}",
        data=body,
        headers={"Content-Type": "application/octet-stream"},
    )
    start = time.perf_counter()
    with urllib.request.urlopen(req, timeout=600) as resp:
        payload = json.loads(resp.read())
    return (time.perf_counter() - start) * 1000, payload


def parse_mem_mb(usage: str) -> float:
    value = usage.split("/")[0].strip()
    for unit in sorted(UNITS, key=len, reverse=True):
        if value.endswith(unit):
            return float(value[: -len(unit)]) * UNITS[unit]
    return 0.0


class MemorySampler(threading.Thread):
    """Polls `docker stats` for the container's memory usage and keeps the peak."""

    def __init__(self, container: str) -> None:
        super().__init__(daemon=True)
        self.container = container
        self.peak_mb = 0.0
        self.stop = threading.Event()

    def run(self) -> None:
        while not self.stop.is_set():
            out = subprocess.run(
                ["docker", "stats", "--no-stream", "--format", "{{.MemUsage}}", self.container],
                capture_output=True,
                text=True,
                check=False,
            )
            if out.returncode == 0 and out.stdout.strip():
                self.peak_mb = max(self.peak_mb, parse_mem_mb(out.stdout))


def pct(values: list[float], q: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, round(q / 100 * (len(ordered) - 1)))]


def run_level(url: str, container: str, items: list, concurrency: int, n: int) -> dict[str, Any]:
    latencies: list[float] = []
    server: list[dict[str, Any]] = []
    errors = 0
    sampler = MemorySampler(container)
    sampler.start()

    def one(i: int) -> None:
        nonlocal errors
        body, box = items[i % len(items)]
        try:
            ms, payload = post(url, body, box)
        except OSError as exc:
            logger.warning("request %d failed: %s", i, exc)
            errors += 1
            return
        latencies.append(ms)
        server.append(payload)

    start = time.perf_counter()
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        list(pool.map(one, range(n)))
    wall = time.perf_counter() - start
    sampler.stop.set()
    sampler.join()
    return {
        "concurrency": concurrency,
        "requests": n,
        "errors": errors,
        "wall_s": round(wall, 2),
        "throughput_rps": round(len(latencies) / wall, 3),
        "p50_ms": round(statistics.median(latencies)),
        "p95_ms": round(pct(latencies, 95)),
        "max_ms": round(max(latencies)),
        "encoder_ms_median": round(statistics.median(s["encoder_ms"] for s in server)),
        "queue_ms_median": round(statistics.median(s["queue_ms"] for s in server)),
        "peak_mem_mb": round(sampler.peak_mb),
    }


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--url", default="http://127.0.0.1:8000")
    parser.add_argument("--container", default="folium-sam-server")
    parser.add_argument("--concurrency", type=int, nargs="+", default=[1, 2, 4, 8])
    parser.add_argument("--requests", type=int, default=16, help="requests per level")
    parser.add_argument("--tag", required=True, help="results/load_<tag>.json")
    args = parser.parse_args()

    items = load_requests()
    post(args.url, *items[0])  # warm-up
    rows = []
    for level in args.concurrency:
        row = run_level(args.url, args.container, items, level, args.requests)
        logger.info(json.dumps(row))
        rows.append(row)
    RESULTS_DIR.mkdir(exist_ok=True)
    dest = RESULTS_DIR / f"load_{args.tag}.json"
    dest.write_text(json.dumps(rows, indent=2))
    logger.info("wrote %s", dest)


if __name__ == "__main__":
    main()
