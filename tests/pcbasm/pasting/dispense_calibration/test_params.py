"""DispenseCalibrationParams（ジョブ param の読み直しと点格子）のテスト."""

import pytest

from pcbasm.pasting.dispense_calibration.layout import DotGrid
from pcbasm.pasting.dispense_calibration.params import (
    LAYOUT_MARGIN_MM,
    DispenseCalibrationParams,
)


class TestDispenseCalibrationParams:
    """from_mapping の正規化・既定値と grid."""

    def test_missing_keys_fall_back_to_defaults(self):
        params = DispenseCalibrationParams.from_mapping({"large_amount": 0.4})

        assert params.large_amount == 0.4
        assert params == DispenseCalibrationParams(large_amount=0.4)

    @pytest.mark.parametrize(
        ("name", "value", "expected"),
        [
            ("large_dot_count", 0, 1),
            ("large_dot_count", -3, 1),
            ("small_dot_count", 2.9, 2),
            ("small_dot_count", 7, 7),
        ],
    )
    def test_dot_counts_are_clamped_to_at_least_one(self, name, value, expected):
        params = DispenseCalibrationParams.from_mapping({name: value})

        assert getattr(params, name) == expected

    def test_unknown_keys_are_ignored(self):
        params = DispenseCalibrationParams.from_mapping(
            {"loading_amount": 0.1, "board_width": 50.0}
        )

        assert params.board_width == 50.0

    def test_grid_uses_dot_pitch_and_layout_margin(self):
        grid = DispenseCalibrationParams(dot_pitch=3.0).grid

        assert grid == DotGrid(
            board_width=40.0, board_height=40.0, pitch=3.0, margin=LAYOUT_MARGIN_MM
        )

    def test_default_grid_is_13_by_13(self):
        assert DispenseCalibrationParams().grid.capacity == 169

    def test_default_dots_fit_the_default_grid(self):
        params = DispenseCalibrationParams()

        assert params.large_dot_count + params.small_dot_count <= params.grid.capacity
