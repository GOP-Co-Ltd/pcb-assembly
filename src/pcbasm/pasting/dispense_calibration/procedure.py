"""流量キャリブレーションの機械手順（銅板・applicator を束ねる）.

計測済みの銅板（:class:`~pcbasm.pasting.plate.CopperPlate`）へ線を引き、
ラウンドをまたいで保持し続ける applicator を管理する。吐出量の校正で採用した
``rotations_per_ul`` と ``dispense_offset_ul`` はこの applicator へ差し替え、以降の塗布に使う。

ユーザー対話・進捗・中断・ログ文言は持たない（web ジョブ側の責務）。
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from typing import Self, cast

import attrs

from pcbasm.gcode import GCode
from pcbasm.geometry import Point2d, Transform
from pcbasm.pasting.applicator import DispenseExecution, PasteApplicator
from pcbasm.pasting.plate import CopperPlate
from pcbasm.pasting.session import PasteSession

logger = logging.getLogger(__name__)


class FlowCalibrationProcedure:
    """銅板上に線を引いて計量するための HAL 側手順.

    コンテキストマネージャとして使い、``with`` の間だけ applicator（ディスペンサー）が
    有効になる。

    Example:
        with FlowCalibrationProcedure(CopperPlate.measure(session)) as procedure:
            executions = procedure.draw_lines(layout.lines, amount_ul=0.5)
            procedure.move_to_removal_z(0.0)
    """

    def __init__(self, plate: CopperPlate) -> None:
        """計測済みの銅板で組む."""
        self._session = plate.session
        self._transform = plate.transform
        self._applicator = plate.session.make_applicator()

    def __enter__(self) -> Self:
        self._applicator.__enter__()
        return self

    def __exit__(self, *args: object) -> None:
        self._applicator.__exit__(*args)

    @property
    def session(self) -> PasteSession:
        return self._session

    @property
    def applicator(self) -> PasteApplicator:
        return self._applicator

    @property
    def rotations_per_ul(self) -> float:
        """現在の applicator が使っている rotations_per_ul [rev/μL]."""
        return self._applicator.rotations_per_ul

    @property
    def dispense_offset_ul(self) -> float:
        """現在の applicator が使っている dispense_offset_ul [μL]."""
        return self._applicator.dispense_offset_ul

    @property
    def transform(self) -> Transform:
        """銅板 board 座標 → 機械座標（高さ面込み）."""
        return self._transform

    def move_to_loading_z(self) -> None:
        """プライム/ふき取りのためヘッドを Z=0 へ上げる（ブロッキング）."""
        self._send_move(z=0.0)

    def removal_z(self, offset: float) -> float:
        """計量で基板を取り出すときの退避 Z = max(z_min, z_max - offset)."""
        z = self._session.stage.limits.z
        return max(z.min, z.max - offset)

    def move_to_removal_z(self, offset: float) -> float:
        """ヘッドを退避 Z へ上げ、その Z を返す（ブロッキング）."""
        z = self.removal_z(offset)
        logger.info("計量退避: Z=%.3f", z)
        self._send_move(z=z)
        return z

    def draw_lines(
        self,
        lines: Sequence[tuple[Point2d, Point2d]],
        *,
        amount_ul: float | Sequence[float],
        prime_extra_delay: float | Sequence[float] | None = None,
        checkpoint: Callable[[int], None] | None = None,
    ) -> tuple[DispenseExecution, ...]:
        """Retract してから各線を順に塗布する（ブロッキング）.

        各 ``draw_line`` の ``FillSequence`` が prime → 吐出 → retract を内包するため、
        線間・線後の追加 retract は不要。先頭の retract はプライム済みのペーストを
        baseline まで引き戻すためのもの。

        Args:
            lines: 各線の (始点, 終点)（``transform`` 適用前の board 座標）
            amount_ul: 塗布量 [μL]（スカラーか線ごとの列）
            prime_extra_delay: prime 後の追加遅延 [sec]（``None`` で machine 既定。スカラーか列）
            checkpoint: 各線を引く直前に線番号（0 始まり）で呼ぶコールバック
                （web ジョブが中断確認・進捗表示に使う）

        Raises:
            ValueError: 列で渡した ``amount_ul`` / ``prime_extra_delay`` の長さが ``lines`` と一致しない場合
        """
        amounts = _per_line(amount_ul, len(lines), "amount_ul")
        delays = _per_line(prime_extra_delay, len(lines), "prime_extra_delay")
        self._applicator.retract()
        executions: list[DispenseExecution] = []
        for index, (start, end) in enumerate(lines):
            if checkpoint is not None:
                checkpoint(index)
            executions.append(
                self._applicator.draw_line(
                    start,
                    end,
                    amount_ul=amounts[index],
                    transform=self._transform,
                    prime_extra_delay=delays[index],
                )
            )
        return tuple(executions)

    def deposit_dots(
        self,
        points: Sequence[Point2d],
        *,
        amount_ul: float,
        paste_height: float | None = None,
        checkpoint: Callable[[int], None] | None = None,
    ) -> tuple[DispenseExecution, ...]:
        """各点へ ``amount_ul`` ずつ点塗布する（ブロッキング）.

        各点は machine 既定の塗布パラメータで prime → 吐出 → retract する（実際の点塗布と同じ）。
        ``paste_height`` を渡すと塗布高さだけを置き換える。
        先頭の retract は行わない。最初の呼び出しの前に呼び出し側が 1 回 retract する。

        Args:
            points: 点の位置（``transform`` 適用前の board 座標）
            amount_ul: 1 点あたりの塗布量 [μL]
            paste_height: 塗布高さ [mm]（``None`` で machine 既定）
            checkpoint: 各点を打つ直前に点番号（0 始まり）で呼ぶコールバック
        """
        params = self._applicator.default_params
        if paste_height is not None:
            params = attrs.evolve(params, paste_height=paste_height)
        executions: list[DispenseExecution] = []
        for index, point in enumerate(points):
            if checkpoint is not None:
                checkpoint(index)
            result = self._applicator.deposit_at(
                point, amount_ul=amount_ul, transform=self._transform, params=params
            )
            executions.extend(result.sequences)
        return tuple(executions)

    def adopt(self, *, rotations_per_ul: float, dispense_offset_ul: float) -> None:
        """吐出量の校正の算出値を採用し、以降の塗布に使う."""
        self._applicator.adopt_rotations_per_ul(rotations_per_ul)
        self._applicator.adopt_dispense_offset_ul(dispense_offset_ul)

    def _send_move(self, *, z: float) -> None:
        self._session.klipper.send_gcode(
            self._session.stage.move(z=z) + GCode.wait_for_done()
        )


def _per_line[T](value: T | Sequence[T], count: int, name: str) -> tuple[T, ...]:
    """スカラーは線数ぶん複製し、列は長さを検証してそのまま返す."""
    if isinstance(value, Sequence):
        items = cast("Sequence[T]", value)
        if len(items) != count:
            raise ValueError(
                f"{name} は線数 {count} と同じ長さが必要です: {len(items)}"
            )
        return tuple(items)
    return (cast("T", value),) * count
