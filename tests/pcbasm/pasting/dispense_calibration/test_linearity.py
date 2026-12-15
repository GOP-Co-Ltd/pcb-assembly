"""吐出量の線形性検証（pcbasm.pasting.dispense_calibration.linearity）の公開契約."""

from __future__ import annotations

import csv
from pathlib import Path

import cv2
import pytest

from pcbasm.geometry import Point2d
from pcbasm.pasting.dispense_calibration.linearity import (
    DotGrid,
    LinearityMeasurement,
    LinearityParams,
    LinearityResult,
    Spacing,
    dot_count_for,
    plan_linearity,
)
from pcbasm.pasting.dispense_calibration.plot import render_linearity

DENSITY = 4.0  # 計算しやすい密度 [mg/uL]


class TestLinearityParams:
    """ジョブの ``ctx.params`` から読み直すパラメータ."""

    def test_from_mapping_normalizes_types(self):
        params = LinearityParams.from_mapping(
            {
                "amount_min": "0.02",
                "divisions": 3.0,
                "min_dots": 0,
                "max_dots": 50,
                "spacing": "linear",
            }
        )

        assert params.amount_min == pytest.approx(0.02)
        assert params.divisions == 3
        assert params.min_dots == 1  # 本数・分割数は 1 以上へ丸める
        assert params.max_dots == 50
        assert params.spacing == "linear"

    def test_missing_keys_keep_defaults(self):
        assert LinearityParams.from_mapping({}) == LinearityParams()

    def test_log_spacing_amounts(self):
        params = LinearityParams(
            amount_min=0.01, amount_max=1.0, divisions=3, spacing="log"
        )
        assert params.amounts == pytest.approx((0.01, 0.1, 1.0))

    def test_linear_spacing_amounts(self):
        params = LinearityParams(
            amount_min=0.1, amount_max=0.3, divisions=3, spacing="linear"
        )
        assert params.amounts == pytest.approx((0.1, 0.2, 0.3))


class TestDotCountFor:
    """目標質量に届く点数（切り上げ、min/max でクランプ）."""

    def test_rounds_up_to_reach_target_mass(self):
        # 1 点 0.01 uL × 4 mg/uL = 0.04 mg。3 mg には 75 点
        assert (
            dot_count_for(
                0.01, density=DENSITY, target_mass_mg=3.0, min_dots=1, max_dots=1000
            )
            == 75
        )
        assert (
            dot_count_for(
                0.01, density=DENSITY, target_mass_mg=3.01, min_dots=1, max_dots=1000
            )
            == 76
        )

    def test_exact_division_is_not_bumped_by_float_error(self):
        # 3.78 / (0.1 × 3.78) は浮動小数で 10 をわずかに超えうる
        assert (
            dot_count_for(
                0.1, density=3.78, target_mass_mg=3.78, min_dots=1, max_dots=1000
            )
            == 10
        )

    def test_clamped_by_min_and_max(self):
        kwargs = {"density": DENSITY, "target_mass_mg": 3.0}
        assert dot_count_for(1.0, min_dots=10, max_dots=100, **kwargs) == 10
        assert dot_count_for(0.001, min_dots=10, max_dots=100, **kwargs) == 100


class TestDotGrid:
    """銅板の描画領域に等間隔で並べる点格子（行ごとに折り返す）."""

    def test_capacity_from_usable_area(self):
        grid = DotGrid(board_width=40.0, board_height=20.0, pitch=2.0, margin=5.0)

        assert grid.columns == 16  # (40 - 10) / 2 + 1
        assert grid.rows == 6  # (20 - 10) / 2 + 1
        assert grid.capacity == 96

    def test_points_snake_row_by_row(self):
        grid = DotGrid(board_width=14.0, board_height=14.0, pitch=2.0, margin=5.0)
        # 描画領域 4x4 → 3 列 × 3 行

        assert [grid.point(i) for i in range(6)] == [
            Point2d(5.0, 5.0),
            Point2d(7.0, 5.0),
            Point2d(9.0, 5.0),
            Point2d(9.0, 7.0),
            Point2d(7.0, 7.0),
            Point2d(5.0, 7.0),
        ]

    def test_out_of_range_index_raises(self):
        grid = DotGrid(board_width=14.0, board_height=14.0, pitch=2.0, margin=5.0)
        with pytest.raises(IndexError):
            grid.point(grid.capacity)


class TestPlanLinearity:
    """水準ごとの点数と、格子上の連続した点の割り当て."""

    def test_levels_take_consecutive_grid_points(self):
        params = LinearityParams(
            board_width=40.0,
            board_height=40.0,
            dot_pitch=2.0,
            amount_min=0.1,
            amount_max=0.2,
            divisions=2,
            spacing="linear",
            target_mass_mg=4.0,
            min_dots=1,
            max_dots=100,
        )

        levels, message = plan_linearity(params, density=DENSITY)

        assert message is None
        assert levels is not None
        assert [level.amount_ul for level in levels] == pytest.approx([0.1, 0.2])
        assert [level.dot_count for level in levels] == [10, 5]
        grid = params.grid
        assert levels[0].points == tuple(grid.point(i) for i in range(10))
        assert levels[1].points == tuple(grid.point(i) for i in range(10, 15))

    @pytest.mark.parametrize("spacing", ["log", "linear"])
    def test_heights_interpolate_along_the_level_spacing(self, spacing: Spacing):
        # 高さは水準の番号で等間隔に補間する（指令量の間隔と同じ軸での補間）
        params = LinearityParams(
            amount_min=0.01,
            amount_max=0.09,
            divisions=3,
            spacing=spacing,
            height_min=0.1,
            height_max=0.3,
            min_dots=1,
            max_dots=1,
        )

        levels, _ = plan_linearity(params, density=DENSITY)

        assert levels is not None
        assert [level.paste_height for level in levels] == pytest.approx(
            [0.1, 0.2, 0.3]
        )

    def test_single_level_uses_height_min(self):
        params = LinearityParams(divisions=1, height_min=0.1, height_max=0.3)

        levels, _ = plan_linearity(params, density=DENSITY)

        assert levels is not None
        assert [level.paste_height for level in levels] == pytest.approx([0.1])

    @pytest.mark.parametrize(("height_min", "height_max"), [(0.0, 0.3), (0.1, -0.1)])
    def test_non_positive_height_returns_message(
        self, height_min: float, height_max: float
    ):
        params = LinearityParams(height_min=height_min, height_max=height_max)

        levels, message = plan_linearity(params, density=DENSITY)

        assert levels is None
        assert message is not None

    def test_too_many_dots_returns_message(self):
        params = LinearityParams(
            board_width=14.0,
            board_height=14.0,
            dot_pitch=2.0,
            min_dots=10,
            max_dots=10,
            divisions=1,
        )

        levels, message = plan_linearity(params, density=DENSITY)

        assert levels is None
        assert message is not None
        assert "10" in message
        assert "9" in message  # 格子の容量

    def test_invalid_amount_range_returns_message(self):
        params = LinearityParams(amount_min=0.0)

        levels, message = plan_linearity(params, density=DENSITY)

        assert levels is None
        assert message is not None


class TestLinearityMeasurement:
    """1 水準の計量から 1 点あたりの実塗布量と効率を出す."""

    def test_per_dot_volume_and_efficiency(self):
        measurement = LinearityMeasurement(
            amount_ul=0.01,
            dot_count=100,
            mass_mg=2.0,
            density_mg_per_ul=DENSITY,
            paste_height=0.1,
        )

        assert measurement.measured_ul_per_dot == pytest.approx(0.005)
        assert measurement.efficiency == pytest.approx(0.5)

    def test_zero_mass_is_allowed(self):
        measurement = LinearityMeasurement(
            amount_ul=0.01,
            dot_count=100,
            mass_mg=0.0,
            density_mg_per_ul=DENSITY,
            paste_height=0.1,
        )
        assert measurement.efficiency == 0.0


def _measurement(amount_ul: float, per_dot_ul: float) -> LinearityMeasurement:
    return LinearityMeasurement(
        amount_ul=amount_ul,
        dot_count=10,
        mass_mg=per_dot_ul * 10 * DENSITY,
        density_mg_per_ul=DENSITY,
        paste_height=0.25,
    )


class TestLinearityResult:
    """全水準の計測から比例・一次のあてはめを出す."""

    def test_affine_fit_recovers_offset(self):
        # 実塗布 = 1.2 × 指令 - 0.01（微小量で出が落ちる）
        result = LinearityResult(
            measurements=tuple(
                _measurement(x, 1.2 * x - 0.01) for x in (0.02, 0.05, 0.1)
            ),
            rotations_per_ul=8.0,
        )

        fit = result.affine_fit
        assert fit is not None
        slope, intercept = fit
        assert slope == pytest.approx(1.2)
        assert intercept == pytest.approx(-0.01)

    def test_proportional_slope_through_origin(self):
        result = LinearityResult(
            measurements=(_measurement(0.1, 0.08), _measurement(0.2, 0.16)),
            rotations_per_ul=8.0,
        )
        assert result.proportional_slope == pytest.approx(0.8)

    def test_fits_need_enough_levels(self):
        empty = LinearityResult(measurements=(), rotations_per_ul=8.0)
        single = LinearityResult(
            measurements=(_measurement(0.1, 0.08),), rotations_per_ul=8.0
        )

        assert empty.proportional_slope is None
        assert empty.affine_fit is None
        assert single.proportional_slope == pytest.approx(0.8)
        assert single.affine_fit is None

    def test_calibration_makes_the_fit_the_identity(self):
        # いまの設定（rpu 10、ずれ 0.01）で押し出す量は a - 0.01。
        # 真の吐出 = 0.8 × 押し出し - 0.005 なら、rpu は 10 / 0.8、ずれは -0.005 にすると実塗布 = 指令
        result = LinearityResult(
            measurements=tuple(
                _measurement(a, 0.8 * (a - 0.01) - 0.005) for a in (0.02, 0.05, 0.1)
            ),
            rotations_per_ul=10.0,
            dispense_offset_ul=0.01,
        )

        calibration = result.calibration
        assert calibration is not None
        assert calibration.rotations_per_ul == pytest.approx(12.5)
        assert calibration.dispense_offset_ul == pytest.approx(-0.005)

    def test_calibration_needs_a_positive_affine_slope(self):
        single = LinearityResult(
            measurements=(_measurement(0.1, 0.08),), rotations_per_ul=8.0
        )
        falling = LinearityResult(
            measurements=(_measurement(0.1, 0.08), _measurement(0.2, 0.04)),
            rotations_per_ul=8.0,
        )

        assert single.calibration is None
        assert falling.calibration is None

    def test_write_csv(self, tmp_path: Path):
        result = LinearityResult(
            measurements=(_measurement(0.1, 0.08),),
            rotations_per_ul=8.0,
            dispense_offset_ul=0.02,
        )
        path = tmp_path / "linearity.csv"

        result.write_csv(path)

        with path.open(newline="") as f:
            rows = list(csv.DictReader(f))
        assert len(rows) == 1
        row = rows[0]
        assert float(row["commanded_ul_per_dot"]) == pytest.approx(0.1)
        # 押し出す回転数はずれを差し引いた量から: (0.1 - 0.02) × 8
        assert float(row["commanded_rev_per_dot"]) == pytest.approx(0.64)
        assert int(row["dot_count"]) == 10
        assert float(row["mass_mg"]) == pytest.approx(3.2)
        assert float(row["measured_ul_per_dot"]) == pytest.approx(0.08)
        assert float(row["efficiency"]) == pytest.approx(0.8)
        assert float(row["paste_height_mm"]) == pytest.approx(0.25)


class TestRenderLinearity:
    """指令量 vs 実塗布量のグラフ（PNG として読めることだけを確かめる）."""

    @pytest.mark.parametrize("count", [1, 3])
    def test_outputs_readable_png(self, tmp_path: Path, count: int):
        result = LinearityResult(
            measurements=tuple(
                _measurement(x, 0.9 * x) for x in (0.02, 0.05, 0.1)[:count]
            ),
            rotations_per_ul=8.0,
        )
        output = tmp_path / "linearity.png"

        render_linearity(result, "Dispense linearity", output)

        image = cv2.imread(str(output))
        assert image is not None
        assert image.size > 0
