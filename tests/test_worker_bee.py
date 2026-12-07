#!/usr/bin/env python
# * coding: utf8 *
"""
test_worker_bee.py

A module that contains tests for the cache module.
"""

from pathlib import Path

from mock import Mock, call, patch
from pytest import mark

from honeycomb import settings
from honeycomb.worker_bee import (
    SPOT_CACHE_NAME,
    WorkerBee,
    intersect_scales,
    parse_levels,
)


@patch("honeycomb.worker_bee.socket.gethostbyname", return_value="")
@patch("honeycomb.worker_bee.WorkerBee.cache")
@patch("honeycomb.worker_bee.WorkerBee.cache_test_extent")
@patch("honeycomb.worker_bee.WorkerBee.get_bundles_count")
def test_init(get_bundles_count, cache_test_extent, cache, host_mock):
    WorkerBee("Terrain", skip_update=True)

    get_bundles_count.assert_called_once()
    cache_test_extent.assert_called_once()


@patch("__builtin__.raw_input", return_value="F")
@patch("honeycomb.worker_bee.WorkerBee.get_bundles_count")
@patch("honeycomb.worker_bee.socket.gethostbyname", return_value="")
@patch("honeycomb.update_data.main")
def test_cache_extent(update_mock, host_mock, count_mock, input_mock):
    WorkerBee("Terrain", spot_path="blah")


@mark.parametrize(
    ("intersection_count", "missing_only"),
    [(0, False), (0, True), (1, False)],
)
def test_spot_cache_checks_intersection_before_caching(
    intersection_count, missing_only
):
    manager = Mock()

    with (
        patch("honeycomb.worker_bee.config.get_basemap") as get_basemap,
        patch("honeycomb.worker_bee.config.is_dev", return_value=True),
        patch("honeycomb.worker_bee.utilities.validate_map_layers"),
        patch("honeycomb.worker_bee.logger.info") as log_info,
        patch("honeycomb.worker_bee.update_job"),
        patch("honeycomb.worker_bee.WorkerBee.delete_cache"),
        patch("honeycomb.worker_bee.WorkerBee.get_bundles_count", return_value=0),
        patch("honeycomb.worker_bee.WorkerBee.cache_extent") as cache_extent,
        patch("honeycomb.worker_bee.WorkerBee.recache_errors") as recache_errors,
        patch("honeycomb.worker_bee.explode_cache") as explode_cache,
        patch(
            "honeycomb.worker_bee.arcpy.analysis.Intersect", return_value="intersected"
        ),
        patch(
            "honeycomb.worker_bee.arcpy.management.GetCount",
            return_value=[str(intersection_count)],
        ) as get_count,
    ):
        get_basemap.return_value = {"imageType": "jpeg"}
        manager.attach_mock(recache_errors, "recache_errors")
        manager.attach_mock(explode_cache, "explode_cache")

        bee = WorkerBee(
            "Terrain",
            missing_only=missing_only,
            skip_update=True,
            skip_test=True,
            spot_path="blah",
        )

    get_count.assert_called_once_with("intersected")
    expected_calls = [call(settings.SCALES[:18], "blah", SPOT_CACHE_NAME)]
    if intersection_count:
        expected_calls.append(
            call(settings.SCALES[18:20], "intersected", SPOT_CACHE_NAME)
        )
    else:
        log_info.assert_any_call(
            "skipping spot cache levels 18-19: intersection with cache extent is empty"
        )
    assert cache_extent.call_args_list == expected_calls
    assert manager.mock_calls == [
        call.recache_errors(),
        call.explode_cache("Terrain", bee.cache_directory),
    ]


def test_recache_errors_retries_until_empty():
    bee = WorkerBee.__new__(WorkerBee)
    bee.errors = [
        [[1], "first aoi", "first name"],
        [[2], "second aoi", "second name"],
    ]
    bee.cache_extent = Mock()

    bee.recache_errors()

    assert bee.errors == []
    bee.cache_extent.assert_has_calls(
        [
            call([2], "second aoi", "second name"),
            call([1], "first aoi", "first name"),
        ]
    )


@patch("honeycomb.worker_bee.socket.gethostbyname", return_value="")
@patch("honeycomb.worker_bee.WorkerBee.cache")
@patch("honeycomb.worker_bee.WorkerBee.get_bundles_count", return_value=0)
def test_get_progress(get_bundles_count, cache, host_mock):
    bee = WorkerBee("Terrain", skip_update=True, skip_test=True)

    assert (
        bee.get_progress()
        == "0 of 19 (0%) bundle files created.\nEstimated hours remaining: ??"
    )


def test_parse_levels():
    assert parse_levels("5-7") == [1.8489297737236e7, 9244648.868618, 4622324.434309]


def test_intersect_scales():
    assert intersect_scales([1, 2, 4], [1, 2, 3]) == [1, 2]


@patch("honeycomb.worker_bee.get_job_status", return_value=True)
@patch("honeycomb.worker_bee.google.auth.default", return_value=(Mock(), "project"))
@patch("honeycomb.worker_bee.pygsheets.authorize")
@patch("honeycomb.worker_bee.send_email")
def test_cache_uses_cache_extent_override(
    send_email, authorize, auth_default, get_job_status
):
    bee = WorkerBee.__new__(WorkerBee)
    bee.cache_extent_override = "larger-area"
    bee.errors = []
    bee.basemap = "Terrain"
    bee.email_subject = "Cache Update (Terrain)"
    bee.preview_url = "preview"
    bee.complete_num_bundles = 0
    bee.start_bundles = 0
    bee.cache_extent = Mock()
    bee.get_bundles_count = Mock(return_value=0)
    bee.get_progress = Mock(return_value="progress")
    bee.recache_errors = Mock()

    bee.cache(run_all_levels=False)

    assert bee.cache_extent.call_args_list[:3] == [
        call(scales, "larger-area", name, False)
        for name, scales in settings.CACHE_EXTENTS
    ]


@patch("honeycomb.worker_bee.arcpy.management.ManageTileCache")
def test_cache_extent_uses_configured_cache_location(manage_tile_cache):
    bee = WorkerBee.__new__(WorkerBee)
    bee.basemap = "Terrain"
    bee.cache_directory = Path("D:/alternate-cache")
    bee.restrict_scales = [1]
    bee.errors = []

    with (
        patch("honeycomb.worker_bee.config.is_dev", return_value=False),
        patch("honeycomb.worker_bee.utilities.get_pro_map"),
        patch("honeycomb.worker_bee.update_job"),
    ):
        bee.cache_extent([1], "area", "name")

    assert manage_tile_cache.call_args.args[0] == "D:/alternate-cache"


@patch("honeycomb.worker_bee.arcpy.management.ExportTileCache")
def test_explode_cache_uses_flat_cache_layout(export_tile_cache, tmp_path):
    cache_directory = tmp_path / "caches"
    (cache_directory / "Terrain").mkdir(parents=True)

    from honeycomb.worker_bee import explode_cache

    explode_cache("Terrain", cache_directory)

    assert export_tile_cache.call_args.args[0] == str(cache_directory / "Terrain")
