"""ProbeExecutor のテスト.

契約:

- __init__: printer.cfg に [load_cell_probe] セクションが無ければ RuntimeError
- probe(): PROBE 送信 → last_z_result を接触 Z として返す →
  接触 Z + lift_height へ退避する
- settle_sec > 0 のとき PROBE の後に dwell を挟む
"""

from typing import Any

import pytest

from pcbasm.hal import XYZStage
from pcbasm.hal.fake import FAKE_PRINTER_CONFIG, FakeKlipper
from pcbasm.pasting.probe import ProbeExecutor, descend_to_force


class TestProbeExecutor:
    """[load_cell_probe] 検証と PROBE → last_z_result → 退避の契約."""

    @pytest.fixture
    def klipper(self) -> FakeKlipper:
        klipper = FakeKlipper()
        klipper.set_status("probe", "last_z_result", -2.0)
        return klipper

    def test_init_without_load_cell_probe_section_raises(self):
        config = {
            section: values
            for section, values in FAKE_PRINTER_CONFIG.items()
            if section != "load_cell_probe"
        }
        klipper = FakeKlipper(config)

        with pytest.raises(RuntimeError) as exc:
            ProbeExecutor(klipper, XYZStage(klipper), settle_sec=0.0)

        assert "[load_cell_probe]" in str(exc.value)

    def test_probe_returns_contact_z_and_lifts_by_lift_height(
        self, klipper: FakeKlipper
    ):
        executor = ProbeExecutor(
            klipper, XYZStage(klipper), lift_height=3.25, settle_sec=0.0
        )

        z = executor.probe()

        # 接触 Z (-2.0) + lift_height (3.25) = 1.25 へ退避する
        assert z == -2.0
        probe, lift = klipper.sent
        assert "PROBE" in probe.gcode.to_list()
        assert klipper.g1_moves() == [{"z": 1.25, "f": 6000.0}]
        assert lift.gcode.to_list()[-1] == "M400"

    def test_settle_sec_dwell_follows_probe(self, klipper: FakeKlipper):
        executor = ProbeExecutor(klipper, XYZStage(klipper), settle_sec=0.5)

        executor.probe()

        commands = klipper.sent[0].gcode.to_list()
        assert commands.index("PROBE") < commands.index("G4 P500")


class TestDescendToForce:
    """LOAD_CELL_TARE 後の段階下降（粗探索 → 戻し → 精密探索）の契約."""

    def test_finds_contact_z_with_coarse_then_fine_steps(self):
        klipper = FakeKlipper()
        # Z = -3.0 から 100 g/mm で荷重が増える面。10 g 到達は Z = -3.10 mm
        klipper.set_load_cell_surface(z=-3.0, stiffness_g_per_mm=100.0)
        klipper.set_status("gcode_move", "gcode_position", [10.0, 20.0, -2.5, 0.0])
        stage = XYZStage(klipper)

        result = descend_to_force(
            klipper,
            stage,
            target_force_g=10.0,
            coarse_step_mm=0.2,
            fine_step_mm=0.05,
            settle_sec=0.5,
        )

        # -2.5 → -2.7 → -2.9 → -3.1 (10g ヒット) → 戻し -2.9 → -2.95 → -3.0 → -3.05 → -3.10 (10g)
        assert result.z == pytest.approx(-3.1)
        assert result.force_g == pytest.approx(10.0)
        assert "LOAD_CELL_TARE" in klipper.sent_lines
        assert klipper.sent_lines.index("LOAD_CELL_TARE") < next(
            i for i, line in enumerate(klipper.sent_lines) if line.startswith("G1 ")
        )

    def test_finds_higher_press_force_accurately(self):
        """キャップ押し込み相当（50 g）も精密ステップ幅以内で検出する."""
        klipper = FakeKlipper()
        # Z = -3.0 から 100 g/mm → 50 g は Z = -3.50 mm
        klipper.set_load_cell_surface(z=-3.0, stiffness_g_per_mm=100.0)
        klipper.set_status("gcode_move", "gcode_position", [10.0, 20.0, -2.85, 0.0])
        stage = XYZStage(klipper)

        result = descend_to_force(
            klipper,
            stage,
            target_force_g=50.0,
            coarse_step_mm=0.2,
            fine_step_mm=0.05,
            settle_sec=0.5,
        )

        # -2.85 から 0.2 刻みで -3.65 (65g) でヒット → -3.45 へ戻し → -3.50 (50g) で停止
        assert result.z == pytest.approx(-3.5)
        assert result.force_g == pytest.approx(50.0)

    def test_returns_to_start_z_and_raises_when_target_not_reached(self):
        klipper = FakeKlipper()
        klipper.set_status("gcode_move", "gcode_position", [10.0, 20.0, -2.0, 0.0])
        stage = XYZStage(klipper)

        with pytest.raises(RuntimeError, match="目標荷重"):
            descend_to_force(
                klipper, stage, target_force_g=10.0, max_travel_mm=1.0, settle_sec=0.0
            )

        assert stage.get_position().z == pytest.approx(-2.0)

    def test_missing_load_cell_probe_section_raises_before_moving(self):
        config = {
            section: values
            for section, values in FAKE_PRINTER_CONFIG.items()
            if section != "load_cell_probe"
        }
        klipper = FakeKlipper(config)

        with pytest.raises(RuntimeError, match=r"\[load_cell_probe\]"):
            descend_to_force(klipper, XYZStage(klipper), target_force_g=10.0)

        assert klipper.sent == ()

    def test_uncalibrated_load_cell_raises_before_moving(self):
        klipper = FakeKlipper()
        klipper.set_status("load_cell_probe", "is_calibrated", False)
        klipper.set_status("load_cell_probe", "force_g", None)

        with pytest.raises(RuntimeError, match="未校正"):
            descend_to_force(klipper, XYZStage(klipper), target_force_g=10.0)

        assert klipper.sent == ()

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"target_force_g": 0.0},
            {"target_force_g": -5.0},
            {"target_force_g": float("nan")},
            {"target_force_g": 10.0, "coarse_step_mm": 0.0},
            {"target_force_g": 10.0, "fine_step_mm": 0.0},
            {"target_force_g": 10.0, "coarse_step_mm": 0.1, "fine_step_mm": 0.2},
            {"target_force_g": 10.0, "max_travel_mm": 0.0},
            {"target_force_g": 10.0, "speed_mm_s": 0.0},
            {"target_force_g": 10.0, "settle_sec": -0.1},
        ],
    )
    def test_rejects_invalid_parameters(self, kwargs: dict[str, Any]):
        klipper = FakeKlipper()

        with pytest.raises(ValueError):
            descend_to_force(klipper, XYZStage(klipper), **kwargs)

        assert klipper.sent == ()

    def test_unreadable_calibrated_force_raises_distinct_error(self):
        klipper = FakeKlipper()
        klipper.set_status("load_cell_probe", "is_calibrated", True)
        klipper.set_status("load_cell_probe", "force_g", None)

        with pytest.raises(RuntimeError, match="読み取れません"):
            descend_to_force(klipper, XYZStage(klipper), target_force_g=10.0)

        assert klipper.sent == ()

    def test_high_precision_start_z_terminates_cleanly_within_limits(self):
        """小数第 5 位以下を持つ実機 Z 座標でも無限ループや下限割れを起こさない."""
        config = {
            **FAKE_PRINTER_CONFIG,
            "stepper_z": {"position_min": "-5.00006", "position_max": "50"},
        }
        klipper = FakeKlipper(config)
        klipper.set_status("gcode_move", "gcode_position", [10.0, 20.0, -4.50003, 0.0])
        stage = XYZStage(klipper)

        with pytest.raises(RuntimeError, match="目標荷重"):
            descend_to_force(
                klipper,
                stage,
                target_force_g=10.0,
                max_travel_mm=1.0,
                coarse_step_mm=0.2,
                settle_sec=0.0,
            )

        assert stage.get_position().z == pytest.approx(-4.50003)

    def test_return_to_start_lifts_back_after_success(self):
        klipper = FakeKlipper()
        klipper.set_load_cell_surface(z=-3.0, stiffness_g_per_mm=100.0)
        klipper.set_status("gcode_move", "gcode_position", [10.0, 20.0, -2.5, 0.0])
        stage = XYZStage(klipper)

        result = descend_to_force(
            klipper,
            stage,
            target_force_g=50.0,
            settle_sec=0.0,
            return_to_start=True,
        )

        assert result.z == pytest.approx(-3.5)
        assert stage.get_position().z == pytest.approx(-2.5)

    def test_calls_checkpoint_and_returns_to_start_z_on_abort(self):
        klipper = FakeKlipper()
        klipper.set_status("gcode_move", "gcode_position", [10.0, 20.0, -2.0, 0.0])
        stage = XYZStage(klipper)

        class _Aborted(Exception):
            pass

        calls = 0

        def checkpoint() -> None:
            nonlocal calls
            calls += 1
            if calls >= 2:
                raise _Aborted()

        with pytest.raises(_Aborted):
            descend_to_force(
                klipper,
                stage,
                target_force_g=10.0,
                settle_sec=0.0,
                checkpoint=checkpoint,
            )

        assert calls == 2
        assert stage.get_position().z == pytest.approx(-2.0)
