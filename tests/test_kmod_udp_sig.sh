#!/bin/bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Патч совместимости setup_udp_tunnel_sock: порядок вызова и поведение патчера.
#
# Зачем. Апстрим выбирает форму вызова по НОМЕРУ версии ядра
# (`#if LINUX_VERSION_CODE < KERNEL_VERSION(7, 1, 5)` в src/compat/compat.h), а
# Ubuntu внесла новую сигнатуру бэкпортом в 7.0.0-38 и в HWE-ядро 24.04, номер
# не тронув. Макрос срабатывает и сборка падает на «incompatible pointer type»
# — upstream issue #259. Ровно это положило боевой сервер: модуль не
# пересобрался после обновления ядра, оба юнита слоя 2.0 ушли в failed, 62
# клиента остались без связи.
#
# Что здесь меряется:
#
#   порядок   — патч ложится ДО копирования в /usr/src и до dkms build. Это
#               не стиль: из /usr/src DKMS пересобирает модуль на каждом новом
#               ядре, и непропатченное дерево там означает отложенную аварию;
#   громкость — отказ патча обязан останавливать установку. Молчаливый
#               пропуск даёт модуль, который соберётся сегодня и ляжет после
#               обновления ядра, то есть ту же аварию, но позже и без связи с
#               причиной;
#   поведение — патчер идемпотентен, сохраняет апстримный порог версии и
#               ГРОМКО отказывает, когда якоря нет.
#
# Раздел 3 требует рабочего python3. Если его нет, раздел пропускается — и
# пропуск объявляется вслух, в том числе аннотацией для CI: пропуск, выданный
# за пройденную проверку, и есть та ложная зелень, ради которой всё писалось.
#
#   bash tests/test_kmod_udp_sig.sh

fail=0
ROOT="$(cd "$(dirname "$(readlink -f "$0")")/.." && pwd)"
cd "$ROOT" || exit 1

ok()  { printf '  ✔ %s\n' "$1"; }
bad() { printf '  ✘ %s\n' "$1"; [ $# -gt 1 ] && printf '     %s\n' "$2"; fail=1; }
head_() { printf '\n\033[1m%s\033[0m\n' "$1"; }

PATCHER=patches/kmod-udp-tunnel-sig.py
FN="$(sed -n '/^install_kmod()/,/^}$/p' install.sh)"

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

# ═══════════════════════════════════════════════════════════════════════════
head_ "1. Патчер на месте и вызывается установщиком"
if [ -f "$PATCHER" ]; then
    ok "$PATCHER существует"
else
    bad "нет $PATCHER" "установщик откажется собирать модуль"
    printf '\n'; echo "═══ ЕСТЬ ПАДЕНИЯ ═══"; exit 1
fi
if [ -z "$FN" ]; then
    bad "не нашли install_kmod в install.sh" "мерить нечего"
    printf '\n'; echo "═══ ЕСТЬ ПАДЕНИЯ ═══"; exit 1
fi
case "$FN" in
    *'kmod-udp-tunnel-sig.py'*) ok "install_kmod зовёт патчер по имени" ;;
    *) bad "install_kmod не зовёт патч совместимости" \
          "модуль не соберётся на ядрах с бэкпортом сигнатуры (upstream #259)" ;;
esac

# ═══════════════════════════════════════════════════════════════════════════
head_ "2. ПОРЯДОК: патч раньше копирования в /usr/src и раньше сборки"
n_patch="$(printf '%s\n' "$FN" | grep -n 'kmod-udp-tunnel-sig.py' | tail -1 | cut -d: -f1)"
n_copy="$(printf '%s\n'  "$FN" | grep -n 'cp -a "\$ksrc' | head -1 | cut -d: -f1)"
n_add="$(printf '%s\n'   "$FN" | grep -n 'dkms add ' | head -1 | cut -d: -f1)"
n_build="$(printf '%s\n' "$FN" | grep -n 'dkms build ' | head -1 | cut -d: -f1)"
if [ -z "$n_patch" ] || [ -z "$n_copy" ] || [ -z "$n_add" ] || [ -z "$n_build" ]; then
    bad "не нашли все четыре шага" \
        "patch=${n_patch:-нет} copy=${n_copy:-нет} add=${n_add:-нет} build=${n_build:-нет}"
else
    [ "$n_patch" -lt "$n_copy" ] && ok "патч раньше копирования в /usr/src" \
        || bad "в /usr/src копируется НЕпропатченное дерево" \
               "DKMS будет пересобирать оттуда на каждом новом ядре — авария отложена, а не снята"
    [ "$n_patch" -lt "$n_add" ] && ok "патч раньше dkms add" \
        || bad "dkms add раньше патча" "зарегистрируется непропатченный источник"
    [ "$n_patch" -lt "$n_build" ] && ok "патч раньше dkms build" \
        || bad "сборка раньше патча" "первая же сборка упадёт на бэкпортированном ядре"
fi
# Отказ патча обязан останавливать установку.
BLK="$(printf '%s\n' "$FN" | sed -n '/kmod-udp-tunnel-sig.py/,/^    fi$/p')"
case "$BLK" in
    *'return 1'*) ok "отказ патча останавливает установку" ;;
    *) bad "отказ патча не останавливает установку" \
          "соберётся модуль, который ляжет после обновления ядра" ;;
esac

# ═══════════════════════════════════════════════════════════════════════════
head_ "3. Поведение патчера"
PY_OK=0
if command -v python3 >/dev/null 2>&1 && [ "$(python3 -c 'print(1)' 2>/dev/null)" = "1" ]; then
    PY_OK=1
fi
if [ "$PY_OK" != 1 ]; then
    printf '  ⚠ ПРОПУЩЕНО: рабочего python3 нет — поведение патчера не проверено\n'
    printf '::notice title=test_kmod_udp_sig::раздел 3 пропущен: нет рабочего python3, поведение патчера НЕ проверено\n'
else
    mk_src() {  # mk_src <каталог> — минимальное дерево с апстримными якорями
        local d="$1"
        mkdir -p "$d/compat"
        {
            echo '#ifndef _AWG_COMPAT_H'
            echo '#define _AWG_COMPAT_H'
            echo '#if LINUX_VERSION_CODE < KERNEL_VERSION(5, 6, 0)'
            echo '#define something_else(x) (x)'
            echo '#endif'
            echo '#if LINUX_VERSION_CODE < KERNEL_VERSION(7, 1, 5)'
            echo '#define setup_udp_tunnel_sock(net, sk, sock_cfg) setup_udp_tunnel_sock(net, sk->sk_socket, sock_cfg)'
            echo '#define udp_tunnel_sock_release(sk) udp_tunnel_sock_release(sk->sk_socket)'
            echo '#endif'
            echo '#endif'
        } > "$d/compat/compat.h"
        printf 'ccflags-y := -DX\namneziawg-y := main.o\n' > "$d/Kbuild"
    }

    S="$WORK/src"; mk_src "$S"
    if out="$(python3 "$PATCHER" "$S" 2>&1)"; then
        ok "патч применился к дереву с апстримными якорями"
    else
        bad "патч не применился" "$out"
    fi
    grep -q 'AWG_UDP_TUNNEL_TAKES_SOCK' "$S/compat/compat.h" \
        && ok "метка в compat.h" || bad "метки в compat.h нет" "$(cat "$S/compat/compat.h")"
    grep -q 'AWG_UDP_TUNNEL_TAKES_SOCK' "$S/Kbuild" \
        && ok "метка в Kbuild" || bad "метки в Kbuild нет" "$(cat "$S/Kbuild")"
    # Апстримный порог обязан сохраниться: если апстрим его поправит, наш патч
    # не должен подменять его своим — иначе мы молча разойдёмся с апстримом на
    # ядрах между старым и новым порогом.
    grep -q 'KERNEL_VERSION(7, 1, 5)' "$S/compat/compat.h" \
        && ok "апстримный порог 7.1.5 сохранён" || bad "порог версии потерян"
    # И чужой #if по версии трогать нельзя.
    grep -q 'KERNEL_VERSION(5, 6, 0)' "$S/compat/compat.h" \
        && ok "посторонний #if по версии не тронут" || bad "задет чужой #if" "патч выбрал не тот якорь"

    cp "$S/compat/compat.h" "$WORK/c1"; cp "$S/Kbuild" "$WORK/k1"
    python3 "$PATCHER" "$S" >/dev/null 2>&1
    if cmp -s "$WORK/c1" "$S/compat/compat.h" && cmp -s "$WORK/k1" "$S/Kbuild"; then
        ok "повторный запуск ничего не меняет"
    else
        bad "патч не идемпотентен" "второй прогон переписал файлы — в compat.h будет два guard'а"
    fi

    # Якоря нет — обязан быть ГРОМКИЙ отказ. Тихий успех здесь означает
    # несобирающийся модуль через месяц, без связи с причиной.
    S2="$WORK/src2"; mkdir -p "$S2/compat"
    printf '#define unrelated 1\n' > "$S2/compat/compat.h"
    printf 'ccflags-y := -DX\n' > "$S2/Kbuild"
    if python3 "$PATCHER" "$S2" >/dev/null 2>&1; then
        bad "без якоря патчер вышел с успехом" "апстрим перепишет блок — и мы этого не заметим"
    else
        ok "без якоря — громкий отказ"
    fi

    # Kbuild не тот файл (нет ccflags-y) — тоже отказ: дописанное туда до
    # компилятора не дойдёт вовсе, молча.
    S3="$WORK/src3"; mk_src "$S3"; printf 'amneziawg-y := main.o\n' > "$S3/Kbuild"
    if python3 "$PATCHER" "$S3" >/dev/null 2>&1; then
        bad "Kbuild без ccflags-y принят" "определение не дойдёт до компилятора, и никто не узнает"
    else
        ok "Kbuild без ccflags-y отвергнут"
    fi
fi

# ═══════════════════════════════════════════════════════════════════════════
head_ "4. Предел назван в самом патче"
# Патч не заменяет апстримный PR #218 и не притворяется им. Если ссылки
# исчезнут, следующий читатель не поймёт, почему правка вообще существует и
# когда её можно снять.
for s in '#259' '#218' 'Kbuild'; do
    grep -qF "$s" "$PATCHER" && ok "в патчере упомянут $s" \
        || bad "из патчера исчезло упоминание $s" \
               "непонятно, почему правка существует и когда её снимать"
done

printf '\n'
[ "$fail" = 0 ] && echo "═══ ВСЁ ЗЕЛЁНОЕ ═══" || echo "═══ ЕСТЬ ПАДЕНИЯ ═══"
exit $fail
