"""dispense_calibration.dots（大小の点の計画、累計 2 回の計量からのあてはめ、CSV）のテスト."""

import csv
from pathlib import Path

import attrs
import pytest

from pcbasm.pasting.dispense_calibration.dots import (
    GAIN_TOLERANCE,
    OFFSET_TOLERANCE_UL,
    DispenseFit,
    Weighing,
    fit_dispense,
    plan_dots,
    write_weighings_csv,
)
from pcbasm.pasting.dispense_calibration.params import DispenseCalibrationParams

DENSITY = 4.0


def _weighing(
    *,
    gain: float = 1.0,
    offset: float = 0.0,
    c0: float = 0.0,
    rpu0: float = 40.0,
    a_large: float = 0.3,
    a_small: float = 0.02,
    n_large: int = 15,
    n_small: int = 60,
) -> Weighing:
    """モデル V = G × max(a − c0, 0) + c から計量値を作る."""
    y_large = gain * max(a_large - c0, 0.0) + offset
    y_small = gain * max(a_small - c0, 0.0) + offset
    m1 = y_large * n_large * DENSITY
    return Weighing(
        large_amount=a_large,
        large_dot_count=n_large,
        small_amount=a_small,
        small_dot_count=n_small,
        large_mass_mg=m1,
        total_mass_mg=m1 + y_small * n_small * DENSITY,
        density_mg_per_ul=DENSITY,
        rotations_per_ul=rpu0,
        dispense_offset_ul=c0,
    )


class TestPlanDots:
    def test_large_takes_the_head_of_the_grid_and_small_follows(self):
        params = DispenseCalibrationParams(large_dot_count=3, small_dot_count=2)

        plan, message = plan_dots(params)

        assert message is None
        assert plan is not None
        grid = params.grid
        assert plan.large.points == tuple(grid.point(i) for i in range(3))
        assert plan.small.points == tuple(grid.point(i) for i in range(3, 5))
        assert plan.large.dot_count == 3
        assert plan.small.dot_count == 2
        assert (plan.large.amount_ul, plan.large.paste_height) == (
            params.large_amount,
            params.large_paste_height,
        )
        assert (plan.small.amount_ul, plan.small.paste_height) == (
            params.small_amount,
            params.small_paste_height,
        )

    def test_defaults_are_plannable(self):
        plan, message = plan_dots(DispenseCalibrationParams())

        assert message is None
        assert plan is not None

    @pytest.mark.parametrize(
        ("overrides", "expected"),
        [
            ({"small_amount": 0.0}, "0 より大きく"),
            ({"large_amount": -0.1}, "0 より大きく"),
            ({"large_amount": 0.02}, "大きい点の指令量は小さい点より大きく"),
            ({"large_amount": 0.01}, "大きい点の指令量は小さい点より大きく"),
            ({"large_paste_height": 0.0}, "塗布高さ"),
            ({"small_paste_height": -0.1}, "塗布高さ"),
            ({"dot_pitch": 0.0}, "点の間隔"),
            ({"board_width": 0.0}, "銅板の寸法"),
            ({"board_height": -1.0}, "銅板の寸法"),
            ({"large_dot_count": 100, "small_dot_count": 100}, "最大 169 個"),
        ],
    )
    def test_invalid_input_returns_reason(self, overrides, expected):
        plan, message = plan_dots(DispenseCalibrationParams(**overrides))

        assert plan is None
        assert message is not None
        assert expected in message


class TestWeighing:
    def test_ul_per_dot_from_cumulative_masses(self):
        w = Weighing(
            large_amount=0.3,
            large_dot_count=10,
            small_amount=0.02,
            small_dot_count=20,
            large_mass_mg=12.0,
            total_mass_mg=20.0,
            density_mg_per_ul=4.0,
            rotations_per_ul=40.0,
            dispense_offset_ul=0.0,
        )

        assert w.large_ul_per_dot == pytest.approx(12.0 / 4.0 / 10)
        assert w.small_ul_per_dot == pytest.approx(8.0 / 4.0 / 20)

    def test_pushed_amount_is_command_minus_offset(self):
        w = _weighing(c0=0.01)

        assert w.large_pushed_ul == pytest.approx(0.29)
        assert w.small_pushed_ul == pytest.approx(0.01)

    def test_pushed_amount_is_clamped_at_zero(self):
        assert _weighing(c0=0.05).small_pushed_ul == 0.0

    def test_from_plan_copies_amounts_and_counts(self):
        params = DispenseCalibrationParams(large_dot_count=4, small_dot_count=5)
        plan, _ = plan_dots(params)
        assert plan is not None

        w = Weighing.from_plan(
            plan,
            large_mass_mg=1.0,
            total_mass_mg=2.0,
            density_mg_per_ul=DENSITY,
            rotations_per_ul=40.0,
            dispense_offset_ul=0.0,
        )

        assert (w.large_amount, w.large_dot_count) == (params.large_amount, 4)
        assert (w.small_amount, w.small_dot_count) == (params.small_amount, 5)

    @pytest.mark.parametrize(
        "overrides", [{"n_large": 0}, {"n_small": 0}, {"rpu0": 0.0}]
    )
    def test_invalid_values_are_rejected(self, overrides):
        with pytest.raises(ValueError):
            _weighing(**overrides)

    def test_zero_density_is_rejected(self):
        with pytest.raises(ValueError):
            Weighing(
                large_amount=0.3,
                large_dot_count=1,
                small_amount=0.02,
                small_dot_count=1,
                large_mass_mg=1.0,
                total_mass_mg=2.0,
                density_mg_per_ul=0.0,
                rotations_per_ul=40.0,
                dispense_offset_ul=0.0,
            )


class TestFitDispense:
    @pytest.mark.parametrize(
        ("gain", "offset", "c0"),
        [(1.0, 0.0, 0.0), (1.2, -0.01, 0.0), (0.9, 0.004, 0.01), (1.05, -0.02, -0.01)],
    )
    def test_recovers_gain_and_offset_from_the_model(self, gain, offset, c0):
        fit, message = fit_dispense(_weighing(gain=gain, offset=offset, c0=c0))

        assert message is None
        assert fit is not None
        assert fit.gain == pytest.approx(gain)
        assert fit.offset_ul == pytest.approx(offset)
        assert fit.rotations_per_ul == pytest.approx(40.0 / gain)
        assert fit.dispense_offset_ul == pytest.approx(offset)

    @pytest.mark.parametrize(
        ("gain", "offset", "c0"), [(1.2, -0.01, 0.0), (0.9, 0.004, 0.01)]
    )
    def test_adopted_values_make_actual_equal_commanded(self, gain, offset, c0):
        rpu0 = 40.0
        fit, _ = fit_dispense(_weighing(gain=gain, offset=offset, c0=c0, rpu0=rpu0))
        assert fit is not None

        # 採用後の回転数は (a - c') × rpu'。モデルの実体積は gain × 回転数 / rpu0 + offset
        for amount in (0.02, 0.1, 0.3):
            rotations = (amount - fit.dispense_offset_ul) * fit.rotations_per_ul
            actual = gain * rotations / rpu0 + offset
            assert actual == pytest.approx(amount)

    def test_ideal_dispense_converges(self):
        fit, _ = fit_dispense(_weighing())

        assert fit is not None
        assert fit.gain == pytest.approx(1.0)
        assert fit.offset_ul == pytest.approx(0.0)
        assert fit.converged()

    @pytest.mark.parametrize(
        ("overrides", "expected"),
        [
            ({"a_large": 0.02}, "大きい点の指令量"),
            ({"c0": 0.3, "offset": 0.01}, "押し出し量が 0"),
            ({"c0": 0.5, "offset": 0.01}, "押し出し量が 0"),
        ],
    )
    def test_unusable_amounts_return_reason(self, overrides, expected):
        fit, message = fit_dispense(_weighing(**overrides))

        assert fit is None
        assert message is not None
        assert expected in message

    def test_total_not_above_large_returns_reason(self):
        w = _weighing()
        w = _with_total(w, w.large_mass_mg)

        fit, message = fit_dispense(w)

        assert fit is None
        assert message is not None
        assert "累計質量" in message

    def test_small_dots_heavier_than_large_returns_reason(self):
        # 大きい点より小さい点の方が 1 点あたり重い → G <= 0
        w = _weighing()
        w = _with_total(w, w.large_mass_mg * 6)

        fit, message = fit_dispense(w)

        assert fit is None
        assert message is not None
        assert "傾き" in message


def _with_total(w: Weighing, total: float) -> Weighing:
    return attrs.evolve(w, total_mass_mg=total)


class TestDispenseFitConverged:
    @staticmethod
    def _fit(gain: float, offset: float, c0: float = 0.0) -> DispenseFit:
        return DispenseFit(
            gain=gain,
            offset_ul=offset,
            previous_rotations_per_ul=40.0,
            previous_dispense_offset_ul=c0,
        )

    @pytest.mark.parametrize(
        ("gain", "expected"),
        [
            (1.0 + GAIN_TOLERANCE * 0.99, True),
            (1.0 - GAIN_TOLERANCE * 0.99, True),
            (1.0 + GAIN_TOLERANCE * 1.01, False),
            (1.0 - GAIN_TOLERANCE * 1.01, False),
        ],
    )
    def test_gain_boundary(self, gain, expected):
        assert self._fit(gain, 0.0).converged() is expected

    @pytest.mark.parametrize(
        ("offset", "expected"),
        [
            (0.01 + OFFSET_TOLERANCE_UL * 0.99, True),
            (0.01 - OFFSET_TOLERANCE_UL * 0.99, True),
            (0.01 + OFFSET_TOLERANCE_UL * 1.01, False),
            (0.01 - OFFSET_TOLERANCE_UL * 1.01, False),
        ],
    )
    def test_offset_boundary_is_measured_from_previous_offset(self, offset, expected):
        assert self._fit(1.0, offset, c0=0.01).converged() is expected

    def test_explicit_tolerances(self):
        fit = self._fit(1.1, 0.0)

        assert not fit.converged()
        assert fit.converged(gain_tolerance=0.2)


class TestWriteWeighingsCsv:
    def test_one_row_per_round_and_blank_result_when_not_fitted(self, tmp_path: Path):
        good = _weighing(gain=1.1)
        bad = _with_total(good, good.large_mass_mg)
        path = tmp_path / "out.csv"

        write_weighings_csv(path, [good, bad])

        rows = list(csv.reader(path.read_text().splitlines()))
        assert rows[0][0] == "round"
        assert len(rows) == 3
        assert rows[1][0] == "1"
        assert all(rows[1][-4:])
        assert rows[2][0] == "2"
        assert rows[2][-4:] == ["", "", "", ""]
