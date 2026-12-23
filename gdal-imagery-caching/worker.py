"""Cloud Run worker: plan, render, reduce and top stages for the XYZ cache.

Sources are read in place with GDAL /vsigs/ range reads; no task needs scratch disk.
Each task writes a small done marker so a retried or re-dispatched task skips work
that already finished; Cloud Run's "all tasks succeeded" status gates each stage.
"""

import argparse
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor

from google.api_core.exceptions import NotFound
from google.api_core.retry import Retry
from google.cloud import storage
from osgeo import gdal

import tiles

GDAL_CONFIG = {
    # Cloud Run may lack GCE DMI files; still use metadata-server credentials.
    "CPL_GCE_CHECK_LOCAL_FILES": "NO",
    "GDAL_DISABLE_READDIR_ON_OPEN": "EMPTY_DIR",
    "CPL_VSIL_CURL_ALLOWED_EXTENSIONS": ".tif,.tiff",
    "CPL_VSIL_CURL_CACHE_SIZE": str(128 * 1024 * 1024),
    "GDAL_INGESTED_BYTES_AT_OPEN": "65536",
    "GDAL_HTTP_MULTIRANGE": "YES",
    "GDAL_HTTP_MERGE_CONSECUTIVE_RANGES": "YES",
    "GDAL_HTTP_MAX_RETRY": "5",
    "GDAL_HTTP_RETRY_DELAY": "1",
    "GDAL_CACHEMAX": "256",
    "GDAL_PAM_ENABLED": "NO",
    "VSI_CACHE": "TRUE",
}
MAX_TASKS = 10000
UPLOAD_THREADS = 16
OPEN_THREADS = 16
RETRY = Retry(deadline=300)


def configure_gdal():
    for key, value in GDAL_CONFIG.items():
        if gdal.GetConfigOption(key) is None:
            gdal.SetConfigOption(key, value)


def split_uri(uri):
    if not uri.startswith("gs://") or "/" not in uri[5:]:
        raise ValueError(f"Expected gs://BUCKET/PATH, got {uri}")
    bucket, path = uri[5:].split("/", 1)
    return bucket, path.rstrip("/")


def vsigs(uri):
    return "/vsigs/" + uri[5:]


class Staging:
    """Run state under gs://BUCKET/gdal-staging/RUN: plan, chunk list, raw tiles, markers."""

    def __init__(self, client, uri):
        bucket, self.prefix = split_uri(uri)
        self.bucket = client.bucket(bucket)

    def blob(self, name):
        return self.bucket.blob(f"{self.prefix}/{name}")

    def read_json(self, name):
        try:
            return json.loads(self.blob(name).download_as_bytes(retry=RETRY))
        except NotFound:
            return None

    def write(self, name, data, content_type):
        self.blob(name).upload_from_string(data, content_type=content_type, retry=RETRY)

    def write_json(self, name, value):
        self.write(name, json.dumps(value, sort_keys=True), "application/json")

    def chunks(self):
        data = self.blob("chunks.ndjson").download_as_bytes(retry=RETRY)
        return [json.loads(line) for line in data.splitlines() if line]

    def raw(self, z, x, y):
        try:
            return self.blob(f"raw/{z}/{x}/{y}.png").download_as_bytes(retry=RETRY)
        except NotFound:
            return None


def task_identity():
    return (
        int(os.environ.get("CLOUD_RUN_TASK_INDEX", "0")),
        int(os.environ.get("CLOUD_RUN_TASK_COUNT", "1")),
    )


# --- plan -----------------------------------------------------------------


def inspect_source(item):
    uri, generation = item
    dataset = gdal.Open(vsigs(uri))
    try:
        return uri, generation, tiles.footprint(dataset), tiles.validity(dataset)
    except ValueError as error:
        raise ValueError(f"{uri}: {error}") from error


def plan(client, staging, source, destination, expected_count):
    """List pinned sources, compute exact footprints and write the chunk list."""
    config = {"source": source, "destination": destination}
    existing = staging.read_json("plan.json")
    if existing is not None:
        if existing["config"] != config:
            raise ValueError("Staging already holds a plan for a different source or destination")
        print("Plan already exists; skipping.", flush=True)
        return existing
    bucket, prefix = split_uri(source)
    listed = [
        (f"gs://{bucket}/{blob.name}", str(blob.generation))
        for blob in client.list_blobs(bucket, prefix=prefix + "/")
        if blob.name.lower().endswith((".tif", ".tiff"))
    ]
    if len(listed) != expected_count:
        raise ValueError(f"Expected {expected_count} source TIFFs, found {len(listed)}")
    listed.sort()
    with ThreadPoolExecutor(OPEN_THREADS) as executor:
        inspected = list(executor.map(inspect_source, listed))
    chunks = {}
    modes = {}
    for uri, generation, polygon, mode in inspected:
        modes[mode] = modes.get(mode, 0) + 1
        for xy in tiles.covering_tiles(polygon, tiles.CHUNK_ZOOM):
            chunks.setdefault(xy, []).append({"uri": uri, "generation": generation})
    ordered = sorted(chunks, key=lambda xy: tiles.morton(*xy))
    lines = [
        json.dumps({"x": x, "y": y, "sources": chunks[(x, y)]}, sort_keys=True)
        for x, y in ordered
    ]
    staging.write("chunks.ndjson", "\n".join(lines) + "\n", "application/x-ndjson")
    parents = sorted(
        {tiles.ancestor(tiles.CHUNK_ZOOM, x, y, tiles.SPLIT_ZOOM)[1:] for x, y in ordered}
    )
    summary = {
        "config": config,
        "sources": len(listed),
        "chunks": len(ordered),
        "render_tasks": min(len(ordered), MAX_TASKS),
        "reduce_parents": [list(xy) for xy in parents],
        "source_validity": modes,
    }
    if len(parents) > MAX_TASKS:
        raise ValueError("Too many reduce parents for one execution")
    staging.write_json("plan.json", summary)
    print(json.dumps({k: v for k, v in summary.items() if k != "reduce_parents"}), flush=True)
    if modes.get("nodata"):
        print(
            "Warning: some sources declare nodata; pixels equal to nodata in every band "
            "become transparent.",
            flush=True,
        )
    return summary


# --- shared task plumbing ---------------------------------------------------


class Output:
    """Upload tiles to the destination with bounded concurrency."""

    def __init__(self, client, destination):
        bucket, self.prefix = split_uri(destination)
        self.bucket = client.bucket(bucket)
        self.executor = ThreadPoolExecutor(UPLOAD_THREADS)
        self.pending = []
        self.counts = {}

    def put(self, z, x, y, rgba):
        encoded = tiles.encode(rgba)
        if encoded is None:
            return
        data, content_type = encoded
        blob = self.bucket.blob(f"{self.prefix}/{z}/{x}/{y}")
        self.pending.append(self.executor.submit(
            blob.upload_from_string, data, content_type=content_type, retry=RETRY
        ))
        self.counts[z] = self.counts.get(z, 0) + 1
        if len(self.pending) >= 4 * UPLOAD_THREADS:
            self.drain()

    def drain(self):
        pending, self.pending = self.pending, []
        for future in pending:
            future.result()

    def close(self):
        self.drain()
        self.executor.shutdown()


def run_task(staging, stage, work):
    """Skip a task with a done marker; otherwise run it and write the marker."""
    index, count = task_identity()
    marker = f"done/{stage}/{index}.json"
    if staging.blob(marker).exists(retry=RETRY):
        print(f"{stage} task {index} already done; skipping.", flush=True)
        return
    started = time.monotonic()
    result = work(index, count)
    result.update(task=index, tasks=count, seconds=round(time.monotonic() - started, 1))
    staging.write_json(marker, result)
    print(json.dumps({"stage": stage, **result}), flush=True)


def reduce_tree(z, x, y, leaf_zoom, keys, load, emit):
    """Depth-first reduction from leaf_zoom tiles up to z/x/y, emitting every tile.

    Only subtrees listed in keys are visited; load(x, y) returns a leaf array or None.
    """
    if z == leaf_zoom:
        return load(x, y)
    rgba = tiles.combine([
        reduce_tree(cz, cx, cy, leaf_zoom, keys, load, emit) if (cz, cx, cy) in keys else None
        for cz, cx, cy in tiles.children(z, x, y)
    ])
    if tiles.is_empty(rgba):
        return None
    emit(z, x, y, rgba)
    return rgba


def subtree_keys(leaf_zoom, leaf_coords, top_zoom):
    """All tiles between top_zoom and leaf_zoom that have at least one leaf below."""
    keys = set()
    for x, y in leaf_coords:
        for zoom in range(top_zoom, leaf_zoom + 1):
            keys.add(tiles.ancestor(leaf_zoom, x, y, zoom))
    return keys


# --- render -------------------------------------------------------------------


class Sources:
    """Open /vsigs/ datasets once per task and confirm their pinned generations."""

    def __init__(self, client):
        self.client = client
        self.datasets = {}
        self.generations = {}

    def _generation(self, uri):
        bucket, name = split_uri(uri)
        blob = self.client.bucket(bucket).get_blob(name, retry=RETRY)
        return None if blob is None else str(blob.generation)

    def open(self, items):
        opened = []
        for item in items:
            uri, generation = item["uri"], item["generation"]
            if uri not in self.datasets:
                if self._generation(uri) != generation:
                    raise RuntimeError(f"Source changed since planning: {uri}")
                self.generations[uri] = generation
                self.datasets[uri] = gdal.Open(vsigs(uri))
            opened.append(self.datasets[uri])
        return opened

    def confirm_unchanged(self):
        """Fail if any source was replaced while this task was reading it."""
        for uri, generation in self.generations.items():
            if self._generation(uri) != generation:
                raise RuntimeError(f"Source changed during rendering: {uri}")


def render_chunk(chunk, sources, output, staging):
    """Render z20..z14 for one chunk; write tiles and the lossless z14 raw tile."""
    datasets = sources.open(chunk["sources"])
    z, x, y = tiles.CHUNK_ZOOM, chunk["x"], chunk["y"]
    leaves = {}
    for bz, bx, by in _descendants(z, x, y, tiles.BLOCK_ZOOM):
        block = tiles.warp_block(datasets, bz, bx, by, tiles.MAX_ZOOM)
        if not block[3].any():
            continue
        level = {(bx, by): block}
        for zoom in range(tiles.BLOCK_ZOOM, tiles.MAX_ZOOM):
            nxt = {}
            for (px, py), array in level.items():
                for (cz, cx, cy), quadrant in zip(tiles.children(zoom, px, py), tiles.split(array)):
                    nxt[(cx, cy)] = quadrant
            level = nxt
        _emit_block(level, tiles.MAX_ZOOM, output)
        for zoom in range(tiles.MAX_ZOOM - 1, tiles.BLOCK_ZOOM - 1, -1):
            level = _reduce_level(level, zoom, output)
        leaves.update(level)
    keys = subtree_keys(tiles.BLOCK_ZOOM, leaves, z)
    raw = reduce_tree(
        z, x, y, tiles.BLOCK_ZOOM, keys, lambda lx, ly: leaves.get((lx, ly)), output.put
    )
    if raw is not None:
        staging.write(f"raw/{z}/{x}/{y}.png", tiles.encode(raw, lossless=True)[0], "image/png")
    return raw is not None


def _descendants(z, x, y, zoom):
    shift = zoom - z
    return [
        (zoom, (x << shift) + dx, (y << shift) + dy)
        for dy in range(1 << shift) for dx in range(1 << shift)
    ]


def _emit_block(level, zoom, output):
    for (x, y), array in level.items():
        if array[3].any():
            output.put(zoom, x, y, array)


def _reduce_level(level, zoom, output):
    parents = {}
    for (x, y) in {(x >> 1, y >> 1) for x, y in level}:
        quadrants = [level.get((cx, cy)) for _, cx, cy in tiles.children(zoom, x, y)]
        rgba = tiles.combine([q if q is not None and q[3].any() else None for q in quadrants])
        if not tiles.is_empty(rgba):
            output.put(zoom, x, y, rgba)
            parents[(x, y)] = rgba
    return parents


def render(client, staging):
    summary = staging.read_json("plan.json")
    if summary is None:
        raise ValueError("No plan found; run the plan stage first")

    def work(index, count):
        if count != summary["render_tasks"]:
            raise ValueError("Task count does not match the plan")
        chunks = staging.chunks()
        mine = chunks[index * len(chunks) // count:(index + 1) * len(chunks) // count]
        sources = Sources(client)
        output = Output(client, summary["config"]["destination"])
        rendered = 0
        try:
            for chunk in mine:
                rendered += render_chunk(chunk, sources, output, staging)
        finally:
            output.close()
        sources.confirm_unchanged()
        return {"chunks": len(mine), "non_empty": rendered, "tiles": output.counts}

    run_task(staging, "render", work)


# --- reduce / top ---------------------------------------------------------------


def reduce_from_raw(client, staging, summary, root, leaf_zoom, leaf_coords, write_raw):
    """Reduce lossless leaf tiles under root, prefetching them in groups of <=64."""
    group_zoom = max(root[0], leaf_zoom - 3)
    below = [
        (x, y) for x, y in leaf_coords if tiles.ancestor(leaf_zoom, x, y, root[0]) == root
    ]
    keys = subtree_keys(leaf_zoom, below, root[0])
    groups = {}
    for x, y in below:
        groups.setdefault(tiles.ancestor(leaf_zoom, x, y, group_zoom), []).append((x, y))
    cache = {}
    output = Output(client, summary["config"]["destination"])
    try:
        with ThreadPoolExecutor(UPLOAD_THREADS) as executor:

            def load(x, y):
                if (x, y) not in cache:
                    cache.clear()
                    group = groups[tiles.ancestor(leaf_zoom, x, y, group_zoom)]
                    cache.update(zip(group, executor.map(
                        lambda xy: staging.raw(leaf_zoom, *xy), group
                    )))
                data = cache.pop((x, y))
                return None if data is None else tiles.decode(data)

            rgba = reduce_tree(*root, leaf_zoom, keys, load, output.put) if below else None
        if rgba is not None and write_raw:
            staging.write(
                f"raw/{root[0]}/{root[1]}/{root[2]}.png",
                tiles.encode(rgba, lossless=True)[0], "image/png",
            )
    finally:
        output.close()
    return {"leaves": len(below), "tiles": output.counts}


def reduce(client, staging):
    """Each task builds z13..z8 for one z8 parent from the lossless z14 tiles."""
    summary = staging.read_json("plan.json")

    def work(index, count):
        parents = summary["reduce_parents"]
        if count != len(parents):
            raise ValueError("Task count does not match the plan")
        chunks = [(c["x"], c["y"]) for c in staging.chunks()]
        root = (tiles.SPLIT_ZOOM, *parents[index])
        return reduce_from_raw(client, staging, summary, root, tiles.CHUNK_ZOOM, chunks, True)

    run_task(staging, "reduce", work)


def top(client, staging):
    """One task builds z7..z0 from the lossless z8 tiles."""
    summary = staging.read_json("plan.json")

    def work(index, count):
        if count != 1:
            raise ValueError("The top stage requires exactly one task")
        parents = [tuple(xy) for xy in summary["reduce_parents"]]
        return reduce_from_raw(
            client, staging, summary, (0, 0, 0), tiles.SPLIT_ZOOM, parents, False
        )

    run_task(staging, "top", work)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=("plan", "render", "reduce", "top"))
    parser.add_argument("--staging", required=True, help="gs://BUCKET/gdal-staging/RUN")
    parser.add_argument("--source", help="plan: gs://BUCKET/PREFIX of source TIFFs")
    parser.add_argument("--destination", help="plan: tile root gs://BUCKET/PREFIX")
    parser.add_argument("--expected-source-count", type=int, help="plan: exact TIFF count")
    args = parser.parse_args(argv)
    if args.stage == "plan" and not (
        args.source and args.destination and args.expected_source_count
    ):
        parser.error("plan requires --source, --destination and --expected-source-count")
    configure_gdal()
    client = storage.Client()
    staging = Staging(client, args.staging)
    if args.stage == "plan":
        index, count = task_identity()
        if (index, count) != (0, 1):
            raise ValueError("The plan stage requires exactly one task")
        plan(client, staging, args.source, args.destination, args.expected_source_count)
    else:
        {"render": render, "reduce": reduce, "top": top}[args.stage](client, staging)


if __name__ == "__main__":
    sys.exit(main())
