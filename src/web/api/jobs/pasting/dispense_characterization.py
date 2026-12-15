"""吐出特性の計測ジョブ（線形性 / 出始めの遅れ）.

- 線形性: 指令量の水準ごとに点を大量に打って計量し、指令量 vs 実塗布量の図を出す
- 出始めの遅れ: ``prime_extra_delay`` を変えた線を並べて引き、始点が盛り上がり始める手前の値を選ぶ

計画・あてはめ・図は :mod:`pcbasm.pasting.dispense_calibration` の ``linearity`` / ``prime_delay`` /
``plot`` に置き、ここは prompt / 進捗 / 中断と成果物の出力だけを担う。
"""

from __future__ import annotations

from typing import Literal, get_args

import attrs

from pcbasm.pasting.dispense_calibration.linearity import (
    SPACINGS,
    LinearityLevel,
    LinearityMeasurement,
    LinearityParams,
    LinearityResult,
    plan_linearity,
)
from pcbasm.pasting.dispense_calibration.plot import render_linearity
from pcbasm.pasting.dispense_calibration.prime_delay import (
    PrimeDelayParams,
    PrimeDelaySweep,
    plan_prime_delay_sweep,
)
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

type Measurement = Literal["linearity", "prime_delay"]
MEASUREMENTS: tuple[Measurement, ...] = get_args(Measurement.__value__)

_LINEARITY = LinearityParams()
_PRIME_DELAY = PrimeDelayParams()
_COMMON = ParamGroup("計測と銅板")
_LEVELS = ParamGroup("線形性: 指令量の水準")
_DOTS = ParamGroup("線形性: 1 水準の点数（目標質量から自動）")
_DELAY = ParamGroup("出始めの遅れ: prime_extra_delay の掃引")

_PLOT = "dispense_linearity.png"
_CSV = "dispense_linearity.csv"
# 設定を変えずに終える選択肢と、反映する選択肢
_KEEP = "反映しない"
_APPLY = "反映する"


def register(catalog: JobCatalog) -> None:
    params = (
        ParamSpec(
            "measurement",
            "計測",
            "choice",
            MEASUREMENTS[0],
            choices=MEASUREMENTS,
            help="linearity: 点の質量で線形性 / prime_delay: 線の始点で出始めの遅れ",
            group=_COMMON,
        ),
        ParamSpec(
            "board_width",
            "銅板幅",
            "float",
            _LINEARITY.board_width,
            unit="mm",
            group=_COMMON,
        ),
        ParamSpec(
            "board_height",
            "銅板高さ",
            "float",
            _LINEARITY.board_height,
            unit="mm",
            group=_COMMON,
        ),
        ParamSpec(
            "removal_z_offset",
            "計量退避 Z オフセット",
            "float",
            _LINEARITY.removal_z_offset,
            unit="mm",
            minimum=0.0,
            group=_COMMON,
        ),
        ParamSpec(
            "dot_pitch",
            "点の間隔",
            "float",
            _LINEARITY.dot_pitch,
            unit="mm",
            minimum=0.1,
            group=_LEVELS,
        ),
        ParamSpec(
            "amount_min",
            "1 点の指令量 最小",
            "float",
            _LINEARITY.amount_min,
            unit="uL",
            group=_LEVELS,
        ),
        ParamSpec(
            "amount_max",
            "1 点の指令量 最大",
            "float",
            _LINEARITY.amount_max,
            unit="uL",
            group=_LEVELS,
        ),
        ParamSpec(
            "divisions",
            "水準数",
            "int",
            _LINEARITY.divisions,
            minimum=1,
            group=_LEVELS,
        ),
        ParamSpec(
            "spacing",
            "水準の間隔",
            "choice",
            _LINEARITY.spacing,
            choices=SPACINGS,
            help="log は微小量側を密に取る",
            group=_LEVELS,
        ),
        ParamSpec(
            "height_min",
            "塗布高さ（最小量）",
            "float",
            _LINEARITY.height_min,
            unit="mm",
            help="指令量が最小の水準を打つ高さ。間の水準は水準の間隔に沿って補間する",
            group=_LEVELS,
        ),
        ParamSpec(
            "height_max",
            "塗布高さ（最大量）",
            "float",
            _LINEARITY.height_max,
            unit="mm",
            help="指令量が最大の水準を打つ高さ",
            group=_LEVELS,
        ),
        ParamSpec(
            "target_mass_mg",
            "目標質量",
            "float",
            _LINEARITY.target_mass_mg,
            unit="mg",
            help="点数 = 目標質量 ÷ (指令量 × 密度) の切り上げ",
            group=_DOTS,
        ),
        ParamSpec(
            "min_dots",
            "点数の下限",
            "int",
            _LINEARITY.min_dots,
            minimum=1,
            group=_DOTS,
        ),
        ParamSpec(
            "max_dots",
            "点数の上限",
            "int",
            _LINEARITY.max_dots,
            minimum=1,
            group=_DOTS,
        ),
        ParamSpec(
            "delay_min",
            "delay 最小",
            "float",
            _PRIME_DELAY.delay_min,
            unit="s",
            minimum=0.0,
            group=_DELAY,
        ),
        ParamSpec(
            "delay_max",
            "delay 最大",
            "float",
            _PRIME_DELAY.delay_max,
            unit="s",
            minimum=0.0,
            group=_DELAY,
        ),
        ParamSpec(
            "delay_step",
            "delay 刻み",
            "float",
            _PRIME_DELAY.delay_step,
            unit="s",
            group=_DELAY,
        ),
        ParamSpec(
            "delay_line_length",
            "線の長さ",
            "float",
            _PRIME_DELAY.delay_line_length,
            unit="mm",
            group=_DELAY,
        ),
        ParamSpec(
            "delay_row_pitch",
            "線の段ずらし間隔",
            "float",
            _PRIME_DELAY.delay_row_pitch,
            unit="mm",
            group=_DELAY,
        ),
    )
    catalog.register(
        JobDefinition(
            name="dispense_characterization",
            label="吐出特性の計測",
            run=_run_dispense_characterization,
            params=params,
            requires_pcb=False,
            uses_machine=True,
            accepts_commands=True,
            persisted_params=tuple(spec.name for spec in params),
            loading=LoadingPanel(amount="amount_max", stages=(LOADING_STAGE,)),
        )
    )


def _run_dispense_characterization(ctx: JobContext) -> JobResult:
    """銅板を計測してプライムし、選んだ計測を行う.

    計画（点や線が銅板に収まるか）は装置を動かす前に確かめる。
    """
    linearity = LinearityParams.from_mapping(ctx.params)
    if ctx.params.get("measurement") == "prime_delay":
        sweep, message = plan_prime_delay_sweep(
            PrimeDelayParams.from_mapping(ctx.params),
            ul_per_mm2=ctx.solder.defaults.ul_per_mm2,
            bead_width=ctx.solder.nozzle.diameter
            * ctx.solder.defaults.bead_width_factor,
        )
        if sweep is None:
            raise ValueError(message)
        levels = None
    else:
        levels, message = plan_linearity(linearity, density=ctx.solder.paste_density)
        if levels is None:
            raise ValueError(message)
        sweep = None

    width, height = linearity.board_width, linearity.board_height
    with ctx.open_camera() as camera:
        board = write_rect_board(
            ctx.artifacts_dir
            / f"dispense_characterization_rect_{width:g}x{height:g}.kicad_pcb",
            width,
            height,
        )
        session = setup_paste_session(ctx, camera, board=board)
        ctx.progress("高さ計測")
        with FlowCalibrationProcedure(CopperPlate.measure(session)) as procedure:
            ctx.log("ヘッドを Z=0 に上げます。プライム/ふき取りをしてください")
            procedure.move_to_loading_z()
            loading_loop(ctx, session.klipper, session.stage, procedure.applicator)
            if sweep is not None:
                return _measure_prime_delay(ctx, procedure, sweep, linearity)
            assert levels is not None
            return _measure_linearity(ctx, procedure, linearity, levels)


def _measure_prime_delay(
    ctx: JobContext,
    procedure: FlowCalibrationProcedure,
    sweep: PrimeDelaySweep,
    params: LinearityParams,
) -> JobResult:
    """Delay を変えた線を引き、盛り上がり始める手前の番号を選ばせて machine.toml へ反映する."""
    points = sweep.points
    ctx.log(
        f"{len(points)} 本の線を {sweep.amount_ul:.4f} uL ずつ、"
        "prime_extra_delay だけを変えて引きます"
    )

    def checkpoint(index: int) -> None:
        ctx.checkpoint()
        ctx.progress("出始めの遅れ: 線引き", 100.0 * index / len(points))

    procedure.draw_lines(
        [(p.start, p.end) for p in points],
        amount_ul=sweep.amount_ul,
        prime_extra_delay=[p.prime_extra_delay for p in points],
        checkpoint=checkpoint,
    )
    procedure.move_to_removal_z(params.removal_z_offset)
    for point in points:
        ctx.log(f"番号 {point.label}")

    current = ctx.solder.defaults.prime_extra_delay
    selection = ctx.choose(
        "線の始点が盛り上がり始める手前の番号を選んでください"
        f"（現在の prime_extra_delay = {current:g} s）",
        (*(p.label for p in points), _KEEP),
        default=_KEEP,
    )
    if selection == _KEEP:
        return JobResult(summary=f"prime_extra_delay は {current:g} s のままです")
    chosen = next(p for p in points if p.label == selection).prime_extra_delay
    ctx.apply_machine_settings({"solder.defaults.prime_extra_delay": chosen})
    ctx.log(f"machine.toml へ反映しました: prime_extra_delay = {chosen:g} s")
    return JobResult(
        summary=f"prime_extra_delay = {chosen:g} s（machine.toml 反映済み、前回 {current:g} s）"
    )


def _measure_linearity(
    ctx: JobContext,
    procedure: FlowCalibrationProcedure,
    params: LinearityParams,
    levels: tuple[LinearityLevel, ...],
) -> JobResult:
    """水準ごとに点を打って計量し、指令量 vs 実塗布量の図と CSV を出す.

    水準ごとに「タール確認 → 点を打つ → 退避 → 質量入力」を繰り返す。

    タール確認や質量入力を中止すると、以降の水準を打ち切って測れた分で図を出す。

    図と CSV は水準ごとに描き直すので、途中でもログのリンクから見られる。
    """
    density = ctx.solder.paste_density
    ctx.log(
        f"ペースト密度（machine.toml の solder.paste_density）= {density:.3f} mg/uL"
    )
    for level in levels:
        ctx.log(
            f"水準 {level.index + 1}: {level.amount_ul:.4f} uL × {level.dot_count} 点"
            f"（高さ {level.paste_height:.3f} mm）"
        )
    procedure.applicator.retract()
    result = LinearityResult(
        measurements=(),
        rotations_per_ul=procedure.rotations_per_ul,
        dispense_offset_ul=ctx.solder.dispenser.dispense_offset_ul,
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
            level.points,
            amount_ul=level.amount_ul,
            paste_height=level.paste_height,
            checkpoint=checkpoint,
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
            paste_height=level.paste_height,
        )
        ctx.log(
            f"{position} 指令 {measurement.amount_ul:.4f} uL/点 → 実測 "
            f"{measurement.measured_ul_per_dot:.4f} uL/点（効率 "
            f"{measurement.efficiency:.3f}）"
        )
        result = attrs.evolve(result, measurements=(*result.measurements, measurement))
        _write_outputs(ctx, result, first=len(result.measurements) == 1)

    if not result.measurements:
        return JobResult(summary="計量した水準がありません")
    summary = _summary(result)
    if (applied := _apply_calibration(ctx, result)) is not None:
        summary += f" / {applied}"
    return JobResult(
        summary=summary,
        artifacts=(
            ctx.artifact("指令量 vs 実塗布量", _PLOT, "image"),
            ctx.artifact("計量結果 CSV", _CSV, "file"),
        ),
    )


def _apply_calibration(ctx: JobContext, result: LinearityResult) -> str | None:
    """実塗布量 = 指令量になる設定を示し、選ばれたら machine.toml へ書く（書いた内容を返す）."""
    calibration = result.calibration
    if calibration is None:
        ctx.log("一次式が求まらないため、校正値は出せません（2 水準以上が要ります）")
        return None
    values = {
        "solder.dispenser.rotations_per_ul": round(calibration.rotations_per_ul, 6),
        "solder.dispenser.dispense_offset_ul": round(calibration.dispense_offset_ul, 6),
    }
    text = (
        f"rotations_per_ul = {calibration.rotations_per_ul:.4f} rev/uL"
        f"（現在 {result.rotations_per_ul:.4f}）、dispense_offset_ul = "
        f"{calibration.dispense_offset_ul:+.4f} uL（現在 {result.dispense_offset_ul:+.4f}）"
    )
    ctx.log(f"実塗布量 = 指令量になる設定: {text}")
    if (
        ctx.choose(
            "この設定を machine.toml へ反映しますか",
            (_APPLY, _KEEP),
            default=_KEEP,
        )
        != _APPLY
    ):
        return None
    ctx.apply_machine_settings(values)
    ctx.log(f"machine.toml へ反映しました: {text}")
    return f"反映済み: {text}"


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
