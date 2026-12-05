#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Installed as awg3-update. Parse the whole function before updating this file.
set -euo pipefail

update() {
    (( EUID == 0 )) || { echo "Запустите от root" >&2; exit 1; }
    if [[ $# == 1 && $1 == --recover ]]; then
        local runner=/var/lib/awg3-update/bin/safe_update.py
        [[ -f "$runner" ]] || { echo "Нет локального журнала обновления" >&2; exit 1; }
        exec python3 -EsB "$runner" --recover
    fi
    (( $# <= 1 )) || { echo "Укажите только ветку обновления" >&2; exit 2; }
    branch=${1:-}
    if [[ -z "$branch" ]]; then
        branch=$(cat /opt/awg3/.branch)
    fi
    git check-ref-format --branch "$branch" >/dev/null
    work=$(mktemp -d)
    trap 'rm -rf -- "$work"' EXIT
    git clone --depth 1 --branch "$branch" https://github.com/blindtechnique/awg3.git "$work/repo"
    [[ -f "$work/repo/bin/safe_update.py" && -f "$work/repo/bin/awg_rollback.py" ]] || {
        echo "Ветка $branch не поддерживает безопасное обновление с откатом" >&2
        exit 1
    }
    AWG_REPO_BRANCH="$branch" bash "$work/repo/install.sh" --safe-update </dev/null
}

update "$@"
