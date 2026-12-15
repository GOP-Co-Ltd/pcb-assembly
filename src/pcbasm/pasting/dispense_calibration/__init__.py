"""吐出の事前校正（rotations_per_ul / dispense_offset_ul と prime_extra_delay）.

吐出量の校正は、銅板に大小 2 種の点を打ち、累計 2 回の計量から ``machine.toml`` の
``rotations_per_ul`` と ``dispense_offset_ul`` を同時に決める。
出始めの遅れの計測は、``prime_extra_delay`` を変えた線を並べて目視で選ぶ。
塗布ジョブ中の補正は :mod:`pcbasm.pasting.paste_volume.runtime_correction`。

re-export は持たない。サブモジュールを直接 import する。

- :mod:`~pcbasm.pasting.dispense_calibration.params`: 吐出量の校正のジョブパラメータ（既定値の唯一の出典）
- :mod:`~pcbasm.pasting.dispense_calibration.layout`: 銅板上の線配置と点格子
- :mod:`~pcbasm.pasting.dispense_calibration.dots`: 大小 2 種の点の計画、累計 2 回の計量からのあてはめ、CSV
- :mod:`~pcbasm.pasting.dispense_calibration.plot`: 吐出量の校正の図（指令量 vs 実塗布量）
- :mod:`~pcbasm.pasting.dispense_calibration.mass`: 質量 → rotations_per_ul（ローディングページの質量キャリブ）と線の面積換算
- :mod:`~pcbasm.pasting.dispense_calibration.procedure`: 銅板・transform・applicator を束ねる HAL 側手順
- :mod:`~pcbasm.pasting.dispense_calibration.prime_delay`: 出始めの遅れ（prime_extra_delay）の掃引計画

テスト塗布基板（KiCad）の生成は別パッケージ :mod:`pcbasm.pasting.test_board` にある。
"""
