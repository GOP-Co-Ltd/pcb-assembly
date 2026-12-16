"""出始めの遅れ（prime_extra_delay）の掃引計画."""

from __future__ import annotations

import pytest

from pcbasm.pasting.dispense_calibration.mass import area_equivalent_amount_ul
from pcbasm.pasting.dispense_calibration.prime_delay import (
    PrimeDelayParams,
    delay_schedule,
    plan_prime_delay_sweep,
)


class TestDelaySchedule:
    """0 から始められる、刻み幅指定の昇順列（端点含む）."""

    def test_includes_both_ends(self):
        assert delay_schedule(0.0, 0.3, 0.01) == pytest.approx(
            tuple(i / 100 for i in range(31))
        )

    def test_values_are_rounded_to_step_grid(self):
        # 0.1 + 0.01 × 7 の浮動小数点誤差を残さない（ログ・選択肢に出す値）
        assert delay_schedule(0.1, 0.2, 0.01)[7] == 0.17

    def test_single_value_when_min_equals_max(self):
        assert delay_schedule(0.05, 0.05, 0.01) == (0.05,)

    @pytest.mark.parametrize(
        ("minimum", "maximum", "step"),
        [(-0.01, 0.3, 0.01), (0.3, 0.0, 0.01), (0.0, 0.3, 0.0), (0.0, 0.3, -0.01)],
    )
    def test_invalid_input_returns_empty(self, minimum, maximum, step):
        assert delay_schedule(minimum, maximum, step) == ()


class TestPrimeDelayParams:
    def test_defaults_sweep_31_lines(self):
        assert len(PrimeDelayParams().delays) == 31

    def test_from_mapping_reads_only_its_own_keys(self):
        params = PrimeDelayParams.from_mapping(
            {
                "delay_max": "0.2",
                "board_width": 50,
                "removal_z_offset": 2,
                "amount_min": 0.01,
            }
        )

        assert params.delay_max == pytest.approx(0.2)
        assert params.board_width == pytest.approx(50.0)
        assert params.removal_z_offset == pytest.approx(2.0)
        assert params == PrimeDelayParams(
            delay_max=0.2, board_width=50.0, removal_z_offset=2.0
        )


class TestPlanPrimeDelaySweep:
    def test_one_line_per_delay_with_area_equivalent_amount(self):
        params = PrimeDelayParams(delay_min=0.0, delay_max=0.02, delay_step=0.01)

        sweep, message = plan_prime_delay_sweep(params, ul_per_mm2=0.2, bead_width=0.3)

        assert message is None
        assert sweep is not None
        assert [p.prime_extra_delay for p in sweep.points] == pytest.approx(
            [0.0, 0.01, 0.02]
        )
        assert [p.index for p in sweep.points] == [0, 1, 2]
        assert sweep.amount_ul == pytest.approx(
            area_equivalent_amount_ul(params.delay_line_length, 0.3, 0.2)
        )
        layout = params.line_layout(3)
        assert [(p.start, p.end) for p in sweep.points] == list(layout.lines)

    def test_too_many_lines_returns_message(self):
        params = PrimeDelayParams(
            board_width=20.0, board_height=20.0, delay_max=1.0, delay_step=0.01
        )

        sweep, message = plan_prime_delay_sweep(params, ul_per_mm2=0.2, bead_width=0.3)

        assert sweep is None
        assert message is not None

    def test_invalid_schedule_returns_message(self):
        sweep, message = plan_prime_delay_sweep(
            PrimeDelayParams(delay_step=0.0), ul_per_mm2=0.2, bead_width=0.3
        )

        assert sweep is None
        assert message is not None
