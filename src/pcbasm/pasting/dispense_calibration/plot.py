"""吐出量の線形性検証の図（指令量 vs 実塗布量、効率 vs 指令量）."""

from __future__ import annotations

from pathlib import Path

import matplotlib.pyplot as plt

from pcbasm.pasting.dispense_calibration.linearity import LinearityResult
from pcbasm.plotting import save_png


def render_linearity(result: LinearityResult, title: str, output_path: Path) -> None:
    """指令量 vs 実塗布量（左）と、効率 vs 指令量（右、対数軸）を PNG 保存する.

    左は y = x（指令どおり）と、原点を通る比例・一次式のあてはめを重ねる。
    比例の仮定が成り立てば点は原点を通る直線に乗り、右の効率は水準に依らず一定になる。
    """
    commanded = [m.amount_ul for m in result.measurements]
    measured = [m.measured_ul_per_dot for m in result.measurements]
    efficiency = [m.efficiency for m in result.measurements]

    fig, (left, right) = plt.subplots(1, 2, figsize=(12.0, 5.0))

    limit = max([*commanded, *measured, 0.0]) * 1.1 or 1.0
    left.plot(
        [0.0, limit], [0.0, limit], color="tab:gray", linestyle="--", label="y = x"
    )
    if (slope := result.proportional_slope) is not None:
        left.plot(
            [0.0, limit],
            [0.0, slope * limit],
            color="tab:orange",
            linewidth=1.0,
            label=f"proportional: y = {slope:.3f} x",
        )
    if (fit := result.affine_fit) is not None:
        a, b = fit
        left.plot(
            [0.0, limit],
            [b, a * limit + b],
            color="tab:green",
            linewidth=1.0,
            label=f"affine: y = {a:.3f} x {b:+.4f}",
        )
    left.plot(commanded, measured, "o-", color="tab:blue", label="measured")
    left.set_xlabel("Commanded volume per dot [uL]")
    left.set_ylabel("Measured volume per dot [uL]")
    left.set_xlim(0.0, limit)
    left.set_ylim(0.0, limit)
    left.grid(True, alpha=0.3)
    left.legend(loc="upper left", fontsize=9)

    right.axhline(1.0, color="tab:gray", linestyle="--", label="commanded")
    right.plot(commanded, efficiency, "o-", color="tab:blue", label="measured")
    if commanded:
        right.set_xscale("log")
    right.set_xlabel("Commanded volume per dot [uL]")
    right.set_ylabel("Efficiency (measured / commanded)")
    right.set_ylim(bottom=0.0)
    right.grid(True, which="both", alpha=0.3)
    right.legend(loc="lower right", fontsize=9)

    fig.suptitle(f"{title} (rotations_per_ul = {result.rotations_per_ul:.4g} rev/uL)")
    save_png(fig, output_path)
