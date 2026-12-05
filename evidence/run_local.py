"""Reproduce the local Martin cache comparison (requires Docker and httpx)."""

import csv
import gzip
import hashlib
import json
import platform
import sqlite3
import struct
import subprocess
import sys
import tempfile
import time
import zlib
from contextlib import contextmanager
from pathlib import Path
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


def create_fixture(path):
    digest = hashlib.sha256()
    coordinates = set()
    for workload in ("pan", "revisit"):
        with (ROOT / "workloads" / f"{workload}.csv").open(newline="") as file:
            coordinates.update(tuple(map(int, row)) for row in list(csv.reader(file))[1:])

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


def main(output):
    proof = {
        "image": IMAGE,
        "martin_version": command("docker", "run", "--rm", IMAGE, "--version"),
        "host": platform.platform(),
        "python": platform.python_version(),
        "runs": [],
    }
    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        revision = create_fixture(directory / "fixture.mbtiles")
        for trial, cache_sizes in enumerate(((0, 64), (64, 0), (0, 64)), start=1):
            for cache_mb in cache_sizes:
                with martin(directory, cache_mb) as (url, container):
                    start_log = subprocess.run(
                        ["docker", "logs", container], capture_output=True, text=True, check=True
                    )
                    for workload, concurrency in CASES:
                        result_path = directory / "run.json"
                        args = [
                            "benchmark.py", "--base-url", url, "--source", "fixture",
                            "--tiles", f"workloads/{workload}.csv", "--config-label", f"cache-{cache_mb}mb",
                            "--concurrency", str(concurrency), "--warmup-seconds", "1", "--replays", "32",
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


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("usage: python evidence/run_local.py OUTPUT.json.gz")
    main(Path(sys.argv[1]))
