# Martin tile benchmark

Replay an ordered list of XYZ tiles against one Martin deployment. Run the same workload against each configuration and compare latency, throughput, and error rate. The runner sends tile GET requests; configuration changes are applied separately on the VPS.

## Set up the client

Use Python 3.11 or newer on a machine separate from the VPS.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

Alternatively, run commands below with `uv run --no-project --with-requirements requirements.txt python` in place of `python`.

## Choose a workload and run it

Set `MARTIN_VPS_URL` to the Martin root URL, including any reverse-proxy prefix. Leave out the source ID and tile coordinates. An explicit `--base-url` overrides the environment variable.

If you put `MARTIN_VPS_URL=https://tiles.example.com` in a local `.env`, skip the `export` below and use `uv run --env-file .env --no-project --with-requirements requirements.txt python` in place of `python`. Git ignores `.env`.

Use Martin's `/catalog` endpoint or your map's configuration to find the tile source ID. The runner requests `BASE_URL/SOURCE/z/x/y` and accepts raster image responses by default. Save known, non-empty Web Mercator tiles from the deployed dataset in CSV files with a `z,x,y` header, in request order:

- [`workloads/pan.csv`](workloads/pan.csv) shows a sweep across neighboring tiles at two zooms. For cache-size comparisons, use a larger working set that puts pressure on the baseline cache.
- [`workloads/revisit.csv`](workloads/revisit.csv) repeatedly requests a small subset of the pan tiles to measure a hot working set.

The included coordinates are examples. Replace them if your source doesn't serve those tiles. Repeated rows are preserved.

```bash
export MARTIN_VPS_URL='https://tiles.example.com/martin'
python benchmark.py --source my_raster_source \
  --tiles path/to/raster-pan.csv --config-label baseline \
  --concurrency 8 --warmup-seconds 15 --replays 25 \
  --output results/baseline-pan-c8-r1.json
```

Optionally record `--martin-version`, `--dataset-revision`, `--source-type`, and `--config-note` (for example, relevant settings and whether the endpoint goes through a proxy). Use `python benchmark.py --help` for all options.

## Compare configurations

1. Keep the Martin version, dataset revision, source, VPS, client machine, and network path fixed. Use a direct endpoint or a proxy with caching disabled when measuring Martin itself. If benchmarking the public endpoint, keep proxy and CDN behavior consistent across trials.
2. Compare the deployed settings with one change at a time, such as tile-cache size or the connection pool size for a PostGIS source. Check the [configuration reference](https://maplibre.org/martin/config-file/) for your deployed version. Apply the variant on the VPS, then rerun the same commands with a different `--config-label` and output filenames.
3. Run each workload at concurrency `1` and `8`, with three trials for each combination. Alternate baseline and variant trials where practical. Keep `--warmup-seconds`, `--replays`, and `--timeout` fixed for matching trials. Adjust replay count before the comparison if runs are too short to produce stable results; record CPU and memory separately if VPS metrics are available.
4. Compare the median of the three runs' p95 latencies and the median of their successful tiles/second. Check the spread and error rate in each run. A difference smaller than ordinary run-to-run variation is inconclusive.

For a raster baseline, record the source format (e.g. MBTiles or PMTiles), Martin workers and cache size, VPS CPU and memory, where the source is stored, and any proxy or CDN caching. If the hot revisit workload improves while the wider pan workload still drives disk or remote-storage reads, test a larger Martin cache within the VPS memory budget. If CPU is saturated and throughput stalls as concurrency rises, test worker count against available vCPUs. If direct Martin is fast but the public endpoint is slow, check proxy or CDN cache hits and tile cache headers before tuning Martin.

## Inferred consequences

These observations come from [the GitHub Actions traffic test](RESULTS.md#github-actions-synthetic-map-traffic) and [the local cache comparison](RESULTS.md#local-martin-cache-disabled-vs-64-mb-total-cache). Both used synthetic MBTiles sources.

| Observation | What it means for the VPS benchmark |
| --- | --- |
| In Actions, all 79,872 measured requests succeeded. For simulated browsing, median p95 rose from about 6 ms at concurrency 8 to 112 ms at 32 with either cache setting. | Include a concurrency sweep and measure both client and server utilization. The CI runner shared CPU between them, so the source of the slowdown is unknown. |
| In Actions, enabling the cache changed median browsing throughput by less than 2% at both concurrency levels; the trial ranges overlapped. | The Actions run verifies that both settings handle the simulated traffic. It does not establish a browsing throughput improvement on the VPS. |
| At concurrency 1, every cache-enabled pan run served more tiles per second than any cache-disabled pan run. The p95 ranges overlapped. | Test whether the real pan workload also gains throughput; the local trials do not establish a repeatable tail-latency improvement. |
| At concurrency 8, throughput and p95 ranges overlapped for both workloads. | There is no clear winner at this load. Use longer trials with real traffic patterns before choosing a cache setting. |
| All 12,288 measured tile requests succeeded. | The fixture confirmed that both configurations served the workload. It gives no estimate of production reliability. |
| The pan workload used only 16 distinct tiles, and the revisit workload used four. | This comparison can show effects of enabling a cache for small warmed workloads. To select a cache size, test multiple nonzero sizes against a representative working set. |

## Read the results

The runner checks up to 10 distinct tiles spread across the CSV before warming up, then replays the workload with bounded concurrency and reused HTTP connections. Warm-up stops launching requests at the deadline and waits for those already in flight; measured requests start with a fresh pass through the CSV. This measures a warmed endpoint. Even with `--warmup-seconds 0`, preflight can populate caches.

The JSON includes settings, a hash of the ordered workload, a warm-up summary, measured metrics, and one sample per measured request. Samples are stored in dispatch order; with concurrent requests, completion and server arrival order can differ. The timed interval includes reading the entire response body. Body sizes are decoded bytes, and on a failed transfer they can be partial. Latency percentiles use nearest rank over successful tiles. Successful tiles/second divides successful responses by the measured wall time, including failed requests.

A successful tile is HTTP `200` with a non-empty body and a recognized vector or image content type. Use `--tile-content-type` to override the accepted MIME types for your source. Empty responses (including HTTP `204`), unexpected responses, and timeouts are recorded as failures. Exit status is `0` for a clean measured run, `1` for measured failures (JSON is still saved), and `2` for invalid input, preflight failure, or output errors.
