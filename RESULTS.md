# Benchmark results

## GitHub Actions synthetic map traffic

[GitHub Actions run 47514284986](https://github.com/shri-acha/martin_tilemapserver_benchmark/actions/runs/47514284986) passed on 2026-12-05: **79,872 measured tile requests across 18 runs, with zero measured or warm-up failures**. Martin 1.16.1 and the Python client shared an Ubuntu runner. The browsing workload simulates 32 sessions with neighboring viewport requests, zoom-ins, and returns to a frequently visited area. The revisit workload loops over four tiles. Each row is the median of three trials.

| Traffic | Concurrency | Total cache | Successful tiles/s | p50 latency (ms) | p95 latency (ms) |
| --- | ---: | ---: | ---: | ---: | ---: |
| Browse | 8 | 0 MB | 1,293.35 | 5.37 | 5.89 |
| Browse | 8 | 64 MB | 1,309.56 | 5.20 | 5.70 |
| Browse | 32 | 0 MB | 765.76 | 30.91 | 112.66 |
| Browse | 32 | 64 MB | 778.53 | 29.70 | 111.79 |
| Revisit | 32 | 0 MB | 788.33 | 29.41 | 110.05 |
| Revisit | 32 | 64 MB | 796.66 | 28.93 | 109.18 |

**Proof:** The [Actions job](https://github.com/shri-acha/martin_tilemapserver_benchmark/actions/runs/47514284986/job/145656229997) has the per-trial logs. The [workflow artifact](https://github.com/shri-acha/martin_tilemapserver_benchmark/actions/runs/47514284986/artifacts/15930303146) contains the summary, generated workload CSV, and raw request data (`traffic-runs.json.gz`, SHA-256 `c9d6ef1ba5e55fc54d328294599fa6fc1d45b8205a6728d9edebee8a13fd0d56`). Actions retains the artifact for 30 days. Run the [workflow](.github/workflows/traffic.yml) again from the Actions tab to generate a fresh artifact.

## Local Martin: cache disabled vs. 64 MB total cache

Measured on 2026-12-05 against Martin **1.16.1** in Docker on an AMD Ryzen 5 5500U Linux host. The Python 3.14.6 client ran on the same host over loopback without a reverse proxy. The MBTiles fixture contains 16 synthetic PNG tiles. No VPS measurements are included.

Both configurations used two Martin workers. The server logs confirm that `--cache-size 0` disabled tile caching and `--cache-size 64` initialized a 32 MB tile cache. Each row summarizes three measured runs (512 requests per run, after preflight and a one-second warm-up). A fresh container was started for each configuration in each trial; the order was 0/64, 64/0, then 0/64 MB.

| Workload | Concurrency | Total cache | Successful tiles/s, median (min–max) | p50 latency, median (ms) | p95 latency, median (min–max, ms) | Measured errors |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Pan | 1 | 0 MB | 772.93 (753.18–777.64) | 1.25 | 1.56 (1.55–1.82) | 0/1,536 |
| Pan | 1 | 64 MB | 968.14 (844.83–1,083.24) | 0.97 | 1.35 (1.18–1.61) | 0/1,536 |
| Pan | 8 | 0 MB | 1,011.46 (775.51–1,041.14) | 6.50 | 7.47 (7.43–7.74) | 0/1,536 |
| Pan | 8 | 64 MB | 845.60 (801.68–913.79) | 6.15 | 7.32 (6.98–7.59) | 0/1,536 |
| Revisit | 1 | 0 MB | 768.25 (747.78–821.86) | 1.30 | 1.54 (1.53–1.60) | 0/1,536 |
| Revisit | 1 | 64 MB | 857.88 (794.45–890.32) | 1.15 | 1.40 (1.33–1.69) | 0/1,536 |
| Revisit | 8 | 0 MB | 798.45 (785.45–813.33) | 6.17 | 7.38 (6.71–7.64) | 0/1,536 |
| Revisit | 8 | 64 MB | 846.10 (805.55–1,031.34) | 6.15 | 7.19 (7.10–8.40) | 0/1,536 |

## Proof and reproduction

- [Raw results and Martin startup logs](evidence/local-cache-runs.json.gz) — all 24 runs, including settings, timestamps, warm-up summaries, and all 12,288 measured requests. SHA-256: `1ef4265b80734d14aee9693aae1e947c53727753298aef883c0a5cba7a219e55`.
- [Reproduction script](evidence/run_local.py) — generates the raster MBTiles fixture, starts the pinned Martin container, and runs the same trial matrix.
- [Pan workload](workloads/pan.csv) and [revisit workload](workloads/revisit.csv) — exact request sequences.

To reproduce from the repository root with Docker running:

```bash
uv run --no-project --with-requirements requirements.txt python \
  evidence/run_local.py local-cache-rerun.json.gz
```
