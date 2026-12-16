"""servo_setup ジョブの仕様テスト（部品実装だけの機体、サーボは FakeServoBus）.

- ID の振り直し: 2 台見つからなければ、新しいサーボだけをつないでもらって空いている ID を書き、
  外したサーボをつなぎ直してもらう（新品のサーボは出荷時の ID が同じで、応答がぶつかる）
- 始める前: ピンセットを中ほどにしてもらってから振る
- 役割の判別: 振ってから尋ね、同じ役割を 2 回選ぶと尋ね直す。「もう一度動かす」で振り直す
- 開閉の範囲: トルクを切って人が手で回した位置を読み、使えない範囲なら読み直す。手を離してもらってから
  確認の開閉をし、止まりきらなければトルクを切って読み直す。確認で「やり直す」なら読み直す
- 結果: 最後に「反映して終了」を選ぶと [pnp.servo] の 4 値が machine.toml に入り、「反映せず終了」なら入らない
- 実機のサーボでの確認は受け入れ試験（docs/acceptance.md の A23）
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
import tomlkit

from pcbasm.hal import ServoError, ServoMode
from pcbasm.hal.fake import FakeAudioPlayer, FakeServo, FakeServoBus, ServoCommand
from pcbasm.machine.devices import Devices
from pcbasm.pnp.servo_setup import ServoRole
from tests.support.machine_toml import pnp_only
from tests.support.polling import wait_until
from tests.support.web import job_manager
from web.api.backend import Backend, open_backend
from web.api.env import Env
from web.api.jobs.pnp.servo_setup import AGAIN
from web.api.jobs.runtime.manager import JobManager
from web.api.jobs.runtime.record import JobRecord, JobStatus, PromptSpec
from web.api.machine_config import MachineConfigFile

ROTATION = ServoRole.ROTATION.label
OPEN_CLOSE = ServoRole.OPEN_CLOSE.label
PARAMS = {"max_id": 5}


def _with_servo(text: str, *, servo: bool = True) -> str:
    document = tomlkit.parse(pnp_only(text))
    if servo:
        table = tomlkit.table()
        table["port"] = "/dev/ttyUSB0"
        document["pnp"]["servo"] = table  # type: ignore[index]
    return tomlkit.dumps(document)


@pytest.fixture
def bus() -> FakeServoBus:
    return FakeServoBus({1: ServoMode.STEP, 2: ServoMode.POSITION}, {2: 1000})


@pytest.fixture
def servo_section() -> bool:
    return True


@pytest.fixture
def backend(
    webui_settings: Env, bus: FakeServoBus, servo_section: bool
) -> Iterator[Backend]:
    path = MachineConfigFile(webui_settings.config_dir).path
    path.write_text(_with_servo(path.read_text(), servo=servo_section))
    devices = Devices(
        path, webui_settings.journal_dir, audio=FakeAudioPlayer(), servo_bus=bus
    )
    backend = open_backend(webui_settings, devices=devices)
    yield backend
    backend.close()


@pytest.fixture
def manager(backend: Backend) -> Iterator[JobManager]:
    manager = job_manager(backend, backend.catalog)
    yield manager
    manager.shutdown()


class _Operator:
    """ジョブの問いに 1 つずつ答える人."""

    def __init__(self, record: JobRecord, manager: JobManager) -> None:
        self._record = record
        self._manager = manager
        self._answered: set[str] = set()
        self.messages: list[str] = []

    def wait(self) -> PromptSpec:
        """次の問いが出るまで待って返す（まだ答えない）."""
        wait_until(
            lambda: (pending := self._record.pending_prompt) is not None
            and pending[0] not in self._answered,
            timeout=30.0,
        )
        pending = self._record.pending_prompt
        assert pending is not None
        return pending[1]

    def answer(self, answer: object) -> PromptSpec:
        """次の問いに答え、その問いを返す."""
        spec = self.wait()
        pending = self._record.pending_prompt
        assert pending is not None
        self._manager.respond_prompt(pending[0], answer)
        self._answered.add(pending[0])
        self.messages.append(spec.message)
        return spec

    def start(self) -> PromptSpec:
        """ピンセットを中ほどにして「始める」を押す."""
        return self.answer(True)

    def read_range(self, bus: FakeServoBus, closed: int, opened: int) -> None:
        """手で閉じ切り・開き切りにして「読む」を押す."""
        self.wait()
        bus.turn_by_hand(2, closed)
        self.answer(True)
        self.wait()
        bus.turn_by_hand(2, opened)
        self.answer(True)

    def read_and_move(self, bus: FakeServoBus, closed: int, opened: int) -> None:
        """閉じ切り・開き切りを読ませ、手を離して「動かす」を押す."""
        self.read_range(bus, closed, opened)
        self.answer(True)


def _finish(record: JobRecord) -> None:
    wait_until(lambda: record.status.terminal, timeout=30.0)


def _servo(backend: Backend):
    servo = backend.machine_config.machine().pnp.servo  # type: ignore[union-attr]
    assert servo is not None
    return servo


def _move_count(bus: FakeServoBus, servo_id: int) -> int:
    """そのサーボへの移動の指令（goto と step）の数."""
    return sum(
        1 for c in bus.commands if c.servo_id == servo_id and c.kind in {"goto", "step"}
    )


class TestServoSetupJob:
    def test_success_yields_the_four_values_and_apply_writes_them(
        self, manager: JobManager, backend: Backend, bus: FakeServoBus
    ):
        record = manager.start("servo_setup", PARAMS)
        operator = _Operator(record, manager)

        start = operator.start()
        assert "中ほど" in start.message
        first = operator.answer(ROTATION)
        # 役割はボタンで選び、「もう一度動かす」は別段のボタンにする
        assert (first.kind, first.choices, first.false_label) == (
            "buttons",
            (ROTATION, OPEN_CLOSE),
            AGAIN,
        )
        assert first.default == ROTATION  # ID 1 はステップモード
        assert "ID 1" in first.message
        second = operator.answer(OPEN_CLOSE)
        assert second.default == OPEN_CLOSE
        operator.read_range(bus, 1000, 1300)
        move = operator.answer(True)
        assert "手を離して" in move.message
        operator.answer(True)  # 確認の開閉に「はい」
        confirm = operator.answer(True)  # 反映して終了
        _finish(record)

        assert record.status == JobStatus.SUCCEEDED, record.error
        assert (confirm.true_label, confirm.false_label) == (
            "反映して終了",
            "反映せず終了",
        )
        for text in (
            "pnp.servo.rotation_id = 1",
            "pnp.servo.open_close_id = 2",
            "pnp.servo.closed_angle = 87.89",
            "pnp.servo.open_angle = 114.26",
        ):
            assert text in confirm.message
        assert record.result is not None and record.result.summary is not None
        for value in ("ID 1", "ID 2", "87.89°", "114.26°"):
            assert value in record.result.summary
        # 開き過ぎないよう、確認の開閉の前にサーボ自身の角度制限を閉じ切り〜開き切りにする
        assert bus.commands[-5:] == [
            ServoCommand(2, "min_angle", 1000),
            ServoCommand(2, "max_angle", 1300),
            ServoCommand(2, "goto", 1000),  # 確認の開閉は閉じ切り → 開き切り
            ServoCommand(2, "goto", 1300),
            ServoCommand(254, "torque", 0),  # 終わったら全サーボを脱力する
        ]
        # Rotation は制限を外す（0 / 0）。ステップモードでも制限が効き、回し続けると端で止まるため
        assert bus.angle_limits(1) == (0, 0)
        assert "87.89°〜114.26°" in "\n".join(record.log_lines)

        servo = _servo(backend)
        assert (
            servo.rotation_id,
            servo.open_close_id,
            servo.closed_angle,
            servo.open_angle,
        ) == (1, 2, 87.89, 114.26)
        assert servo.port == "/dev/ttyUSB0"
        assert "machine.toml 反映済み" in record.result.summary

    def test_keep_and_finish_leaves_the_servo_settings(
        self, manager: JobManager, backend: Backend, bus: FakeServoBus
    ):
        before = _servo(backend)
        record = manager.start("servo_setup", PARAMS)
        operator = _Operator(record, manager)

        operator.start()
        operator.answer(ROTATION)
        operator.answer(OPEN_CLOSE)
        operator.read_and_move(bus, 1000, 1300)
        operator.answer(True)  # 確認の開閉に「はい」
        operator.answer(False)  # 反映せず終了
        _finish(record)

        assert record.status == JobStatus.SUCCEEDED, record.error
        assert record.result is not None and record.result.summary is not None
        assert "反映せず終了" in record.result.summary
        assert _servo(backend) == before

    @pytest.mark.parametrize(
        "bus", [FakeServoBus({1: ServoMode.STEP})]
    )  # 新品の Open Close も出荷時の ID 1 のまま、後でつなぐ
    def test_servos_sharing_an_id_are_renumbered_then_set_up(
        self, manager: JobManager, backend: Backend, bus: FakeServoBus
    ):
        bus.plug(FakeServo(1, ServoMode.POSITION, 1000))
        record = manager.start("servo_setup", PARAMS)
        operator = _Operator(record, manager)

        alone = operator.wait()
        assert "新しく付けたサーボだけ" in alone.message
        rotation = bus.unplug(1)  # 先につないでいた Rotation を外す
        operator.answer(True)
        again = operator.wait()
        assert "つなぎ直して" in again.message
        bus.plug(rotation)
        operator.answer(True)
        operator.start()
        operator.answer(ROTATION)
        operator.answer(OPEN_CLOSE)
        operator.read_and_move(bus, 1000, 1300)
        operator.answer(True)
        operator.answer(True)  # 反映して終了
        _finish(record)

        assert record.status == JobStatus.SUCCEEDED, record.error
        assert ServoCommand(1, "id", 2) in bus.commands
        assert "ID 1 を ID 2 に" in "\n".join(record.log_lines)
        servo = _servo(backend)
        assert (servo.rotation_id, servo.open_close_id) == (1, 2)

    @pytest.mark.parametrize("bus", [FakeServoBus({1: ServoMode.STEP})])
    def test_renumbering_asks_again_until_one_servo_answers(
        self, manager: JobManager, bus: FakeServoBus
    ):
        bus.plug(FakeServo(1, ServoMode.POSITION, 1000))
        record = manager.start("servo_setup", PARAMS)
        operator = _Operator(record, manager)

        first = operator.answer(True)  # 外し忘れて、まだ 2 台が ID 1 にいる
        second = operator.answer(True)  # 外し忘れたまま、もう一度
        assert second.message == first.message
        assert all(c.kind != "id" for c in bus.commands)
        manager.request_abort()
        _finish(record)

        assert record.status == JobStatus.ABORTED
        assert bus.commands[-1] == ServoCommand(254, "torque", 0)  # 中止でも脱力する

    @pytest.mark.parametrize("bus", [FakeServoBus({})])  # 電源が入っていなかった
    def test_two_servos_answering_while_renumbering_go_on_without_renumbering(
        self, manager: JobManager, bus: FakeServoBus
    ):
        record = manager.start("servo_setup", PARAMS)
        operator = _Operator(record, manager)

        operator.wait()
        bus.plug(FakeServo(1, ServoMode.STEP))
        bus.plug(FakeServo(2, ServoMode.POSITION, 1000))
        operator.answer(True)
        start = operator.answer(True)
        assert "中ほど" in start.message
        manager.request_abort()
        _finish(record)

        assert all(c.kind != "id" for c in bus.commands)

    def test_same_role_twice_asks_again(self, manager: JobManager, bus: FakeServoBus):
        record = manager.start("servo_setup", PARAMS)
        operator = _Operator(record, manager)

        operator.start()
        operator.answer(ROTATION)
        operator.answer(ROTATION)
        again = operator.answer(ROTATION)
        assert "ID 1" in again.message
        operator.answer(OPEN_CLOSE)
        operator.read_and_move(bus, 1000, 1300)
        operator.answer(True)
        operator.answer(False)  # 反映せず終了
        _finish(record)

        assert record.status == JobStatus.SUCCEEDED, record.error
        assert "同じ役割" in "\n".join(record.log_lines)

    def test_wiggle_again_moves_the_servo_again(
        self, manager: JobManager, bus: FakeServoBus
    ):
        record = manager.start("servo_setup", PARAMS)
        operator = _Operator(record, manager)

        operator.start()
        operator.wait()
        once = _move_count(bus, 1)
        operator.answer(AGAIN)
        operator.wait()

        assert _move_count(bus, 1) == 2 * once
        manager.request_abort()
        _finish(record)

    def test_wiggle_degrees_sets_how_far_the_servo_swings(
        self, manager: JobManager, bus: FakeServoBus
    ):
        record = manager.start("servo_setup", {**PARAMS, "wiggle_degrees": 10.0})
        operator = _Operator(record, manager)

        operator.start()
        prompt = operator.wait()

        assert "±10°" in prompt.message
        # ID 1 はステップモード。10° = 114 step を +、-2 倍、+ で振って元へ戻す
        assert [c.value for c in bus.commands if c.kind == "step"] == [114, -228, 114]
        manager.request_abort()
        _finish(record)

    def test_open_close_outside_the_previous_limits_swings_around_where_it_is(
        self, manager: JobManager, bus: FakeServoBus
    ):
        # 前回の設定の制限（1999〜2377）の外にいる。制限が残ると行き先が端へ引っ張られ大きく振り切る
        bus.set_angle_limits(2, 1999, 2377)
        record = manager.start("servo_setup", PARAMS)
        operator = _Operator(record, manager)

        operator.start()
        operator.answer(ROTATION)
        operator.wait()  # ID 2 を振り終えて役割を尋ねている

        # 今の位置（1000）で保持し、5° = 57 step を + と - に振って戻る
        gotos = [c.value for c in bus.commands if (c.servo_id, c.kind) == (2, "goto")]
        assert gotos == [1000, 1057, 943, 1000]
        # 指令は制限があっても同じ。制限が残ると、位置が制限の端（1999）に丸められる
        assert bus.position(2) == 1000
        manager.request_abort()
        _finish(record)

    def test_freshly_installed_servos_get_the_mode_of_their_role(
        self, manager: JobManager, bus: FakeServoBus
    ):
        bus.set_mode(1, ServoMode.POSITION)  # 取り付けたばかりで 2 台とも位置モード
        record = manager.start("servo_setup", PARAMS)
        operator = _Operator(record, manager)

        operator.start()
        operator.answer(ROTATION)
        operator.answer(OPEN_CLOSE)
        operator.read_and_move(bus, 1000, 1300)
        operator.answer(True)
        operator.answer(False)  # 反映せず終了
        _finish(record)

        assert record.status == JobStatus.SUCCEEDED, record.error
        assert (bus.mode(1), bus.mode(2)) == (ServoMode.STEP, ServoMode.POSITION)
        assert "ID 1 のモードを STEP（3）に書きました" in record.log_lines

    def test_swapped_roles_rewrite_both_modes(
        self, manager: JobManager, bus: FakeServoBus
    ):
        record = manager.start("servo_setup", PARAMS)
        operator = _Operator(record, manager)

        operator.start()
        operator.answer(OPEN_CLOSE)
        operator.answer(ROTATION)
        operator.wait()  # Open Close（ID 1）の閉じ切りを読む問い

        assert (bus.mode(1), bus.mode(2)) == (ServoMode.POSITION, ServoMode.STEP)
        assert {
            "ID 2 のモードを STEP（3）に書きました",
            "ID 1 のモードを POSITION（0）に書きました",
        } <= set(record.log_lines)
        manager.request_abort()
        _finish(record)

    def test_unusable_range_reads_again(
        self, manager: JobManager, backend: Backend, bus: FakeServoBus
    ):
        record = manager.start("servo_setup", PARAMS)
        operator = _Operator(record, manager)

        operator.start()
        operator.answer(ROTATION)
        operator.answer(OPEN_CLOSE)
        operator.read_range(bus, 1000, 1010)  # 1° 未満
        operator.read_and_move(bus, 1300, 1000)
        operator.answer(True)
        operator.answer(True)  # 反映して終了
        _finish(record)

        assert record.status == JobStatus.SUCCEEDED, record.error
        assert "開き量" in "\n".join(record.log_lines)
        assert _servo(backend).closed_angle == 114.26

    def test_redo_on_the_check_reads_the_range_again(
        self, manager: JobManager, backend: Backend, bus: FakeServoBus
    ):
        record = manager.start("servo_setup", PARAMS)
        operator = _Operator(record, manager)

        operator.start()
        operator.answer(ROTATION)
        operator.answer(OPEN_CLOSE)
        operator.read_and_move(bus, 1000, 1300)
        operator.answer(False)  # やり直す
        operator.read_and_move(bus, 1000, 1200)
        operator.answer(True)
        operator.answer(True)  # 反映して終了
        _finish(record)

        assert record.status == JobStatus.SUCCEEDED, record.error
        assert _servo(backend).open_angle == 105.47

    def test_wider_range_on_redo_is_read_past_the_previous_limits(
        self, manager: JobManager, backend: Backend, bus: FakeServoBus
    ):
        record = manager.start("servo_setup", PARAMS)
        operator = _Operator(record, manager)

        operator.start()
        operator.answer(ROTATION)
        operator.answer(OPEN_CLOSE)
        operator.read_and_move(bus, 1000, 1300)
        operator.answer(False)  # やり直す（前回の制限 1000〜1300 が書かれている）
        operator.read_range(bus, 900, 1500)
        operator.wait()  # 「動かす」の問い（開き切りでトルクが入っている）

        # 前回の制限の端（1300）へ引き戻されず、開き切りのまま保持している
        assert bus.position(2) == 1500
        assert bus.angle_limits(2) == (900, 1500)
        operator.answer(True)
        operator.answer(True)
        operator.answer(True)  # 反映して終了
        _finish(record)

        assert record.status == JobStatus.SUCCEEDED, record.error
        assert _servo(backend).open_angle == 131.84

    def test_torque_is_back_on_after_reading(
        self, manager: JobManager, bus: FakeServoBus
    ):
        record = manager.start("servo_setup", PARAMS)
        operator = _Operator(record, manager)

        operator.start()
        operator.answer(ROTATION)
        operator.answer(OPEN_CLOSE)
        operator.read_range(bus, 1000, 1300)
        operator.wait()

        with pytest.raises(ServoError, match="トルク"):
            bus.turn_by_hand(2, 1100)
        manager.request_abort()
        _finish(record)

    @pytest.mark.slow
    def test_jammed_check_releases_the_torque_and_reads_again(
        self, manager: JobManager, bus: FakeServoBus
    ):
        record = manager.start("servo_setup", PARAMS)
        operator = _Operator(record, manager)

        operator.start()
        operator.answer(ROTATION)
        operator.answer(OPEN_CLOSE)
        operator.read_range(bus, 1000, 1300)
        operator.wait()
        bus.jam(2)  # 確認の開閉で当たりに押し付けて止まりきらない
        before = len(bus.commands)
        operator.answer(True)  # 動かす
        reread = operator.wait()  # 待ち時間は確認の開閉のタイムアウト（6 秒）

        assert not record.status.terminal
        assert "閉じ切り" in reread.message
        assert "トルクを切りました" in "\n".join(record.log_lines)
        # 閉じ切りへの移動が終わらないので、開き切りへは動かさずにトルクを切る
        check = bus.commands[before:]
        assert check[:2] == [
            ServoCommand(2, "goto", 1000),
            ServoCommand(2, "torque", 0),
        ]
        assert ServoCommand(2, "goto", 1300) not in check
        bus.turn_by_hand(2, 1100)  # トルクが切れているので手で回せる
        manager.request_abort()
        _finish(record)

    @pytest.mark.parametrize(
        "servo_section", [False]
    )  # [pnp] だけで [pnp.servo] が無い
    def test_without_pnp_servo_fails(self, manager: JobManager):
        record = manager.start("servo_setup", PARAMS)
        _finish(record)

        assert record.status == JobStatus.FAILED
        assert record.error is not None and "pnp.servo" in record.error

    @pytest.mark.parametrize(
        "bus",
        [
            FakeServoBus({1: ServoMode.STEP}),  # もう 1 台のつなぎ忘れ
            FakeServoBus(dict.fromkeys((1, 2, 3), ServoMode.POSITION)),
        ],
        ids=["one", "three"],
    )
    def test_one_or_three_servos_fail_without_renumbering(
        self, manager: JobManager, bus: FakeServoBus
    ):
        """振り直しても直らない（1 台ならつなぎ忘れ。振り直すと、つないだ後に ID がぶつかり得る）."""
        record = manager.start("servo_setup", PARAMS)
        _finish(record)

        assert record.status == JobStatus.FAILED
        assert record.error is not None and "2 台" in record.error
        assert all(c.kind != "id" for c in bus.commands)
        assert bus.commands[-1] == ServoCommand(254, "torque", 0)  # 失敗でも脱力する

    @pytest.mark.parametrize("bus", [FakeServoBus({1: ServoMode.STEP})])
    def test_still_not_two_servos_after_renumbering_fails(
        self, manager: JobManager, bus: FakeServoBus
    ):
        bus.plug(FakeServo(1, ServoMode.POSITION, 1000))
        record = manager.start("servo_setup", PARAMS)
        operator = _Operator(record, manager)

        operator.wait()
        bus.unplug(1)  # Rotation を外したまま、つなぎ直し忘れる
        operator.answer(True)
        operator.answer(True)
        _finish(record)

        assert record.status == JobStatus.FAILED
        assert record.error is not None and "2 台" in record.error

    def test_aborted_job_leaves_both_servos_relaxed(
        self, manager: JobManager, bus: FakeServoBus
    ):
        record = manager.start("servo_setup", PARAMS)
        operator = _Operator(record, manager)

        operator.start()
        operator.wait()  # Rotation を振ってトルクが入った後の問い
        manager.request_abort()
        _finish(record)

        assert record.status == JobStatus.ABORTED
        bus.turn_by_hand(1, 100)  # 2 台ともトルクが切れていて手で回せる
        bus.turn_by_hand(2, 200)


class TestRegistration:
    def test_is_not_a_machine_job(self, backend: Backend):
        assert backend.catalog.get("servo_setup").uses_machine is False
