"""塗布系ジョブが実機へ送る G-code の列を、分岐とカメラの回転ごとに golden で固定する.

ジョブは実 JobManager で走らせ、カメラは SceneCamera が fake 機体の位置から描く。
シナリオは scenarios.py の表にあり、golden は ``jobs/<シナリオ名>.gcode`` に置く。
送信列には、ジョブの本体に続けて、終了時の駐機（JobManager が行う）も入る。
数値は OpenCV の検出結果そのもので、Pi 5（aarch64）と uv.lock の opencv-python 4.12.0.88 で採った。
"""

import json
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any, override

import pytest
import tomlkit
from shapely import Polygon
from tomlkit.items import Table

from pcbasm.gcode import GCodeLike
from pcbasm.hal import Camera
from pcbasm.hal.fake import FakeAudioPlayer, FakeKlipper, StepperMove
from pcbasm.kicad.build import generate_rect_pcb, save_board
from tests.golden.scenarios import Scenario, scenarios_of
from tests.support.golden import (
    CAMERA_MODEL,
    JOBS,
    SOLDER,
    assert_transcript,
    enable_flow_calibration,
    finish,
    scene_camera,
    wait_operator,
)
from tests.support.paths import LED_BLINKER_PCB
from tests.support.web import answer_next_prompt
from web.api.backend import Backend
from web.api.env import Env
from web.api.jobs.runtime.manager import JobManager
from web.api.jobs.runtime.record import JobRecord, JobStatus
from web.api.jobs.steps import LOADING_STAGE
from web.api.machine_config import MachineConfigFile


class CloggedKlipper(FakeKlipper):
    """先端が詰まりうる fake 機体（:meth:`clog` で与えた回数の押し出しではペーストが出ない）.

    押し出し 1 回は、manual_stepper を正の向きに進める ``MOVE`` を含む送信 1 回と数える。
    出なかった送信の ``MOVE`` は ``stepper_moves`` から除くので、SceneCamera は塗布痕を描かない。
    """

    def __init__(self) -> None:
        super().__init__()
        # connection() と共有するので、属性を差し替えずに中身を更新する
        self._clogged = [0.0]
        self._swallowed: set[int] = set()

    def clog(self, times: float) -> None:
        """次の times 回の押し出しでペーストを出さない."""
        self._clogged[0] = times

    @property
    @override
    def stepper_moves(self) -> tuple[StepperMove, ...]:
        return tuple(
            move
            for index, move in enumerate(super().stepper_moves)
            if index not in self._swallowed
        )

    @override
    def send_gcode(
        self, gcode: GCodeLike, *, timeout: float | None = None
    ) -> dict[str, Any]:
        start = len(super().stepper_moves)
        result = super().send_gcode(gcode, timeout=timeout)
        moves = super().stepper_moves[start:]
        if self._clogged[0] > 0 and any(move.distance > 0 for move in moves):
            self._clogged[0] -= 1
            self._swallowed.update(range(start, start + len(moves)))
        return result


def _forget_nozzle_clean(settings: Env) -> None:
    """machine.toml のクリーニング節を座標の無い節にする（設定ページから動作値だけを保存した未教示の機体）."""
    path = MachineConfigFile(settings.config_dir).path
    document = tomlkit.parse(path.read_text(encoding="utf-8"))
    nozzle = document["solder"]["nozzle"]
    assert isinstance(nozzle, Table)
    nozzle["clean"] = {"passes": 3}
    path.write_text(tomlkit.dumps(document), encoding="utf-8")


@pytest.mark.slow
class TestPasteSolder:
    @pytest.fixture
    def machine_klipper(self) -> CloggedKlipper:
        klipper = CloggedKlipper()
        klipper.set_load_cell_surface(-3.0)
        return klipper

    @pytest.fixture
    def run(
        self,
        manager: JobManager,
        job_backend: Backend,
        machine_klipper: CloggedKlipper,
        mount_camera: Callable[[Camera], None],
        led_blinker_shapes: list[Polygon],
    ) -> Callable[..., None]:
        """詰まりの回数を与えてはんだ塗布を走らせ、送信列を golden と比べる関数を返す."""

        def run(scenario: Scenario, *, clogged: float = 0) -> None:
            machine_klipper.clog(clogged)
            mount_camera(
                scene_camera(
                    machine_klipper, scenario.rotation, shapes=led_blinker_shapes
                )
            )

            record = manager.start("paste_solder", {})
            status = JobStatus.SUCCEEDED if scenario.succeeds else JobStatus.FAILED
            finish(job_backend, record, status)

            assert_transcript(machine_klipper.sent, JOBS / f"{scenario.name}.gcode")

        return run

    @pytest.mark.parametrize(
        "scenario", scenarios_of("paste_solder", "purge_shows"), ids=lambda s: s.name
    )
    def test_purge_shows(self, run: Callable[..., None], scenario: Scenario):
        """初回パージが写れば、クリーニングせずに全 pad を塗る（運転時補正なし）."""
        run(scenario)

    @pytest.mark.parametrize(
        "scenario", scenarios_of("paste_solder", "cleaned"), ids=lambda s: s.name
    )
    def test_cleaned(self, run: Callable[..., None], scenario: Scenario):
        """初回パージが写らなければ、クリーニングしてパージし直し、写れば塗る."""
        run(scenario, clogged=1)

    @pytest.mark.parametrize(
        "scenario", scenarios_of("paste_solder", "still_clogged"), ids=lambda s: s.name
    )
    def test_still_clogged(self, run: Callable[..., None], scenario: Scenario):
        """クリーニングしてパージし直しても写らなければ、pad を塗らずに失敗する."""
        run(scenario, clogged=float("inf"))

    @pytest.mark.parametrize(
        "scenario",
        scenarios_of("paste_solder", "no_nozzle_clean"),
        ids=lambda s: s.name,
    )
    def test_no_nozzle_clean(
        self,
        run: Callable[..., None],
        job_settings: Env,
        scenario: Scenario,
    ):
        """クリーニング位置が未教示なら、こすらずにパージだけやり直す."""
        _forget_nozzle_clean(job_settings)

        run(scenario, clogged=1)

    @pytest.mark.parametrize(
        "scenario", scenarios_of("paste_solder", "flow_corrected"), ids=lambda s: s.name
    )
    def test_flow_corrected(
        self,
        run: Callable[..., None],
        job_settings: Env,
        job_backend: Backend,
        scenario: Scenario,
    ):
        """運転時補正の測定点を塗って撮り、補正した rotations_per_ul で pad を塗る."""
        enable_flow_calibration(job_settings, job_backend, LED_BLINKER_PCB)

        run(scenario)

    @pytest.mark.parametrize(
        "scenario", scenarios_of("paste_solder", "pad_refined"), ids=lambda s: s.name
    )
    def test_pad_refined(
        self, run: Callable[..., None], job_settings: Env, scenario: Scenario
    ):
        """短辺 0.6 mm 以下の pad は、領域の補正を初期値に pad 中心で照合し直し、その結果で塗る."""
        MachineConfigFile(job_settings.config_dir).write(
            {"alignment.refine_max_short_side": 0.6}
        )

        run(scenario)


@pytest.mark.slow
class TestHeightPlane:
    @pytest.mark.parametrize(
        "scenario", scenarios_of("height_plane"), ids=lambda s: s.name
    )
    def test_success(
        self,
        manager: JobManager,
        job_backend: Backend,
        machine_klipper: FakeKlipper,
        mount_camera: Callable[[Camera], None],
        led_blinker_shapes: list[Polygon],
        scenario: Scenario,
    ):
        """計画点を確かめてから、基板計測 → TOP 銅箔の高さ計測."""
        mount_camera(
            scene_camera(machine_klipper, scenario.rotation, shapes=led_blinker_shapes)
        )

        record = manager.start("height_plane", {})
        answer_next_prompt(record, manager, True, set())
        finish(job_backend, record)

        assert_transcript(machine_klipper.sent, JOBS / f"{scenario.name}.gcode")


@pytest.mark.slow
class TestToolheadOffset:
    @pytest.fixture
    def plate_shapes(
        self,
        tmp_path: Path,
        place_board: Callable[[Path], list[Polygon]],
    ) -> list[Polygon]:
        """未塗布の銅板（外形だけの 30 mm 角）を選び、置いた基板の基準円を返す."""
        path = tmp_path / "plate.kicad_pcb"
        save_board(generate_rect_pcb(30.0, 30.0), path)
        return place_board(path)

    @pytest.fixture
    def measure(
        self,
        manager: JobManager,
        job_backend: Backend,
        machine_klipper: FakeKlipper,
        audio_player: FakeAudioPlayer,
        mount_camera: Callable[[Camera], None],
        plate_shapes: list[Polygon],
    ) -> Callable[[float], JobRecord]:
        """カメラの回転を与えて 5 点で計測し、終わったジョブを返す関数を返す."""

        def measure(rotation: float) -> JobRecord:
            mount_camera(scene_camera(machine_klipper, rotation, shapes=plate_shapes))
            record = manager.start("toolhead_offset", {"point_count": 5})
            wait_operator(record, audio_player, LOADING_STAGE)
            manager.submit_command({"type": "finish"})
            answer_next_prompt(record, manager, True, set())  # 反映して終了
            finish(job_backend, record)
            return record

        return measure

    @pytest.mark.parametrize(
        "scenario", scenarios_of("toolhead_offset"), ids=lambda s: s.name
    )
    def test_success(
        self,
        measure: Callable[[float], JobRecord],
        job_backend: Backend,
        machine_klipper: FakeKlipper,
        scenario: Scenario,
    ):
        """基板計測 → 全点の高さ計測 → ローディング → 全点に塗布 → 全点を撮って測る."""
        measure(scenario.rotation)

        # SceneCamera は machine.toml の nozzle.offset だけずらして塗布痕を描くので、1 画素以内でそれを測り返す
        offset = job_backend.machine_config.machine().solder.nozzle.offset  # type: ignore[union-attr]
        pixel = 1.0 / CAMERA_MODEL.pixel_per_mm
        assert offset.x == pytest.approx(SOLDER.nozzle.offset.x, abs=pixel)
        assert offset.y == pytest.approx(SOLDER.nozzle.offset.y, abs=pixel)
        assert_transcript(machine_klipper.sent, JOBS / f"{scenario.name}.gcode")

    def test_uses_machine_alignment_tolerance(
        self,
        measure: Callable[[float], JobRecord],
        job_settings: Env,
        caplog: pytest.LogCaptureFixture,
    ):
        """基準円と塗布痕の位置補正と、ばらつきの上限のどれにも [alignment].tolerance を使う."""
        MachineConfigFile(job_settings.config_dir).write({"alignment.tolerance": 0.05})

        with caplog.at_level(logging.INFO, logger="pcbasm.align.position"):
            record = measure(0.0)

        converged = [m for m in caplog.messages if "以内に収束" in m]
        # 基準円 4 個と塗布痕 5 個
        assert len(converged) == 9
        assert all(m.startswith("許容誤差 0.05 mm ") for m in converged)
        assert record.result is not None
        (result,) = (a for a in record.result.artifacts if a.label == "計測結果 JSON")
        path = job_settings.webui_data_dir / result.path
        assert json.loads(path.read_text(encoding="utf-8"))["tolerance"] == 0.05


class TestLoading:
    @pytest.mark.parametrize("scenario", scenarios_of("loading"), ids=lambda s: s.name)
    def test_commands(
        self,
        manager: JobManager,
        job_backend: Backend,
        machine_klipper: FakeKlipper,
        audio_player: FakeAudioPlayer,
        scenario: Scenario,
    ):
        """ホーミング → 指定 X へ移動 → 押出・吸引・回転（引き戻し付き）・jog・焦点 Z → 終了."""
        record = manager.start("loading", {"position_x": 50.0})
        wait_operator(record, audio_player, LOADING_STAGE)
        for command in (
            {"type": "extrude", "amount": 0.1},
            {"type": "suck", "amount": 0.05},
            {
                "type": "extrude_rotations",
                "rotations": 5.0,
                "rate": 0.5,
                "accel": 0.5,
                "retract_rotations": 1.0,
            },
            {"type": "suck_rotations", "rotations": 2.0, "rate": 0.5, "accel": 0.5},
            {"type": "jog", "axis": "z", "distance": 10.0},
            {"type": "focus_z"},
            {"type": "finish"},
        ):
            manager.submit_command(command)
        finish(job_backend, record)

        assert_transcript(machine_klipper.sent, JOBS / f"{scenario.name}.gcode")


class TestNozzleCleanTest:
    @pytest.mark.parametrize(
        "scenario", scenarios_of("nozzle_clean_test"), ids=lambda s: s.name
    )
    def test_cleans_once(
        self,
        manager: JobManager,
        job_backend: Backend,
        machine_klipper: FakeKlipper,
        scenario: Scenario,
    ):
        """（未ホーミングならホーミング →）プライム → 接近 → パージ → 十字往復 → 退避 → リトラクト → キャップで脱力."""
        if scenario.branch == "homed":
            machine_klipper.set_status("toolhead", "homed_axes", "xyz")

        finish(job_backend, manager.start("nozzle_clean_test", {}))

        assert_transcript(machine_klipper.sent, JOBS / f"{scenario.name}.gcode")
