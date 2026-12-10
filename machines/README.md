# 機種ごとの資料

[ドキュメント一覧](../README.md) · [機体の検証](../docs/hardware-verification.md) · [マシン設定テンプレート](../deploy/templates/README.md)

機種ごとに、機構の仕様、CAD、検証の合格基準と記録を置く。

| 機種                    | 機能       | 機構                        | 個体                           |
| ----------------------- | ---------- | --------------------------- | ------------------------------ |
| [usaremino](usaremino/) | はんだ塗布 | cartesian、台形ねじ         | `usaremino001`、`usaremino002` |
| [kurousagi](kurousagi/) | 部品実装   | inversed_corexy、GT2 ベルト | `kurousagi`                    |

## `deploy/templates/` との分担

| 場所                       | 置くもの                                 | 読むもの               |
| -------------------------- | ---------------------------------------- | ---------------------- |
| `deploy/templates/<機種>/` | `machine.toml` と `printer.cfg` の初期値 | `./install.sh machine` |
| `machines/<機種>/`         | 機構の仕様、CAD、検証の合格基準と記録    | 人                     |

ソフトウェアは `machines/` を読まない。設定値の正は `deploy/templates/` と、機体の `config/` にある。
`machines/<機種>/README.md` の仕様の表に設定値を書き写すときは、どのファイルの値かを書き添える。

## 構成

```
machines/<機種>/
├── README.md        # 機構の仕様、合格基準、CAD の一覧、検証記録の一覧
├── cad/             # STEP と元の CAD 形式のファイル（Git LFS）
└── verification/
    └── <個体>/
        └── <YYYY-MM-DD>.md   # 検証の記録（書式は docs/hardware-verification.md）
```

## CAD

- 組立品と部品の STEP（`.step`）と、元の CAD 形式のファイルを `cad/` に置く。どちらも Git LFS で管理する。
    `.gitattributes` に無い拡張子のファイルを初めて置くときは、先にその拡張子を足す
- ファイル名は部品名にし、版を名前に入れない。版は Git の履歴で追う
- 3D プリントで作る部品は、`machines/<機種>/README.md` の CAD の表に材料と印刷条件を書く
