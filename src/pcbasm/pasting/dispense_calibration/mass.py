"""質量 → rotations_per_ul（ローディングページの質量キャリブ）と、線の面積換算.

HAL には触れない純粋な算出のみ。線の塗布面積はスロット（stadium）近似で統一する（:func:`slot_area`）。
"""

import math
import statistics
from typing import Self

import attrs

from pcbasm.validators import is_finite_number


@attrs.frozen
class FlowCalibration:
    """N 回転分のペーストを計量した質量と密度から ``rotations_per_ul`` を算出する.

    同一 ``rotations`` で複数回計測した場合は質量の平均を使う（質量は直接計測量なので、
    非線形な ``rotations_per_ul`` を平均するより素直）。

        volume_ul = mean_mass_mg / density_mg_per_ul
        rotations_per_ul = rotations / volume_ul

    Attributes:
        rotations: 各計測で実行した回転数 [rev]
        masses_mg: 各計測で得られたペースト質量 [mg]（1 要素以上）
        density_mg_per_ul: はんだペースト密度 [mg/μL]
    """

    rotations: float = attrs.field(validator=attrs.validators.gt(0.0))
    masses_mg: tuple[float, ...] = attrs.field(
        converter=tuple,
        validator=attrs.validators.and_(
            attrs.validators.min_len(1),
            attrs.validators.deep_iterable(attrs.validators.gt(0.0)),
        ),
    )
    density_mg_per_ul: float = attrs.field(validator=attrs.validators.gt(0.0))

    @property
    def mean_mass_mg(self) -> float:
        """各計測質量の平均 [mg]."""
        return statistics.mean(self.masses_mg)

    @property
    def volume_ul(self) -> float:
        """平均質量と密度から算出した体積 [μL]."""
        return self.mean_mass_mg / self.density_mg_per_ul

    @property
    def rotations_per_ul(self) -> float:
        """1μL あたりの回転数 [rev/μL]."""
        return self.rotations / self.volume_ul

    def dispense_rate_for(self, rotation_rate: float) -> float:
        """回転速度 [rev/sec] を吐出レート [μL/sec] に変換する."""
        return rotation_rate / self.rotations_per_ul

    def dispense_accel_for(self, rotation_accel: float) -> float:
        """回転加速度 [rev/sec²] を吐出加速度 [μL/sec²] に変換する."""
        return rotation_accel / self.rotations_per_ul


@attrs.frozen
class MassFlowEstimate:
    """部分入力を許す質量キャリブレーションの見積り（導出不能の値は ``None``）.

    Attributes:
        volume_ul: 計測質量から算出した体積 [μL]
        rotations_per_ul: 1μL あたりの回転数 [rev/μL]
        max_dispense_rate: 回転速度を変換した吐出レート [μL/sec]
        dispense_accel: 回転加速度を変換した吐出加速度 [μL/sec²]
    """

    volume_ul: float | None
    rotations_per_ul: float | None
    max_dispense_rate: float | None
    dispense_accel: float | None

    @classmethod
    def estimate(
        cls,
        *,
        mass_mg: float,
        rotations: float,
        rate: float,
        accel: float,
        density_mg_per_ul: float,
    ) -> Self:
        """質量計測の部分入力からキャリブレーション値を見積もる.

        非正・非有限の入力から導出できない値は ``None`` を返す（エラーにしない）。
        算術は :class:`FlowCalibration` へ委譲し、確定値は小数第 6 位へ丸める。
        桁あふれや丸めにより有限の正値として表せない結果も ``None`` にする。

        Args:
            mass_mg: 計測されたペースト質量 [mg]
            rotations: キャリブレーションに使った実効回転数 [rev]
            rate: 回転速度 [rev/sec]
            accel: 回転加速度 [rev/sec²]
            density_mg_per_ul: はんだペースト密度 [mg/μL]
        """
        if not _positive_finite(mass_mg) or not _positive_finite(density_mg_per_ul):
            return cls(None, None, None, None)
        volume_ul = mass_mg / density_mg_per_ul
        if not _positive_finite(volume_ul):
            return cls(None, None, None, None)
        if not _positive_finite(rotations):
            return cls(_rounded_positive(volume_ul), None, None, None)
        calib = FlowCalibration(
            rotations=rotations,
            masses_mg=(mass_mg,),
            density_mg_per_ul=density_mg_per_ul,
        )
        rotations_per_ul = calib.rotations_per_ul
        if not _positive_finite(rotations_per_ul):
            return cls(_rounded_positive(volume_ul), None, None, None)
        return cls(
            volume_ul=_rounded_positive(volume_ul),
            rotations_per_ul=_rounded_positive(rotations_per_ul),
            max_dispense_rate=(
                _rounded_positive(calib.dispense_rate_for(rate))
                if _positive_finite(rate)
                else None
            ),
            dispense_accel=(
                _rounded_positive(calib.dispense_accel_for(accel))
                if _positive_finite(accel)
                else None
            ),
        )


def _positive_finite(value: float) -> bool:
    return is_finite_number(value) and value > 0


def _rounded_positive(value: float) -> float | None:
    if not _positive_finite(value):
        return None
    rounded = round(value, 6)
    return rounded if rounded > 0 else None


def slot_area(length: float, bead_width: float) -> float:
    """線の塗布面積をスロット（stadium）近似で算出する [mm²].

    長方形（``length × bead_width``）に両端の半円キャップ（合計 1 円）を加える。
    キャリブ線（~10mm）の端キャップ寄与（数%）を長方形近似で無視しないための統一式。

    Args:
        length: 線の長さ [mm]
        bead_width: ビード幅 [mm]（= ``nozzle_diameter × bead_width_factor``）
    """
    return length * bead_width + math.pi * (bead_width / 2.0) ** 2


def area_equivalent_amount_ul(
    line_length: float, bead_width: float, ul_per_mm2: float
) -> float:
    """1 線に塗る実塗布同等の量 [μL]（面積換算）.

    Args:
        line_length: 線の長さ [mm]
        bead_width: ビード幅 [mm]
        ul_per_mm2: 単位面積あたりの塗布量 [μL/mm²]
    """
    return ul_per_mm2 * slot_area(line_length, bead_width)
