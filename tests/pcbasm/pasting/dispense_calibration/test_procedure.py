"""FlowCalibrationProcedure のテスト.

自前 HAL の fake は ``FakeKlipper`` だけで、``XYZStage`` / ``PasteDispenser`` /
``PasteApplicator`` は実物を組み合わせる。銅板の高さ計測は Board 計測結果（実カメラ）を
要するため unit では通さず、平らな高さ面の ``CopperPlate`` を直接組んで渡す。
検証は送信された G-code（``MANUAL_STEPPER ... MOVE=`` の距離を rotation_distance と
rotations_per_ul で μL に戻す、``G1`` の座標を読む）に対して行う。
"""

from __future__ import annotations

import re
from typing import Any

import pytest

from pcbasm.align import BoardFrame
from pcbasm.config import load_machine
from pcbasm.geometry import HeightPlane, Identity, Point2d, Point3d, Shift
from pcbasm.hal import XYZStage
from pcbasm.hal.fake import FAKE_PRINTER_CONFIG, FakeKlipper
from pcbasm.pasting.dispense_calibration.mass import RotationsPerUlRound
from pcbasm.pasting.dispense_calibration.procedure import FlowCalibrationProcedure
from pcbasm.pasting.fill_path import paste_height_mm
from pcbasm.pasting.plate import CopperPlate
from pcbasm.pasting.session import PasteSession
from tests.support.paths import MINIMAL_MACHINE_TOML

MACHINE = load_machine(MINIMAL_MACHINE_TOML)
ROTATION_DISTANCE = float(
    FAKE_PRINTER_CONFIG["manual_stepper paste_dispenser"]["rotation_distance"]
)
RETRACT_AMOUNT = MACHINE.require_solder().dispenser.retract_amount

_MOVE_RE = re.compile(r"MANUAL_STEPPER STEPPER=paste_dispenser MOVE=(\S+)(.*)")

LINES = (
    (Point2d(0.0, 0.0), Point2d(10.0, 0.0)),
    (Point2d(0.0, 3.0), Point2d(10.0, 3.0)),
    (Point2d(0.0, 6.0), Point2d(10.0, 6.0)),
)


def _session(klipper: FakeKlipper) -> PasteSession:
    unused: Any = object()
    return PasteSession(
        machine=MACHINE,
        klipper=klipper,
        stage=XYZStage(klipper),
        camera=unused,
        board_frame=BoardFrame(
            board=unused,
            camera_model=unused,
            board_transform=Shift(x=100.0, y=50.0),
        ),
        toolhead_offset=Identity(),
        probe_executor=unused,
        height_measurer=unused,
    )


def _dispense_moves(klipper: FakeKlipper) -> list[re.Match[str]]:
    """塗布吐出（SET_POSITION 直後の SYNC=0 付き MOVE）の行を呼び出し順に返す."""
    lines = klipper.sent_lines
    moves: list[re.Match[str]] = []
    for previous, line in zip(lines, lines[1:], strict=False):
        match = _MOVE_RE.match(line)
        if (
            previous.endswith("SET_POSITION=0.0")
            and match
            and "SYNC=0" in match.group(2)
        ):
            moves.append(match)
    return moves


def _move_param(move: re.Match[str], name: str) -> float:
    """吐出 MOVE 行の ``<name>=<値>`` を float で取り出す."""
    match = re.search(rf"{name}=(\S+)", move.group(2))
    assert match is not None, f"{name} が MOVE 行にありません: {move.group(0)}"
    return float(match.group(1))


def _dispense_distances_mm(klipper: FakeKlipper) -> list[float]:
    """塗布吐出の距離 [mm] を呼び出し順に返す."""
    return [float(move.group(1)) for move in _dispense_moves(klipper)]


def _dispense_amounts_ul(klipper: FakeKlipper, rotations_per_ul: float) -> list[float]:
    return [
        distance / ROTATION_DISTANCE / rotations_per_ul
        for distance in _dispense_distances_mm(klipper)
    ]


def _dispense_accels_ul_s2(
    klipper: FakeKlipper, rotations_per_ul: float
) -> list[float]:
    """塗布吐出の ACCEL [mm/sec²] を μL/sec² に戻して呼び出し順に返す."""
    return [
        _move_param(move, "ACCEL") / ROTATION_DISTANCE / rotations_per_ul
        for move in _dispense_moves(klipper)
    ]


def _lowest_z(klipper: FakeKlipper) -> float:
    """送信された G1 の Z の最小（平らな銅板では塗布高さに当たる）."""
    return min(m["z"] for m in klipper.g1_moves() if "z" in m)


@pytest.fixture
def klipper() -> FakeKlipper:
    return FakeKlipper()


@pytest.fixture
def procedure(klipper: FakeKlipper) -> FlowCalibrationProcedure:
    flat = HeightPlane(
        tuple(
            Point3d(x, y, 0.0)
            for x, y in ((0, 0), (1, 0), (0, 1), (1, 1), (2, 0), (0, 2))
        )
    )
    return FlowCalibrationProcedure(CopperPlate(_session(klipper), flat))


class TestLifecycle:
    """With で applicator を有効化し、抜けるときに無効化する."""

    def test_enter_enables_and_exit_disables_dispenser(self, procedure, klipper):
        with procedure:
            enabled = klipper.sent_lines
            klipper.clear_sent()
        disabled = klipper.sent_lines

        assert any("ENABLE=1" in line for line in enabled)
        assert any("ENABLE=0" in line for line in disabled)

    def test_initial_values_mirror_machine_config(self, procedure):
        config = MACHINE.require_solder()

        assert procedure.rotations_per_ul == config.dispenser.rotations_per_ul
        assert (
            procedure.applicator.rotations_per_ul == config.dispenser.rotations_per_ul
        )


class TestDrawLines:
    """Retract 1 回 + 線 N 本を transform 適用で塗布する."""

    def test_sends_one_retract_then_one_gcode_per_line(self, procedure, klipper):
        with procedure:
            klipper.clear_sent()
            executions = procedure.draw_lines(LINES, amount_ul=0.5)
            # retract（load）1 送信 + 各線 1 送信（__exit__ の disable 送信は含めない）
            assert len(klipper.sent) == 1 + len(LINES)

        assert len(executions) == len(LINES)
        assert all(e.applied_mode == "line" for e in executions)
        assert _dispense_amounts_ul(
            klipper, procedure.rotations_per_ul
        ) == pytest.approx([RETRACT_AMOUNT + 0.5] * len(LINES))

    def test_retract_false_skips_the_leading_retract(self, procedure, klipper):
        with procedure:
            klipper.clear_sent()
            procedure.draw_lines(LINES[:1], amount_ul=0.5, retract=False)
            assert len(klipper.sent) == 1

        assert _dispense_amounts_ul(
            klipper, procedure.rotations_per_ul
        ) == pytest.approx([RETRACT_AMOUNT + 0.5])

    def test_transform_is_applied_to_every_line(self, procedure, klipper):
        with procedure:
            klipper.clear_sent()
            procedure.draw_lines(LINES, amount_ul=0.5)

        visited = {
            (round(m["x"], 6), round(m["y"], 6)) for m in klipper.g1_moves() if "x" in m
        }
        for start, end in LINES:
            assert (start.x + 100.0, start.y + 50.0) in visited
            assert (end.x + 100.0, end.y + 50.0) in visited

    def test_per_line_amounts(self, procedure, klipper):
        with procedure:
            klipper.clear_sent()
            procedure.draw_lines(LINES, amount_ul=(0.5, 1.0, 1.5))

        assert _dispense_amounts_ul(
            klipper, procedure.rotations_per_ul
        ) == pytest.approx(
            [RETRACT_AMOUNT + 0.5, RETRACT_AMOUNT + 1.0, RETRACT_AMOUNT + 1.5]
        )

    def test_per_line_fill_speed_changes_effective_speed(self, procedure):
        with procedure:
            executions = procedure.draw_lines(
                LINES, amount_ul=0.5, fill_speed=(1.0, 4.0, 8.0), rate_cap=float("inf")
            )

        speeds = [
            e.fill_speed.resolve(100.0) for e in executions if e.fill_speed is not None
        ]
        assert speeds == pytest.approx([1.0, 4.0, 8.0])

    @pytest.mark.parametrize(
        "kwargs",
        [
            dict(amount_ul=(0.5, 1.0)),
            dict(amount_ul=0.5, fill_speed=(1.0,)),
            dict(amount_ul=0.5, rate_cap=(1.0, 2.0, 3.0, 4.0)),
        ],
    )
    def test_sequence_length_mismatch_raises(self, procedure, klipper, kwargs):
        with procedure, pytest.raises(ValueError, match="線数"):
            procedure.draw_lines(LINES, **kwargs)

    def test_checkpoint_is_called_with_each_line_index_before_drawing(
        self, procedure, klipper
    ):
        seen: list[tuple[int, int]] = []

        def checkpoint(index: int) -> None:
            seen.append((index, len(klipper.sent)))

        with procedure:
            klipper.clear_sent()
            procedure.draw_lines(LINES, amount_ul=0.5, checkpoint=checkpoint)

        # retract 送信（1 件）の後、線 i を引く前に (i, 1 + i) で呼ばれる
        assert seen == [(0, 1), (1, 2), (2, 3)]


class TestRemovalZ:
    """退避 Z = max(z_min, z_max - offset)（FAKE の Z 可動域は -5..50）."""

    @pytest.mark.parametrize(
        ("offset", "expected"), [(0.0, 50.0), (10.0, 40.0), (100.0, -5.0)]
    )
    def test_removal_z_clamps_to_limits(self, procedure, offset, expected):
        assert procedure.removal_z(offset) == expected

    def test_move_to_removal_z_sends_blocking_z_move(self, procedure, klipper):
        z = procedure.move_to_removal_z(10.0)

        assert z == 40.0
        assert klipper.g1_moves()[-1]["z"] == pytest.approx(40.0)
        assert klipper.sent_lines[-1] == "M400"

    def test_move_to_loading_z_sends_z_zero(self, procedure, klipper):
        procedure.move_to_loading_z()

        assert klipper.g1_moves()[-1]["z"] == pytest.approx(0.0)
        assert klipper.sent_lines[-1] == "M400"


class TestAdopt:
    """① の採用で rotations_per_ul だけを差し替え、ディスペンサーは有効のまま保つ."""

    def test_adopt_switches_rotations_per_ul_without_cycling_the_dispenser(
        self, procedure, klipper
    ):
        round_ = RotationsPerUlRound(
            previous=procedure.rotations_per_ul,
            computed=2.0,
            rotations_used=5.0,
        )
        with procedure:
            klipper.clear_sent()
            procedure.adopt(round_)
            switched = klipper.sent_lines
            klipper.clear_sent()
            procedure.draw_lines(LINES[:1], amount_ul=0.5)

        assert procedure.rotations_per_ul == 2.0
        assert procedure.applicator.rotations_per_ul == 2.0
        # 採用後の吐出加速度 [μL/sec²] は machine 設定の値そのもの
        # （applicator は rotations_per_ul だけ差し替わり、加速度は設定由来のまま）
        assert _dispense_accels_ul_s2(klipper, 2.0) == pytest.approx(
            [MACHINE.require_solder().dispenser.dispense_accel]
        )
        # AirPump の OFF→ON もステッパーの無効化も挟まない
        assert switched == []
        # 以降の線引きは新 rotations_per_ul で回転距離が決まる
        assert _dispense_distances_mm(klipper) == pytest.approx(
            [(RETRACT_AMOUNT + 0.5) * 2.0 * ROTATION_DISTANCE]
        )


class TestDrawLinesPrimeExtraDelay:
    """線ごとに prime 後の追加遅延を変える（出始めの遅れの掃引）."""

    def test_per_line_delay_pushes_rate_times_delay(self, procedure):
        with procedure:
            executions = procedure.draw_lines(
                LINES, amount_ul=0.5, prime_extra_delay=(0.0, 0.1, 0.2)
            )

        extras = [e.prime_extra_volume_ul for e in executions]
        rates = [e.effective_rate_ul_s for e in executions]
        assert extras == pytest.approx([r * d for r, d in zip(rates, (0.0, 0.1, 0.2))])
        assert extras[2] > extras[1] > 0.0

    def test_none_uses_machine_default(self, procedure):
        default = MACHINE.require_solder().defaults.prime_extra_delay
        with procedure:
            (execution,) = procedure.draw_lines(LINES[:1], amount_ul=0.5)

        assert execution.prime_extra_volume_ul == pytest.approx(
            execution.effective_rate_ul_s * default
        )


class TestDepositDots:
    """点を順に塗る（各点 prime → 吐出 → retract、先頭の retract は呼び出し側）."""

    POINTS = (Point2d(0.0, 0.0), Point2d(2.0, 0.0), Point2d(4.0, 0.0))

    def test_sends_one_gcode_per_dot(self, procedure, klipper):
        with procedure:
            klipper.clear_sent()
            executions = procedure.deposit_dots(self.POINTS, amount_ul=0.02)
            assert len(klipper.sent) == len(self.POINTS)

        assert len(executions) == len(self.POINTS)
        assert all(e.applied_mode == "dot" for e in executions)
        assert _dispense_amounts_ul(
            klipper, procedure.rotations_per_ul
        ) == pytest.approx([RETRACT_AMOUNT + 0.02] * len(self.POINTS))

    def test_transform_is_applied_to_every_dot(self, procedure, klipper):
        with procedure:
            klipper.clear_sent()
            procedure.deposit_dots(self.POINTS, amount_ul=0.02)

        visited = {
            (round(m["x"], 6), round(m["y"], 6)) for m in klipper.g1_moves() if "x" in m
        }
        for point in self.POINTS:
            assert (point.x + 100.0, point.y + 50.0) in visited

    def test_checkpoint_is_called_before_each_dot(self, procedure):
        seen: list[int] = []
        with procedure:
            procedure.deposit_dots(self.POINTS, amount_ul=0.02, checkpoint=seen.append)

        assert seen == [0, 1, 2]

    def test_paste_height_overrides_machine_default(self, procedure, klipper):
        default = paste_height_mm(procedure.applicator.default_params)
        with procedure:
            klipper.clear_sent()
            procedure.deposit_dots(self.POINTS, amount_ul=0.02)
            default_z = _lowest_z(klipper)
            klipper.clear_sent()
            procedure.deposit_dots(self.POINTS, amount_ul=0.02, paste_height=0.05)
            lowered_z = _lowest_z(klipper)

        assert lowered_z - default_z == pytest.approx(0.05 - default)
