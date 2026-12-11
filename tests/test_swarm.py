#!/usr/bin/env python
# * coding: utf8 *
"""
test_swarm.py

A module that contains tests for the swarm module
"""

from pathlib import Path

from mock import Mock, patch
from PIL import Image
from pytest import raises

from honeycomb import config, swarm

giza_instance = config.get_config_value("gizaInstance")
login_path = "{}/login".format(giza_instance)


def mock_success(requests_mock):
    requests_mock.post(login_path, status_code=200)
    requests_mock.get("{}/reset".format(giza_instance), status_code=200)


def test_swarm_processes_rows_and_busts_discover_cache(tmp_path):
    row_folder = tmp_path / "Terrain_Exploded" / "_alllayers" / "L05" / "R0000000a"
    row_folder.mkdir(parents=True)

    with (
        patch(
            "honeycomb.swarm.process_row_folder",
            return_value=swarm._empty_upload_summary(),
        ) as process_row_folder,
        patch("honeycomb.swarm.bust_discover_cache") as bust_discover_cache,
    ):
        swarm.swarm("Terrain", "bucket", "png", cache_directory=tmp_path)

    process_row_folder.assert_called_once()
    assert process_row_folder.call_args.args[:3] == ("Terrain", "bucket", "5")
    assert process_row_folder.call_args.args[-1] == row_folder
    bust_discover_cache.assert_called_once()


def test_mixed_upload_keeps_transparent_pngs_and_converts_opaque_pngs(tmp_path):
    row_folder = tmp_path / "R0000000a"
    row_folder.mkdir()
    Image.new("RGBA", (1, 1), (255, 0, 0, 0)).save(row_folder / "C00000004.png")
    Image.new("RGBA", (1, 1), (255, 0, 0, 255)).save(row_folder / "C00000005.png")

    blob = Mock()
    blob.exists.return_value = False
    bucket = Mock()
    bucket.blob.return_value = blob
    storage_client = Mock()
    storage_client.bucket.return_value = bucket

    with patch("honeycomb.swarm.config.get_storage_client", return_value=storage_client):
        swarm.process_row_folder(
            "Terrain", "bucket", "5", Mock(), "MIXED", False, False, row_folder
        )

    uploaded = {
        Path(call.args[0]).stem: call.kwargs["content_type"]
        for call in blob.upload_from_filename.call_args_list
    }
    assert uploaded == {
        "C00000004": "image/png",
        "C00000005": "image/jpeg",
    }


def test_bust_discover_cache(requests_mock):
    mock_success(requests_mock)

    swarm.bust_discover_cache()

    requests_mock.post(login_path, status_code=304)

    with raises(Exception):
        swarm.bust_discover_cache()
