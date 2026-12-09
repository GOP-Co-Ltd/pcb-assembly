#!/bin/bash
# apt のパッケージを deploy/packages/ の一覧に揃える（root で実行する）。
#   packages.sh <base|machine> <一覧のディレクトリ>
#   base     base.txt だけ（frontend 専用機）
#   machine  base.txt と machine.txt（機体）
# install.sh packages はこのファイルを sudo で直接実行する。自己更新は、install.sh services が
# profile と一覧の場所を埋め込んで設置した root 所有の複製を、sudoers が許す引数なしの形で実行する。
#
# 一覧に無いものを入れ、前回の一覧から外れたものは apt-mark auto に戻して autoremove する
# （他のパッケージが依存していれば残る）。片付けの対象は、前回この script が記録した一覧に
# 載っていたものだけ。差が無ければ apt を呼ばない。

set -euo pipefail

PROFILE="${1:-@PROFILE@}"
LISTS_DIR="${2:-@LISTS_DIR@}"
# 以下はテスト用の継ぎ目。既定値は実機のもの。自己更新の経路（引数なしの複製）では効かせない
# （sudoers が env_keep を持つサイトでも、root で別のコマンドを実行させない）
[ "$#" -eq 2 ] || unset APT_GET APT_MARK DPKG DPKG_QUERY PACKAGES_STATE
APT_GET="${APT_GET:-apt-get}"
APT_MARK="${APT_MARK:-apt-mark}"
DPKG="${DPKG:-dpkg}"
DPKG_QUERY="${DPKG_QUERY:-dpkg-query}"
PACKAGES_STATE="${PACKAGES_STATE:-/var/lib/pcbasm/packages}"
# unattended-upgrades などが apt を掴んでいても、すぐには失敗させない
# 依存の更新で設定ファイルの確認が出ても、stdin の無い自己更新で止まらないよう既存の設定を残す
APT_OPTIONS=(-o DPkg::Lock::Timeout=300 -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold)
export DEBIAN_FRONTEND=noninteractive

die() {
    echo "エラー: $1" >&2
    exit 1
}

# read_names <ファイル>...: コメントと空行を除いたパッケージ名を 1 行ずつ出す。
# 一覧は gop が書き換えられる repo の中にあり、root で読むので次を守る。
# - 通常ファイルだけを読む（symlink で root しか読めないファイルやデバイスを読ませない）
# - 検査に落ちた行の中身は出さない（出力は更新ページに表示される）
# - Debian のパッケージ名の形だけを通す（.deb のパス・版や release の指定・オプションを apt-get に渡させない）
read_names() {
    local file line number
    for file in "$@"; do
        if [ ! -f "${file}" ] || [ -L "${file}" ]; then
            die "通常のファイルではありません: ${file}"
        fi
        number=0
        while IFS= read -r line || [ -n "${line}" ]; do
            number=$((number + 1))
            line="${line%%#*}"
            line="${line//[[:space:]]/}"
            [ -n "${line}" ] || continue
            [[ "${line}" =~ ^[a-z0-9][a-z0-9+.-]+$ ]] || die "パッケージ名ではありません: ${file}:${number}"
            echo "${line}"
        done <"${file}"
    done
}

is_installed() {
    # shellcheck disable=SC2016 # ${db:Status-Status} は dpkg-query の書式
    [ "$("${DPKG_QUERY}" -W -f='${db:Status-Status}' "$1" 2>/dev/null)" = installed ]
}

main() {
    local -a lists wanted=() previous=() missing=() dropped=()
    local names name
    case "${PROFILE}" in
        base) lists=("${LISTS_DIR}/base.txt") ;;
        machine) lists=("${LISTS_DIR}/base.txt" "${LISTS_DIR}/machine.txt") ;;
        *) die "不正な profile: ${PROFILE}（base|machine のいずれか）" ;;
    esac
    # 代入を local と分けるのは、read_names の失敗で set -e を効かせるため
    names="$(read_names "${lists[@]}")"
    [ -z "${names}" ] || mapfile -t wanted <<<"${names}"
    if [ -f "${PACKAGES_STATE}" ]; then
        names="$(read_names "${PACKAGES_STATE}")"
        [ -z "${names}" ] || mapfile -t previous <<<"${names}"
    fi

    for name in "${wanted[@]}"; do
        is_installed "${name}" || missing+=("${name}")
    done
    # 手で消されたものは片付けない（apt-mark が未導入のパッケージで失敗する）
    for name in "${previous[@]}"; do
        if [[ " ${wanted[*]} " != *" ${name} "* ]] && is_installed "${name}"; then
            dropped+=("${name}")
        fi
    done

    if [ "${#missing[@]}" -gt 0 ] || [ "${#dropped[@]}" -gt 0 ]; then
        # 前回の apt が途中で止まっていても（サービスの再起動で cgroup ごと止まるなど）やり直せるように
        "${DPKG}" --configure -a
    fi
    if [ "${#missing[@]}" -gt 0 ]; then
        "${APT_GET}" "${APT_OPTIONS[@]}" update
        # 足りないものだけを渡す（導入済みのものを upgrade させない）
        "${APT_GET}" "${APT_OPTIONS[@]}" install -y "${missing[@]}"
    fi
    if [ "${#dropped[@]}" -gt 0 ]; then
        "${APT_MARK}" auto "${dropped[@]}"
        # 一覧のものが依存として入っていた（auto）場合に、autoremove で消さない
        "${APT_MARK}" manual "${wanted[@]}"
        "${APT_GET}" "${APT_OPTIONS[@]}" autoremove -y
    fi

    # 記録は揃え終えてから進める（途中で失敗したら、次の実行で同じ差分をやり直す）
    mkdir -p "$(dirname "${PACKAGES_STATE}")"
    printf '%s\n' "${wanted[@]}" >"${PACKAGES_STATE}.tmp"
    mv "${PACKAGES_STATE}.tmp" "${PACKAGES_STATE}"
    echo "apt パッケージ: 追加 ${#missing[@]} 件、片付け ${#dropped[@]} 件（${PROFILE}）"
}

main
