"""出始めの遅れの計測ジョブ（prime_extra_delay を変えた線を並べて引き、目視で選ぶ）.

prime_extra_delay を少しずつ変えた線を引き、始点が盛り上がり始める手前の番号を選ぶ。
計画は :mod:`pcbasm.pasting.dispense_calibration.prime_delay` に置き、ここは prompt / 進捗 / 中断と
設定の反映だけを担う。
"""

from __future__ import annotations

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
    LOADING_DEFAULT_AMOUNT,
    LoadingPanel,
    loading_loop,
    setup_paste_session,
)

# ParamSpec 既定値の唯一の出典（pcbasm 側）
_DEFAULTS = PrimeDelayParams()
_PLATE = ParamGroup("銅板と計量")
_DELAY = ParamGroup("prime_extra_delay の掃引")

# 設定を変えずに終える選択肢
_KEEP = "反映せず終了"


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
            "removal_z_offset",
            "計量退避 Z オフセット",
            "float",
            _DEFAULTS.removal_z_offset,
            unit="mm",
            minimum=0.0,
            group=_PLATE,
        ),
        ParamSpec(
            "loading_amount",
            "ローディング既定量",
            "float",
            LOADING_DEFAULT_AMOUNT,
            unit="uL",
            group=_PLATE,
        ),
        ParamSpec(
            "delay_min",
            "delay 最小",
            "float",
            _DEFAULTS.delay_min,
            unit="s",
            minimum=0.0,
            group=_DELAY,
        ),
        ParamSpec(
            "delay_max",
            "delay 最大",
            "float",
            _DEFAULTS.delay_max,
            unit="s",
            minimum=0.0,
            group=_DELAY,
        ),
        ParamSpec(
            "delay_step",
            "delay 刻み",
            "float",
            _DEFAULTS.delay_step,
            unit="s",
            group=_DELAY,
        ),
        ParamSpec(
            "delay_line_length",
            "線の長さ",
            "float",
            _DEFAULTS.delay_line_length,
            unit="mm",
            group=_DELAY,
        ),
        ParamSpec(
            "delay_row_pitch",
            "線の段ずらし間隔",
            "float",
            _DEFAULTS.delay_row_pitch,
            unit="mm",
            group=_DELAY,
        ),
    )
    catalog.register(
        JobDefinition(
            name="prime_delay_calibration",
            label="出始めの遅れの計測",
            run=_run_prime_delay_calibration,
            params=params,
            requires_pcb=False,
            uses_machine=True,
            accepts_commands=True,
            persisted_params=tuple(spec.name for spec in params),
            loading=LoadingPanel(amount="loading_amount"),
        )
    )


def _run_prime_delay_calibration(ctx: JobContext) -> JobResult:
    """銅板を計測してプライムし、delay を変えた線を引いて番号を選ばせる.

    計画（線が銅板に収まるか）は装置を動かす前に確かめる。
    """
    params = PrimeDelayParams.from_mapping(ctx.params)
    sweep, message = plan_prime_delay_sweep(
        params,
        ul_per_mm2=ctx.solder.defaults.ul_per_mm2,
        bead_width=ctx.solder.nozzle.diameter * ctx.solder.defaults.bead_width_factor,
    )
    if sweep is None:
        raise ValueError(message)

    width, height = params.board_width, params.board_height
    with ctx.open_camera() as camera:
        board = write_rect_board(
            ctx.artifacts_dir
            / f"prime_delay_calibration_rect_{width:g}x{height:g}.kicad_pcb",
            width,
            height,
        )
        session = setup_paste_session(ctx, camera, board=board)
        ctx.progress("高さ計測")
        with FlowCalibrationProcedure(CopperPlate.measure(session)) as procedure:
            ctx.log("ヘッドを Z=0 に上げます。プライム/ふき取りをしてください")
            procedure.move_to_loading_z()
            loading_loop(ctx, session.klipper, session.stage, procedure.applicator)
            return _measure(ctx, procedure, sweep, params)


def _measure(
    ctx: JobContext,
    procedure: FlowCalibrationProcedure,
    sweep: PrimeDelaySweep,
    params: PrimeDelayParams,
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
