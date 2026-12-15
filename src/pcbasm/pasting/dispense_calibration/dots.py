"""吐出量の校正: 大小 2 種の点の計画と、累計 2 回の計量からのあてはめ.

実塗布量は押し出し量に線形で、1 回の吐出ごとに ``V = G × 押し出し量 + c`` と書ける。
``G`` は rotations_per_ul の誤差、``c`` は ``dispense_offset_ul``。
押し出し量は ``max(指令量 − c0, 0)``（c0 は点を打ったときの dispense_offset_ul）。

大きい点 N_L 個を打って計量（M1）、続けて小さい点 N_S 個を打って累計を計量（M2）すれば、
2 つの 1 点あたり体積から ``G`` と ``c`` が求まる。HAL には触れない純粋な算出のみ。
"""

from __future__ import annotations

import csv
import math
from collections.abc import Sequence
from pathlib import Path
from typing import Self

import attrs

from pcbasm.geometry import Point2d
from pcbasm.pasting.dispense_calibration.params import DispenseCalibrationParams

# 収束の目安: 傾き G が 1 から、ずれ c が c0 からこれ以内なら、反映しても値がほぼ動かない
GAIN_TOLERANCE = 0.02
OFFSET_TOLERANCE_UL = 0.002


@attrs.frozen
class DotSet:
    """同じ指令量・塗布高さで打つ点の集まり.

    Attributes:
        amount_ul: 1 点あたりの指令量 [uL]
        paste_height: 塗布高さ [mm]
        points: 点の位置（board 座標）
    """

    amount_ul: float
    paste_height: float
    points: tuple[Point2d, ...]

    @property
    def dot_count(self) -> int:
        """点の数."""
        return len(self.points)


@attrs.frozen
class DotPlan:
    """大小 2 種の点の計画（格子の先頭から大きい点、続けて小さい点）."""

    large: DotSet
    small: DotSet


def plan_dots(
    params: DispenseCalibrationParams,
) -> tuple[DotPlan | None, str | None]:
    """大小の点を格子へ割り当てる.

    Returns:
        ``(plan, None)`` または ``(None, 理由)``（量・高さ・間隔・寸法が不正 / 点が格子に収まらない）
    """
    if params.large_amount <= 0.0 or params.small_amount <= 0.0:
        return None, "指令量は 0 より大きくしてください"
    if params.large_amount <= params.small_amount:
        return None, "大きい点の指令量は小さい点より大きくしてください"
    if params.large_paste_height <= 0.0 or params.small_paste_height <= 0.0:
        return None, "塗布高さは 0 より大きくしてください"
    if params.dot_pitch <= 0.0:
        return None, "点の間隔は 0 より大きくしてください"
    if params.board_width <= 0.0 or params.board_height <= 0.0:
        return None, "銅板の寸法は 0 より大きくしてください"
    grid = params.grid
    total = params.large_dot_count + params.small_dot_count
    if total > grid.capacity:
        return (
            None,
            f"点 {total} 個は銅板の描画領域に収まりません（最大 {grid.capacity} 個）。"
            "点数・点の間隔・銅板の寸法を調整してください",
        )
    large_count = params.large_dot_count
    return (
        DotPlan(
            large=DotSet(
                amount_ul=params.large_amount,
                paste_height=params.large_paste_height,
                points=tuple(grid.point(i) for i in range(large_count)),
            ),
            small=DotSet(
                amount_ul=params.small_amount,
                paste_height=params.small_paste_height,
                points=tuple(grid.point(i) for i in range(large_count, total)),
            ),
        ),
        None,
    )


@attrs.frozen
class Weighing:
    """1 ラウンドの計量（大きい点の質量 M1 と、大小を合わせた累計質量 M2）.

    Attributes:
        large_amount: 大きい点の指令量 [uL/点]
        large_dot_count: 大きい点の数
        small_amount: 小さい点の指令量 [uL/点]
        small_dot_count: 小さい点の数
        large_mass_mg: 大きい点の質量 M1 [mg]
        total_mass_mg: 大小を合わせた累計質量 M2 [mg]
        density_mg_per_ul: はんだペースト密度 [mg/uL]
        rotations_per_ul: 点を打ったときの rotations_per_ul [rev/uL]
        dispense_offset_ul: 点を打ったときの dispense_offset_ul [uL]
    """

    large_amount: float
    large_dot_count: int = attrs.field(validator=attrs.validators.ge(1))
    small_amount: float
    small_dot_count: int = attrs.field(validator=attrs.validators.ge(1))
    large_mass_mg: float = attrs.field(validator=attrs.validators.ge(0.0))
    total_mass_mg: float = attrs.field(validator=attrs.validators.ge(0.0))
    density_mg_per_ul: float = attrs.field(validator=attrs.validators.gt(0.0))
    rotations_per_ul: float = attrs.field(validator=attrs.validators.gt(0.0))
    dispense_offset_ul: float

    @classmethod
    def from_plan(
        cls,
        plan: DotPlan,
        *,
        large_mass_mg: float,
        total_mass_mg: float,
        density_mg_per_ul: float,
        rotations_per_ul: float,
        dispense_offset_ul: float,
    ) -> Self:
        """計画の量と点数に、計量値と打ったときの設定を添えて作る."""
        return cls(
            large_amount=plan.large.amount_ul,
            large_dot_count=plan.large.dot_count,
            small_amount=plan.small.amount_ul,
            small_dot_count=plan.small.dot_count,
            large_mass_mg=large_mass_mg,
            total_mass_mg=total_mass_mg,
            density_mg_per_ul=density_mg_per_ul,
            rotations_per_ul=rotations_per_ul,
            dispense_offset_ul=dispense_offset_ul,
        )

    @property
    def large_pushed_ul(self) -> float:
        """大きい点 1 点の押し出し量 [uL]（指令量 − c0、0 で切る）."""
        return max(self.large_amount - self.dispense_offset_ul, 0.0)

    @property
    def small_pushed_ul(self) -> float:
        """小さい点 1 点の押し出し量 [uL]（指令量 − c0、0 で切る）."""
        return max(self.small_amount - self.dispense_offset_ul, 0.0)

    @property
    def large_ul_per_dot(self) -> float:
        """大きい点 1 点あたりの実塗布量 [uL]."""
        return self.large_mass_mg / self.density_mg_per_ul / self.large_dot_count

    @property
    def small_ul_per_dot(self) -> float:
        """小さい点 1 点あたりの実塗布量 [uL]（累計から大きい点を引く）."""
        return (
            (self.total_mass_mg - self.large_mass_mg)
            / self.density_mg_per_ul
            / self.small_dot_count
        )


@attrs.frozen
class DispenseFit:
    """あてはめ ``V = gain × 押し出し量 + offset_ul`` の結果.

    Attributes:
        gain: 傾き G（1 より大きいと指令より多く出ている）
        offset_ul: 1 回の吐出ごとに乗る実塗布量 c [uL]
        previous_rotations_per_ul: 点を打ったときの rotations_per_ul [rev/uL]
        previous_dispense_offset_ul: 点を打ったときの dispense_offset_ul [uL]
    """

    gain: float
    offset_ul: float
    previous_rotations_per_ul: float
    previous_dispense_offset_ul: float

    @property
    def rotations_per_ul(self) -> float:
        """実塗布量 = 指令量にする rotations_per_ul [rev/uL]."""
        return self.previous_rotations_per_ul / self.gain

    @property
    def dispense_offset_ul(self) -> float:
        """実塗布量 = 指令量にする dispense_offset_ul [uL]."""
        return self.offset_ul

    def actual_ul(self, amount_ul: float) -> float:
        """指令量 ``amount_ul`` を打ったときの実塗布量 [uL/点]（点を打ったときの設定で）."""
        pushed = max(amount_ul - self.previous_dispense_offset_ul, 0.0)
        return self.gain * pushed + self.offset_ul

    def converged(
        self,
        *,
        gain_tolerance: float = GAIN_TOLERANCE,
        offset_tolerance_ul: float = OFFSET_TOLERANCE_UL,
    ) -> bool:
        """傾きが 1 から、ずれが前回の設定から、それぞれ許容内か."""
        return (
            abs(self.gain - 1.0) <= gain_tolerance
            and abs(self.offset_ul - self.previous_dispense_offset_ul)
            <= offset_tolerance_ul
        )


def fit_dispense(weighing: Weighing) -> tuple[DispenseFit | None, str | None]:
    """大小 2 点の体積から ``G`` と ``c`` を求める.

    ``G = (y_L − y_S) / (p_L − p_S)``、``c = y_S − G × p_S``。

    Returns:
        ``(fit, None)`` または ``(None, 理由)``（入力が不正 / 傾きが正でない）
    """
    w = weighing
    if w.large_amount <= w.small_amount:
        return None, "大きい点の指令量は小さい点より大きくしてください"
    if w.total_mass_mg <= w.large_mass_mg:
        return None, "累計質量は大きい点の質量より大きくしてください"
    pushed_gap = w.large_pushed_ul - w.small_pushed_ul
    if pushed_gap == 0.0:
        return (
            None,
            "dispense_offset_ul が指令量以上のため、どちらの点も押し出し量が 0 です。"
            "dispense_offset_ul を下げるか指令量を上げてください",
        )
    gain = (w.large_ul_per_dot - w.small_ul_per_dot) / pushed_gap
    if not math.isfinite(gain) or gain <= 0.0:
        return (
            None,
            f"傾き G = {gain:.4g} が正になりません。"
            "計量値か点の打ち方（位置・高さ）を確かめてください",
        )
    if not math.isfinite(w.rotations_per_ul / gain):
        return None, "新しい rotations_per_ul が有限になりません"
    return (
        DispenseFit(
            gain=gain,
            offset_ul=w.small_ul_per_dot - gain * w.small_pushed_ul,
            previous_rotations_per_ul=w.rotations_per_ul,
            previous_dispense_offset_ul=w.dispense_offset_ul,
        ),
        None,
    )


def write_weighings_csv(path: Path, weighings: Sequence[Weighing]) -> None:
    """ラウンドごとの計量結果を 1 行ずつ CSV へ書く（あてはめできない行は最後の 4 列を空にする）."""
    with path.open("w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(
            (
                "round",
                "rotations_per_ul",
                "dispense_offset_ul",
                "large_amount_ul",
                "large_dot_count",
                "large_mass_mg",
                "large_ul_per_dot",
                "small_amount_ul",
                "small_dot_count",
                "total_mass_mg",
                "small_ul_per_dot",
                "gain",
                "offset_ul",
                "new_rotations_per_ul",
                "new_dispense_offset_ul",
            )
        )
        for number, w in enumerate(weighings, start=1):
            fit, _ = fit_dispense(w)
            result = (
                ("", "", "", "")
                if fit is None
                else (
                    f"{fit.gain:.6g}",
                    f"{fit.offset_ul:.6g}",
                    f"{fit.rotations_per_ul:.6g}",
                    f"{fit.dispense_offset_ul:.6g}",
                )
            )
            writer.writerow(
                (
                    number,
                    f"{w.rotations_per_ul:.6g}",
                    f"{w.dispense_offset_ul:.6g}",
                    f"{w.large_amount:.6g}",
                    w.large_dot_count,
                    f"{w.large_mass_mg:.6g}",
                    f"{w.large_ul_per_dot:.6g}",
                    f"{w.small_amount:.6g}",
                    w.small_dot_count,
                    f"{w.total_mass_mg:.6g}",
                    f"{w.small_ul_per_dot:.6g}",
                    *result,
                )
            )
