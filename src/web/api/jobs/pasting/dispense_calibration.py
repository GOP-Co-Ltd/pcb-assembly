"""吐出量の校正ジョブ.

大小 2 種の点を打ち、累計 2 回の計量から rotations_per_ul と dispense_offset_ul を求める。

計画・あてはめ・図・CSV・機械手順は :mod:`pcbasm.pasting.dispense_calibration` に置き、ここは
prompt / 進捗 / 中断とラウンドの流れ、成果物の出力だけを担う。
"""

from __future__ import annotations

from pcbasm.pasting.dispense_calibration.dots import (
    GAIN_TOLERANCE,
    OFFSET_TOLERANCE_UL,
    DispenseFit,
    DotPlan,
    DotSet,
    Weighing,
    fit_dispense,
    plan_dots,
    write_weighings_csv,
)
from pcbasm.pasting.dispense_calibration.params import DispenseCalibrationParams
from pcbasm.pasting.dispense_calibration.plot import render_weighing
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
_DEFAULTS = DispenseCalibrationParams()

_PLATE = ParamGroup("銅板と計量")
_LARGE = ParamGroup("大きい点")
_SMALL = ParamGroup("小さい点")

_CSV = "dispense_calibration.csv"
_APPLY_AND_REMEASURE = "反映して再計測"
_APPLY_AND_FINISH = "反映して終了"
_KEEP_AND_FINISH = "反映せず終了"
_REMEASURE = "再計測する"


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
            runtime_editable=True,
            group=_PLATE,
        ),
        # 退避 Z = max(z_min, z_max - offset)。負 offset は退避 Z がはみ出るため拒否する
        ParamSpec(
            "removal_z_offset",
            "計量退避 Z オフセット",
            "float",
            _DEFAULTS.removal_z_offset,
            unit="mm",
            minimum=0.0,
            runtime_editable=True,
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
            "large_amount",
            "1 点の指令量",
            "float",
            _DEFAULTS.large_amount,
            unit="uL",
            runtime_editable=True,
            group=_LARGE,
        ),
        ParamSpec(
            "large_dot_count",
            "点数",
            "int",
            _DEFAULTS.large_dot_count,
            unit="個",
            minimum=1,
            runtime_editable=True,
            group=_LARGE,
        ),
        ParamSpec(
            "large_paste_height",
            "塗布高さ",
            "float",
            _DEFAULTS.large_paste_height,
            unit="mm",
            runtime_editable=True,
            group=_LARGE,
        ),
        ParamSpec(
            "small_amount",
            "1 点の指令量",
            "float",
            _DEFAULTS.small_amount,
            unit="uL",
            runtime_editable=True,
            group=_SMALL,
        ),
        ParamSpec(
            "small_dot_count",
            "点数",
            "int",
            _DEFAULTS.small_dot_count,
            unit="個",
            minimum=1,
            runtime_editable=True,
            group=_SMALL,
        ),
        ParamSpec(
            "small_paste_height",
            "塗布高さ",
            "float",
            _DEFAULTS.small_paste_height,
            unit="mm",
            runtime_editable=True,
            group=_SMALL,
        ),
    )
    catalog.register(
        JobDefinition(
            name="dispense_calibration",
            label="吐出量の校正",
            run=_run_dispense_calibration,
            params=params,
            requires_pcb=False,
            uses_machine=True,
            accepts_commands=True,
            persisted_params=tuple(spec.name for spec in params),
            loading=LoadingPanel(amount="loading_amount"),
        )
    )


def _plan(
    ctx: JobContext,
) -> tuple[DispenseCalibrationParams, DotPlan | None, str | None]:
    """点の設定は実行中変更可のため、使う直前に ``ctx.params`` から読み直して計画する."""
    params = DispenseCalibrationParams.from_mapping(ctx.params)
    plan, message = plan_dots(params)
    return params, plan, message


def _run_dispense_calibration(ctx: JobContext) -> JobResult:
    """銅板を計測してプライムし、大小の点を打つ → 計量 2 回 → 反映、をラウンドとして繰り返す.

    計画（点が銅板に収まるか）は装置を動かす前に確かめる。
    """
    params, plan, message = _plan(ctx)
    if plan is None:
        raise ValueError(message)

    width, height = params.board_width, params.board_height
    with ctx.open_camera() as camera:
        board = write_rect_board(
            ctx.artifacts_dir
            / f"dispense_calibration_rect_{width:g}x{height:g}.kicad_pcb",
            width,
            height,
        )
        session = setup_paste_session(ctx, camera, board=board)
        ctx.progress("高さ計測")
        with FlowCalibrationProcedure(CopperPlate.measure(session)) as procedure:
            return _rounds(ctx, procedure)


def _rounds(ctx: JobContext, procedure: FlowCalibrationProcedure) -> JobResult:
    """ラウンドを繰り返し、結果をまとめる."""
    density = ctx.solder.paste_density
    ctx.log(
        f"ペースト密度（machine.toml の solder.paste_density）= {density:.3f} mg/uL"
    )
    weighings: list[Weighing] = []
    outcome = ""
    applied: tuple[float, float, float, float] | None = None
    number = 0
    while True:
        params, plan, message = _plan(ctx)
        if plan is None:
            ctx.log(f"点を計画できません: {message}")
            if not ctx.confirm(
                "設定を直してから続行を押してください。中止で終了します"
            ):
                outcome = "中止"
                break
            continue
        number += 1

        ctx.log("ヘッドを Z=0 に上げます。プライム/ふき取りをしてください")
        procedure.move_to_loading_z()
        loading_loop(
            ctx,
            procedure.session.klipper,
            procedure.session.stage,
            procedure.applicator,
        )
        procedure.applicator.retract()

        weighing = _weigh(ctx, procedure, params, plan, number, density)
        if weighing is None:
            outcome = f"ラウンド {number} を中止"
            break
        weighings.append(weighing)
        fit, reason = fit_dispense(weighing)
        _log_fit(ctx, weighing, fit)
        _write_outputs(ctx, weighings, weighing, fit, number)

        choice = _choose(ctx, fit, reason)
        if fit is not None and choice in (_APPLY_AND_REMEASURE, _APPLY_AND_FINISH):
            rpu = round(fit.rotations_per_ul, 6)
            offset = round(fit.dispense_offset_ul, 6)
            ctx.apply_machine_settings(
                {
                    "solder.dispenser.rotations_per_ul": rpu,
                    "solder.dispenser.dispense_offset_ul": offset,
                }
            )
            ctx.log(
                f"machine.toml へ反映しました: rotations_per_ul = {rpu:.6g} rev/uL、"
                f"dispense_offset_ul = {offset:+.6g} uL"
            )
            applied = (
                rpu,
                offset,
                fit.previous_rotations_per_ul,
                fit.previous_dispense_offset_ul,
            )
            if choice == _APPLY_AND_REMEASURE:
                procedure.adopt(rotations_per_ul=rpu, dispense_offset_ul=offset)
                continue
            outcome = "反映して終了"
        else:
            if choice == _REMEASURE:
                continue
            outcome = "反映せず終了"
        break

    return _result(ctx, weighings, outcome, applied)


def _weigh(
    ctx: JobContext,
    procedure: FlowCalibrationProcedure,
    params: DispenseCalibrationParams,
    plan: DotPlan,
    number: int,
    density: float,
) -> Weighing | None:
    """タール → 大きい点 → M1 → 小さい点 → M2 の 1 ラウンドを行う（中止したら None）."""
    large, small = plan.large, plan.small
    round_label = f"[ラウンド {number}]"
    if not ctx.confirm(
        f"{round_label} 銅板を拭いて電子天秤に載せ、タール（ゼロ）してから装置へ戻し、"
        f"続行を押してください。続行すると大きい点 {large.amount_ul:.4f} uL × "
        f"{large.dot_count} 点を打ちます"
    ):
        return None
    _deposit(ctx, procedure, large, f"{round_label} 大きい点")
    _retreat(ctx, procedure, params)
    large_mass = ctx.ask_positive(
        f"{round_label} 大きい点 {large.dot_count} 点の質量 (mg) を入力"
        f"（指令 {large.amount_ul * large.dot_count * density:.3f} mg 相当）",
        cancel_label="中止",
    )
    if large_mass is None:
        return None

    if not ctx.confirm(
        f"{round_label} 銅板をタールせずに装置へ戻し、続行を押してください。"
        f"続行すると小さい点 {small.amount_ul:.4f} uL × {small.dot_count} 点を打ちます"
    ):
        return None
    _deposit(ctx, procedure, small, f"{round_label} 小さい点")
    _retreat(ctx, procedure, params)
    small_expected = small.amount_ul * small.dot_count * density
    while True:
        total_mass = ctx.ask_positive(
            f"{round_label} 大小の点を合わせた累計質量 (mg) を入力"
            f"（大きい点 {large_mass:g} mg を含む。小さい点の指令 "
            f"{small_expected:.3f} mg 相当）",
            cancel_label="中止",
        )
        if total_mass is None:
            return None
        if total_mass > large_mass:
            break
        ctx.log(f"累計質量は大きい点の質量 {large_mass:g} mg より大きくしてください")
    return Weighing.from_plan(
        plan,
        large_mass_mg=large_mass,
        total_mass_mg=total_mass,
        density_mg_per_ul=density,
        rotations_per_ul=procedure.rotations_per_ul,
        dispense_offset_ul=procedure.dispense_offset_ul,
    )


def _deposit(
    ctx: JobContext,
    procedure: FlowCalibrationProcedure,
    dots: DotSet,
    label: str,
) -> None:
    def checkpoint(index: int) -> None:
        ctx.checkpoint()
        ctx.progress(label, 100.0 * index / dots.dot_count)

    procedure.deposit_dots(
        dots.points,
        amount_ul=dots.amount_ul,
        paste_height=dots.paste_height,
        checkpoint=checkpoint,
    )


def _retreat(
    ctx: JobContext,
    procedure: FlowCalibrationProcedure,
    params: DispenseCalibrationParams,
) -> None:
    ctx.log(
        f"ヘッドを退避 Z={procedure.removal_z(params.removal_z_offset):.3f} へ"
        "移動します。銅板を取り出して計量してください"
    )
    procedure.move_to_removal_z(params.removal_z_offset)


def _log_fit(ctx: JobContext, weighing: Weighing, fit: DispenseFit | None) -> None:
    ctx.log(
        f"1 点あたりの実体積: 大 {weighing.large_ul_per_dot:.4f} uL"
        f"（指令 {weighing.large_amount:.4f}）、小 {weighing.small_ul_per_dot:.4f} uL"
        f"（指令 {weighing.small_amount:.4f}）"
    )
    if fit is None:
        return
    ctx.log(f"あてはめ: 傾き G = {fit.gain:.4f}、ずれ c = {fit.offset_ul:+.4f} uL")
    ctx.log(
        f"算出した設定: rotations_per_ul = {fit.rotations_per_ul:.4f} rev/uL"
        f"（今回 {fit.previous_rotations_per_ul:.4f}）、dispense_offset_ul = "
        f"{fit.dispense_offset_ul:+.4f} uL（今回 {fit.previous_dispense_offset_ul:+.4f}）"
    )
    tolerance = (
        f"許容 |G−1| ≤ {GAIN_TOLERANCE * 100:g}%、|c−c0| ≤ {OFFSET_TOLERANCE_UL:g} uL"
    )
    if fit.converged():
        ctx.log(f"収束しています（{tolerance}）")
    else:
        ctx.log(f"収束していません（{tolerance}）。反映して再計測してください")


def _write_outputs(
    ctx: JobContext,
    weighings: list[Weighing],
    weighing: Weighing,
    fit: DispenseFit | None,
    number: int,
) -> None:
    """CSV はラウンドごとに描き直し、図はラウンドごとに 1 枚出す."""
    write_weighings_csv(ctx.artifacts_dir / _CSV, weighings)
    png = _png(number)
    render_weighing(weighing, fit, "Dispense calibration", ctx.artifacts_dir / png)
    if number == 1:
        ctx.log(
            f"CSV: /artifacts/{ctx.artifacts_dir.name}/{_CSV}（ラウンドごとに更新）"
        )
    ctx.log(f"図: /artifacts/{ctx.artifacts_dir.name}/{png}")


def _png(number: int) -> str:
    return f"dispense_calibration_round{number}.png"


def _choose(ctx: JobContext, fit: DispenseFit | None, reason: str | None) -> str:
    if fit is None:
        ctx.log(f"校正値を算出できません: {reason}")
        return ctx.choose(
            "計量し直しますか",
            (_REMEASURE, _KEEP_AND_FINISH),
            default=_KEEP_AND_FINISH,
        )
    return ctx.choose(
        "算出した値をどうしますか",
        (_APPLY_AND_REMEASURE, _APPLY_AND_FINISH, _KEEP_AND_FINISH),
        default=_APPLY_AND_FINISH if fit.converged() else _APPLY_AND_REMEASURE,
    )


def _result(
    ctx: JobContext,
    weighings: list[Weighing],
    outcome: str,
    applied: tuple[float, float, float, float] | None,
) -> JobResult:
    if not weighings:
        return JobResult(summary="計量したラウンドがありません")
    parts = [f"{len(weighings)} ラウンド計量"]
    if applied is not None:
        rpu, offset, previous_rpu, previous_offset = applied
        parts.append(
            f"反映済み: rotations_per_ul = {rpu:.6g}, dispense_offset_ul = {offset:.6g}"
            f"（最後に反映したラウンドの計量時 {previous_rpu:.6g}, {previous_offset:.6g}）"
        )
    if outcome != "反映して終了":
        parts.append(outcome)
    return JobResult(
        summary=" / ".join(parts),
        artifacts=(
            ctx.artifact("計量結果 CSV", _CSV, "file"),
            *(
                ctx.artifact(f"ラウンド {n}: 指令量 vs 実塗布量", _png(n), "image")
                for n in range(1, len(weighings) + 1)
            ),
        ),
    )
