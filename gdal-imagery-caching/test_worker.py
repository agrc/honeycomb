import json
import unittest
from unittest.mock import patch

import numpy as np
from google.api_core.exceptions import NotFound
from google.cloud._helpers import _to_bytes
from osgeo import gdal, osr

import tiles
import worker

gdal.UseExceptions()

# Small area near Salt Lake City in EPSG:6341 (NAD83(2011) / UTM 12N).
ORIGIN = (424000.0, 4513000.0)
PIXEL = 0.5


def make_source(path, offset=(0.0, 0.0), size=200, value=(120, 80, 40), nodata=None, black_box=False):
    dataset = gdal.GetDriverByName("GTiff").Create(path, size, size, 3, gdal.GDT_Byte)
    dataset.SetGeoTransform((ORIGIN[0] + offset[0], PIXEL, 0, ORIGIN[1] + offset[1], 0, -PIXEL))
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(6341)
    dataset.SetProjection(srs.ExportToWkt())
    for band, fill in enumerate(value, start=1):
        array = np.full((size, size), fill, dtype=np.uint8)
        if black_box:
            array[50:150, 50:150] = 0
        dataset.GetRasterBand(band).WriteArray(array)
        if nodata is not None:
            dataset.GetRasterBand(band).SetNoDataValue(nodata)
    dataset = None
    return path


class FakeBlob:
    def __init__(self, store, bucket, name):
        self.store, self.bucket_name, self.name = store, bucket, name

    @property
    def generation(self):
        return self.store[(self.bucket_name, self.name)][2]

    def upload_from_string(self, data, content_type=None, retry=None):
        # Same coercion as Blob.upload_from_string: rejects bytearray payloads.
        data = _to_bytes(data, encoding="utf-8")
        old = self.store.get((self.bucket_name, self.name))
        self.store[(self.bucket_name, self.name)] = (
            data, {"content_type": content_type},
            (old[2] + 1) if old else 1,
        )

    def download_as_bytes(self, retry=None):
        try:
            return self.store[(self.bucket_name, self.name)][0]
        except KeyError:
            raise NotFound("missing") from None

    def exists(self, retry=None):
        return (self.bucket_name, self.name) in self.store


class FakeBucket:
    def __init__(self, store, name):
        self.store, self.name = store, name

    def blob(self, name):
        return FakeBlob(self.store, self.name, name)

    def get_blob(self, name, retry=None):
        return FakeBlob(self.store, self.name, name) if (self.name, name) in self.store else None


class FakeClient:
    def __init__(self):
        self.store = {}

    def bucket(self, name):
        return FakeBucket(self.store, name)

    def list_blobs(self, bucket, prefix):
        return [
            FakeBlob(self.store, b, n) for (b, n) in sorted(self.store)
            if b == bucket and n.startswith(prefix)
        ]

    def objects(self, bucket, prefix):
        return {n[len(prefix):]: v for (b, n), v in self.store.items() if b == bucket and n.startswith(prefix)}


class TileMathTest(unittest.TestCase):
    def test_tile_bounds_and_children(self):
        self.assertEqual(tiles.tile_bounds(0, 0, 0), (-tiles.HALF_WORLD, -tiles.HALF_WORLD, tiles.HALF_WORLD, tiles.HALF_WORLD))
        self.assertEqual(tiles.children(1, 1, 0), [(2, 2, 0), (2, 3, 0), (2, 2, 1), (2, 3, 1)])
        self.assertEqual(tiles.ancestor(14, 3000, 6000, 8), (8, 46, 93))

    def test_footprint_is_exact_and_covering_tiles_avoid_padding(self):
        path = make_source("/vsimem/footprint.tif", size=2000)
        polygon = tiles.footprint(gdal.Open(path))
        minx, maxx, miny, maxy = polygon.GetEnvelope()
        # A 1 km UTM square spans ~1.33 km in Web Mercator here (scale + grid
        # convergence), not the old padded ~4 km envelope.
        self.assertAlmostEqual(maxx - minx, 1332, delta=10)
        self.assertAlmostEqual(maxy - miny, 1332, delta=10)
        chunks = set(tiles.covering_tiles(polygon, 14, halo=0))
        size = 2 * tiles.HALF_WORLD / (1 << 14)
        self.assertLessEqual(len(chunks), (int(1332 / size) + 2) ** 2)
        for x, y in chunks:
            left, bottom, right, top = tiles.tile_bounds(14, x, y)
            self.assertTrue(left < maxx and right > minx and bottom < maxy and top > miny)

    def test_validity_modes(self):
        self.assertEqual(tiles.validity(gdal.Open(make_source("/vsimem/none.tif"))), "none")
        self.assertEqual(tiles.validity(gdal.Open(make_source("/vsimem/nd.tif", nodata=0))), "nodata")

    def test_halve_is_alpha_weighted(self):
        rgba = np.zeros((4, 2, 2), dtype=np.uint8)
        rgba[:3, 0, 0] = 200
        rgba[3, 0, 0] = 255
        out = tiles.halve(rgba)
        self.assertEqual(out[:3, 0, 0].tolist(), [200, 200, 200])
        self.assertEqual(out[3, 0, 0], 64)

    def test_encode_choices_and_round_trip(self):
        empty = np.zeros((4, 256, 256), dtype=np.uint8)
        self.assertIsNone(tiles.encode(empty))
        opaque = np.full((4, 256, 256), 255, dtype=np.uint8)
        self.assertEqual(tiles.encode(opaque)[1], "image/jpeg")
        data, kind = tiles.encode(opaque, lossless=True)
        self.assertEqual(kind, "image/png")
        np.testing.assert_array_equal(tiles.decode(data), opaque)
        partial = opaque.copy()
        partial[3, :10] = 0
        self.assertEqual(tiles.encode(partial)[1], "image/png")

    def test_encoded_payloads_are_uploadable_bytes(self):
        opaque = np.full((4, 256, 256), 255, dtype=np.uint8)
        partial = opaque.copy()
        partial[3, :10] = 0
        for data, _ in (tiles.encode(opaque), tiles.encode(partial), tiles.encode(opaque, lossless=True)):
            self.assertIs(type(data), bytes)
            self.assertEqual(_to_bytes(data), data)


class WarpTest(unittest.TestCase):
    def block(self, *paths):
        datasets = [gdal.Open(p) for p in paths]
        polygon = tiles.footprint(datasets[0])
        x, y = next(tiles.covering_tiles(polygon, 17, halo=0))
        return tiles.warp_block(datasets, 17, x, y, 19), polygon

    def test_black_pixels_stay_opaque_without_nodata(self):
        path = make_source("/vsimem/black.tif", size=600, black_box=True)
        block, _ = self.block(path)
        black = (block[3] == 255) & (block[:3].max(axis=0) == 0)
        self.assertTrue(black.any(), "genuine black pixels must not become holes")
        self.assertTrue((block[3] == 0).any(), "outside the source must be transparent")
        self.assertTrue(set(np.unique(block[3])) <= {0, 255})

    def test_later_source_wins_overlap_without_mixing(self):
        first = make_source("/vsimem/a.tif", size=600, value=(255, 0, 0))
        second = make_source("/vsimem/b.tif", size=600, value=(0, 0, 255))
        block, _ = self.block(first, second)
        opaque = block[3] == 255
        self.assertTrue(opaque.any())
        self.assertTrue((block[2][opaque] == 255).all() and (block[0][opaque] == 0).all())

    def test_declared_nodata_is_unified_across_bands(self):
        path = make_source("/vsimem/nodata.tif", size=600, value=(0, 0, 9), nodata=0)
        block, _ = self.block(path)
        # Band 1 and 2 equal nodata but band 3 does not, so the pixel stays opaque.
        self.assertTrue((block[3] == 255).any())


class WorkerTest(unittest.TestCase):
    def setUp(self):
        self.client = FakeClient()
        for name, offset in (("src/a.tif", (0, 0)), ("src/b.tif", (60, -60))):
            path = make_source(f"/vsimem/bucket/{name}", offset=offset, size=200)
            data = gdal.VSIGetMemFileBuffer_unsafe(path)
            self.client.bucket("bucket").blob(name).upload_from_string(bytes(data))
        self.staging = worker.Staging(self.client, "gs://bucket/gdal-staging/run")
        patcher = patch.object(worker, "vsigs", lambda uri: "/vsimem/" + uri[5:])
        patcher.start()
        self.addCleanup(patcher.stop)
        for name, value in (("CHUNK_ZOOM", 16), ("BLOCK_ZOOM", 17), ("MAX_ZOOM", 18), ("SPLIT_ZOOM", 14)):
            patcher = patch.object(tiles, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_stage(self, stage, index=0, count=1):
        env = {"CLOUD_RUN_TASK_INDEX": str(index), "CLOUD_RUN_TASK_COUNT": str(count)}
        with patch.dict("os.environ", env), patch.object(worker, "storage") as storage:
            storage.Client.return_value = self.client
            worker.main([stage, "--staging=gs://bucket/gdal-staging/run"])

    def plan(self):
        return worker.plan(self.client, self.staging, "gs://bucket/src", "gs://out/WMTS", 2)

    def test_full_pipeline_writes_tiles_and_markers(self):
        summary = self.plan()
        self.assertEqual(summary["source_validity"], {"none": 2})
        chunks = self.staging.chunks()
        self.assertEqual(len(chunks), summary["chunks"])
        self.assertTrue(all(c["sources"] and c["sources"][0]["generation"] == "1" for c in chunks))
        for index in range(summary["render_tasks"]):
            self.run_stage("render", index, summary["render_tasks"])
        for index in range(len(summary["reduce_parents"])):
            self.run_stage("reduce", index, len(summary["reduce_parents"]))
        self.run_stage("top")
        tiles_out = self.client.objects("out", "WMTS/")
        zooms = {int(name.split("/")[0]) for name in tiles_out}
        # Coverage this small averages to fully transparent (skipped) tiles below ~z5.
        self.assertEqual(zooms, set(range(min(zooms), 19)))
        self.assertLessEqual(min(zooms), 6)
        markers = self.client.objects("bucket", "gdal-staging/run/done/")
        self.assertIn("top/0.json", markers)
        self.assertEqual(sum(1 for m in markers if m.startswith("render/")), summary["render_tasks"])

    def test_done_marker_skips_rerun(self):
        summary = self.plan()
        self.run_stage("render", 0, summary["render_tasks"])
        before = dict(self.client.store)
        with patch.object(worker, "render_chunk", side_effect=AssertionError("re-rendered")):
            self.run_stage("render", 0, summary["render_tasks"])
        self.assertEqual(before, self.client.store)

    def test_changed_source_fails_render(self):
        summary = self.plan()
        blob = self.client.bucket("bucket").blob("src/a.tif")
        blob.upload_from_string(blob.download_as_bytes())
        with self.assertRaisesRegex(RuntimeError, "changed"):
            for index in range(summary["render_tasks"]):
                self.run_stage("render", index, summary["render_tasks"])

    def test_plan_checks_count_and_reuses_matching_plan(self):
        with self.assertRaisesRegex(ValueError, "Expected 3"):
            worker.plan(self.client, self.staging, "gs://bucket/src", "gs://out/WMTS", 3)
        self.assertEqual(self.plan(), self.plan())
        with self.assertRaisesRegex(ValueError, "different"):
            worker.plan(self.client, self.staging, "gs://bucket/src", "gs://out/Other", 2)

    def test_task_count_must_match_plan(self):
        summary = self.plan()
        with self.assertRaisesRegex(ValueError, "Task count"):
            self.run_stage("render", 0, summary["render_tasks"] + 1)


if __name__ == "__main__":
    unittest.main()
