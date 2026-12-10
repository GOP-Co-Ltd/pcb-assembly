# kurousagi

[機種ごとの資料](../README.md) · [機体の検証](../../docs/hardware-verification.md)

ピンセットで部品を実装する inversed_corexy の機種。ステージが動き、ピンセットは動かない。
設定の初期値は [deploy/templates/kurousagi/](../../deploy/templates/kurousagi/) にある。
`[pnp.motion]` があると、XYZ は Klipper ではなく [pnp-motion ファーム](../../src/firmware/pnp-motion/README.md) で動く。

## 機構

値の正は [printer.cfg](../../deploy/templates/kurousagi/printer.cfg) と
[machine.toml](../../deploy/templates/kurousagi/machine.toml) の `[pnp.motion]` にある。ここは検証の基準として書き写したもの。

| 軸  | 送り機構                              | ストローク [mm] | microsteps | 1 マイクロステップ [µm] |
| --- | ------------------------------------- | --------------- | ---------- | ----------------------- |
| X   | GT2 ベルト、16T プーリー（32 mm/rev） | 0〜68           | 64         | 2.5                     |
| Y   | GT2 ベルト、16T プーリー（32 mm/rev） | 0〜50           | 64         | 2.5                     |
| Z   | GT2 ベルト、16T プーリー（32 mm/rev） | -40〜0          | 64         | 2.5                     |

- モーター: 未記入
- ドライバー: TMC2209（BTT SKR Pico。3 つのドライバーが 1 本の UART を共有する）
- 速度と加速度の上限: `[pnp.motion.x]`・`[pnp.motion.y]` は 100 mm/s、500 mm/s²。`[pnp.motion.z]` は 10 mm/s、250 mm/s²
- ベルト駆動なので、ベルトの張りが直交性と送り量に効く（H5、H6 で測る）

## 合格基準

[機体の検証](../../docs/hardware-verification.md) の H 項目の合格基準。
初回の測定の前なので暫定値で、初回の記録を見て決め直す。

目安は位置合わせの収束の許容値 `[alignment] converge_tolerance`（テンプレートでは 0.03 mm）。

| 項目                      | 合格基準 |
| ------------------------- | -------- |
| H2 原点の再現性           | 未定     |
| H3 位置決めの繰返し精度   | 未定     |
| H4 バックラッシュ         | 未定     |
| H5 送り量                 | 未定     |
| H6 直交性                 | 未定     |
| H7 Z の平面度             | 未定     |
| H8 脱調しない速さと加速度 | 未定     |
| H9 静定時間               | 未定     |
| H10 連続運転のドリフト    | 未定     |

## CAD

[cad/](cad/) に置く。

| ファイル | 内容 | 作り方 |
| -------- | ---- | ------ |

## 検証の記録

`verification/<個体>/<YYYY-MM-DD>.md` に置き、ここに一覧を書く。

| 日付 | 個体 | 実施した項目 | 結果 |
| ---- | ---- | ------------ | ---- |
