"""吐出量の線形性検証（指令量ごとに点を大量に打って計量し、実塗布量と比べる）.

塗布量はスクリュー回転数に比例する（``rotations_per_ul`` 一定）と仮定して制御している。
この仮定が微小量でも成り立つかを、指令量の水準ごとに多数の点を打ち、合計質量から
1 点あたりの実塗布量を求めて確かめる。HAL には触れない純粋な算出のみ。
点を打って計量する手順は web ジョブ ``dispense_characterization`` が担う。
"""

from __future__ import annotations

import csv
import math
import statistics
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal, Self, get_args

import attrs

from pcbasm.geometry import Point2d
from pcbasm.pasting.dispense_calibration.params import LAYOUT_MARGIN_MM
from pcbasm.pasting.sweep import log_sweep_schedule, sweep_schedule

type Spacing = Literal["log", "linear"]
SPACINGS: tuple[Spacing, ...] = get_args(Spacing.__value__)

_INT_FIELDS = frozenset({"divisions", "min_dots", "max_dots"})
# 点数の切り上げで、ちょうど割り切れる値が浮動小数点誤差で 1 点増えないための許容
_CEIL_EPSILON = 1e-9
# 格子の「ちょうど収まる」寸法が浮動小数点誤差で 1 行/1 列失われないための許容
_GRID_EPSILON = 1e-9


@attrs.frozen
class LinearityParams:
    """線形性検証ジョブの入力パラメータ（web ジョブの既定値の唯一の出典）.

    Attributes:
        board_width: 銅板幅 [mm]
        board_height: 銅板高さ [mm]
        dot_pitch: 点の間隔 [mm]
        amount_min: 1 点あたりの指令量の最小 [μL]
        amount_max: 1 点あたりの指令量の最大 [μL]
        divisions: 指令量の水準数
        spacing: 水準の間隔（``log`` は微小量側を密に取る）
        height_min: 指令量が最小の水準を打つ塗布高さ [mm]（基板表面からのノズル高さ）
        height_max: 指令量が最大の水準を打つ塗布高さ [mm]。間の水準は ``spacing`` の軸で補間する
        target_mass_mg: 1 水準で打つ点の合計の目標質量 [mg]（点数の自動算出に使う）
        min_dots: 1 水準の点数の下限
        max_dots: 1 水準の点数の上限
        removal_z_offset: 計量退避 Z オフセット [mm]（z_max から引く量。0 で全退避）
    """

    board_width: float = 40.0
    board_height: float = 40.0
    dot_pitch: float = 1.5
    amount_min: float = 0.01
    amount_max: float = 0.1
    divisions: int = 5
    spacing: Spacing = attrs.field(
        default="log", validator=attrs.validators.in_(SPACINGS)
    )
    height_min: float = 0.1
    height_max: float = 0.3
    target_mass_mg: float = 3.0
    min_dots: int = 10
    max_dots: int = 200
    removal_z_offset: float = 0.0

    @classmethod
    def from_mapping(cls, values: Mapping[str, Any]) -> Self:
        """ジョブの ``ctx.params`` から読み直す.

        int 系（水準数・点数）は ``max(1, int(v))`` に正規化する。欠落キーは既定値。
        """
        kwargs: dict[str, Any] = {}
        for field in attrs.fields(cls):
            if field.name not in values:
                continue
            value = values[field.name]
            if field.name in _INT_FIELDS:
                kwargs[field.name] = max(1, int(value))
            elif field.name == "spacing":
                kwargs[field.name] = str(value)
            else:
                kwargs[field.name] = float(value)
        return cls(**kwargs)

    @property
    def amounts(self) -> tuple[float, ...]:
        """1 点あたりの指令量の水準列 [μL]（昇順。入力不正なら空）."""
        schedule = log_sweep_schedule if self.spacing == "log" else sweep_schedule
        return schedule(self.amount_min, self.amount_max, self.divisions)

    @property
    def grid(self) -> DotGrid:
        """銅板上の点格子."""
        return DotGrid(
            board_width=self.board_width,
            board_height=self.board_height,
            pitch=self.dot_pitch,
            margin=LAYOUT_MARGIN_MM,
        )


def dot_count_for(
    amount_ul: float,
    *,
    density: float,
    target_mass_mg: float,
    min_dots: int,
    max_dots: int,
) -> int:
    """合計が目標質量に届く点数（``min_dots``〜``max_dots`` に収める）.

    微小量ほど点を増やし、天秤の分解能に対する相対誤差を水準間で揃える。

    Args:
        amount_ul: 1 点あたりの指令量 [μL]
        density: はんだペースト密度 [mg/μL]
        target_mass_mg: 目標の合計質量 [mg]
        min_dots: 点数の下限
        max_dots: 点数の上限
    """
    needed = math.ceil(target_mass_mg / (amount_ul * density) - _CEIL_EPSILON)
    return min(max(needed, min_dots), max_dots)


@attrs.frozen
class DotGrid:
    """銅板の描画領域（``margin`` を除いた内側）に ``pitch`` 間隔で並べる点格子.

    点は行ごとに折り返して並べる（偶数行は X+、奇数行は X- へ進む）。移動を短くするため。

    Attributes:
        board_width: 基板の幅 [mm]
        board_height: 基板の高さ [mm]
        pitch: 点の間隔 [mm]
        margin: 基板端から描画領域までのマージン [mm]
    """

    board_width: float = attrs.field(validator=attrs.validators.gt(0.0))
    board_height: float = attrs.field(validator=attrs.validators.gt(0.0))
    pitch: float = attrs.field(validator=attrs.validators.gt(0.0))
    margin: float = attrs.field(default=0.0, validator=attrs.validators.ge(0.0))

    @property
    def columns(self) -> int:
        """1 行に並ぶ点の数."""
        return self._count(self.board_width)

    @property
    def rows(self) -> int:
        """行の数."""
        return self._count(self.board_height)

    @property
    def capacity(self) -> int:
        """格子に並ぶ点の総数."""
        return self.columns * self.rows

    def point(self, index: int) -> Point2d:
        """Index 番目（0 始まり）の点（board 座標）。範囲外は IndexError."""
        if not 0 <= index < self.capacity:
            raise IndexError(index)
        row, column = divmod(index, self.columns)
        if row % 2 == 1:
            column = self.columns - 1 - column
        return Point2d(
            self.margin + column * self.pitch, self.margin + row * self.pitch
        )

    def _count(self, length: float) -> int:
        usable = length - 2.0 * self.margin
        if usable < 0.0:
            return 0
        return int(usable / self.pitch + _GRID_EPSILON) + 1


@attrs.frozen
class LinearityLevel:
    """指令量の 1 水準（この水準で打つ点の位置付き）.

    Attributes:
        index: 水準の順番（0 始まり）
        amount_ul: 1 点あたりの指令量 [μL]
        paste_height: 塗布高さ [mm]
        points: 点の位置（board 座標）
    """

    index: int
    amount_ul: float
    paste_height: float
    points: tuple[Point2d, ...]

    @property
    def dot_count(self) -> int:
        """この水準で打つ点の数."""
        return len(self.points)


def plan_linearity(
    params: LinearityParams, *, density: float
) -> tuple[tuple[LinearityLevel, ...] | None, str | None]:
    """水準ごとの点数と塗布高さを決め、格子上の連続した点を割り当てる.

    Args:
        params: 指令量の範囲・点数の決め方・銅板寸法
        density: はんだペースト密度 [mg/μL]

    Returns:
        ``(levels, None)`` または ``(None, 理由)``（水準列が空 / 塗布高さが 0 以下 /
        点が銅板に収まらない）
    """
    amounts = params.amounts
    if not amounts:
        return (
            None,
            "指令量の水準列が生成できません（最小 / 最大 / 水準数を確認してください）",
        )
    if params.height_min <= 0.0 or params.height_max <= 0.0:
        return None, "塗布高さは 0 より大きくしてください"
    heights = _interpolate(params.height_min, params.height_max, len(amounts))
    counts = [
        dot_count_for(
            amount,
            density=density,
            target_mass_mg=params.target_mass_mg,
            min_dots=params.min_dots,
            max_dots=params.max_dots,
        )
        for amount in amounts
    ]
    grid = params.grid
    total = sum(counts)
    if total > grid.capacity:
        return (
            None,
            f"点 {total} 個は銅板の描画領域に収まりません（最大 {grid.capacity} 個）。"
            "点の間隔・目標質量・点数の上限・水準数を調整してください",
        )
    levels: list[LinearityLevel] = []
    start = 0
    for index, (amount, height, count) in enumerate(
        zip(amounts, heights, counts, strict=True)
    ):
        points = tuple(grid.point(i) for i in range(start, start + count))
        levels.append(
            LinearityLevel(
                index=index, amount_ul=amount, paste_height=height, points=points
            )
        )
        start += count
    return tuple(levels), None


def _interpolate(first: float, last: float, count: int) -> tuple[float, ...]:
    """``first`` から ``last`` まで、番号に対して等間隔な ``count`` 個の列（1 個なら ``first``）."""
    if count == 1:
        return (first,)
    step = (last - first) / (count - 1)
    return tuple(first + step * i for i in range(count))


@attrs.frozen
class LinearityMeasurement:
    """1 水準の計量結果.

    Attributes:
        amount_ul: 1 点あたりの指令量 [μL]
        dot_count: 打った点の数
        mass_mg: 全点の合計質量 [mg]
        density_mg_per_ul: はんだペースト密度 [mg/μL]
        paste_height: 点を打った塗布高さ [mm]
    """

    amount_ul: float = attrs.field(validator=attrs.validators.gt(0.0))
    dot_count: int = attrs.field(validator=attrs.validators.ge(1))
    mass_mg: float = attrs.field(validator=attrs.validators.ge(0.0))
    density_mg_per_ul: float = attrs.field(validator=attrs.validators.gt(0.0))
    paste_height: float

    @property
    def measured_ul_per_dot(self) -> float:
        """1 点あたりの実塗布量 [μL]."""
        return self.mass_mg / self.density_mg_per_ul / self.dot_count

    @property
    def efficiency(self) -> float:
        """実塗布量 / 指令量（比例の仮定どおりなら水準に依らず一定）."""
        return self.measured_ul_per_dot / self.amount_ul


@attrs.frozen
class DispenseCalibration:
    """実塗布量が指令量に一致する吐出の設定.

    Attributes:
        rotations_per_ul: 1μL あたりの回転数 [rev/μL]
        dispense_offset_ul: 1 回の吐出ごとに乗る実塗布量 [μL]
    """

    rotations_per_ul: float
    dispense_offset_ul: float


@attrs.frozen
class LinearityResult:
    """全水準の計量結果と、指令量 → 実塗布量のあてはめ.

    Attributes:
        measurements: 水準ごとの計量結果（指令量の昇順）
        rotations_per_ul: 点を打ったときの rotations_per_ul [rev/μL]
        dispense_offset_ul: 点を打ったときの 1 回の吐出のずれ [μL]（押し出す量は指令量からこれを引いた量）
    """

    measurements: tuple[LinearityMeasurement, ...] = attrs.field(converter=tuple)
    rotations_per_ul: float
    dispense_offset_ul: float = 0.0

    @property
    def proportional_slope(self) -> float | None:
        """原点を通る直線 ``実塗布 = k × 指令`` の最小二乗の傾き k（計測が無ければ None）."""
        if not self.measurements:
            return None
        xs, ys = self._xy()
        return sum(x * y for x, y in zip(xs, ys, strict=True)) / sum(x * x for x in xs)

    @property
    def affine_fit(self) -> tuple[float, float] | None:
        """一次式 ``実塗布 = a × 指令 + b`` の最小二乗の ``(a, b)``.

        切片 b が負なら、微小量ほど指令より出が落ちる（比例の仮定から外れる）。

        指令量が 2 水準以上なければ None。
        """
        xs, ys = self._xy()
        if len(set(xs)) < 2:
            return None
        slope, intercept = statistics.linear_regression(xs, ys)
        return slope, intercept

    @property
    def calibration(self) -> DispenseCalibration | None:
        """一次式のあてはめから、実塗布量 = 指令量になる設定を求める.

        押し出す量は ``指令 − c0``（c0 は点を打ったときのずれ）なので、
        ``実塗布 = a × (指令 − c0) + c`` とみると、一次式の切片 b は ``c − a × c0`` になる。
        rotations_per_ul を ``1 / a`` 倍、ずれを ``c = b + a × c0`` にすれば ``実塗布 = 指令`` になる。

        一次式が求まらない、または傾きが正でなければ None。
        """
        fit = self.affine_fit
        if fit is None or fit[0] <= 0.0:
            return None
        slope, intercept = fit
        return DispenseCalibration(
            rotations_per_ul=self.rotations_per_ul / slope,
            dispense_offset_ul=intercept + slope * self.dispense_offset_ul,
        )

    def write_csv(self, path: Path) -> None:
        """水準ごとの計量結果を CSV へ書き出す."""
        with path.open("w", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(
                (
                    "commanded_ul_per_dot",
                    "commanded_rev_per_dot",
                    "dot_count",
                    "mass_mg",
                    "measured_ul_per_dot",
                    "efficiency",
                    "paste_height_mm",
                )
            )
            for m in self.measurements:
                writer.writerow(
                    (
                        f"{m.amount_ul:.6g}",
                        f"{self._pushed_ul(m.amount_ul) * self.rotations_per_ul:.6g}",
                        m.dot_count,
                        f"{m.mass_mg:.6g}",
                        f"{m.measured_ul_per_dot:.6g}",
                        f"{m.efficiency:.6g}",
                        f"{m.paste_height:.6g}",
                    )
                )

    def _pushed_ul(self, amount_ul: float) -> float:
        return max(amount_ul - self.dispense_offset_ul, 0.0)

    def _xy(self) -> tuple[list[float], list[float]]:
        return (
            [m.amount_ul for m in self.measurements],
            [m.measured_ul_per_dot for m in self.measurements],
        )
