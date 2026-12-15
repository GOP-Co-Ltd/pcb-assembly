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
from pcbasm.pasting.dispense_calibration.dots import (
    DispenseFit,
    Weighing,
    fit_dispense,
)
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


def _prompt_sounds(audio_player: FakeAudioPlayer) -> int:
    return sum(sound == "prompt" for sound, *_ in audio_player.played)


def _expected_fit(
    *, rpu0: float, c0: float, large_mass: float, total_mass: float
) -> DispenseFit:
    """Density 3.78 と :data:`DOT_PARAMS` の大小の点の計量からのあてはめ."""
    fit, message = fit_dispense(
        Weighing(
            large_amount=0.3,
            large_dot_count=2,
            small_amount=0.02,
            small_dot_count=3,
            large_mass_mg=large_mass,
            total_mass_mg=total_mass,
            density_mg_per_ul=3.78,
            rotations_per_ul=rpu0,
            dispense_offset_ul=c0,
        )
    )
    assert fit is not None, message
    return fit


# 既定値を変えても golden が変わらないよう、点の量・数・高さを固定する
DOT_PARAMS = {
    "large_amount": 0.3,
    "large_dot_count": 2,
    "large_paste_height": 0.2,
    "small_amount": 0.02,
    "small_dot_count": 3,
    "small_paste_height": 0.1,
}
# 指令どおりの質量（0.3 uL × 2 点、0.02 uL × 3 点、密度 3.78 mg/uL）
IDEAL_LARGE_MASS = 0.3 * 2 * 3.78
IDEAL_TOTAL_MASS = IDEAL_LARGE_MASS + 0.02 * 3 * 3.78


@pytest.mark.slow
class TestDispenseCalibration:
    @pytest.mark.parametrize(
        "scenario",
        scenarios_of("dispense_calibration", "apply_and_remeasure"),
        ids=lambda s: s.name,
    )
    def test_apply_and_remeasure(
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
        """1 ラウンド目の値を反映して再計測し、2 ラウンド目で収束して反映して終える."""
        mount_camera(
            scene_camera(
                machine_klipper, scenario.rotation, shapes=plate_shapes(40.0, 40.0)
            )
        )
        dispenser = job_backend.machine_config.machine().require_solder().dispenser
        rpu0, c0 = dispenser.rotations_per_ul, dispenser.dispense_offset_ul

        record = manager.start("dispense_calibration", DOT_PARAMS)
        wait_operator(record, audio_player, LOADING_STAGE)
        manager.submit_command({"type": "extrude", "amount": 0.1})
        manager.submit_command({"type": "finish"})
        answered: set[str] = set()
        # ラウンド 1: 大きい点を打って M1、小さい点を打って M2（累計）。
        # 質量を指令量に比例させず、c ≠ 0 にして offset の差し替えも G-code に表す
        for answer in (True, 2.0, True, 2.3):
            answer_next_prompt(record, manager, answer, answered)
        before = _prompt_sounds(audio_player)
        answer_next_prompt(record, manager, "反映して再計測", answered)
        # ラウンド 2: 再びローディング。新しい値で指令どおりの質量が出る
        polling.wait_until(
            lambda: record.progress_stage == LOADING_STAGE
            and _prompt_sounds(audio_player) > before,
            timeout=60.0,
        )
        manager.submit_command({"type": "extrude", "amount": 0.1})
        manager.submit_command({"type": "finish"})
        for answer in (True, IDEAL_LARGE_MASS, True, IDEAL_TOTAL_MASS, "反映して終了"):
            answer_next_prompt(record, manager, answer, answered)
        finish(job_backend, record)

        first = _expected_fit(rpu0=rpu0, c0=c0, large_mass=2.0, total_mass=2.3)
        assert round(first.dispense_offset_ul, 6) != 0.0
        second = _expected_fit(
            rpu0=round(first.rotations_per_ul, 6),
            c0=round(first.dispense_offset_ul, 6),
            large_mass=IDEAL_LARGE_MASS,
            total_mass=IDEAL_TOTAL_MASS,
        )
        assert second.converged()
        # machine.toml には 6 桁に丸めて書く
        written = job_backend.machine_config.machine().require_solder().dispenser
        assert written.rotations_per_ul == pytest.approx(
            second.rotations_per_ul, abs=1e-6
        )
        assert written.dispense_offset_ul == pytest.approx(
            second.dispense_offset_ul, abs=1e-6
        )

        artifacts = job_settings.webui_data_dir / record.id
        assert record.result is not None
        assert [a.label for a in record.result.artifacts][:3] == [
            "計量結果 CSV",
            "ラウンド 1: 指令量 vs 実塗布量",
            "ラウンド 2: 指令量 vs 実塗布量",
        ]
        assert (artifacts / "dispense_calibration_round1.png").is_file()
        assert (artifacts / "dispense_calibration_round2.png").is_file()
        csv_lines = (artifacts / "dispense_calibration.csv").read_text().splitlines()
        assert len(csv_lines) == 3  # 見出し + 2 ラウンド
        assert_transcript(machine_klipper.sent, JOBS / f"{scenario.name}.gcode")

    @pytest.mark.parametrize(
        "scenario",
        scenarios_of("dispense_calibration", "keep"),
        ids=lambda s: s.name,
    )
    def test_keep(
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
        """累計質量が大きい点以下なら尋ね直され、反映せず終えると machine.toml は変わらない."""
        mount_camera(
            scene_camera(
                machine_klipper, scenario.rotation, shapes=plate_shapes(40.0, 40.0)
            )
        )
        before = job_backend.machine_config.machine().require_solder().dispenser

        record = manager.start("dispense_calibration", DOT_PARAMS)
        wait_operator(record, audio_player, LOADING_STAGE)
        manager.submit_command({"type": "extrude", "amount": 0.1})
        manager.submit_command({"type": "finish"})
        answered: set[str] = set()
        # 1 回目の累計質量（1.5 mg）は大きい点（2.0 mg）以下なので、尋ね直される
        for answer in (True, 2.0, True, 1.5, 2.2, "反映せず終了"):
            answer_next_prompt(record, manager, answer, answered)
        finish(job_backend, record)

        after = job_backend.machine_config.machine().require_solder().dispenser
        assert after.rotations_per_ul == before.rotations_per_ul
        assert after.dispense_offset_ul == before.dispense_offset_ul
        artifacts = job_settings.webui_data_dir / record.id
        assert (artifacts / "dispense_calibration_round1.png").is_file()
        csv_lines = (artifacts / "dispense_calibration.csv").read_text().splitlines()
        assert len(csv_lines) == 2  # 見出し + 1 ラウンド
        assert_transcript(machine_klipper.sent, JOBS / f"{scenario.name}.gcode")


@pytest.mark.slow
class TestPrimeDelayCalibration:
    @pytest.mark.parametrize(
        "scenario", scenarios_of("prime_delay_calibration"), ids=lambda s: s.name
    )
    def test_select(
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
            "prime_delay_calibration",
            {"delay_min": 0.0, "delay_max": 0.02, "delay_step": 0.01},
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
