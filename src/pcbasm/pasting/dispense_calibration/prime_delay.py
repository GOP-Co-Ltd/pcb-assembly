"""出始めの遅れ（``prime_extra_delay``）の掃引計画.

prime してからノズルの先にペーストが出てくるまでには遅れがある。``prime_extra_delay`` は、
その間ヘッドを線の始点に留めて押し出し続ける時間である。短いと始点が欠け、長いと始点が盛り上がる。

delay を少しずつ変えた線を並べて引き、始点が盛り上がり始める手前の delay を目視で選ぶ。
HAL には触れない純粋な計画のみ。線を引いて選ばせる手順は web ジョブ ``prime_delay_calibration`` が担う。
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any, Self

import attrs

from pcbasm.geometry import Point2d
from pcbasm.pasting.dispense_calibration.layout import LineLayout
from pcbasm.pasting.dispense_calibration.mass import area_equivalent_amount_ul
from pcbasm.pasting.dispense_calibration.params import LAYOUT_MARGIN_MM

# 刻みの個数を数えるとき、ちょうど割り切れる範囲が浮動小数点誤差で 1 点失われないための許容
_STEP_EPSILON = 1e-9
# 列の値を丸める桁（ログと選択肢に出す値に浮動小数点誤差を残さない）
_DIGITS = 6
# PrimeDelayParams の属性名とフォームのキーが同じもの
_FIELDS = (
    "board_width",
    "board_height",
    "removal_z_offset",
    "delay_min",
    "delay_max",
    "delay_step",
    "delay_line_length",
    "delay_row_pitch",
)


def delay_schedule(minimum: float, maximum: float, step: float) -> tuple[float, ...]:
    """``minimum`` から ``maximum`` まで ``step`` 刻みの昇順列（端点含む）.

    Args:
        minimum: 最小値（0 以上）
        maximum: 最大値（``minimum`` 以上）
        step: 刻み（0 より大きい）

    Returns:
        昇順の列。入力不正なら空。
    """
    if minimum < 0.0 or maximum < minimum or step <= 0.0:
        return ()
    count = math.floor((maximum - minimum) / step + _STEP_EPSILON) + 1
    return tuple(round(minimum + step * i, _DIGITS) for i in range(count))


@attrs.frozen
class PrimeDelayParams:
    """出始めの遅れの掃引パラメータ（web ジョブの既定値の唯一の出典）.

    Attributes:
        board_width: 銅板幅 [mm]
        board_height: 銅板高さ [mm]
        removal_z_offset: 計量退避 Z オフセット [mm]（z_max から引く量。0 で全退避）
        delay_min: delay の最小 [sec]
        delay_max: delay の最大 [sec]
        delay_step: delay の刻み [sec]
        delay_line_length: 線の長さ [mm]
        delay_row_pitch: 線の段ずらし間隔 [mm]
    """

    board_width: float = 40.0
    board_height: float = 40.0
    removal_z_offset: float = 0.0
    delay_min: float = 0.0
    delay_max: float = 0.3
    delay_step: float = 0.01
    delay_line_length: float = 5.0
    delay_row_pitch: float = 2.0

    @classmethod
    def from_mapping(cls, values: Mapping[str, Any]) -> Self:
        """ジョブの ``ctx.params`` から自分のキーだけを読む（欠落キーは既定値）."""
        return cls(**{name: float(values[name]) for name in _FIELDS if name in values})

    @property
    def delays(self) -> tuple[float, ...]:
        """掃引する delay の列 [sec]（入力不正なら空）."""
        return delay_schedule(self.delay_min, self.delay_max, self.delay_step)

    def line_layout(self, line_count: int) -> LineLayout:
        """``line_count`` 本の段ずらしレイアウト."""
        return LineLayout(
            line_length=self.delay_line_length,
            line_count=line_count,
            row_pitch=self.delay_row_pitch,
            board_width=self.board_width,
            board_height=self.board_height,
            margin=LAYOUT_MARGIN_MM,
        )


@attrs.frozen
class PrimeDelayPoint:
    """掃引の 1 本（専用の線位置付き）.

    Attributes:
        index: 掃引順（0 始まり。目視選択の番号）
        prime_extra_delay: この線の prime 後の追加遅延 [sec]
        start: 線の始点（board 座標）
        end: 線の終点（board 座標）
    """

    index: int
    prime_extra_delay: float
    start: Point2d
    end: Point2d

    @property
    def label(self) -> str:
        """選択肢に出す文言（``番号: delay s``）."""
        return f"{self.index}: {self.prime_extra_delay:g} s"


@attrs.frozen
class PrimeDelaySweep:
    """出始めの遅れの掃引計画.

    Attributes:
        points: delay 昇順の線
        amount_ul: 各線に塗る実塗布同等の量 [μL]（全線で同じ）
    """

    points: tuple[PrimeDelayPoint, ...]
    amount_ul: float


def plan_prime_delay_sweep(
    params: PrimeDelayParams, *, ul_per_mm2: float, bead_width: float
) -> tuple[PrimeDelaySweep | None, str | None]:
    """Delay 列と線位置を計画する（各線は実塗布同等の量で、delay だけが異なる）.

    Args:
        params: delay の範囲・線設定・銅板寸法
        ul_per_mm2: 単位面積あたりの塗布量 [μL/mm²]
        bead_width: ビード幅 [mm]

    Returns:
        ``(sweep, None)`` または ``(None, 理由)``（delay 列が空 / 線が収まらない）
    """
    delays = params.delays
    if not delays:
        return (
            None,
            "delay の列が生成できません（最小 / 最大 / 刻みを確認してください）",
        )
    layout = params.line_layout(len(delays))
    if (message := layout.validate()) is not None:
        return None, message
    return (
        PrimeDelaySweep(
            points=tuple(
                PrimeDelayPoint(
                    index=index, prime_extra_delay=delay, start=start, end=end
                )
                for index, (delay, (start, end)) in enumerate(
                    zip(delays, layout.lines, strict=True)
                )
            ),
            amount_ul=area_equivalent_amount_ul(
                params.delay_line_length, bead_width, ul_per_mm2
            ),
        ),
        None,
    )
