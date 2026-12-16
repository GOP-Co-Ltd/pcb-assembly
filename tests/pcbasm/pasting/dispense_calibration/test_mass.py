"""dispense_calibration.mass（質量計測 → 係数、線の面積換算）のテスト."""

import math

import pytest

from pcbasm.pasting.dispense_calibration.mass import (
    FlowCalibration,
    MassFlowEstimate,
    area_equivalent_amount_ul,
    slot_area,
)


class TestFlowCalibration:
    """質量計測（1 回または複数回）から rotations_per_ul を算出する."""

    @pytest.mark.parametrize(
        ("rotations", "masses", "density", "expected"),
        [
            # 一般的なソルダーペースト: 10rev × 4.4 / 200mg = 0.22
            (10.0, (200.0,), 4.4, 0.22),
            # 単位確認: 1rev で 1g (=1000mg) の水 (1 mg/μL) → 1mL → 0.001 rev/μL
            (1.0, (1000.0,), 1.0, 0.001),
            # 同値 3 回 → 平均 200mg → 0.22
            (10.0, (200.0, 200.0, 200.0), 4.4, 0.22),
            # 異なる質量: 平均 (100+200)/2 = 150mg → 10 × 2.0 / 150
            (10.0, (100.0, 200.0), 2.0, 10.0 * 2.0 / 150.0),
        ],
    )
    def test_rotations_per_ul_uses_mean_mass(
        self, rotations, masses, density, expected
    ):
        calib = FlowCalibration(
            rotations=rotations, masses_mg=masses, density_mg_per_ul=density
        )

        assert calib.rotations_per_ul == pytest.approx(expected)

    def test_volume_and_mean_mass(self):
        calib = FlowCalibration(
            rotations=10.0, masses_mg=(100.0, 200.0, 300.0), density_mg_per_ul=2.0
        )

        assert calib.mean_mass_mg == pytest.approx(200.0)
        assert calib.volume_ul == pytest.approx(100.0)

    def test_dispense_rate_and_accel_for(self):
        # rotations_per_ul = 50 / 1000 = 0.05
        calib = FlowCalibration(
            rotations=50.0, masses_mg=(1000.0,), density_mg_per_ul=1.0
        )

        assert calib.dispense_rate_for(2.5) == pytest.approx(50.0)
        assert calib.dispense_accel_for(25.0) == pytest.approx(500.0)

    @pytest.mark.parametrize(
        ("rotations", "masses", "density"),
        [
            (0.0, (10.0,), 3.78),
            (5.0, (), 3.78),
            (5.0, (0.0,), 3.78),
            (5.0, (10.0,), 0.0),
        ],
    )
    def test_non_positive_inputs_are_rejected(self, rotations, masses, density):
        with pytest.raises(ValueError):  # noqa: PT011 - attrs の詳細文言は固定しない
            FlowCalibration(
                rotations=rotations, masses_mg=masses, density_mg_per_ul=density
            )


class TestMassFlowEstimate:
    """MassFlowEstimate.estimate は部分入力から導出可能な値だけを丸めて返す."""

    def test_arithmetic_matches_flow_calibration(self):
        calib = FlowCalibration(
            rotations=5.0, masses_mg=(10.0,), density_mg_per_ul=3.78
        )

        estimate = MassFlowEstimate.estimate(
            mass_mg=10.0, rotations=5.0, rate=0.5, accel=0.7, density_mg_per_ul=3.78
        )

        assert estimate.volume_ul == round(10.0 / 3.78, 6)
        assert estimate.rotations_per_ul == round(calib.rotations_per_ul, 6)
        assert estimate.max_dispense_rate == round(calib.dispense_rate_for(0.5), 6)
        assert estimate.dispense_accel == round(calib.dispense_accel_for(0.7), 6)

    @pytest.mark.parametrize(
        "value", [0.0, -1.0, float("nan"), float("inf"), -float("inf")]
    )
    @pytest.mark.parametrize(
        ("field", "expected"),
        [
            ("mass_mg", MassFlowEstimate(None, None, None, None)),
            ("density_mg_per_ul", MassFlowEstimate(None, None, None, None)),
            ("rotations", MassFlowEstimate(2.0, None, None, None)),
            ("rate", MassFlowEstimate(2.0, 8.0, None, 0.25)),
            ("accel", MassFlowEstimate(2.0, 8.0, 1.0, None)),
        ],
    )
    def test_unusable_input_nulls_only_dependent_values(self, field, value, expected):
        inputs = dict(
            mass_mg=8.0, rotations=16.0, rate=8.0, accel=2.0, density_mg_per_ul=4.0
        )
        inputs[field] = value

        assert MassFlowEstimate.estimate(**inputs) == expected

    @pytest.mark.parametrize(
        ("overrides", "expected"),
        [
            pytest.param(
                {"mass_mg": 1e308, "density_mg_per_ul": 1e-308},
                MassFlowEstimate(None, None, None, None),
                id="volume-overflow",
            ),
            pytest.param(
                {"mass_mg": 1e-308, "density_mg_per_ul": 1e308},
                MassFlowEstimate(None, None, None, None),
                id="volume-underflow",
            ),
            pytest.param(
                {"mass_mg": 1e-308},
                MassFlowEstimate(None, None, None, None),
                id="coefficient-overflow",
            ),
            pytest.param(
                {"mass_mg": 1e308, "density_mg_per_ul": 1.0, "rotations": 1e-308},
                MassFlowEstimate(1e308, None, None, None),
                id="coefficient-underflow",
            ),
            pytest.param(
                {"rotations": 1e-308},
                MassFlowEstimate(2.0, None, None, None),
                id="rate-and-accel-overflow",
            ),
            pytest.param(
                {"rate": 1e-8, "accel": 1e-8},
                MassFlowEstimate(2.0, 8.0, None, None),
                id="rounding-would-yield-zero",
            ),
        ],
    )
    def test_unrepresentable_results_are_not_offered_for_application(
        self, overrides, expected
    ):
        inputs = dict(
            mass_mg=8.0, rotations=16.0, rate=8.0, accel=2.0, density_mg_per_ul=4.0
        )

        assert MassFlowEstimate.estimate(**(inputs | overrides)) == expected


class TestLineAmounts:
    """線 1 本の面積と面積換算の量."""

    def test_slot_area_is_rectangle_plus_circle_cap(self):
        assert slot_area(10.0, 0.4) == pytest.approx(10.0 * 0.4 + math.pi * 0.2**2)

    def test_slot_area_zero_length_is_full_circle(self):
        assert slot_area(0.0, 0.6) == pytest.approx(math.pi * 0.3**2)

    def test_area_equivalent_amount_is_slot_area_times_density(self):
        assert area_equivalent_amount_ul(10.0, 0.4, 0.05) == pytest.approx(
            0.05 * slot_area(10.0, 0.4)
        )
