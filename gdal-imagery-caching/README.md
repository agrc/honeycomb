# GDAL imagery cache

Builds a z0–20 Web Mercator XYZ cache (JPEG for opaque tiles, PNG otherwise)
from native-CRS GeoTIFFs in Cloud Storage, using one Cloud Run job.

Run the commands below from the `gdal-imagery-caching` directory.

## One-time setup

Install Docker and `gcloud`, then run:

```sh
gcloud auth login
gcloud auth configure-docker us-central1-docker.pkg.dev
```

The CLI needs only Python 3.10+. The Artifact Registry repository
`gdal-imagery-cache` must exist and be readable by the Cloud Run service account.
On the tile bucket `gs://state-of-utah-hexagon-2024-tiles`, the Cloud Run service
account needs `roles/storage.objectUser` (reruns overwrite tiles, which needs
delete permission), and Giza's service account needs read access
(`roles/storage.objectViewer`).

## Build and deploy

```sh
python imagery.py build --push
python imagery.py deploy
```

`deploy` resolves the image tag to its digest and creates or updates the job
with `gcloud run jobs deploy`. Don't redeploy a job while a run is using it.
Later stages would use the new image.

Defaults: job `imagery-cache`, project `ut-dts-agrc-honeycomb-prod`, region `us-central1`,
the project's `compute-sa` service account, 1 vCPU, 2 GiB RAM, **no scratch
disk**, three retries, 2-hour task timeout and 250 concurrent tasks
(`--parallelism`). Tasks read sources in place via GDAL `/vsigs/` range reads,
so the ephemeral-disk quota no longer limits parallelism. Regional Cloud Run
CPU and memory quotas still apply: 250 tasks need 250 vCPU and 500 GiB.

## Run

Statewide:

```sh
python imagery.py run \
  --source gs://ut-dts-agrc-honeycomb-upload/HxGN_Compressed \
  --destination gs://state-of-utah-hexagon-2024-tiles/WMTS \
  --expected-source-count 24128 --run-id statewide-01
```

`--source`, `--destination` and `--expected-source-count` are always required.
The count must exactly match the number of TIFFs under the source, or the plan
stage stops.

`run` starts four stages in order. It describes each stage before starting it,
then summarizes it afterwards: wall time, tiles per zoom from the done markers,
and failed/retried tasks. It ends with the total time and tile count. While a
stage runs, `run` checks it once a minute, printing a line such as `render: 74/80 done, 6 running, 0 failed | avg
1m27s/task | stage ETA ~2m (≈ 2026-12-22 17:28)`. The ETA appears once a task
finishes; it covers only the current stage, and reduce and top are short. Each
stage starts only after every task in the previous one succeeds:

1. **plan** (1 task): lists the TIFFs, pins their generations, projects each
   raster's exact footprint (densified edges), and writes
   `gs://<source-bucket>/gdal-staging/<run-id>/chunks.ndjson` (one z14 chunk
   and its candidate sources per line) plus `plan.json`.
2. **render** (1 task per chunk, up to 10,000): renders z20–z14 for each
   chunk and saves a lossless z14 tile to staging.
3. **reduce** (1 task per z8 parent): builds z13–z8.
4. **top** (1 task): builds z7–z0.

Tiles go directly to `<destination>/{z}/{x}/{y}`, overwriting tiles at the
same paths; no custom `Cache-Control` is set (the tile-serving service controls
browser caching). Tiles from earlier runs are **not deleted**: if coverage
shrank or moved, clear the destination first or stale tiles will remain.

**Resuming:** rerun the same command. The plan is reused, and tasks that
finished write `done/<stage>/<task>.json`, so they skip their work. Before
rerunning after an interruption, check
`gcloud run jobs executions list --job imagery-cache` so you don't run two
executions of the same stage. Duplicates are harmless but cost compute.
Done markers also record per-task seconds and tile counts.

**Consistency:** each render task checks the planned generation of every
source before first use and again after rendering. If a source changes
during a run, the task fails. Start a new run ID.

**Transparency:** pixels outside every source footprint are transparent.
Overlaps are filled in source order, with no per-band mixing. A source's
alpha band or per-dataset mask is honored. If a source declares nodata, a
pixel is transparent only when every band equals it. Without either, every
pixel, including pure black, stays opaque. `plan.json` reports which case
applies (`source_validity`).

`--dry-run` prints the commands without cloud access. Old staging prefixes
(`gdal-staging/<run-id>`) can be deleted after a run completes.

## Tests

```sh
docker build --platform linux/amd64 -t imagery-cache-test .
docker run --rm -v "$PWD":/work -w /work --entrypoint python3 imagery-cache-test -m unittest
```
