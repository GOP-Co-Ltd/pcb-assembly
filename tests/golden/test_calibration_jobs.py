"""校正系ジョブが実機へ送る G-code の列と、装置を使わない校正ジョブの成果物を golden で固定する.

ジョブは実 JobManager で走らせ、カメラは SceneCamera が fake 機体の位置から描く。
シナリオは scenarios.py の表にあり、golden は ``jobs/<シナリオ名>.gcode`` に置く。
送信列には、ジョブの本体に続けて、終了時の駐機（JobManager が行う）も入る。
装置を使わないジョブは、送信 0 行と成果物の JSON（``artifacts/``）で固定する。
運転時補正は送信列に表れない補正値も JSON（``artifacts/``）で固定する。
塗布量の校正は、書いた dataset の metadata.json（生成時刻は伏せる）も JSON（``artifacts/``）で固定する。
数値は OpenCV の検出結果そのもので、Pi 5（aarch64）と uv.lock の opencv-python 4.12.0.88 で採った。
"""

import json
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import attrs
import pytest
from shapely import Polygon

from pcbasm.align import BoardFrame
from pcbasm.geometry import Identity
from pcbasm.hal import Camera, XYZStage
from pcbasm.hal.fake import FakeAudioPlayer, FakeKlipper
from pcbasm.kicad import load_board
from pcbasm.kicad.build import generate_rect_pcb, save_board
from pcbasm.pasting.paste_volume.calibration import CALIBRATION_SUFFIX
from pcbasm.pasting.paste_volume.runtime_correction import (
    FlowCalibrationOutcome,
    plan_flow_calibration,
    run_flow_calibration,
)
from pcbasm.pasting.session import PasteSession
from tests.golden.scenarios import Scenario, scenarios_of
from tests.support import polling
from tests.support.golden import (
    BOARD_PLACEMENT,
    CAMERA_MODEL,
    FLOW_POINTS,
    GOLDEN_DIR,
    JOBS,
    assert_document,
    assert_transcript,
    board_shapes,
    enable_flow_calibration,
    finish,
    scene_camera,
    wait_operator,
)
from tests.support.paste_session import full_board_correction
from tests.support.paste_volume import build_paste_volume_session
from tests.support.paths import LED_BLINKER_PCB, PASTE_DATASET_PENDING
from tests.support.web import answer_next_prompt, register_synthetic
from web.api.backend import Backend
from web.api.env import Env
from web.api.jobs.pasting.dispense_calibration import CALIBRATION_MENU_STAGE
from web.api.jobs.runtime.catalog import JobCatalog
from web.api.jobs.runtime.context import JobContext
from web.api.jobs.runtime.manager import JobManager
from web.api.jobs.runtime.record import JobRecord, JobStatus
from web.api.jobs.steps import LOADING_STAGE
from web.api.machine_config import MachineConfigFile

ARTIFACTS = GOLDEN_DIR / "artifacts"
# 保存名に時刻を足させない（suffix まで書いた名前はそのまま保存名になる）
SAVE_NAME = f"golden{CALIBRATION_SUFFIX}"


def _mask_created_at(calibration: dict[str, Any]) -> dict[str, Any]:
    """校正の生成時刻（created_at と、label 末尾のその地方時）を伏せる（実行ごとに変わる）."""
    created_at = datetime.fromisoformat(calibration["created_at"])
    local = created_at.astimezone().strftime("%Y-%m-%d %H:%M:%S")
    label = calibration["label"]
    assert label.endswith(local)
    return {
        **calibration,
        "created_at": "<created_at>",
        "label": label.removesuffix(local) + "<created_at>",
    }


@pytest.fixture
def plate_shapes(
    tmp_path: Path, job_backend: Backend
) -> Callable[[float, float], list[Polygon]]:
    """ジョブがその場で作る銅板（外形だけ）を置いたときの基準円を返す関数を返す."""

    def shapes(width: float, height: float) -> list[Polygon]:
        path = tmp_path / f"plate_{width:g}x{height:g}.kicad_pcb"
        save_board(generate_rect_pcb(width, height), path)
        return board_shapes(load_board(path), job_backend.machine_config.machine())

    return shapes


@pytest.mark.slow
class TestDispenseCalibration:
    @pytest.mark.parametrize(
        "scenario", scenarios_of("dispense_calibration"), ids=lambda s: s.name
    )
    def test_all(
        self,
        manager: JobManager,
        job_backend: Backend,
        machine_klipper: FakeKlipper,
        audio_player: FakeAudioPlayer,
        mount_camera: Callable[[Camera], None],
        plate_shapes: Callable[[float, float], list[Polygon]],
        scenario: Scenario,
    ):
        """メニューの「すべて」で ① → ② → ③ を続けて回し、採った値を machine.toml へ反映して終える."""
        mount_camera(
            scene_camera(
                machine_klipper, scenario.rotation, shapes=plate_shapes(40.0, 40.0)
            )
        )

        record = manager.start("dispense_calibration", {})
        wait_operator(record, audio_player, CALIBRATION_MENU_STAGE)
        manager.submit_command({"type": "run_calib", "which": "all"})
        answered: set[str] = set()
        # ① プライムしてからタール → 10 本の線 → 計量 → 採用して ② へ
        wait_operator(record, audio_player, LOADING_STAGE, calls=2)
        manager.submit_command({"type": "extrude", "amount": 0.1})
        manager.submit_command({"type": "finish"})
        for answer in (True, 18.0, "採用して他のキャリブレーションへ進む"):
            answer_next_prompt(record, manager, answer, answered)
        # ② レートごとにタール → 線 → 計量。速いほど出なくなる質量を与え、採る値は手で入れる
        for mass in (1.0, 1.9, 2.8, 3.4, 3.6, 3.7):
            for answer in (True, mass):
                answer_next_prompt(record, manager, answer, answered)
        answer_next_prompt(record, manager, 3.0, answered)
        # ③ 速度を振った線を引き、きれいに引けた最大の番号を選ぶ
        answer_next_prompt(record, manager, "3: 6.40 mm/s", answered)
        manager.submit_command({"type": "run_calib", "which": "finish"})
        finish(job_backend, record)

        solder = job_backend.machine_config.machine().require_solder()
        assert solder.dispenser.rotations_per_ul == pytest.approx(48.07229)
        assert solder.dispenser.max_dispense_rate == 3.0
        assert solder.motion.max_fill_speed == pytest.approx(6.4)
        assert_transcript(machine_klipper.sent, JOBS / f"{scenario.name}.gcode")


@pytest.mark.slow
class TestDispenseCharacterization:
    @pytest.mark.parametrize(
        "scenario",
        scenarios_of("dispense_characterization", "linearity"),
        ids=lambda s: s.name,
    )
    def test_linearity(
        self,
        manager: JobManager,
        job_backend: Backend,
        job_settings: Env,
        machine_klipper: FakeKlipper,
        audio_player: FakeAudioPlayer,
        mount_camera: Callable[[Camera], None],
        plate_shapes: Callable[[float, float], list[Polygon]],
        scenario: Scenario,
    ):
        """プライム → 水準ごとにタール → 点 → 計量 → 指令量 vs 実塗布量の図と CSV."""
        mount_camera(
            scene_camera(
                machine_klipper, scenario.rotation, shapes=plate_shapes(40.0, 40.0)
            )
        )

        record = manager.start(
            "dispense_characterization",
            {
                "measurement": "linearity",
                "amount_min": 0.05,
                "amount_max": 0.1,
                "divisions": 2,
                "spacing": "linear",
                "min_dots": 3,
                "max_dots": 3,
            },
        )
        wait_operator(record, audio_player, LOADING_STAGE)
        manager.submit_command({"type": "extrude", "amount": 0.1})
        manager.submit_command({"type": "finish"})
        answered: set[str] = set()
        # 0.05 uL × 3 点は 0.567 mg 相当、0.1 uL × 3 点は 1.134 mg 相当
        for answer in (True, 0.3, True, 0.9, "反映する"):
            answer_next_prompt(record, manager, answer, answered)
        finish(job_backend, record)

        # 1 点あたり 0.3 / 3 / 3.78 と 0.9 / 3 / 3.78 uL の一次式で、実塗布 = 指令になる値
        dispenser = job_backend.machine_config.machine().require_solder().dispenser
        slope = (0.9 - 0.3) / 3 / 3.78 / 0.05
        # machine.toml には 6 桁に丸めて書く
        assert dispenser.rotations_per_ul == pytest.approx(45.783133 / slope, abs=1e-6)
        assert dispenser.dispense_offset_ul == pytest.approx(
            0.3 / 3 / 3.78 - slope * 0.05, abs=1e-6
        )

        artifacts = job_settings.webui_data_dir / record.id
        assert record.result is not None
        assert [a.label for a in record.result.artifacts][:2] == [
            "指令量 vs 実塗布量",
            "計量結果 CSV",
        ]
        assert (artifacts / "dispense_linearity.png").is_file()
        csv_lines = (artifacts / "dispense_linearity.csv").read_text().splitlines()
        assert len(csv_lines) == 3  # 見出し + 2 水準
        assert_transcript(machine_klipper.sent, JOBS / f"{scenario.name}.gcode")

    @pytest.mark.parametrize(
        "scenario",
        scenarios_of("dispense_characterization", "prime_delay"),
        ids=lambda s: s.name,
    )
    def test_prime_delay(
        self,
        manager: JobManager,
        job_backend: Backend,
        machine_klipper: FakeKlipper,
        audio_player: FakeAudioPlayer,
        mount_camera: Callable[[Camera], None],
        plate_shapes: Callable[[float, float], list[Polygon]],
        scenario: Scenario,
    ):
        """プライム → delay を振った線 → 盛り上がりの手前の番号を選び machine.toml へ反映."""
        mount_camera(
            scene_camera(
                machine_klipper, scenario.rotation, shapes=plate_shapes(40.0, 40.0)
            )
        )

        record = manager.start(
            "dispense_characterization",
            {
                "measurement": "prime_delay",
                "delay_min": 0.0,
                "delay_max": 0.02,
                "delay_step": 0.01,
            },
        )
        wait_operator(record, audio_player, LOADING_STAGE)
        manager.submit_command({"type": "extrude", "amount": 0.1})
        manager.submit_command({"type": "finish"})
        answer_next_prompt(record, manager, "1: 0.01 s", set())
        finish(job_backend, record)

        solder = job_backend.machine_config.machine().require_solder()
        assert solder.defaults.prime_extra_delay == pytest.approx(0.01)
        assert_transcript(machine_klipper.sent, JOBS / f"{scenario.name}.gcode")


@pytest.mark.slow
class TestPasteVolumeCalibration:
    @pytest.mark.parametrize(
        "scenario",
        scenarios_of("paste_volume_calibration"),
        ids=lambda s: s.name,
    )
    def test_small_grid(
        self,
        manager: JobManager,
        job_backend: Backend,
        job_settings: Env,
        machine_klipper: FakeKlipper,
        audio_player: FakeAudioPlayer,
        mount_camera: Callable[[Camera], None],
        plate_shapes: Callable[[float, float], list[Polygon]],
        scenario: Scenario,
    ):
        """塗布前撮影 → ローディング → 点塗布 → 塗布後撮影 → 計量 → 校正の生成."""
        mount_camera(
            scene_camera(
                machine_klipper, scenario.rotation, shapes=plate_shapes(20.0, 20.0)
            )
        )

        record = manager.start(
            "paste_volume_calibration",
            {
                "plate_width": 20.0,
                "plate_height": 20.0,
                "volume_divisions": 3,
                "samples_per_volume": 2,
                "blank_count": 1,
                "shuffle_seed": 7,
                "paste_id": "golden",
                "save_name": SAVE_NAME,
            },
        )
        answered: set[str] = set()
        for answer in (True, True):
            answer_next_prompt(record, manager, answer, answered)
        wait_operator(record, audio_player, LOADING_STAGE, calls=3)
        manager.submit_command({"type": "extrude", "amount": 0.1})
        manager.submit_command({"type": "finish"})
        answer_next_prompt(record, manager, 2.4, answered, timeout=120.0)
        finish(job_backend, record)

        assert (job_settings.paste_volume_calibration_dir / SAVE_NAME).is_file()
        (metadata,) = job_settings.paste_dataset_dir.glob("*/metadata.json")
        assert_document(
            {
                **json.loads(metadata.read_text(encoding="utf-8")),
                "created_at": "<created_at>",
            },
            ARTIFACTS / f"{scenario.name}_metadata.json",
        )
        assert_transcript(machine_klipper.sent, JOBS / f"{scenario.name}.gcode")


def _flow_calibration_job(
    machine_klipper: FakeKlipper,
    job_settings: Env,
    outcomes: list[FlowCalibrationOutcome | None],
) -> Callable[[JobContext], None]:
    """paste_solder の運転時補正だけを走らせる合成ジョブ（結果を ``outcomes`` へ足す）."""

    def run(ctx: JobContext) -> None:
        pcb = load_board(LED_BLINKER_PCB)
        plan, error = plan_flow_calibration(
            config=ctx.machine.require_solder().volume_correction,
            points=FLOW_POINTS,
            outline=pcb.outline.polygon,
        )
        assert plan is not None, error
        with ctx.open_camera() as camera:
            session = PasteSession.from_board_frame(
                BoardFrame(
                    board=pcb,
                    camera_model=CAMERA_MODEL,
                    board_transform=BOARD_PLACEMENT,
                ),
                ctx.machine,
                klipper=machine_klipper,
                stage=XYZStage(machine_klipper),
                camera=camera,
            )
            with session.make_applicator() as applicator:
                outcomes.append(
                    run_flow_calibration(
                        ctx,
                        session,
                        full_board_correction(),
                        applicator,
                        plan,
                        calibration_dir=job_settings.paste_volume_calibration_dir,
                    )
                )

    return run


class TestFlowCalibration:
    @pytest.mark.parametrize(
        "scenario",
        scenarios_of("paste_solder", "flow_calibration_only"),
        ids=lambda s: s.name,
    )
    def test_standalone(
        self,
        manager: JobManager,
        catalog: JobCatalog,
        job_settings: Env,
        job_backend: Backend,
        machine_klipper: FakeKlipper,
        mount_camera: Callable[[Camera], None],
        led_blinker_shapes: list[Polygon],
        scenario: Scenario,
    ):
        """paste_solder の運転時補正だけを合成ジョブで走らせ、rotations_per_ul の補正値を出す."""
        enable_flow_calibration(job_settings, job_backend, LED_BLINKER_PCB)
        mount_camera(
            scene_camera(machine_klipper, scenario.rotation, shapes=led_blinker_shapes)
        )
        outcomes: list[FlowCalibrationOutcome | None] = []

        register_synthetic(
            catalog,
            _flow_calibration_job(machine_klipper, job_settings, outcomes),
            name="flow_calibration",
        )
        finish(job_backend, manager.start("flow_calibration", {}))

        (outcome,) = outcomes
        assert outcome is not None
        assert_document(
            attrs.asdict(outcome), ARTIFACTS / "flow_calibration_outcome.json"
        )
        assert_transcript(machine_klipper.sent, JOBS / f"{scenario.name}.gcode")

    def test_fails_when_the_factor_changes_beyond_the_limit(
        self,
        manager: JobManager,
        catalog: JobCatalog,
        job_settings: Env,
        job_backend: Backend,
        machine_klipper: FakeKlipper,
        mount_camera: Callable[[Camera], None],
        led_blinker_shapes: list[Polygon],
    ):
        """補正が許容倍率を超えたら、係数を採らずにジョブを失敗させて校正のやり直しを促す.

        このシナリオの補正は約 1.09 倍なので、許容を 1.05 倍へ絞ると超える。
        """
        enable_flow_calibration(job_settings, job_backend, LED_BLINKER_PCB)
        MachineConfigFile(job_settings.config_dir).write(
            {"solder.volume_correction.max_correction_scale": 1.05}
        )
        (scenario, *_) = scenarios_of("paste_solder", "flow_calibration_only")
        mount_camera(
            scene_camera(machine_klipper, scenario.rotation, shapes=led_blinker_shapes)
        )
        outcomes: list[FlowCalibrationOutcome | None] = []

        register_synthetic(
            catalog,
            _flow_calibration_job(machine_klipper, job_settings, outcomes),
            name="flow_calibration",
        )
        record = manager.start("flow_calibration", {})
        finish(job_backend, record, JobStatus.FAILED)

        assert outcomes == []
        assert "吐出量キャリブレーションをやり直してください" in str(record.error)


class TestPasteVolumeRefit:
    def test_sends_nothing_and_writes_calibration(
        self,
        manager: JobManager,
        job_backend: Backend,
        job_settings: Env,
        machine_klipper: FakeKlipper,
    ):
        """実画像の session を選んで計測・フィットし、校正ファイルを書く（装置は動かさない）."""
        session = build_paste_volume_session(
            job_settings.paste_dataset_dir / "plate-20x20-20260908T143052.123+0000"
        )

        record = manager.start("paste_volume_refit", {"save_name": SAVE_NAME})
        answer_next_prompt(record, manager, session.name, set())
        finish(job_backend, record)

        assert machine_klipper.sent == ()
        path = job_settings.paste_volume_calibration_dir / SAVE_NAME
        assert_document(
            _mask_created_at(json.loads(path.read_text(encoding="utf-8"))),
            ARTIFACTS / "paste_volume_refit_calibration.json",
        )


class TestPasteDatasetFinalize:
    STEM = "plate-20x20-20260908T143052.123+0000"

    def test_sends_nothing_and_writes_metadata(
        self,
        manager: JobManager,
        job_backend: Backend,
        job_settings: Env,
        machine_klipper: FakeKlipper,
    ):
        """未完了 session の pending.json と計量質量から metadata.json を書いて確定する."""
        document = json.loads(PASTE_DATASET_PENDING.read_text(encoding="utf-8"))
        incomplete = job_settings.paste_dataset_dir / f"{self.STEM}.incomplete"
        for target in (*document["samples"], *document["blanks"]):
            for view in target["views"]:
                for phase in ("pre", "post"):
                    (incomplete / view[phase]).parent.mkdir(parents=True, exist_ok=True)
                    (incomplete / view[phase]).write_bytes(b"")
        (incomplete / "pending.json").write_text(
            json.dumps(document, ensure_ascii=False), encoding="utf-8"
        )

        record = manager.start("paste_dataset_finalize", {"measured_mass": 0.945})
        answer_next_prompt(record, manager, incomplete.name, set())
        finish(job_backend, record)

        assert machine_klipper.sent == ()
        metadata = job_settings.paste_dataset_dir / self.STEM / "metadata.json"
        assert_document(
            json.loads(metadata.read_text(encoding="utf-8")),
            ARTIFACTS / "paste_dataset_finalize_metadata.json",
        )
