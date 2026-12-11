#!/usr/bin/env python
# * coding: utf8 *
"""
test_update_data.py

A module that contains tests for update_data.py
"""

from unittest.mock import Mock, call, patch

from honeycomb import update_data


@patch("honeycomb.update_data.pyodbc.connect")
def test_get_sgid_lookup(connect):
    cursor = connect.return_value.cursor.return_value
    cursor.fetchall.return_value = [
        ("SGID10", "BOUNDARIES", "CountyBoundaries"),
        ("SGID10", "LOCATION", "Schools"),
    ]

    assert update_data.get_SGID_lookup() == {
        "COUNTYBOUNDARIES": "SGID10.BOUNDARIES.CountyBoundaries",
        "SCHOOLS": "SGID10.LOCATION.Schools",
    }


def test_main_updates_all_data_without_waiting(tmp_path):
    with (
        patch.object(update_data, "LOCAL", tmp_path),
        patch.object(update_data, "sgid") as sgid,
        patch.object(update_data, "static") as static,
        patch.object(update_data, "run_forklift") as run_forklift,
    ):
        update_data.main(dont_wait=True)

    sgid.assert_called_once_with(None)
    static.assert_called_once_with()
    run_forklift.assert_called_once()


def test_run_forklift_calls_engine_in_order():
    engine = Mock()
    with patch.object(update_data, "engine", engine):
        update_data.run_forklift("pallet")

    assert engine.mock_calls == [
        call.build_pallets("pallet"),
        call.lift_pallets("pallet"),
        call.ship_data(),
    ]
