"""Reproduce the local Martin cache comparison (requires Docker and httpx)."""

import argparse
import csv
import gzip
import hashlib
import json
import platform
import random
import sqlite3
import struct
import subprocess
import sys
import tempfile
import time
import zlib
from contextlib import contextmanager
from pathlib import Path
from statistics import median
from urllib.request import urlopen


ROOT = Path(__file__).resolve().parents[1]
IMAGE = "ghcr.io/maplibre/martin@sha256:59902019bf9038926ff0c71174237d6852e64c457830a6349abe7090be8818ca"
CASES = [(workload, concurrency) for workload in ("pan", "revisit") for concurrency in (1, 8)]


def command(*args):
    return subprocess.check_output(args, cwd=ROOT, text=True).strip()


def tile_png(z, x, y):
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    size = 128
    pixels = hashlib.shake_128(f"{z}/{x}/{y}".encode()).digest(size * size)
    rows = b"".join(b"\0" + pixels[start:start + size] for start in range(0, len(pixels), size))
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 0, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(rows))
        + chunk(b"IEND", b"")
    )


def write_browse_workload(path):
    """Simulate sessions with local pans, zoom-ins, and occasional returns to a hot area."""
    rng = random.Random(20261205)
    with path.open("w", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(("z", "x", "y"))
        for session in range(32):
            if session % 4 == 0:
                x, y = 650, 1580
            else:
                x, y = rng.randrange(630, 680), rng.randrange(1560, 1610)
            for dx in (0, 1, 2):
                writer.writerows((12, x + dx + i, y + j) for j in range(3) for i in range(3))
            writer.writerows((13, 2 * (x + 2) + i, 2 * y + j) for j in range(3) for i in range(3))


def create_fixture(path, workloads):
    digest = hashlib.sha256()
    coordinates = set()
    for workload in workloads:
        with workload.open(newline="") as file:
            reader = csv.reader(file)
            next(reader)
            coordinates.update(tuple(map(int, row)) for row in reader)

    with sqlite3.connect(path) as database:
        database.executescript("""
            CREATE TABLE metadata (name TEXT PRIMARY KEY, value TEXT);
            INSERT INTO metadata VALUES ('name', 'fixture'), ('format', 'png'),
                ('bounds', '-180,-85,180,85'), ('minzoom', '12'), ('maxzoom', '13');
            CREATE TABLE tiles (zoom_level INTEGER, tile_column INTEGER, tile_row INTEGER,
                tile_data BLOB, PRIMARY KEY (zoom_level, tile_column, tile_row));
        """)
        for z, x, y in sorted(coordinates):
            png = tile_png(z, x, y)
            digest.update(f"{z}/{x}/{y}\n".encode() + png)
            database.execute("INSERT INTO tiles VALUES (?, ?, ?, ?)", (z, x, 2**z - 1 - y, png))
    return digest.hexdigest()


@contextmanager
def martin(directory, cache_mb):
    container = command(
        "docker", "run", "--detach", "--rm", "--publish", "127.0.0.1::3000",
        "--mount", f"type=bind,src={directory},dst=/data,readonly",
        IMAGE, "--workers", "2", "--cache-size", str(cache_mb), "/data/fixture.mbtiles",
    )
    try:
        address = command("docker", "port", container, "3000/tcp")
        url = f"http://{address}"
        limit = time.monotonic() + 10
        while time.monotonic() < limit:
            try:
                with urlopen(f"{url}/health", timeout=1) as response:
                    if response.status == 200:
                        break
            except OSError:
                time.sleep(0.1)
        else:
            raise RuntimeError(f"Martin failed its health check: {command('docker', 'logs', container)}")
        yield url, container
    finally:
        command("docker", "stop", container)


def traffic_report(runs):
    groups = {}
    failures = 0
    warmup_failures = 0
    requests = 0
    for run in runs:
        settings = run["result"]["settings"]
        summary = run["result"]["summary"]
        requests += summary["requests"]
        failures += summary["requests"] - summary["successes"]
        warmup_failures += sum(run["result"]["warmup"]["errors"].values())
        groups.setdefault((run["workload"], settings["concurrency"], run["cache_mb"]), []).append(summary)
    lines = [
        "## Martin synthetic traffic test", "",
        f"{len(runs)} measured runs, {requests:,} tile requests, {failures:,} failed. "
        f"Warm-up failures: {warmup_failures:,}.", "",
        "| Traffic | Concurrency | Cache (MB) | Tiles/s | p50 (ms) | p95 (ms) | Errors |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for (workload, concurrency, cache_mb), summaries in sorted(groups.items()):
        metrics = []
        for key in ("successful_tiles_per_second", "p50_ms", "p95_ms"):
            values = [summary[key] for summary in summaries if summary[key] is not None]
            metrics.append(f"{median(values):.2f}" if values else "—")
        errors = sum(summary["requests"] - summary["successes"] for summary in summaries)
        lines.append(f"| {workload} | {concurrency} | {cache_mb} | {' | '.join(metrics)} | {errors} |")
    lines.extend(["", "Rates and latencies are medians across trials. Raw samples are in the workflow artifact.", ""])
    return "\n".join(lines), failures + warmup_failures


def main(output, traffic_summary):
    proof = {
        "image": IMAGE,
        "martin_version": command("docker", "run", "--rm", IMAGE, "--version"),
        "host": platform.platform(),
        "python": platform.python_version(),
        "runs": [],
    }
    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        workloads = {name: ROOT / "workloads" / f"{name}.csv" for name in ("pan", "revisit")}
        cases = CASES
        if traffic_summary:
            workloads["browse"] = directory / "browse.csv"
            write_browse_workload(workloads["browse"])
            (output.parent / "browse.csv").write_bytes(workloads["browse"].read_bytes())
            cases = [("browse", 8), ("browse", 32), ("revisit", 32)]
        revision = create_fixture(directory / "fixture.mbtiles", workloads.values())
        for trial, cache_sizes in enumerate(((0, 64), (64, 0), (0, 64)), start=1):
            for cache_mb in cache_sizes:
                with martin(directory, cache_mb) as (url, container):
                    start_log = subprocess.run(
                        ["docker", "logs", container], capture_output=True, text=True, check=True
                    )
                    for workload, concurrency in cases:
                        result_path = directory / "run.json"
                        result_path.unlink(missing_ok=True)
                        replays = {"browse": 4, "revisit": 256}[workload] if traffic_summary else 32
                        args = [
                            "benchmark.py", "--base-url", url, "--source", "fixture",
                            "--tiles", str(workloads[workload]), "--config-label", f"cache-{cache_mb}mb",
                            "--concurrency", str(concurrency), "--warmup-seconds", "2" if traffic_summary else "1",
                            "--replays", str(replays),
                            "--martin-version", proof["martin_version"], "--dataset-revision", revision,
                            "--source-type", "MBTiles", "--config-note", f"--workers 2 --cache-size {cache_mb}; Docker loopback",
                            "--output", str(result_path),
                        ]
                        run = subprocess.run([sys.executable, *args], cwd=ROOT, check=False)
                        if run.returncode not in (0, 1):
                            raise SystemExit(run.returncode)
                        proof["runs"].append({
                            "trial": trial,
                            "cache_mb": cache_mb,
                            "workload": workload,
                            "container_log": start_log.stdout + start_log.stderr,
                            "result": json.loads(result_path.read_text(encoding="utf-8")),
                        })

    output.write_bytes(gzip.compress(json.dumps(proof, separators=(",", ":")).encode(), mtime=0))
    if traffic_summary:
        report, failures = traffic_report(proof["runs"])
        traffic_summary.write_text(report, encoding="utf-8")
        return int(failures > 0)
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--traffic-summary", type=Path, help="Run the simulated traffic test and write its Markdown summary")
    args = parser.parse_args()
    raise SystemExit(main(args.output, args.traffic_summary))
