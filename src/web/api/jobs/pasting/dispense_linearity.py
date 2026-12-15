"""吐出量の線形性検証ジョブ（指令量の水準ごとに点を大量に打って計量する）.

水準・点数・あてはめ・図は :mod:`pcbasm.pasting.dispense_calibration.linearity` と
:mod:`~pcbasm.pasting.dispense_calibration.plot` に置き、ここは prompt / 進捗 / 中断と成果物の出力だけを担う。
"""

from __future__ import annotations

from pcbasm.pasting.dispense_calibration.linearity import (
    SPACINGS,
    LinearityLevel,
    LinearityMeasurement,
    LinearityParams,
    LinearityResult,
    plan_linearity,
)
from pcbasm.pasting.dispense_calibration.plot import render_linearity
from pcbasm.pasting.dispense_calibration.procedure import FlowCalibrationProcedure
from pcbasm.pasting.plate import CopperPlate, write_rect_board
from web.api.jobs.runtime.catalog import (
    JobCatalog,
    JobDefinition,
    ParamGroup,
    ParamSpec,
)
from web.api.jobs.runtime.context import JobContext
from web.api.jobs.runtime.record import JobResult
from web.api.jobs.steps import (
    LOADING_STAGE,
    LoadingPanel,
    loading_loop,
    setup_paste_session,
)

_DEFAULTS = LinearityParams()
_PLATE = ParamGroup("銅板")
_LEVELS = ParamGroup("指令量の水準")
_DOTS = ParamGroup("1 水準の点数（目標質量から自動）")

_PLOT = "dispense_linearity.png"
_CSV = "dispense_linearity.csv"


def register(catalog: JobCatalog) -> None:
    params = (
        ParamSpec(
            "board_width",
            "銅板幅",
            "float",
            _DEFAULTS.board_width,
            unit="mm",
            group=_PLATE,
        ),
        ParamSpec(
            "board_height",
            "銅板高さ",
            "float",
            _DEFAULTS.board_height,
            unit="mm",
            group=_PLATE,
        ),
        ParamSpec(
            "dot_pitch",
            "点の間隔",
            "float",
            _DEFAULTS.dot_pitch,
            unit="mm",
            minimum=0.1,
            group=_PLATE,
        ),
        ParamSpec(
            "removal_z_offset",
            "計量退避 Z オフセット",
            "float",
            _DEFAULTS.removal_z_offset,
            unit="mm",
            minimum=0.0,
            group=_PLATE,
        ),
        ParamSpec(
            "amount_min",
            "1 点の指令量 最小",
            "float",
            _DEFAULTS.amount_min,
            unit="uL",
            group=_LEVELS,
        ),
        ParamSpec(
            "amount_max",
            "1 点の指令量 最大",
            "float",
            _DEFAULTS.amount_max,
            unit="uL",
            group=_LEVELS,
        ),
        ParamSpec(
            "divisions",
            "水準数",
            "int",
            _DEFAULTS.divisions,
            minimum=1,
            group=_LEVELS,
        ),
        ParamSpec(
            "spacing",
            "水準の間隔",
            "choice",
            _DEFAULTS.spacing,
            choices=SPACINGS,
            help="log は微小量側を密に取る",
            group=_LEVELS,
        ),
        ParamSpec(
            "target_mass_mg",
            "目標質量",
            "float",
            _DEFAULTS.target_mass_mg,
            unit="mg",
            help="点数 = 目標質量 ÷ (指令量 × 密度) の切り上げ",
            group=_DOTS,
        ),
        ParamSpec(
            "min_dots",
            "点数の下限",
            "int",
            _DEFAULTS.min_dots,
            minimum=1,
            group=_DOTS,
        ),
        ParamSpec(
            "max_dots",
            "点数の上限",
            "int",
            _DEFAULTS.max_dots,
            minimum=1,
            group=_DOTS,
        ),
    )
    catalog.register(
        JobDefinition(
            name="dispense_linearity",
            label="吐出量の線形性検証",
            run=_run_dispense_linearity,
            params=params,
            requires_pcb=False,
            uses_machine=True,
            accepts_commands=True,
            persisted_params=tuple(spec.name for spec in params),
            loading=LoadingPanel(amount="amount_max", stages=(LOADING_STAGE,)),
        )
    )


def _run_dispense_linearity(ctx: JobContext) -> JobResult:
    """銅板に指令量の水準ごとの点を打って計量し、指令量 vs 実塗布量の図を出す.

    水準ごとに「タール確認 → 点を打つ → 退避 → 質量入力」を繰り返す。

    タール確認や質量入力を中止すると、以降の水準を打ち切って測れた分で図を出す。

    図と CSV は水準ごとに描き直すので、途中でもログのリンクから見られる。
    """
    params = LinearityParams.from_mapping(ctx.params)
    density = ctx.solder.paste_density
    levels, message = plan_linearity(params, density=density)
    if levels is None:
        raise ValueError(message)
    ctx.log(
        f"ペースト密度（machine.toml の solder.paste_density）= {density:.3f} mg/uL"
    )
    for level in levels:
        ctx.log(
            f"水準 {level.index + 1}: {level.amount_ul:.4f} uL × {level.dot_count} 点"
        )

    width, height = params.board_width, params.board_height
    with ctx.open_camera() as camera:
        board = write_rect_board(
            ctx.artifacts_dir
            / f"dispense_linearity_rect_{width:g}x{height:g}.kicad_pcb",
            width,
            height,
        )
        session = setup_paste_session(ctx, camera, board=board)
        ctx.progress("高さ計測")
        with FlowCalibrationProcedure(CopperPlate.measure(session)) as procedure:
            ctx.log("ヘッドを Z=0 に上げます。プライム/ふき取りをしてください")
            procedure.move_to_loading_z()
            loading_loop(ctx, session.klipper, session.stage, procedure.applicator)
            procedure.applicator.retract()
            result = _measure_levels(ctx, procedure, params, levels, density)

    if not result.measurements:
        return JobResult(summary="計量した水準がありません")
    return JobResult(
        summary=_summary(result),
        artifacts=(
            ctx.artifact("指令量 vs 実塗布量", _PLOT, "image"),
            ctx.artifact("計量結果 CSV", _CSV, "file"),
        ),
    )


def _measure_levels(
    ctx: JobContext,
    procedure: FlowCalibrationProcedure,
    params: LinearityParams,
    levels: tuple[LinearityLevel, ...],
    density: float,
) -> LinearityResult:
    """水準ごとに点を打って計量する（中止した水準以降は打ち切る）."""
    result = LinearityResult(
        measurements=(), rotations_per_ul=procedure.rotations_per_ul
    )
    for level in levels:
        position = f"[{level.index + 1}/{len(levels)}]"
        if not ctx.confirm(
            f"{position} 基板を電子天秤に載せてタール（ゼロ）し、基板を装置へ戻してから"
            f"続行を押してください。続行すると {level.amount_ul:.4f} uL × "
            f"{level.dot_count} 点を打ちます。中止すると測れた水準までで図を出します"
        ):
            break

        def checkpoint(index: int, level: LinearityLevel = level) -> None:
            ctx.checkpoint()
            ctx.progress(
                f"{position} {level.amount_ul:.4f} uL の点塗布",
                100.0 * index / level.dot_count,
            )

        procedure.deposit_dots(
            level.points, amount_ul=level.amount_ul, checkpoint=checkpoint
        )
        ctx.log(
            f"ヘッドを退避 Z={procedure.removal_z(params.removal_z_offset):.3f} へ"
            "移動します。基板を取り出して計量してください"
        )
        procedure.move_to_removal_z(params.removal_z_offset)
        mass = ctx.ask_positive(
            f"{position} {level.dot_count} 点の合計質量 (mg) を入力"
            f"（指令 {level.amount_ul * level.dot_count:.4f} uL = "
            f"{level.amount_ul * level.dot_count * density:.3f} mg 相当）",
            cancel_label="打ち切る",
        )
        if mass is None:
            break
        measurement = LinearityMeasurement(
            amount_ul=level.amount_ul,
            dot_count=level.dot_count,
            mass_mg=mass,
            density_mg_per_ul=density,
        )
        ctx.log(
            f"{position} 指令 {measurement.amount_ul:.4f} uL/点 → 実測 "
            f"{measurement.measured_ul_per_dot:.4f} uL/点（効率 "
            f"{measurement.efficiency:.3f}）"
        )
        result = LinearityResult(
            measurements=(*result.measurements, measurement),
            rotations_per_ul=result.rotations_per_ul,
        )
        _write_outputs(ctx, result, first=len(result.measurements) == 1)
    return result


def _write_outputs(ctx: JobContext, result: LinearityResult, *, first: bool) -> None:
    """図と CSV を描き直す（初回だけリンクを log する）."""
    render_linearity(result, "Dispense linearity", ctx.artifacts_dir / _PLOT)
    result.write_csv(ctx.artifacts_dir / _CSV)
    if first:
        ctx.log(f"図: /artifacts/{ctx.artifacts_dir.name}/{_PLOT}（水準ごとに更新）")


def _summary(result: LinearityResult) -> str:
    parts = [f"{len(result.measurements)} 水準を計量"]
    if (slope := result.proportional_slope) is not None:
        parts.append(f"比例 実塗布 = {slope:.3f} × 指令")
    if (fit := result.affine_fit) is not None:
        parts.append(f"一次 実塗布 = {fit[0]:.3f} × 指令 {fit[1]:+.4f} uL")
    return " / ".join(parts)
