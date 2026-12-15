"""吐出量の校正の図（指令量 vs 実塗布量）."""

from __future__ import annotations

from pathlib import Path

import matplotlib.pyplot as plt

from pcbasm.pasting.dispense_calibration.dots import DispenseFit, Weighing
from pcbasm.plotting import save_png


def render_weighing(
    weighing: Weighing, fit: DispenseFit | None, title: str, output_path: Path
) -> None:
    """指令量/点 vs 実塗布量/点を PNG 保存する.

    大小 2 点の計量値に、y = x（指令どおり）と、あてはめた直線を重ねる。

    反映後に直線が y = x に重なれば収束している。
    """
    commanded = [weighing.small_amount, weighing.large_amount]
    measured = [weighing.small_ul_per_dot, weighing.large_ul_per_dot]

    fig, ax = plt.subplots(figsize=(6.0, 5.0))
    limit = max([*commanded, *measured, 0.0]) * 1.1 or 1.0
    ax.plot([0.0, limit], [0.0, limit], color="tab:gray", linestyle="--", label="y = x")
    if fit is not None:
        xs = [0.0, weighing.dispense_offset_ul, limit]
        ax.plot(
            xs,
            [fit.actual_ul(x) for x in xs],
            color="tab:green",
            linewidth=1.0,
            label=f"fit: G = {fit.gain:.3f}, c = {fit.offset_ul:+.4f} uL",
        )
    ax.plot(commanded, measured, "o", color="tab:blue", label="measured")
    ax.set_xlabel("Commanded volume per dot [uL]")
    ax.set_ylabel("Measured volume per dot [uL]")
    ax.set_xlim(0.0, limit)
    ax.grid(True, alpha=0.3)
    ax.legend(loc="upper left", fontsize=9)
    fig.suptitle(
        f"{title} (rotations_per_ul = {weighing.rotations_per_ul:.4g} rev/uL, "
        f"c0 = {weighing.dispense_offset_ul:+.4f} uL)"
    )
    save_png(fig, output_path)
