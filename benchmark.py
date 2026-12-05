"""Replay an ordered XYZ tile workload against one Martin deployment."""

import argparse
import asyncio
import csv
import hashlib
import io
import json
import math
import os
import sys
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import perf_counter
from urllib.parse import quote

import httpx


VECTOR_TYPES = {
    "application/vnd.mapbox-vector-tile",
    "application/vnd.maplibre-tile",
    "application/x-protobuf",
    "application/protobuf",
    "application/octet-stream",
}


@dataclass
class Sample:
    tile: str
    latency_ms: float
    status: int | None
    content_type: str
    body_bytes: int
    error: str | None


def load_tiles(path):
    text = path.read_text(encoding="utf-8-sig")
    reader = csv.reader(io.StringIO(text, newline=""), strict=True)
    if next(reader, None) != ["z", "x", "y"]:
        raise ValueError(f"{path}: expected CSV header z,x,y")

    tiles = []
    for row in reader:
        if not row:
            continue
        try:
            z, x, y = map(int, row)
        except ValueError:
            raise ValueError(f"{path}:{reader.line_num}: expected three integers") from None
        if not (0 <= z <= 31 and 0 <= x < 2**z and 0 <= y < 2**z):
            raise ValueError(f"{path}:{reader.line_num}: invalid Web Mercator XYZ tile")
        tiles.append(f"{z}/{x}/{y}")
    if not tiles:
        raise ValueError(f"{path}: no tiles found")
    return tiles


async def fetch_tile(client, tile, timeout, content_types):
    start = perf_counter()
    status = None
    content_type = ""
    body_bytes = 0
    error = None
    try:
        async with asyncio.timeout(timeout):
            async with client.stream("GET", tile) as response:
                status = response.status_code
                content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                async for chunk in response.aiter_bytes():
                    body_bytes += len(chunk)
        if status != 200:
            error = "empty_tile" if status == 204 else f"http_{status}"
        elif not body_bytes:
            error = "empty_tile"
        elif content_types:
            if content_type not in content_types:
                error = "unexpected_content_type"
        elif content_type not in VECTOR_TYPES and not content_type.startswith("image/"):
            error = "unexpected_content_type"
    except (TimeoutError, httpx.TimeoutException):
        error = "timeout"
    except httpx.RequestError as exc:
        error = type(exc).__name__

    return Sample(tile, (perf_counter() - start) * 1000, status, content_type, body_bytes, error)


async def replay(client, tiles, args, *, seconds=None):
    """Use a fixed worker pool and assign tile indices in CSV order."""
    loop = asyncio.get_running_loop()
    started = loop.time()
    deadline = None if seconds is None else started + seconds
    total = len(tiles) * args.replays
    samples = [None] * total if deadline is None else []
    errors = Counter()
    next_index = 0

    async def worker():
        nonlocal next_index
        while True:
            if deadline is None:
                if next_index == total:
                    return
            elif loop.time() >= deadline:
                return
            index = next_index
            next_index += 1
            sample = await fetch_tile(client, tiles[index % len(tiles)], args.timeout, args.tile_content_type)
            if sample.error:
                errors[sample.error] += 1
            if deadline is None:
                samples[index] = sample

    workers = args.concurrency if deadline is not None else min(args.concurrency, total)
    await asyncio.gather(*(worker() for _ in range(workers)))
    return samples, {
        "requests": next_index,
        "elapsed_seconds": loop.time() - started,
        "errors": dict(errors),
    }


def summarize(samples, phase):
    successful = [sample for sample in samples if sample.error is None]
    latencies = sorted(sample.latency_ms for sample in successful)
    count = len(samples)
    return {
        **phase,
        "successes": len(successful),
        "successful_tiles_per_second": len(successful) / phase["elapsed_seconds"],
        "error_rate": (count - len(successful)) / count,
        "p50_ms": latencies[math.ceil(0.50 * len(latencies)) - 1] if latencies else None,
        "p95_ms": latencies[math.ceil(0.95 * len(latencies)) - 1] if latencies else None,
        "status_counts": dict(Counter(str(sample.status) for sample in samples if sample.status is not None)),
    }


async def benchmark(args, tiles):
    source = quote(args.source, safe=",")
    async with httpx.AsyncClient(
        base_url=f"{args.base_url.rstrip('/')}/{source}/",
        limits=httpx.Limits(max_connections=args.concurrency, max_keepalive_connections=args.concurrency),
        timeout=args.timeout,
        follow_redirects=False,
        headers={"Accept-Encoding": "gzip, deflate"},
    ) as client:
        unique_tiles = list(dict.fromkeys(tiles))
        checks = min(10, len(unique_tiles))
        for index in range(checks):
            tile = unique_tiles[index * (len(unique_tiles) - 1) // max(1, checks - 1)]
            sample = await fetch_tile(client, tile, args.timeout, args.tile_content_type)
            if sample.error:
                raise ValueError(
                    f"preflight failed for {args.source}/{tile}: {sample.error} "
                    f"(status={sample.status}, content-type={sample.content_type or 'missing'})"
                )

        _, warmup = await replay(client, tiles, args, seconds=args.warmup_seconds)
        started_at = datetime.now(timezone.utc).isoformat()
        samples, measured = await replay(client, tiles, args)

    return {
        "schema_version": 1,
        "started_at": started_at,
        "config_label": args.config_label,
        "deployment": {
            "martin_version": args.martin_version,
            "dataset_revision": args.dataset_revision,
            "source_type": args.source_type,
            "config_note": args.config_note,
        },
        "settings": {
            "base_url": args.base_url,
            "source": args.source,
            "workload": args.tiles.name,
            "workload_sha256": hashlib.sha256("\n".join(tiles).encode()).hexdigest(),
            "workload_rows": len(tiles),
            "replays": args.replays,
            "concurrency": args.concurrency,
            "warmup_seconds": args.warmup_seconds,
            "timeout_seconds": args.timeout,
            "tile_content_types": sorted(set(args.tile_content_type)),
        },
        "warmup": warmup,
        "summary": summarize(samples, measured),
        "samples": [asdict(sample) for sample in samples],
    }


def write_result(path, result):
    path.parent.mkdir(parents=True, exist_ok=True)
    output = NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False)
    temporary_path = Path(output.name)
    try:
        with output:
            json.dump(result, output, indent=2, allow_nan=False)
            output.write("\n")
        os.replace(temporary_path, path)
    finally:
        temporary_path.unlink(missing_ok=True)


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default=os.environ.get("MARTIN_VPS_URL") or None,
                        help="Martin root URL, including any proxy prefix (default: MARTIN_VPS_URL)")
    parser.add_argument("--source", required=True, help="Martin source ID or comma-separated composite")
    parser.add_argument("--tiles", type=Path, required=True, help="CSV with columns z,x,y in replay order")
    parser.add_argument("--config-label", required=True, help="Name of the active Martin configuration")
    parser.add_argument("--concurrency", type=int, default=1)
    parser.add_argument("--replays", type=int, default=1, help="Number of full CSV passes to measure")
    parser.add_argument("--warmup-seconds", type=float, default=15, help="Warm-up launch window; use 0 to skip")
    parser.add_argument("--timeout", type=float, default=10, help="Total timeout per tile in seconds")
    parser.add_argument("--tile-content-type", action="append", default=[],
                        help="Override accepted MIME types; repeat to accept multiple types")
    parser.add_argument("--martin-version")
    parser.add_argument("--dataset-revision")
    parser.add_argument("--source-type")
    parser.add_argument("--config-note", help="Relevant settings and endpoint path (e.g. direct or proxy)")
    parser.add_argument("--output", type=Path, required=True, help="JSON output path (replaces an existing file)")
    args = parser.parse_args()
    if args.base_url is None:
        parser.error("set MARTIN_VPS_URL or pass --base-url")
    if args.concurrency < 1 or args.replays < 1:
        parser.error("--concurrency and --replays must be positive")
    if not (math.isfinite(args.warmup_seconds) and args.warmup_seconds >= 0):
        parser.error("--warmup-seconds must be finite and nonnegative")
    if not (math.isfinite(args.timeout) and args.timeout > 0):
        parser.error("--timeout must be finite and positive")
    if not args.source.strip() or args.source in {".", ".."} or not args.config_label.strip():
        parser.error("--source must be a source ID and --config-label must not be blank")
    try:
        url = httpx.URL(args.base_url)
    except httpx.InvalidURL:
        parser.error("--base-url / MARTIN_VPS_URL must be a valid HTTP(S) URL")
    if url.scheme not in {"http", "https"} or not url.host or any(c in args.base_url for c in "?#") or url.userinfo:
        parser.error("--base-url / MARTIN_VPS_URL must be an HTTP(S) URL without credentials, a query, or a fragment")
    args.base_url = str(url).rstrip("/")
    args.tile_content_type = [value.strip().lower() for value in args.tile_content_type]
    if args.output.resolve() == args.tiles.resolve():
        parser.error("--output must be different from --tiles")
    return args


def main():
    args = parse_args()
    try:
        tiles = load_tiles(args.tiles)
        result = asyncio.run(benchmark(args, tiles))
        write_result(args.output, result)
    except (OSError, ValueError, csv.Error, httpx.InvalidURL) as exc:
        print(f"benchmark: {exc}", file=sys.stderr)
        return 2

    summary = result["summary"]
    print(f"{args.config_label} | {args.tiles.name} | concurrency {args.concurrency}")
    print(f"{summary['successes']}/{summary['requests']} tiles succeeded in {summary['elapsed_seconds']:.2f}s "
          f"({summary['successful_tiles_per_second']:.2f} tiles/s; {summary['error_rate']:.2%} errors)")
    if summary["successes"]:
        print(f"Successful latency: p50 {summary['p50_ms']:.2f} ms, p95 {summary['p95_ms']:.2f} ms")
    if result["warmup"]["errors"]:
        print(f"Warm-up errors: {result['warmup']['errors']}")
    if summary["errors"]:
        print(f"Measured errors: {summary['errors']}")
    print(f"Results: {args.output}")
    return int(bool(summary["errors"]))


if __name__ == "__main__":
    sys.exit(main())
