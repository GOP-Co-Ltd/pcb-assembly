"""`pcbasm.pasting.nozzle_clean` の仕様テスト.

ノズル先端クリーニング（上空へ接近 → ロードセルで接触 Z を探索 → パージ → 十字往復でこすり → 退避）の契約を固定する。

塗布ジョブがこれを呼ぶのは初回パージが写らなかったときだけで、その判断は
`pcbasm.pasting.purge_check` が持つ。

G-code を返す関数の契約:

- `wipe_gcode`: 実測した接触 Z のまま十字往復（wipe 速度）の G-code を返す
- `depart_gcode`: 退避 Z へ戻すだけで XY を動かさない
- いずれも M400 / M84 を含めない（`clean_nozzle` が後置で合成する）

`plan_nozzle_clean` は送信前に接近（上空クリアランス付きの `XYZStage.travel_to`）と記録位置でのこすり・退避の可動域を確かめて例外にする。
ジョブの開始時に `resolve_nozzle_clean` が組んでおき、実行時は `clean_nozzle` が毎回ロードセルで接触 Z を実測してからパージとこすりを行う。

`clean_nozzle` の手順契約:

- リトラクトしない（負の押出 MOVE を出さない）。引き戻しは呼び出し側の `PasteApplicator.retract()` が担う
- 最後は必ず退避 Z へ戻す（接触 Z のまま板の上を走らせない）

自前 HAL の fake は `FakeKlipper` だけで、`XYZStage` / `PasteDispenser` /
`PasteApplicator` は実物を組み合わせる（skill `testing-strategy`）。
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path

import attrs
import pytest

from pcbasm.config import MachineConfig, load_machine
from pcbasm.config.solder import NozzleCleanConfig
from pcbasm.geometry import Point3d
from pcbasm.hal import XYZStage
from pcbasm.hal.fake import FAKE_PRINTER_CONFIG, FakeKlipper
from pcbasm.hal.stage import TRAVEL_VELOCITY, TRAVEL_Z
from pcbasm.pasting.applicator import PasteApplicator, build_applicator
from pcbasm.pasting.nozzle_clean import (
    CLEAN_APPROACH_CLEARANCE_MM,
    NozzleCleanPlan,
    approach_start_point,
    clean_nozzle,
    depart_gcode,
    plan_nozzle_clean,
    resolve_nozzle_clean,
    wipe_gcode,
    wipe_points,
)
from pcbasm.pasting.params import PasteParams
from tests.support.paths import MINIMAL_MACHINE_TOML
from tests.support.solder import solder_config

# FAKE_PRINTER_CONFIG: x,y ∈ [0,300] / z ∈ [-5,50] / max_velocity = 100
CENTER_X = 68.0
CENTER_Y = 53.0
SURFACE_Z = -3.0
POSITION = Point3d(CENTER_X, CENTER_Y, SURFACE_Z)

TRAVEL_FEED = TRAVEL_VELOCITY * 60
ROTATION_DISTANCE = float(
    FAKE_PRINTER_CONFIG["manual_stepper paste_dispenser"]["rotation_distance"]
)
ROTATIONS_PER_UL = 45.0

_MOVE_RE = re.compile(r"MANUAL_STEPPER STEPPER=paste_dispenser MOVE=(-?[\d.]+)")


def _position(**overrides: float) -> Point3d:
    return attrs.evolve(POSITION, **overrides)


def _clean(**overrides) -> NozzleCleanConfig:
    values = {
        "position": POSITION,
        "contact_force_g": 10.0,
        "purge_ul": 0.2,
        "stroke": 2.0,
        "passes": 1,
        "wipe_speed": 10.0,
    }
    return NozzleCleanConfig(**(values | overrides))


def _plan(stage: XYZStage, **overrides) -> NozzleCleanPlan:
    return plan_nozzle_clean(stage, POSITION, _clean(**overrides))


@pytest.fixture
def klipper() -> FakeKlipper:
    fake = FakeKlipper()
    # Z = -3.0 から 100 g/mm → 10 g 接触は Z = -3.10 mm
    fake.set_load_cell_surface(z=SURFACE_Z, stiffness_g_per_mm=100.0)
    return fake


@pytest.fixture
def stage(klipper: FakeKlipper) -> XYZStage:
    return XYZStage(klipper)


@pytest.fixture
def applicator(klipper: FakeKlipper) -> Iterator[PasteApplicator]:
    """有効化済みのディスペンサー."""
    config = solder_config(
        rotations_per_ul=ROTATIONS_PER_UL,
        max_dispense_rate=1.0,
        max_fill_speed=5.0,
        lift_height=5.0,
        defaults=PasteParams(ul_per_mm2=0.05, paste_height=0.5),
    )
    with build_applicator(klipper, XYZStage(klipper), config) as enabled:
        klipper.clear_sent()
        yield enabled


def _stepper_amounts_ul(klipper: FakeKlipper) -> list[float]:
    """ディスペンサーの押出距離を μL に戻して呼び出し順に返す."""
    return [
        float(match.group(1)) / ROTATION_DISTANCE / ROTATIONS_PER_UL
        for line in klipper.sent_lines
        if (match := _MOVE_RE.match(line))
    ]


class TestApproachStartPoint:
    """接触探索を始める上空位置の計算."""

    def test_adds_clearance_above_recorded_z(self):
        start = approach_start_point(Point3d(68.0, 53.0, -3.0))

        assert start == Point3d(68.0, 53.0, -3.0 + CLEAN_APPROACH_CLEARANCE_MM)

    def test_caps_approach_z_at_travel_z(self):
        start = approach_start_point(Point3d(68.0, 53.0, -0.5))

        assert start == Point3d(68.0, 53.0, TRAVEL_Z)


class TestWipePoints:
    """十字往復の点列（マシン座標、実測接触 Z そのまま）の契約."""

    def test_single_pass_traces_cross_through_center(self):
        contact = Point3d(68.0, 53.0, -3.1)
        points = wipe_points(contact, _clean(passes=1))

        assert points.points == (
            Point3d(68.0, 53.0, -3.1),
            Point3d(70.0, 53.0, -3.1),
            Point3d(66.0, 53.0, -3.1),
            Point3d(68.0, 53.0, -3.1),
            Point3d(68.0, 55.0, -3.1),
            Point3d(68.0, 51.0, -3.1),
            Point3d(68.0, 53.0, -3.1),
        )

    def test_every_point_sits_at_contact_z(self):
        contact = Point3d(CENTER_X, CENTER_Y, -3.15)
        clean = _clean(passes=2)

        assert {p.z for p in wipe_points(contact, clean)} == {-3.15}

    def test_two_passes_do_not_repeat_the_center(self):
        points = wipe_points(POSITION, _clean(passes=2))

        assert len(points) == 13
        assert not any(
            a == POSITION and b == POSITION
            for a, b in zip(points.points, points.points[1:], strict=False)
        )

    def test_starts_and_ends_at_center(self):
        points = wipe_points(POSITION, _clean(passes=3))

        assert points[0] == POSITION
        assert points[-1] == POSITION

    @pytest.mark.parametrize("overrides", [{"stroke": 0.0}, {"passes": 0}])
    def test_disabled_wipe_yields_center_only(self, overrides):
        points = wipe_points(POSITION, _clean(**overrides))

        assert len(points) == 1
        assert points[0] == POSITION


class TestWipeGcode:
    """接触 Z での十字往復の契約."""

    def test_wipe_moves_use_wipe_speed_at_contact_z(self, stage: XYZStage):
        contact = Point3d(68.0, 53.0, -3.1)
        clean = _clean(passes=1, wipe_speed=10.0)

        lines = wipe_gcode(stage, contact, clean).to_list()

        assert len(lines) == len(wipe_points(contact, clean))
        assert all(line.endswith(f"F{10.0 * 60}") for line in lines)
        assert lines[0] == f"G1 X68.0 Y53.0 Z-3.1 F{10.0 * 60}"
        assert lines[1] == f"G1 X70.0 Y53.0 Z-3.1 F{10.0 * 60}"

    def test_caps_wipe_speed_at_stage_max_velocity(self):
        slow = FakeKlipper(
            config={**FAKE_PRINTER_CONFIG, "printer": {"max_velocity": "5"}}
        )
        lines = wipe_gcode(XYZStage(slow), POSITION, _clean(wipe_speed=50.0)).to_list()

        assert all(line.endswith(f"F{5 * 60.0}") for line in lines)

    def test_contains_no_m400_or_m84(self, stage: XYZStage):
        lines = wipe_gcode(stage, POSITION, _clean()).to_list()

        assert "M400" not in lines
        assert "M84" not in lines

    def test_contact_below_z_limit_raises(self, stage: XYZStage):
        with pytest.raises(ValueError, match="制限外"):
            wipe_gcode(stage, _position(z=-5.1), _clean())


class TestDepartGcode:
    """こすり後の退避の契約."""

    def test_lifts_to_travel_z_without_moving_xy(self, stage: XYZStage):
        lines = depart_gcode(stage).to_list()

        assert lines == [f"G1 Z{TRAVEL_Z} F{TRAVEL_FEED}"]


class TestPlanNozzleClean:
    """送信前に組む接近 G-code と可動域検証の契約."""

    def test_approaches_above_recorded_position(self, stage: XYZStage):
        clean = _clean()

        plan = plan_nozzle_clean(stage, POSITION, clean)

        assert plan.approach == stage.travel_to(approach_start_point(POSITION))

    def test_reports_the_violating_axis_and_value(self, stage: XYZStage):
        with pytest.raises(ValueError, match="可動域外.*x=999.0"):
            plan_nozzle_clean(stage, _position(x=999.0), _clean())

    def test_rejects_wipe_point_outside_limits(self, stage: XYZStage):
        with pytest.raises(ValueError, match="可動域外.*x=301.0"):
            plan_nozzle_clean(stage, _position(x=299.0), _clean(stroke=2.0))


class TestCleanNozzle:
    """接近 → ロードセル接触探索 → パージ → 接触 Z でこすり → 退避の手順契約."""

    def test_approaches_probes_contact_purges_wipes_and_departs_in_order(
        self, klipper: FakeKlipper, stage: XYZStage, applicator: PasteApplicator
    ):
        clean_nozzle(klipper, stage, applicator, _plan(stage))

        lines = klipper.sent_lines
        tare_index = lines.index("LOAD_CELL_TARE")
        purge_index = next(i for i, l in enumerate(lines) if _MOVE_RE.match(l))
        wipe_index = next(
            i for i, l in enumerate(lines) if l == f"G1 X70.0 Y53.0 Z-3.1 F{10.0 * 60}"
        )
        assert lines[0] == "G90"
        assert tare_index < purge_index < wipe_index
        assert lines[-2] == f"G1 Z{TRAVEL_Z} F{TRAVEL_FEED}"
        assert lines[-1] == "M400"

    def test_wipes_at_measured_contact_z_even_when_surface_shifted(
        self, klipper: FakeKlipper, stage: XYZStage, applicator: PasteApplicator
    ):
        """クリーナー面が記録時より下がっていても、毎回実測した接触 Z でこする."""
        klipper.set_load_cell_surface(z=-3.4, stiffness_g_per_mm=100.0)

        clean_nozzle(klipper, stage, applicator, _plan(stage))

        # -3.4 で 10 g 到達は -3.50 mm
        assert f"G1 X70.0 Y53.0 Z-3.5 F{10.0 * 60}" in klipper.sent_lines

    def test_purges_the_configured_amount(
        self, klipper: FakeKlipper, stage: XYZStage, applicator: PasteApplicator
    ):
        clean_nozzle(klipper, stage, applicator, _plan(stage, purge_ul=0.2))

        assert _stepper_amounts_ul(klipper) == pytest.approx([0.2])

    def test_never_retracts(
        self, klipper: FakeKlipper, stage: XYZStage, applicator: PasteApplicator
    ):
        clean_nozzle(klipper, stage, applicator, _plan(stage))

        amounts = _stepper_amounts_ul(klipper)
        assert amounts
        assert all(amount > 0 for amount in amounts)

    def test_zero_purge_skips_extrusion(
        self, klipper: FakeKlipper, stage: XYZStage, applicator: PasteApplicator
    ):
        clean_nozzle(klipper, stage, applicator, _plan(stage, purge_ul=0.0))

        assert _stepper_amounts_ul(klipper) == []

    def test_zero_stroke_skips_wipe_moves(
        self, klipper: FakeKlipper, stage: XYZStage, applicator: PasteApplicator
    ):
        clean_nozzle(klipper, stage, applicator, _plan(stage, stroke=0.0))

        wipe_feed = f"F{10.0 * 60}"
        assert [line for line in klipper.sent_lines if wipe_feed in line] == [
            f"G1 X68.0 Y53.0 Z-3.1 {wipe_feed}"
        ]

    def test_ends_at_travel_z(
        self, klipper: FakeKlipper, stage: XYZStage, applicator: PasteApplicator
    ):
        clean_nozzle(klipper, stage, applicator, _plan(stage))

        assert klipper.g1_moves()[-1]["z"] == TRAVEL_Z

    def test_departs_to_travel_z_even_when_contact_not_reached(self):
        """接触未達などの異常終了時も接触位置や上空のまま残さず TRAVEL_Z へ退避する."""
        no_surface = FakeKlipper()
        no_surface_stage = XYZStage(no_surface)
        config = solder_config(
            rotations_per_ul=ROTATIONS_PER_UL,
            max_dispense_rate=1.0,
            max_fill_speed=5.0,
            lift_height=5.0,
            defaults=PasteParams(ul_per_mm2=0.05, paste_height=0.5),
        )
        with build_applicator(no_surface, no_surface_stage, config) as app:
            no_surface.clear_sent()
            with pytest.raises(RuntimeError, match="目標荷重"):
                clean_nozzle(no_surface, no_surface_stage, app, _plan(no_surface_stage))

        assert no_surface.g1_moves()[-1]["z"] == TRAVEL_Z

    def test_logs_one_line_with_contact_z_force_purge_and_passes(
        self, klipper: FakeKlipper, stage: XYZStage, applicator: PasteApplicator
    ):
        messages: list[str] = []

        clean_nozzle(
            klipper, stage, applicator, _plan(stage, passes=2), log=messages.append
        )

        assert len(messages) == 1
        assert "-3.100" in messages[0]
        assert "10.0 g" in messages[0]
        assert "0.200" in messages[0]
        assert "2 回" in messages[0]


class TestResolveNozzleClean:
    """ジョブの開始時の確かめ（未教示はスキップを残し、届かない設定は例外）."""

    def _machine(self, tmp_path: Path, extra: str) -> MachineConfig:
        path = tmp_path / "machine.toml"
        source = (MINIMAL_MACHINE_TOML).read_text()
        path.write_text(f"{source}\n{extra}", encoding="utf-8")
        return load_machine(path)

    @pytest.mark.parametrize(
        "extra",
        ["", "[solder.nozzle.clean]\ncontact_force_g = 12.0\n"],
        ids=["no-section", "motion-only"],
    )
    def test_untaught_position_skips_instead_of_failing_the_job(
        self, tmp_path: Path, stage: XYZStage, extra: str
    ):
        messages: list[str] = []

        resolved = resolve_nozzle_clean(
            self._machine(tmp_path, extra), stage, log=messages.append
        )

        assert resolved is None
        assert messages == ["ノズルクリーニング: 位置が未記録のためスキップします"]

    def test_recorded_position_is_resolved(self, tmp_path: Path, stage: XYZStage):
        machine = self._machine(
            tmp_path,
            f"[solder.nozzle.clean]\nx = {CENTER_X}\ny = {CENTER_Y}\nz = {SURFACE_Z}\n",
        )

        resolved = resolve_nozzle_clean(machine, stage)

        assert resolved is not None
        assert resolved.position == POSITION

    def test_unreachable_position_raises(self, tmp_path: Path, stage: XYZStage):
        machine = self._machine(
            tmp_path, "[solder.nozzle.clean]\nx = 999.0\ny = 20.0\nz = -3.0\n"
        )

        with pytest.raises(ValueError, match="可動域外"):
            resolve_nozzle_clean(machine, stage)
