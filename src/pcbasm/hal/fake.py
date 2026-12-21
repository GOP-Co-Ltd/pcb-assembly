"""実機の代わりに使う Klipper・カメラ・音声出力・サーボ・モーションステージの fake.

テストと開発用のシミュレーション起動（``make dev``）が同じ実装を使う。
機構の物理は模擬せず、送信した G-code から位置と押出量を追うところまでにとどめる。
"""

from __future__ import annotations

import contextlib
import copy
import math
import threading
import time
from collections import defaultdict
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from concurrent.futures import Future
from typing import Any, Literal, override

import attrs
import cv2
import numpy as np
from shapely import Polygon

from pcbasm.gcode import GCode, GCodeLike
from pcbasm.geometry import Point2d, Point3d
from pcbasm.hal.klipper import KlipperClient
from pcbasm.vision.image import Image, ImageArray

from .audio import AudioDevice, AudioPlayer, Sound
from .camera import Camera, CameraInfo, Resolution
from .gamepad import Gamepad, GamepadError, GamepadState
from .klipper import GCodeJournal, KlipperError
from .motion import (
    Axis,
    ContactSettings,
    ContactStopped,
    MotionError,
    MotionStage,
    MotionState,
    MotionStatus,
    Velocity,
    contact_move_error,
    contact_velocity,
    homing_order,
    release_direction,
)
from .servo import (
    BROADCAST_ID,
    DEFAULT_ACCELERATION,
    DEFAULT_SPEED,
    MAX_STEPS,
    STEPS_PER_REV,
    ServoBus,
    ServoError,
    ServoMode,
    check_acceleration,
    check_angle_limits,
    check_new_id,
    check_speed,
)
from .stage import Limits, ScalarLimits

# FakeKlipper が既定で返す printer.cfg。XYZStage / PasteDispenser / ProbeExecutor と所要時間の予測が読むセクションだけを持つ
FAKE_PRINTER_CONFIG: dict[str, dict[str, Any]] = {
    "printer": {"max_velocity": "100", "max_accel": "1000"},
    "stepper_x": {"position_min": "0", "position_max": "300"},
    "stepper_y": {"position_min": "0", "position_max": "300"},
    "stepper_z": {"position_min": "-5", "position_max": "50"},
    "manual_stepper paste_dispenser": {"rotation_distance": "1.0"},
    "output_pin air_pump": {},
    "load_cell_probe": {},
}
# 実機と同じく、駐機の PRESENT マクロまでそろえた printer.cfg（make dev の fake 機体）
FAKE_MACHINE_PRINTER_CONFIG: dict[str, dict[str, Any]] = {
    **FAKE_PRINTER_CONFIG,
    "gcode_macro PRESENT": {"gcode": "G1 Y300"},
}

_AXES = "xyz"


@attrs.frozen
class SentGCode:
    """FakeKlipper が受けた 1 回の送信.

    Attributes:
        gcode: 送信した G-code
        timeout: 実効 timeout（送信ごとの指定が無ければコンストラクタの値）
    """

    gcode: GCode
    timeout: float | None


@attrs.frozen
class StepperMove:
    """FakeKlipper が受けた manual_stepper の 1 回の ``MOVE``.

    Attributes:
        stepper: manual_stepper の名前
        at: 送った時点のツールヘッドの XY（機械座標）
        distance: 進めた距離 [mm]（戻すときは負）
    """

    stepper: str
    at: Point2d
    distance: float


class FakeKlipper(KlipperClient):
    """送信を記録し、位置と押出量を追う ``KlipperClient``.

    Moonraker には接続しない。
    実 ``XYZStage`` / ``PasteDispenser`` をそのまま組み合わせられる。
    位置は G28、G90 / G91 下の G0 / G1 で、manual_stepper の位置と押出量は ``MANUAL_STEPPER`` の ``SET_POSITION`` / ``MOVE`` で更新する。
    緊急停止は ``M112`` の送信として記録する。
    ``connection()`` で開いた接続は、この機体の状態と記録を共有する。
    ジャーナルを与えた接続は、``MoonrakerKlipper`` と同じく送信をジャーナルにも書く（緊急停止は書かない）。
    """

    def __init__(
        self,
        config: Mapping[str, Mapping[str, Any]] = FAKE_PRINTER_CONFIG,
        *,
        timeout: float | None = None,
    ) -> None:
        """FakeKlipper を初期化する.

        Args:
            config: printer.cfg の内容（セクション名 → キーと値）
            timeout: 送信ごとの指定が無いときの実効 timeout
        """
        self._config = {section: dict(values) for section, values in config.items()}
        self._timeout = timeout
        self._journal: GCodeJournal | None = None
        # 以下は connection() と共有するので、属性を差し替えずに中身を更新する
        self._status: dict[str, dict[str, Any]] = {
            "gcode_move": {
                "gcode_position": [0.0, 0.0, 0.0, 0.0],
                "absolute_coordinates": True,
            },
            "toolhead": {"homed_axes": ""},
            "probe": {"last_z_result": 0.0},
            "load_cell_probe": {"force_g": 0.0, "is_calibrated": True},
            "webhooks": {"state": "ready", "state_message": "Printer is ready"},
        }
        # 仮想接触面 [surface_z, stiffness_g_per_mm, tare_force_g]（connection() と共有するため list）
        self._load_cell_surface: list[tuple[float, float, float]] = []
        self._steppers: dict[str, float] = {}
        self._extruded: dict[str, float] = {}
        self._stepper_moves: list[StepperMove] = []
        self._sent: list[SentGCode] = []
        self._fails: list[Callable[[GCode], bool]] = []
        self._settles: list[Callable[[], None]] = []

    def connection(
        self, *, timeout: float | None = None, journal: GCodeJournal | None = None
    ) -> FakeKlipper:
        """同じ機体への別の接続を返す.

        位置・押出量・送信の記録・失敗の注入・静定待ちを共有し、送信ごとの指定が無いときの実効 timeout とジャーナルだけが違う。
        ``Devices`` が用途ごとに timeout を替えた接続（塗布の本体、jog、駐機など）を、1 台の機体として記録するのに使う。
        """
        return copy.copy(self)._rebind(timeout=timeout, journal=journal)

    def _rebind(
        self, *, timeout: float | None, journal: GCodeJournal | None
    ) -> FakeKlipper:
        self._timeout = timeout
        self._journal = journal
        return self

    @property
    def sent(self) -> tuple[SentGCode, ...]:
        """送信を呼び出し順に返す."""
        return tuple(self._sent)

    @property
    def sent_lines(self) -> list[str]:
        """送信した全 G-code を行に展開して返す."""
        return [line for sent in self._sent for line in str(sent.gcode).splitlines()]

    @property
    def extruded(self) -> dict[str, float]:
        """manual_stepper ごとの押出量 [mm]（``MOVE`` で進めた距離の合計）を返す."""
        return dict(self._extruded)

    @property
    def stepper_moves(self) -> tuple[StepperMove, ...]:
        """manual_stepper の ``MOVE`` を送った順に返す."""
        return tuple(self._stepper_moves)

    def clear_sent(self) -> None:
        """送信の記録を消す（位置と押出量は保つ）."""
        self._sent.clear()

    def g1_moves(self) -> list[dict[str, float]]:
        """送信した ``G1`` の座標を {軸: 値} の列で返す（``f`` は feed）."""
        return [
            {word[0].lower(): float(word[1:]) for word in line.split()[1:]}
            for line in self.sent_lines
            if line.startswith("G1 ")
        ]

    def set_status(self, object: str, attribute: str, value: Any) -> None:
        """``get_status`` が返す値を置く（初期位置もここで与える）."""
        self._status.setdefault(object, {})[attribute] = value
        if object == "gcode_move" and attribute == "gcode_position":
            self._update_load_cell_force()

    def set_load_cell_surface(
        self, z: float, *, stiffness_g_per_mm: float = 100.0
    ) -> None:
        """Z 座標に応じた仮想的なロードセル接触面を設定する（Z < z で荷重が増える）.

        Args:
            z: 接触面の Z 座標 [mm]
            stiffness_g_per_mm: 押し込み 1 mm あたりの荷重増加 [g/mm]
        """
        self._load_cell_surface[:] = [(z, stiffness_g_per_mm, 0.0)]
        self._update_load_cell_force()

    def fail_on(self, predicate: Callable[[GCode], bool]) -> None:
        """送信が predicate に当たったら、Moonraker の 400 と同じ KlipperError を送出させる."""
        self._fails[:] = [predicate]

    def settle_with(self, wait: Callable[[], None]) -> None:
        """送信を実行し終えてから返るまでに wait を呼ぶ（実機の静定待ちの代わり）."""
        self._settles.append(wait)

    @override
    def send_gcode(
        self, gcode: GCodeLike, *, timeout: float | None = None
    ) -> dict[str, Any]:
        sent = GCode(gcode)
        timeout = self._timeout if timeout is None else timeout
        if self._journal is not None:
            self._journal.write(sent, timeout)
        self._record(sent, timeout)
        for line in str(sent).splitlines():
            self._execute(line.split())
        for wait in self._settles:
            wait()
        return {"result": "ok"}

    @override
    def get_status(self, object: str, attribute: str) -> Any:
        return self._status[object][attribute]

    @override
    def get_config(self) -> dict[str, dict[str, Any]]:
        return self._config

    @override
    def emergency_stop(self) -> None:
        self._record(GCode("M112"), self._timeout)

    def close(self) -> None:
        """何もしない（``open_klipper`` の差し替えで返せるよう口をそろえる）."""

    def _record(self, gcode: GCode, timeout: float | None) -> None:
        self._sent.append(SentGCode(gcode, timeout))
        if any(fails(gcode) for fails in self._fails):
            raise KlipperError("Bad Request")

    def _execute(self, words: list[str]) -> None:
        match words:
            case ["G90"]:
                self._status["gcode_move"]["absolute_coordinates"] = True
            case ["G91"]:
                self._status["gcode_move"]["absolute_coordinates"] = False
            case ["G28", *axes]:
                self._home([axis.lower() for axis in axes] or list(_AXES))
            case ["G0" | "G1", *params]:
                self._move(params)
            case ["MANUAL_STEPPER", *params]:
                self._move_stepper(dict(param.split("=", 1) for param in params))
            case ["LOAD_CELL_TARE"]:
                self._tare_load_cell()

    def _home(self, axes: list[str]) -> None:
        position = list(self._status["gcode_move"]["gcode_position"])
        for axis in axes:
            stepper = self._config.get(f"stepper_{axis}", {})
            position[_AXES.index(axis)] = float(stepper.get("position_endstop", 0.0))
        homed = set(self._status["toolhead"]["homed_axes"]) | set(axes)
        self._status["gcode_move"]["gcode_position"] = position
        self._status["toolhead"]["homed_axes"] = "".join(
            axis for axis in _AXES if axis in homed
        )
        self._update_load_cell_force()

    def _move(self, params: list[str]) -> None:
        position = list(self._status["gcode_move"]["gcode_position"])
        relative = not self._status["gcode_move"]["absolute_coordinates"]
        for word in params:
            index = "XYZE".find(word[0])
            if index < 0:
                continue
            value = float(word[1:])
            position[index] = position[index] + value if relative else value
        self._status["gcode_move"]["gcode_position"] = position
        self._update_load_cell_force()

    def _raw_surface_force(self) -> float:
        if not self._load_cell_surface:
            return 0.0
        surface_z, stiffness, _ = self._load_cell_surface[0]
        current_z = float(self._status["gcode_move"]["gcode_position"][2])
        return max(0.0, (surface_z - current_z) * stiffness)

    def _update_load_cell_force(self) -> None:
        if not self._load_cell_surface:
            return
        if not self._status["load_cell_probe"].get("is_calibrated", True):
            return
        _, _, tare_force = self._load_cell_surface[0]
        self._status["load_cell_probe"]["force_g"] = (
            self._raw_surface_force() - tare_force
        )

    def _tare_load_cell(self) -> None:
        if self._load_cell_surface:
            surface_z, stiffness, _ = self._load_cell_surface[0]
            self._load_cell_surface[0] = (
                surface_z,
                stiffness,
                self._raw_surface_force(),
            )
            self._update_load_cell_force()
            return
        if self._status["load_cell_probe"].get("is_calibrated", True):
            self._status["load_cell_probe"]["force_g"] = 0.0

    def _move_stepper(self, params: dict[str, str]) -> None:
        name = params["STEPPER"]
        if "SET_POSITION" in params:
            self._steppers[name] = float(params["SET_POSITION"])
        if "MOVE" in params:
            target = float(params["MOVE"])
            moved = target - self._steppers.get(name, 0.0)
            self._extruded[name] = self._extruded.get(name, 0.0) + moved
            self._steppers[name] = target
            x, y = self._status["gcode_move"]["gcode_position"][:2]
            self._stepper_moves.append(StepperMove(name, Point2d(x, y), moved))


class _Pacer:
    """``capture()`` を 1/fps 間隔にそろえる（無いと FrameHub の専有スレッドがビジーループになる）."""

    def __init__(self, fps: float) -> None:
        self._interval = 1.0 / fps
        self._next_deadline = time.monotonic()

    def wait(self) -> None:
        now = time.monotonic()
        if now < self._next_deadline:
            time.sleep(self._next_deadline - now)
        self._next_deadline = max(
            self._next_deadline + self._interval, time.monotonic()
        )


class FakeCamera(Camera):
    """与えた画像列を順に返す Camera の fake.

    列を使い切った後は最後の要素を返し続ける。
    列に例外を置くと、その ``capture()`` で送出する。
    ``resolution`` は列の最初の画像から決めるので、列には画像が 1 つ以上必要。
    fps を与えたときだけ ``capture()`` を 1/fps 間隔に合わせて待たせ、与えないときの ``resolution.fps`` は 0（上限なし）にする。
    """

    def __init__(
        self, frames: Sequence[Image | Exception], *, fps: float | None = None
    ) -> None:
        first = next((frame for frame in frames if isinstance(frame, Image)), None)
        if first is None:
            raise ValueError("frames には Image が 1 つ以上必要です")
        self._frames = list(frames)
        self._resolution = Resolution(first.width, first.height, fps or 0.0)
        self._pacer = _Pacer(fps) if fps is not None else None
        self._index = 0

    @property
    @override
    def resolution(self) -> Resolution:
        return self._resolution

    @property
    @override
    def info(self) -> CameraInfo:
        return CameraInfo(name="FakeCamera", formats={"BGR": [self.resolution]})

    @override
    def capture(self) -> Image:
        if self._pacer is not None:
            self._pacer.wait()
        frame = self._frames[min(self._index, len(self._frames) - 1)]
        self._index += 1
        if isinstance(frame, Exception):
            raise frame
        return frame


@attrs.frozen
class Checkerboard:
    """機械座標に置いたチェッカーボード（白い縁 1 マス分の内側に squares x squares マス）.

    Attributes:
        center: 盤の中心（機械座標 [mm]）
        square: 1 マスの辺 [mm]
        squares: 1 辺のマスの数。内側コーナーは 1 辺に squares - 1 個
    """

    center: Point2d
    square: float
    squares: int = 6


# SceneCamera の濃淡（グレースケール）。銅箔と基準円は基板より明るく、塗布痕は暗い
_SCENE_BOARD = 90
_SCENE_SHAPE = 220
_SCENE_PASTE = 30
_SCENE_LIGHT = 240
_SCENE_DARK = 20
# 塗布量 [μL] から痕の径を決めるときの半球の係数（V = 2/3 π r^3）
_HEMISPHERE = 2.0 * math.pi / 3.0
# cv2 の描画に渡す座標の小数部のビット数（1/16 px 単位で描く）
_SUBPIXEL_BITS = 4


class SceneCamera(Camera):
    """FakeKlipper の位置から見える機械座標の図形と塗布痕を描く Camera の fake.

    ステージが s にあるとき、機械座標の点 p は画像中心から ``pixel_per_mm * Rot(rotation)(s - p)`` [px] の位置に写る（+x 右、+y 下）。
    この式は現行の position.py / copper.py の向きに合わせて凍結したもので、align の関数を使わずにここへ直書きする。
    描く側と読む側が同じだけ変わって golden をすり抜けるのを防ぐため。
    図形（銅箔・基準円）は shapely の多角形で受け取り、円は ``buffer`` で多角形にして渡す。
    塗布痕は FakeKlipper が記録した manual_stepper の ``MOVE`` を XY ごとに送った順に足し、正なら体積の半球の径で描く（線も始点の 1 点に描く）。
    引き戻しは、その XY に出ている分までしか減らさない（基板に出ていないペーストは吸い戻せない）。
    痕はノズルの位置から toolhead だけ戻した点、つまりカメラで見る機械座標に描く。

    FrameHub の専有スレッドから撮られている間、FakeKlipper の送信は新しい位置で描いたフレームが配られるまで返らない。
    実機では静定待ちの間に古いフレームが流れ去るのを、待ち時間ではなく描いたフレームで代える。
    """

    def __init__(
        self,
        klipper: FakeKlipper,
        *,
        pixel_per_mm: float,
        toolhead: Point2d,
        rotations_per_ul: float,
        rotation: float = 0.0,
        size: tuple[int, int] = (1280, 800),
        shapes: Sequence[Polygon] = (),
        checkerboard: Checkerboard | None = None,
        fps: float = 100.0,
    ) -> None:
        """SceneCamera を初期化し、klipper の送信に静定待ちを差し込む.

        Args:
            klipper: ステージ位置と塗布の記録を読む機体
            pixel_per_mm: 1 mm あたりの画素数
            toolhead: カメラからノズルへの相対位置 [mm]（machine の solder.nozzle.offset）
            rotations_per_ul: 1 μL あたりの manual_stepper の移動量 [mm]（machine の solder.dispenser.rotations_per_ul）
            rotation: 機械の軸に対するカメラの回転 [度]
            size: 画像サイズ (width, height)
            shapes: 明るく描く図形（機械座標 [mm]）
            checkerboard: 描くチェッカーボード
            fps: ``capture()`` の間隔と ``resolution.fps``
        """
        self._klipper = klipper
        self._pixel_per_mm = pixel_per_mm
        radians = math.radians(rotation)
        self._rotation = np.array(
            [
                [math.cos(radians), -math.sin(radians)],
                [math.sin(radians), math.cos(radians)],
            ]
        )
        self._size = size
        self._center = np.array([size[0] / 2, size[1] / 2])
        self._marks = [(shape, _SCENE_SHAPE) for shape in shapes]
        if checkerboard is not None:
            self._marks += _checkerboard_marks(checkerboard)
        self._toolhead = toolhead
        self._rotations_per_ul = rotations_per_ul
        self._resolution = Resolution(size[0], size[1], fps)
        self._pacer = _Pacer(fps)
        self._cond = threading.Condition()
        self._capturer: threading.Thread | None = None
        self._moves = 0  # 静定待ちに入った送信の数
        self._returned = -1  # 直前に返したフレームを描き始めたときの _moves
        self._delivered = -1  # FrameHub が配り終えたフレームの _moves
        klipper.settle_with(self._settle)

    @property
    @override
    def resolution(self) -> Resolution:
        return self._resolution

    @property
    @override
    def info(self) -> CameraInfo:
        return CameraInfo(name="SceneCamera", formats={"BGR": [self.resolution]})

    @override
    def capture(self) -> Image:
        with self._cond:
            # FrameHub は配り終えてから次を撮るので、ここに来たら直前のフレームは配られている
            self._delivered = self._returned
            self._capturer = threading.current_thread()
            self._cond.notify_all()
        self._pacer.wait()
        with self._cond:
            moves = self._moves
        x, y = self._klipper.get_status("gcode_move", "gcode_position")[:2]
        frame = self._render(np.array([x, y]))
        with self._cond:
            self._returned = moves
        return frame

    def _settle(self) -> None:
        """FrameHub が撮っている間は、送信の後に描いたフレームが配られるまで待つ."""
        with self._cond:
            self._moves += 1
            moves = self._moves
            while self._delivered < moves and self._streaming():
                self._cond.wait(0.1)

    def _streaming(self) -> bool:
        capturer = self._capturer
        return (
            capturer is not None
            and capturer is not threading.current_thread()
            and capturer.is_alive()
        )

    def _render(self, stage: ImageArray) -> Image:
        width, height = self._size
        image = np.full((height, width), _SCENE_BOARD, dtype=np.uint8)
        for shape, value in self._marks:
            cv2.fillPoly(
                image,
                [self._pixels(shape.exterior.coords, stage)],
                value,
                cv2.LINE_AA,
                _SUBPIXEL_BITS,
            )
            for ring in shape.interiors:
                cv2.fillPoly(
                    image,
                    [self._pixels(ring.coords, stage)],
                    _SCENE_BOARD,
                    cv2.LINE_AA,
                    _SUBPIXEL_BITS,
                )
        for at, volume_ul in self._deposits():
            radius = (volume_ul / _HEMISPHERE) ** (1.0 / 3.0)
            x, y = self._pixels([(at.x, at.y)], stage)[0, 0]
            cv2.circle(
                image,
                (int(x), int(y)),
                round(radius * self._pixel_per_mm * (1 << _SUBPIXEL_BITS)),
                _SCENE_PASTE,
                -1,
                cv2.LINE_AA,
                _SUBPIXEL_BITS,
            )
        return Image(cv2.cvtColor(image, cv2.COLOR_GRAY2BGR))

    def _pixels(self, points: Any, stage: ImageArray) -> ImageArray:
        """機械座標の点列を、cv2 の描画に渡す固定小数点の画素座標にする."""
        camera_mm = (stage - np.asarray(points, dtype=np.float64)) @ self._rotation.T
        pixels = self._center + self._pixel_per_mm * camera_mm
        return (
            np.round(pixels * (1 << _SUBPIXEL_BITS)).astype(np.int32).reshape(-1, 1, 2)
        )

    def _deposits(self) -> list[tuple[Point2d, float]]:
        """塗布痕を（カメラで見る機械座標, 体積 [μL]）で返す."""
        distances: defaultdict[Point2d, float] = defaultdict(float)
        for move in self._klipper.stepper_moves:
            distances[move.at] = max(0.0, distances[move.at] + move.distance)
        return [
            (at - self._toolhead, distance / self._rotations_per_ul)
            for at, distance in distances.items()
            if distance > 0
        ]


def _checkerboard_marks(board: Checkerboard) -> list[tuple[Polygon, int]]:
    """白い縁の上に黒マスを並べた多角形の列を返す."""
    half = board.square * (board.squares / 2 + 1)
    marks = [
        (
            _box(board.center.x - half, board.center.y - half, 2 * half),
            _SCENE_LIGHT,
        )
    ]
    origin_x = board.center.x - board.square * board.squares / 2
    origin_y = board.center.y - board.square * board.squares / 2
    for row in range(board.squares):
        for column in range(board.squares):
            if (row + column) % 2 == 0:
                marks.append(
                    (
                        _box(
                            origin_x + column * board.square,
                            origin_y + row * board.square,
                            board.square,
                        ),
                        _SCENE_DARK,
                    )
                )
    return marks


def _box(x: float, y: float, side: float) -> Polygon:
    return Polygon([(x, y), (x + side, y), (x + side, y + side), (x, y + side)])


# FakeAudioPlayer が既定で返すデバイス一覧（実 ALSA 構成に依存しないための固定値）
FAKE_AUDIO_DEVICES = (
    AudioDevice("default", "システム既定"),
    AudioDevice(
        "plughw:CARD=sndrpihifiberry,DEV=0",
        "snd_rpi_hifiberry_dac, HifiBerry DAC HiFi pcm5102a-hifi-0",
    ),
    AudioDevice("plughw:CARD=vc4hdmi0,DEV=0", "vc4-hdmi-0, MAI PCM i2s-hifi-0"),
)


class FakeAudioPlayer(AudioPlayer):
    """再生要求を記録し、ALSA に触れない AudioPlayer の fake."""

    def __init__(
        self,
        devices: Sequence[AudioDevice] | None = None,
        playback_error: Exception | None = None,
    ) -> None:
        self._devices = FAKE_AUDIO_DEVICES if devices is None else tuple(devices)
        self._playback_error = playback_error
        self._played: list[tuple[Sound, str, float]] = []
        self._close_calls = 0

    @property
    def played(self) -> tuple[tuple[Sound, str, float], ...]:
        """再生を要求された (音種, デバイス, 音量) を呼び出し順に返す."""
        return tuple(self._played)

    @property
    def close_calls(self) -> int:
        """終了処理が呼ばれた回数を返す."""
        return self._close_calls

    @override
    def list_devices(self) -> tuple[AudioDevice, ...]:
        return self._devices

    @override
    def play(self, sound: Sound, device: str, volume: float) -> Future[None]:
        self._played.append((sound, device, volume))
        future: Future[None] = Future()
        if self._playback_error is None:
            future.set_result(None)
        else:
            future.set_exception(self._playback_error)
        return future

    @override
    def close(self) -> None:
        self._close_calls += 1


@attrs.frozen
class ServoCommand:
    """FakeServoBus が受けた 1 回の指令.

    Attributes:
        servo_id: 送り先のサーボ ID
        kind: 指令の種類（``goto`` は絶対位置、``step`` は相対 step、``torque`` はトルクの入切、
            ``mode`` は動作モードの書き込み、``min_angle`` / ``max_angle`` は角度制限の書き込み、
            ``id`` は ID の書き換え）
        value: goto は位置、step は step 数、torque は 1（入）か 0（切）、mode はモードの値、
            min_angle / max_angle は制限の位置、id は新しい ID
    """

    servo_id: int
    kind: Literal["goto", "step", "torque", "mode", "min_angle", "max_angle", "id"]
    value: int


@attrs.frozen
class FakeServo:
    """FakeServoBus から外した（または、これからつなぐ）サーボ 1 台.

    Attributes:
        servo_id: ID
        mode: 動作モード
        position: 位置（raw 0〜4095）
        angle_limits: 角度制限（下限、上限）
    """

    servo_id: int
    mode: ServoMode
    position: int = 2048
    angle_limits: tuple[int, int] = (0, STEPS_PER_REV - 1)


class FakeServoBus(ServoBus):
    """指令を記録し、即座に位置へ反映する ``ServoBus``.

    ``modes`` にある ID だけが応答する。位置モードの ID は goto だけ、ステップモードの ID は step だけを受け付ける。
    :meth:`unplug` / :meth:`plug` でサーボを外し・つなげる。同じ ID に 2 台つなぐと、実機と同じく応答が
    ぶつかり、その ID は ping に応答せず、他の操作は ServoError になる。
    goto / step の後は実機と同じく、``start_delay`` 回の :meth:`moving` が False（まだ動き出していない）、
    次の 1 回が True（動いている途中）、その後は False（止まった）を返す。:meth:`jam` したサーボは True を返し続ける。
    """

    def __init__(
        self,
        modes: Mapping[int, ServoMode],
        positions: Mapping[int, int] | None = None,
        *,
        start_delay: int = 0,
        angle_limits: Mapping[int, tuple[int, int]] | None = None,
    ) -> None:
        """Fake のバスを作る.

        Args:
            modes: 応答するサーボの ID とモード
            positions: 初期位置（raw 0〜4095。書かない ID は 2048）
            start_delay: 指令の後、moving が True になるまでに False を返す読み出しの回数
            angle_limits: 角度制限の初期値（下限、上限。書かない ID は 0〜4095）
        """
        self._modes = dict(modes)
        self._positions = {servo_id: 2048 for servo_id in self._modes} | dict(
            positions or {}
        )
        self._commands: list[ServoCommand] = []
        self._torque = dict.fromkeys(self._modes, False)
        self._jammed: set[int] = set()
        self._start_delay = start_delay
        self._limits: dict[int, tuple[int, int]] = dict.fromkeys(
            self._modes, (0, STEPS_PER_REV - 1)
        ) | dict(angle_limits or {})
        self._goals = dict(self._positions)
        self._speeds = dict.fromkeys(self._modes, DEFAULT_SPEED)
        self._accelerations = dict.fromkeys(self._modes, DEFAULT_ACCELERATION)
        self._remaining = dict.fromkeys(self._modes, 0)
        self._reads_until_start: dict[int, int] = {}
        # 同じ ID に後からつないだサーボ（つないだ順）
        self._crowded: dict[int, list[FakeServo]] = {}
        self._closed = False
        self._lock = threading.Lock()

    @property
    def commands(self) -> list[ServoCommand]:
        """受けた goto / step / torque / mode の指令（送った順）."""
        with self._lock:
            return list(self._commands)

    @property
    def closed(self) -> bool:
        """Close() されたか."""
        return self._closed

    @override
    def ping(self, servo_id: int) -> bool:
        return servo_id in self._modes and servo_id not in self._crowded

    @override
    def mode(self, servo_id: int) -> ServoMode:
        return self._mode(servo_id)

    @override
    def position(self, servo_id: int) -> int:
        self._mode(servo_id)
        with self._lock:
            return self._positions[servo_id]

    @override
    def moving(self, servo_id: int) -> bool:
        self._mode(servo_id)
        if servo_id in self._jammed:
            return True
        with self._lock:
            if (reads := self._reads_until_start.pop(servo_id, None)) is None:
                return False
            if reads > 0:
                self._reads_until_start[servo_id] = reads - 1
                return False
            return True

    @override
    def torque_enabled(self, servo_id: int) -> bool:
        self._mode(servo_id)
        with self._lock:
            return self._torque[servo_id]

    @override
    def set_torque(self, servo_id: int, on: bool) -> None:
        self._mode(servo_id)
        with self._lock:
            self._commands.append(ServoCommand(servo_id, "torque", int(on)))
            self._torque[servo_id] = on

    @override
    def release_all(self) -> None:
        with self._lock:
            self._commands.append(ServoCommand(BROADCAST_ID, "torque", 0))
            self._torque = dict.fromkeys(self._modes, False)

    @override
    def set_angle_limits(self, servo_id: int, low: int, high: int) -> None:
        check_angle_limits(low, high)
        self._mode(servo_id)
        with self._lock:
            self._commands.append(ServoCommand(servo_id, "min_angle", low))
            self._commands.append(ServoCommand(servo_id, "max_angle", high))
            self._limits[servo_id] = (low, high)

    @override
    def angle_limits(self, servo_id: int) -> tuple[int, int]:
        self._mode(servo_id)
        return self._limits[servo_id]

    @override
    def clear_angle_limits(self, servo_id: int) -> None:
        self._mode(servo_id)
        with self._lock:
            self._commands.append(ServoCommand(servo_id, "min_angle", 0))
            self._commands.append(ServoCommand(servo_id, "max_angle", 0))
            self._limits[servo_id] = (0, 0)

    @override
    def goal(self, servo_id: int) -> int:
        self._require(servo_id, ServoMode.POSITION)
        with self._lock:
            return self._goals[servo_id]

    @override
    def set_mode(self, servo_id: int, mode: ServoMode) -> None:
        self._mode(servo_id)
        with self._lock:
            self._commands.append(ServoCommand(servo_id, "mode", int(mode)))
            self._modes[servo_id] = mode

    @override
    def set_id(self, servo_id: int, new_id: int) -> None:
        check_new_id(servo_id, new_id)
        self._mode(servo_id)
        with self._lock:
            self._commands.append(ServoCommand(servo_id, "id", new_id))
            self._attach(attrs.evolve(self._take(servo_id), servo_id=new_id))

    def unplug(self, servo_id: int) -> FakeServo:
        """そのサーボのケーブルを外す（同じ ID に 2 台いれば先につないだ方を外し、後の方が応答する）.

        Raises:
            ServoError: その ID のサーボがつながっていない場合
        """
        if servo_id not in self._modes:
            raise ServoError(f"サーボ {servo_id} はつながっていません")
        with self._lock:
            servo = self._take(servo_id)
            if crowded := self._crowded.get(servo_id):
                self._put(crowded.pop(0))
                if not crowded:
                    del self._crowded[servo_id]
            return servo

    def plug(self, servo: FakeServo) -> None:
        """サーボをつなぐ（トルクは切れている。同じ ID のサーボがいれば、その ID は応答しなくなる）."""
        with self._lock:
            self._attach(servo)

    def _attach(self, servo: FakeServo) -> None:
        """サーボをバスに載せる（同じ ID がいれば応答がぶつかる側に積む。lock の下で呼ぶ）."""
        if servo.servo_id in self._modes:
            self._crowded.setdefault(servo.servo_id, []).append(servo)
        else:
            self._put(servo)

    def _take(self, servo_id: int) -> FakeServo:
        """そのサーボの状態をバスから取り除いて返す（lock の下で呼ぶ）."""
        servo = FakeServo(
            servo_id,
            self._modes.pop(servo_id),
            self._positions.pop(servo_id),
            self._limits.pop(servo_id),
        )
        for state in (
            self._torque,
            self._goals,
            self._speeds,
            self._accelerations,
            self._remaining,
            self._reads_until_start,
        ):
            state.pop(servo_id, None)
        self._jammed.discard(servo_id)
        return servo

    def _put(self, servo: FakeServo) -> None:
        """サーボをトルクの切れた止まった状態でバスに載せる（lock の下で呼ぶ）."""
        servo_id = servo.servo_id
        self._modes[servo_id] = servo.mode
        self._positions[servo_id] = servo.position
        self._limits[servo_id] = servo.angle_limits
        self._torque[servo_id] = False
        self._goals[servo_id] = servo.position
        self._speeds[servo_id] = DEFAULT_SPEED
        self._accelerations[servo_id] = DEFAULT_ACCELERATION
        self._remaining[servo_id] = 0

    def speed(self, servo_id: int) -> int:
        """最後の goto / step で送られた goal speed [step/s]（送る前は既定値）."""
        self._mode(servo_id)
        with self._lock:
            return self._speeds[servo_id]

    @override
    def goto(
        self,
        servo_id: int,
        position: int,
        *,
        speed: int = DEFAULT_SPEED,
        acceleration: int = DEFAULT_ACCELERATION,
    ) -> None:
        if not 0 <= position < STEPS_PER_REV:
            raise ValueError(
                f"位置は 0〜{STEPS_PER_REV - 1} の範囲で送ります: {position}"
            )
        check_speed(speed)
        check_acceleration(acceleration)
        self._require(servo_id, ServoMode.POSITION)
        with self._lock:
            self._commands.append(ServoCommand(servo_id, "goto", position))
            self._speeds[servo_id] = speed
            self._accelerations[servo_id] = acceleration
            self._goals[servo_id] = position
            # 実機と同じく、角度制限の外への goal は制限の端で止まる（0 / 0 は制限なし）
            low, high = self._limits[servo_id]
            if (low, high) != (0, 0):
                position = min(max(position, low), high)
            self._positions[servo_id] = position
            self._reads_until_start[servo_id] = self._start_delay

    def acceleration(self, servo_id: int) -> int:
        """最後の goto / step で送られた加速度 [100 step/s²]（送る前は既定値）."""
        self._mode(servo_id)
        with self._lock:
            return self._accelerations[servo_id]

    @override
    def step(
        self,
        servo_id: int,
        steps: int,
        *,
        speed: int = DEFAULT_SPEED,
        acceleration: int = DEFAULT_ACCELERATION,
    ) -> None:
        if abs(steps) > MAX_STEPS:
            raise ValueError(f"1 回に送れる step は ±{MAX_STEPS} までです: {steps}")
        check_speed(speed)
        check_acceleration(acceleration)
        self._require(servo_id, ServoMode.STEP)
        with self._lock:
            self._commands.append(ServoCommand(servo_id, "step", steps))
            self._speeds[servo_id] = speed
            self._accelerations[servo_id] = acceleration
            # 実機と同じく、動いている途中に送った step は残りに足される
            self._remaining[servo_id] += steps
            self._positions[servo_id] = (
                self._positions[servo_id] + steps
            ) % STEPS_PER_REV
            self._reads_until_start[servo_id] = self._start_delay

    @override
    def close(self) -> None:
        self._closed = True

    @override
    def remaining_steps(self, servo_id: int) -> int:
        self._require(servo_id, ServoMode.STEP)
        with self._lock:
            return self._remaining[servo_id]

    def advance(self, servo_id: int, steps: int) -> None:
        """ステップモードのサーボが goal へ steps だけ進んだことにする（残りを減らす。goal を越えない）.

        :meth:`step` は位置へ即座に反映するが、:meth:`remaining_steps` の残りは、これで進めるまで減らない。

        Raises:
            ValueError: steps が負の場合
        """
        if steps < 0:
            raise ValueError(f"進める step は 0 以上です: {steps}")
        self._require(servo_id, ServoMode.STEP)
        with self._lock:
            remaining = self._remaining[servo_id]
            self._remaining[servo_id] = int(
                math.copysign(max(abs(remaining) - steps, 0), remaining)
            )

    def jam(self, servo_id: int) -> None:
        """以後そのサーボが動いている途中のまま止まらないことにする（当たって止まった模擬）.

        Raises:
            ServoError: 応答しない ID の場合
        """
        self._mode(servo_id)
        self._jammed.add(servo_id)

    def turn_by_hand(self, servo_id: int, position: int) -> None:
        """トルクを切っている間に人が手で position まで回したことにする（指令には記録しない）.

        Raises:
            ServoError: 応答しない ID か、トルクが入っている場合
        """
        self._mode(servo_id)
        with self._lock:
            if self._torque[servo_id]:
                raise ServoError(
                    f"サーボ {servo_id} はトルクが入っていて手で回せません"
                )
            self._positions[servo_id] = position

    def _mode(self, servo_id: int) -> ServoMode:
        if servo_id not in self._modes:
            raise ServoError(f"サーボ {servo_id} が応答しません")
        if servo_id in self._crowded:
            raise ServoError(f"サーボ {servo_id} は 2 台以上の応答がぶつかっています")
        return self._modes[servo_id]

    def _require(self, servo_id: int, mode: ServoMode) -> None:
        if (actual := self._mode(servo_id)) is not mode:
            raise ServoError(
                f"サーボ {servo_id} は {actual.name} モードなので受け付けません"
            )


class FakeGamepad(Gamepad):
    """テストが設定した入力を返す ``Gamepad``（:meth:`disconnect` で切断も模擬する）."""

    def __init__(self, state: GamepadState | None = None) -> None:
        """Fake のコントローラを作る.

        Args:
            state: 初めの入力（None なら何も押していない状態）
        """
        self._state = state or GamepadState()
        self._connected = True
        self._closed = False

    @property
    def closed(self) -> bool:
        """Close() されたか."""
        return self._closed

    def set_state(self, state: GamepadState) -> None:
        """以後の :meth:`state` が返す入力を設定する（人がコントローラを操作したことにする）."""
        self._state = state

    def disconnect(self) -> None:
        """コントローラが外れたことにする（以後の :meth:`state` は ``GamepadError``）."""
        self._connected = False

    @override
    def state(self) -> GamepadState:
        if not self._connected:
            raise GamepadError("ゲームパッドが切断されました")
        return self._state

    @override
    def close(self) -> None:
        self._closed = True


def _clamp(value: float, limits: ScalarLimits) -> float:
    return min(max(value, limits.min), limits.max)


class FakeMotionStage(MotionStage):
    """速度指令を時計で積分して位置を追う ``MotionStage``.

    加速度は無視し、位置は可動域でクランプする。期限（``ttl``）を過ぎた速度は 0 にする（状態は ``MOVING`` のまま）。
    :meth:`home` は軸を 0（可動域の外なら近い端）へ、:meth:`move_to` は行き先へ、即座に置く。
    :meth:`shutdown` で MCU の shutdown を、:meth:`disconnect` で USB が外れたことを模擬する。
    ``load_cell`` なら、ロードセルの荷重を :meth:`set_load` で外から与える（:meth:`tare` がその時点の値を 0 にする）。
    :meth:`measure_load_counts` は待たずに、タール値からの荷重に ``counts_per_gram`` を掛けて返す。自動のタールは
    模擬しないので、:meth:`suspend_auto_tare` は :attr:`commands` に ``suspend_auto_tare`` / ``resume_auto_tare``
    を残すだけ。
    ``contact`` も与えると接触停止を模擬する（:mod:`pcbasm.hal.motion` の「接触停止と接触保持」）: 動いている間に
    タール値からの荷重が ``trigger_force`` 以上になったら（:meth:`set_load` か、その荷重のまま動き出したとき）止めて
    接触保持に入る。保持の間は、速度指令を :func:`~pcbasm.hal.motion.contact_velocity` で絞り、座標指定の移動は
    :func:`~pcbasm.hal.motion.contact_move_error` に従い、原点出しとタールを拒む。次の操作の最初に荷重が
    ``release_force`` を下回っていれば戻る（MCU 版と違い、100 ms 下回り続けるのを待たない）。
    時計は注入する（テストは手で進める時計を渡す）。
    """

    def __init__(
        self,
        limits: Limits,
        max_velocity: Velocity,
        *,
        ttl: float = 0.2,
        homed: bool = False,
        clock: Callable[[], float] = time.monotonic,
        load_cell: bool = False,
        contact: ContactSettings | None = None,
        counts_per_gram: float = 1000.0,
    ) -> None:
        """Fake のステージを作る.

        Args:
            limits: 各軸の可動域と、座標指定の移動の速度の範囲
            max_velocity: 各軸の最高速度 [mm/s]
            ttl: 速度指令の期限 [s]
            homed: 初めから全軸の原点出しを済ませたことにするか
            clock: 時刻 [s] を返す時計
            load_cell: ロードセルを持つか（持てば荷重は 0 g で始まる）
            contact: 接触停止の設定（None なら接触で止めない。``load_cell`` のときだけ効く）
            counts_per_gram: :meth:`measure_load_counts` が 1 g を何 counts とするか
        """
        self._limits = limits
        self._max_velocity = max_velocity
        self._ttl = ttl
        self._clock = clock
        self._position = Point3d(
            _clamp(0.0, limits.x), _clamp(0.0, limits.y), _clamp(0.0, limits.z)
        )
        self._velocity = Velocity()
        self._expires_at = 0.0
        self._updated_at = clock()
        self._state = MotionState.IDLE
        self._homed: frozenset[Axis] = frozenset(("x", "y", "z") if homed else ())
        self._shutdown_reason: str | None = None
        self._connected = True
        self._closed = False
        self._velocities: list[tuple[float, Velocity]] = []
        self._commands: list[str] = []
        self._keep_energized = 0  # keep_energized の入れ子の深さ
        self._load_cell = load_cell
        self._load = 0.0
        self._tare = 0.0
        self._contact = contact if load_cell else None
        self._counts_per_gram = counts_per_gram
        self._load_error: str | None = None
        self._holding = False
        self._lock = threading.Lock()

    @property
    def velocities(self) -> list[tuple[float, Velocity]]:
        """送った速度指令（送った時刻と値、送った順）."""
        with self._lock:
            return list(self._velocities)

    @property
    def commands(self) -> list[str]:
        """速度指令以外の操作（送った順）.

        ``home z``・``move_to``・``stop``・``relax``・``restart``・``emergency_stop``・``tare``・
        ``suspend_auto_tare``・``resume_auto_tare``。``keep_energized`` と ``end_keep_energized`` は、
        いちばん外側の入りと出。
        """
        with self._lock:
            return list(self._commands)

    @property
    def closed(self) -> bool:
        """Close() されたか."""
        return self._closed

    def shutdown(self, reason: str) -> None:
        """MCU が shutdown したことにする（以後は :meth:`restart` まで MotionError）."""
        with self._lock:
            self._advance()
            self._halt(MotionState.SHUTDOWN)
            self._shutdown_reason = reason

    def disconnect(self) -> None:
        """USB が外れたことにする（以後の操作はすべて MotionError）."""
        with self._lock:
            self._connected = False

    def set_load(self, grams: float) -> None:
        """ロードセルに掛かる荷重 [g] を与える（タールする前の値）.

        接触停止を模擬していて、動いている間に ``trigger_force`` 以上になれば、止めて接触保持に入る。
        """
        with self._lock:
            self._advance()
            self._load = grams
            if self._state is MotionState.MOVING:
                self._check_contact()

    def set_load_error(self, error: str | None) -> None:
        """ロードセルの誤りのサンプルを模擬する（None で戻す）.

        誤りの間は :meth:`status` の荷重が None で ``load_error`` に理由が出て、:meth:`measure_load_counts` は
        :class:`MotionError` になる。
        """
        with self._lock:
            self._load_error = error

    @property
    @override
    def limits(self) -> Limits:
        return self._limits

    @property
    @override
    def max_velocity(self) -> Velocity:
        return self._max_velocity

    @override
    def status(self) -> MotionStatus:
        with self._lock:
            self._check_connected()
            self._advance()
            reads_load = self._load_cell and self._state is not MotionState.SHUTDOWN
            return MotionStatus(
                position=self._position,
                velocity=self._velocity,
                state=self._state,
                homed=self._homed,
                shutdown_reason=self._shutdown_reason,
                load=self._load - self._tare
                if reads_load and self._load_error is None
                else None,
                load_error=self._load_error if reads_load else None,
                contact=self._holding and not self._released(),
            )

    @override
    def home(self, axes: Collection[Axis] = ()) -> None:
        with self._lock:
            self._check_ready()
            self._settle()
            if self._holding:
                raise ValueError(
                    f"接触中は原点出しできません。{self._release_direction()} で離してください"
                )
            self._advance()
            self._halt(MotionState.IDLE)
            order = homing_order(axes, self._homed)
            for axis in order:
                limits = getattr(self._limits, axis)
                self._position = attrs.evolve(
                    self._position, **{axis: _clamp(0.0, limits)}
                )
                self._commands.append(f"home {axis}")
            self._homed = self._homed.union(order)

    @override
    def set_velocity(self, velocity: Velocity) -> None:
        with self._lock:
            self._check_ready()
            self._settle()
            if self._holding and self._contact is not None:
                velocity = contact_velocity(
                    velocity, press_positive=self._contact.press_positive
                )
            moving = {
                axis for axis in ("x", "y", "z") if getattr(velocity, axis) != 0.0
            }
            if unhomed := sorted(moving - self._homed):
                msg = f"原点出しをしていない軸は動かせません: {', '.join(unhomed)}"
                raise ValueError(msg)
            if not moving:
                # MCU 版と同じく、流していれば止める（止まっている間は接触停止を見ない）
                if self._state is MotionState.MOVING:
                    self._advance()
                    self._velocities.append((self._clock(), velocity))
                    self._halt(MotionState.IDLE)
                return
            self._advance()
            now = self._clock()
            self._velocity = velocity
            self._expires_at = now + self._ttl
            self._state = MotionState.MOVING
            self._velocities.append((now, velocity))
            self._check_contact()

    @override
    def stop(self) -> None:
        with self._lock:
            self._check_ready()
            self._settle()
            self._advance()
            self._halt(MotionState.IDLE)
            self._commands.append("stop")

    @override
    def move_to(
        self,
        x: float | None = None,
        y: float | None = None,
        z: float | None = None,
        *,
        speed: float | None = None,
    ) -> None:
        with self._lock:
            self._check_ready()
            if outside := self._limits.outside(x=x, y=y, z=z, feed=speed):
                msg = f"可動域の外です: {', '.join(outside)}"
                raise ValueError(msg)
            targets = {"x": x, "y": y, "z": z}
            wanted = {axis for axis, value in targets.items() if value is not None}
            if unhomed := sorted(wanted - self._homed):
                msg = f"原点出しをしていない軸は動かせません: {', '.join(unhomed)}"
                raise ValueError(msg)
            self._settle()
            self._advance()
            if self._holding and self._contact is not None:
                reason = contact_move_error(
                    self._position, x, y, z, press_positive=self._contact.press_positive
                )
                if reason is not None:
                    raise ValueError(reason)
            elif self._pressed():
                self._holding = True
                self._halt(MotionState.IDLE)
                raise ContactStopped("移動の途中で接触して止まった")
            self._halt(MotionState.IDLE)
            self._position = attrs.evolve(
                self._position, **{axis: targets[axis] for axis in wanted}
            )
            self._commands.append("move_to")

    @override
    def relax(self) -> None:
        with self._lock:
            self._check_ready()
            self._advance()
            self._halt(MotionState.IDLE)
            self._homed = frozenset()
            self._holding = False
            self._commands.append("relax")

    @override
    @contextlib.contextmanager
    def keep_energized(self) -> Iterator[None]:
        # fake は自動で脱力しないので、いちばん外側の入りと出を記録するだけ
        with self._lock:
            self._check_ready()
            if not self._keep_energized:
                self._commands.append("keep_energized")
            self._keep_energized += 1
        try:
            yield
        finally:
            with self._lock:
                self._keep_energized -= 1
                if not self._keep_energized:
                    self._commands.append("end_keep_energized")

    @override
    def restart(self) -> None:
        with self._lock:
            self._check_connected()
            self._advance()
            self._halt(MotionState.IDLE)
            self._homed = frozenset()
            self._holding = False
            self._shutdown_reason = None
            self._commands.append("restart")

    @override
    def emergency_stop(self) -> None:
        with self._lock:
            self._check_connected()
            self._advance()
            self._halt(MotionState.SHUTDOWN)
            self._shutdown_reason = "Command request"
            self._commands.append("emergency_stop")

    @override
    def tare(self) -> None:
        with self._lock:
            self._check_ready()
            if not self._load_cell:
                raise ValueError("この機体にはロードセルがありません")
            if self._holding:
                raise ValueError(
                    f"接触中はタールできません。{self._release_direction()} で離してください"
                )
            self._tare = self._load
            self._commands.append("tare")

    @override
    def measure_load_counts(self, seconds: float) -> float:
        with self._lock:
            self._check_ready()
            if not self._load_cell:
                raise MotionError("この機体にはロードセルがありません")
            if self._load_error is not None:
                raise MotionError(f"ロードセルが読めない: {self._load_error}")
            return (self._load - self._tare) * self._counts_per_gram

    @override
    def suspend_auto_tare(self, suspended: bool) -> None:
        with self._lock:
            if self._load_cell:
                self._commands.append(
                    "suspend_auto_tare" if suspended else "resume_auto_tare"
                )

    @override
    def close(self) -> None:
        self._closed = True

    def _check_connected(self) -> None:
        if not self._connected:
            raise MotionError("モーションステージが切断されました")

    def _check_ready(self) -> None:
        self._check_connected()
        if self._state is MotionState.SHUTDOWN:
            msg = f"MCU が shutdown しています: {self._shutdown_reason}"
            raise MotionError(msg)

    def _pressed(self) -> bool:
        """接触停止を模擬していて、タール値からの荷重が ``trigger_force`` 以上."""
        contact = self._contact
        return contact is not None and self._load - self._tare >= contact.trigger_force

    def _release_direction(self) -> str:
        contact = self._contact
        return release_direction(
            press_positive=contact is not None and contact.press_positive
        )

    def _released(self) -> bool:
        contact = self._contact
        return contact is None or self._load - self._tare < contact.release_force

    def _check_contact(self) -> None:
        """動いている間に押されていれば、止めて接触保持に入る（保持の間は見ない）."""
        if not self._holding and self._pressed():
            self._halt(MotionState.IDLE)
            self._holding = True

    def _settle(self) -> None:
        """接触保持の間に荷重が ``release_force`` を下回っていれば戻る."""
        if self._holding and self._released():
            self._holding = False

    def _halt(self, state: MotionState) -> None:
        self._velocity = Velocity()
        self._state = state

    def _advance(self) -> None:
        """前回から今までの速度を積分して位置を進める（期限を過ぎたら速度を 0 にする）."""
        now = self._clock()
        end = min(now, self._expires_at)
        dt = max(0.0, end - self._updated_at)
        self._position = Point3d(
            _clamp(self._position.x + self._velocity.x * dt, self._limits.x),
            _clamp(self._position.y + self._velocity.y * dt, self._limits.y),
            _clamp(self._position.z + self._velocity.z * dt, self._limits.z),
        )
        self._updated_at = now
        if now >= self._expires_at:
            self._velocity = Velocity()
