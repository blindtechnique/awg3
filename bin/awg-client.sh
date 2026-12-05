#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
# awg-client.sh — клиенты AmneziaWG.
#
#   awg-client activate NAME SERVICE    повторить применение сохранённого ключа
#   awg-client repair-exports            пересобрать ссылки и QR из .conf
#   awg-client add  <имя> [awg2|awg3|awg31] [--ttl 2h] [--client-preset default|testa|testb|testc]   создать (conf + QR + vpn://)
#   awg-client del  <имя> [awg2|awg3|awg31]              удалить
#   awg-client list [awg2|awg3|awg31]                    список
#   awg-client regen-all [awg2|awg3|awg31]               пересобрать конфиги под
#                                                  текущий профиль обфускации
#   awg-client expire-check                        удалить просроченные временные
#
# Сервис = слой: awg2 — kernel-датапас (2.0), awg3 — userspace (3.1 или прежний профиль). У каждого
# своя подсеть, свой порт и свой профиль обфускации; параметры обфускации у
# сервера и клиента обязаны совпадать, иначе handshake невозможен.
set -euo pipefail
umask 077
STATE_TOOL="$(dirname "$(readlink -f "$0")")/awg_state.py"

AWG_DIR=/etc/amnezia/amneziawg
DEST=/opt/awg3
SERVICES="$AWG_DIR/services.env"
CLIENT_DIR="$DEST/clients"
EXPORT="$DEST/awg-export.py"
EXPIRY_FILE="$DEST/expiry.tsv"
# Экспортёру нужен segno для QR — он ставится в venv, а не в системный python.
# Если venv есть, работаем им, иначе откатываемся на системный интерпретатор.
PY="$DEST/venv/bin/python"
[ -x "$PY" ] || PY=python3

log() { printf '\033[1;36m[awg-client]\033[0m %s\n' "$*"; }
err() { printf '\033[1;31m[awg-client]\033[0m %s\n' "$*" >&2; }
die() { err "$*"; exit 1; }

# ── замок на состояние слоя ────────────────────────────────────────────────
# Под ним: серверные конфиги, каталог клиентов, expiry.tsv, stats.db. Берётся
# внутри самих скриптов, а не в юнитах, — тогда под него попадают сразу все
# входы: бот, меню, ssh и оба таймера (awg-stats раз в минуту, awg-expire раз
# в пять). Образец — flock в bot/awg_bot.py, но там обёртка `flock файл cmd`,
# а здесь нужен ДЕСКРИПТОР: замок обязан быть отпущен до перезапуска сервисов.
#
# /run, а не /tmp: у бота в юните PrivateTmp=true, его /tmp отдельный, и замок
# в /tmp не сериализовал бы ничего, при этом выглядя рабочим. И не в $DEST —
# этот каталог переписывает само восстановление, а смена inode у файла замка
# означала бы две стороны, держащие РАЗНЫЕ замки, без единого признака беды.
AWG_LOCK="${AWG_LOCK:-/run/awg3.lock}"

# Возвращает 0 (открыт), 2 (нет flock), 3 (не открыть файл) — разные беды,
# и путать их нельзя: «нет flock» там, где flock есть, отправляет искать не то.
_lock_open() {
    command -v flock >/dev/null 2>&1 || return 2
    # Фигурные скобки обязательны. `exec 9>файл` с неудачной перенаправкой
    # завершает неинтерактивную оболочку ЦЕЛИКОМ — `|| return` до неё не
    # доходит; а `2>/dev/null`, приписанное к самому exec, применяется уже
    # после открытия и сообщения не прячет. Без скобок восстановление на
    # машине с недоступным на запись /run обрывалось посреди работы.
    { exec 9>"$AWG_LOCK"; } 2>/dev/null || return 3
}
_lock_excuse() {  # _lock_excuse <код _lock_open> <что защищаем>
    case "$1" in
        2) err "нет flock (пакет util-linux): $2 невозможно без блокировки" ;;
        *) err "не открыть замок $AWG_LOCK: $2 невозможно без блокировки" ;;
    esac
}
# Для ручных операций: ждём. Отдельный код 1 именно на «не дождались» — у
# `flock -w` на команде код 1 неотличим от отказа самой команды.
lock_wait() {  # lock_wait <секунд> <что защищаем>
    local o=0
    _lock_open || o=$?
    [ "$o" = 0 ] || { _lock_excuse "$o" "$2"; return 1; }
    flock -w "$1" 9 && return 0
    err "$2: за $1 с не удалось взять $AWG_LOCK — идёт другая операция"
    return 1
}
# Для таймеров: не ждём ни секунды. У oneshot-юнитов TimeoutStartSec по
# умолчанию 90 с, и ожидание кончилось бы SIGTERM посреди правки файлов.
lock_try() {  # lock_try <что защищаем>
    local o=0
    _lock_open || o=$?
    [ "$o" = 0 ] || { _lock_excuse "$o" "$1"; return 1; }
    flock -n 9
}
# Скобки и здесь обязательны, но по другой причине, чем в _lock_open:
# `exec` БЕЗ команды применяет перенаправления к самой оболочке НАВСЕГДА,
# так что `exec 9>&- 2>/dev/null` тихо уводил в /dev/null весь дальнейший
# stderr скрипта — вместе с сообщениями о неподнявшихся сервисах.
lock_drop() { { exec 9>&-; } 2>/dev/null || true; }


# Справка не требует установленного сервера: владелец, набравший --help на
# чистой машине, получал отказ вместо справки. Проверка стоит здесь, а не в
# диспетчере внизу, потому что до него дело просто не доходило.
case "${1:-}" in
    -h|--help|help) ;;
    *) [ -f "$SERVICES" ] || die "нет $SERVICES — сначала установка" ;;
esac

default_service() {
    # shellcheck disable=SC1090
    . "$SERVICES"
    [ "${LAYER2:-0}" = 1 ] && { echo awg2; return 0; }
    echo awg3
}

# ── сервис → интерфейс, подсеть, порт, слой ──────────────────────────────────
resolve_service() {
    local svc="${1:-}"
    # shellcheck disable=SC1090
    . "$SERVICES"
    [ -n "$svc" ] || svc="$(default_service)"
    LAYER=2
    if [[ "$svc" = 31 || "$svc" = 3.1 ]] && [ "${LAYER31:-0}" != 1 ] &&
       grep -Eq "^AWG_RandomTrailers=['\"]?on['\"]?[[:space:]]*$" "$AWG_DIR/obfuscation3.env" 2>/dev/null; then
        svc=awg3
    fi
    case "$svc" in
        awg2|2)
            [ "${LAYER2:-0}" = 1 ] || die "слой 2.0 не установлен"
            SVC=awg2; IFACE="${IFACE2:-awg2}"; SUBNET="${SUBNET2:-10.29.79}"
            PORT="${PORT2:-0}"; MTU="${MTU2:-1420}"; LAYER=2 ;;
        awg3|3)
            [ "${LAYER3:-0}" = 1 ] || die "слой awg3 не установлен"
            SVC=awg3; IFACE="${IFACE3:-awg3}"; SUBNET="${SUBNET3:-10.29.80}"
            PORT="${PORT3:-0}"; MTU="${MTU3:-1380}"; LAYER=3 ;;
        awg31|31|3.1)
            [ "${LAYER31:-0}" = 1 ] || die "отдельный слой 3.1 не установлен"
            SVC=awg31; IFACE="$IFACE31"; SUBNET="$SUBNET31"
            PORT="$PORT31"; MTU="$MTU31"; LAYER=3 ;;
        *) die "неизвестный сервис '$svc' (awg2|awg3|awg31)" ;;
    esac
    SERVER_CONF="$AWG_DIR/${IFACE}.conf"
    [ -f "$SERVER_CONF" ] || die "нет серверного конфига $SERVER_CONF"
    return 0
}

# ── профиль обфускации своего слоя ───────────────────────────────────────────
load_obfuscation() {
    local keys="Jc Jmin Jmax S1 S2 S3 S4 H1 H2 H3 H4 I1 I2 I3 I4 I5"
    # STATE_ENV задаём явно в обеих ветках: regen-all перебирает оба слоя в
    # одном процессе, и «залипшее» значение указало бы на чужой профиль
    STATE_ENV="$AWG_DIR/obfuscation.env"
    if [ "${LAYER:-2}" = 3 ]; then
        STATE_ENV="$AWG_DIR/obfuscation3.env"
        if [ "$SVC" = awg31 ]; then STATE_ENV="$AWG_DIR/obfuscation31.env"; fi
        keys="$keys HeaderProtectionKey ContentPaddingAddition RekeyAfterTime"
        keys="$keys RekeyTimeout RejectAfterTime KeepaliveTimeout MaxHandshakeAttempts RandomTrailers DisableCookies"
    fi
    [ -f "$STATE_ENV" ] || die "нет $STATE_ENV — сначала awg-obfuscation"
    # regen-all проходит оба слоя в одном процессе. Отсутствующее поле
    # (включая I2–I5) не должно наследоваться из предыдущего профиля.
    local field
    for field in $keys; do local "AWG_$field="; done
    # shellcheck disable=SC1090
    . "$STATE_ENV"
    # Client-only signature packets do not change the server handshake profile.
    if [ "$LAYER" = 3 ]; then
        local override="AWG_MIMIC${SVC#awg}_HOST"
        if [ -n "${!override:-}" ]; then
            for field in I1 I2 I3 I4 I5; do
                override="AWG_MIMIC${SVC#awg}_$field"
                printf -v "AWG_$field" '%s' "${!override:-}"
            done
        fi
    fi
    PROFILE_TRAILERS="${AWG_RandomTrailers:-}"
    AWG_OBFUSCATION=""
    local k v val
    for k in $keys; do
        v="AWG_${k}"; val="${!v:-}"
        [ -n "$val" ] && AWG_OBFUSCATION+="${k} = ${val}"$'\n'
    done
    AWG_OBFUSCATION="${AWG_OBFUSCATION%$'\n'}"
    return 0
}

server_pubkey() {
    # cut -d= -f2- сохраняет хвостовой '=' base64-ключа (awk -F' *= *' его срезал бы)
    # Читаем отдельно, а не одной трубой в awg pubkey: под pipefail grep без
    # совпадения отдаёт 1, и вся команда умирала молча — без единой строки о
    # том, что в серверном конфиге нет ключа. Пустой ключ здесь означает
    # ненастроенный сервер, и сказать это надо вслух.
    local priv
    priv="$(grep '^PrivateKey' "$SERVER_CONF" | head -1 | cut -d= -f2- | tr -d ' \t' || true)"
    [ -n "$priv" ] || die "в $SERVER_CONF нет PrivateKey — сервер не настроен"
    printf '%s' "$priv" | awg pubkey
}

next_ip() {
    local used i
    used="$(grep -oE "AllowedIPs = ${SUBNET//./\\.}\.[0-9]+" "$SERVER_CONF" | grep -oE '[0-9]+$' || true)"
    for i in $(seq 2 254); do
        # Без трубы: `echo | grep -q` под pipefail отдаёт 141 при совпадении в
        # начале списка, и занятый адрес выдавался бы как свободный — двум
        # клиентам достался бы один IP. В az-awg2 это уже исправлено.
        case $'\n'"$used"$'\n' in
            *$'\n'"$i"$'\n'*) ;;              # занят — берём следующий
            *) echo "${SUBNET}.${i}"; return 0 ;;
        esac
    done
    die "свободные адреса в ${SUBNET}.0/24 закончились"
}

valid_name() {
    [[ -n "$1" && "$1" != */* && "$1" != *[[:cntrl:]]* && "$1" != *'[Peer]'* ]]
}

activate_saved() {
    local name="$1" svc="$2"
    valid_name "$name" || die "Недопустимое имя клиента"
    resolve_service "$svc"
    svc="$SVC"
    python3 "$STATE_TOOL" activate "$CLIENT_DIR/$svc/$svc-$name-am.conf" "$SERVER_CONF" "$IFACE" "$EXPIRY_FILE" "$name" "$svc" \
        || die "Активация не подтверждена. Проверьте интерфейс и повторите команду awg-client activate $name $svc"
}

add_client() {
    local name="$1" svc="${2:-}" ttl="${3:-}"
    valid_name "$name" || die "Недопустимое имя клиента"
    local when="" note=""
    if [ -n "$ttl" ]; then
        when="$(python3 "$STATE_TOOL" deadline "$ttl")"
        systemctl is-enabled --quiet awg-expire.timer && systemctl is-active --quiet awg-expire.timer \
            || die "Нужен активный awg-expire.timer с автозапуском"
        note=" · до $(date -d "@$when" '+%Y-%m-%d %H:%M')"
    fi
    resolve_service "$svc"; load_obfuscation
    if [ "$4" != default ]; then
        if [ "$SVC" = awg3 ] && [ "$PROFILE_TRAILERS" != on ]; then
            die "TestA, TestB и TestC доступны только на слоях 2.0 и 3.1"
        fi
        MTU=1280
        AWG_OBFUSCATION="$(python3 "$(dirname "$STATE_TOOL")/client_testa.py" "$4" <<<"$AWG_OBFUSCATION")" \
            || die "Не удалось подготовить $4"
    fi
    local outdir="${CLIENT_DIR}/${SVC}"; mkdir -p "$outdir"
    local conf="${outdir}/${SVC}-${name}-am.conf"
    [ -f "$conf" ] && die "клиент '$name' ($SVC) уже существует"

    local cpriv cpub cpsk cip host dns
    cpriv="$(awg genkey)"; cpub="$(printf '%s' "$cpriv" | awg pubkey)"
    cpsk="$(awg genpsk)"; cip="$(next_ip)"
    local key="AWG_ENDPOINT${SVC#awg}"
    host="${!key:-${ENDPOINT:-}}"
    [ -n "$host" ] || host="$(curl -4 -fsS --max-time 10 https://api.ipify.org 2>/dev/null || true)"
    dns="${DNS:-1.1.1.1, 8.8.8.8}"

    # Ключ сервера берём ДО рендера, обычным присваиванием: die внутри $( ) в
    # heredoc убивает только подоболочку — cat дописал бы «PublicKey = »
    # пустым, и клиент получил бы заведомо нерабочий профиль со словом
    # «создан». Здесь отказ виден вызывающему.
    # `|| die` на самом присваивании: без него отказ `awg pubkey` (в отличие от
    # отсутствия ключа, которое ловит сама server_pubkey) убивал бы add_client
    # молча, и проверка на пустоту ниже стала бы недостижимой. Измерено:
    # plain-присваивание с упавшей подстановкой под set -e роняет скрипт.
    local spub
    spub="$(server_pubkey)" || die "не удалось получить публичный ключ сервера — клиент не создан"
    [ -n "$spub" ] || die "публичный ключ сервера пуст — клиент не создан"
    umask 077
    chmod 700 "$CLIENT_DIR" "$outdir"
    [ -n "$cpub" ] || die "Пустой ключ клиента"
    python3 "$STATE_TOOL" expiry "$EXPIRY_FILE" "$name" "$SVC" "$when"
    if ! "$PY" "$EXPORT" --publish "$conf" <<EOF
[Interface]
PrivateKey = ${cpriv}
Address = ${cip}/32
DNS = ${dns}
MTU = ${MTU}
${AWG_OBFUSCATION}

[Peer]
PublicKey = ${spub}
PresharedKey = ${cpsk}
Endpoint = ${host}:${PORT}
AllowedIPs = 0.0.0.0/0, ::/0
PersistentKeepalive = 15
EOF
    then
        python3 "$STATE_TOOL" expiry "$EXPIRY_FILE" "$name" "$SVC" ""
        die "Не удалось записать конфиг"
    fi
    if ! python3 "$STATE_TOOL" append "$SERVER_CONF" <<EOF

[Peer]
# ${name}
PublicKey = ${cpub}
PresharedKey = ${cpsk}
AllowedIPs = ${cip}/32
EOF
    then
        local stem="${conf%-am.conf}"
        rm -f "$conf" "$stem.vpn" "$stem.conf.png" "$stem.vpn.png"
        python3 "$STATE_TOOL" expiry "$EXPIRY_FILE" "$name" "$SVC" ""
        die "Не удалось записать peer"
    fi
    activate_saved "$name" "$SVC"
    log "клиент '$name' ($SVC)${note} создан:"
    log "  conf  : $conf"
    # Путь печатаем по факту наличия файла: QR может не собраться (конфиг не
    # влезает либо нет segno/qrcode), и обещание несуществующего файла отправляет
    # владельца искать его на диске вместо чтения предупреждения выше.
    if [ -f "${outdir}/${SVC}-${name}.conf.png" ]; then
        log "  QR    : ${outdir}/${SVC}-${name}.conf.png"
    else
        log "  QR    : (не создан — см. предупреждение экспортёра выше)"
    fi
    if [ -f "${outdir}/${SVC}-${name}.vpn" ]; then
        log "  vpn://: ${outdir}/${SVC}-${name}.vpn"
    fi
    echo "$conf"
}

# ── удалить клиента ──────────────────────────────────────────────────────────
del_client() {
    local name="$1" svc="${2:-}"
    resolve_service "$svc"
    local outdir="${CLIENT_DIR}/${SVC}"
    local conf="${outdir}/${SVC}-${name}-am.conf"
    [ -f "$conf" ] || die "клиент '$name' ($SVC) не найден"
    local cpriv cpub
    # `|| true` обязателен: под pipefail grep без совпадения отдаёт 1, и
    # удаление умирало без единой строки вывода. В az-awg2 уже исправлено.
    cpriv="$(grep '^PrivateKey' "$conf" | head -1 | cut -d= -f2- | tr -d ' \t' || true)"
    [ -n "$cpriv" ] || die "в конфиге '$conf' нет PrivateKey — по ключу удалять нечего"
    # Проверять здесь обязательно, и вот почему. expire_check зовёт del_client
    # левым операндом ||, а в таком вызове errexit подавлен на ВСЁ тело
    # функции: отказ `awg pubkey` не остановил бы удаление, а оставил бы cpub
    # пустым. Фильтр ниже ищет вхождение подстроки, и пустая входит в любой
    # блок — серверный конфиг вычищался бы целиком, молча, из-под таймера.
    cpub="$(printf '%s' "$cpriv" | awg pubkey)" \
        || die "не удалось вывести публичный ключ клиента из '$conf'"
    [ -n "$cpub" ] || die "пустой публичный ключ клиента ('$conf') — серверный конфиг не трогаю"
    valid_name "$name" || return 1
    python3 "$STATE_TOOL" remove "$SERVER_CONF" "$cpub" || return 1
    if awg set "$IFACE" peer "$cpub" remove 2>/dev/null; then
        local peers
        peers="$(awg show "$IFACE" peers)" || return 1
        if grep -Fxq -- "$cpub" <<< "$peers"; then
            err "Ключ всё ещё активен на $IFACE, срок сохранён"
            return 1
        fi
    else
        local links
        links="$(ip -o link show)" || return 1
        if awk -F': ' -v dev="$IFACE" '$2 == dev || index($2,dev "@")==1 {found=1} END {exit !found}' <<< "$links"; then
            err "Не удалось отозвать доступ на $IFACE, срок сохранён"
            return 1
        fi
    fi
    local base="${outdir}/${SVC}-$name"
    python3 "$STATE_TOOL" expiry "$EXPIRY_FILE" "$name" "$SVC" "" || return 1
    python3 "$STATE_TOOL" remove-exports "$base" || return 1
    log "Клиент удалён"
}

list_clients() {
    local svc="${1:-}"
    resolve_service "$svc"
    ls -1 "${CLIENT_DIR}/${SVC}"/*-am.conf 2>/dev/null \
        | sed "s#.*/${SVC}-##;s/-am.conf//" || true
    return 0
}

# ── пересобрать конфиги под текущий профиль ──────────────────────────────────
regen_all() {
    # сколько конфигов реально изменилось: см. итог в конце функции
    local same=0 changed=0 changed_list="" before after
    # shellcheck disable=SC1090
    . "$SERVICES"
    local svc conf name prof v3 n_left missed=0
    # Ненужные слои отсеиваем ДО resolve_service: она завершается через die(),
    # то есть уронила бы весь regen-all, а не одну итерацию.
    case "${1:-}" in ""|awg2|awg3|awg31) ;; *) die "regen-all [awg2|awg3|awg31]" ;; esac
    for svc in awg2 awg3 awg31; do
        [ -z "${1:-}" ] || [ "$1" = "$svc" ] || continue
        case "$svc" in
            awg2) [ "${LAYER2:-0}" = 1 ] || continue
                  prof="$AWG_DIR/obfuscation.env"; v3="" ;;
            awg31) [ "${LAYER31:-0}" = 1 ] || continue
                   prof="$AWG_DIR/obfuscation31.env"; v3=" --v31" ;;
            awg3) [ "${LAYER3:-0}" = 1 ] || continue
                  prof="$AWG_DIR/obfuscation3.env"; v3=" --v3" ;;
        esac
        [ -d "${CLIENT_DIR}/${svc}" ] || continue
        # Пропуск слоя без профиля остаётся — иначе die() внутри
        # load_obfuscation уронил бы пересборку у всех остальных слоёв. Но
        # молчать о нём нельзя: слой включён, клиенты у него есть, а профиля
        # нет — значит сервер уже на новом профиле, а эти конфиги остались на
        # старом, и соединяться их владельцы перестанут. Итог внизу при этом
        # честно печатал «переимпорт не нужен».
        if [ ! -f "$prof" ]; then
            n_left="$(find "${CLIENT_DIR}/${svc}" -name '*-am.conf' 2>/dev/null | wc -l || true)"
            if [ "$n_left" = 0 ]; then continue; fi
            err "слой $svc ПРОПУЩЕН: нет профиля $prof"
            err "   $n_left конфигов остались на прежнем профиле — эти клиенты не соединятся"
            err "   выпусти профиль (awg-obfuscation$v3 --regenerate --apply) и повтори regen-all"
            missed=$((missed + 1))
            continue
        fi
        resolve_service "$svc"; load_obfuscation
        for conf in "${CLIENT_DIR}/${svc}"/*-am.conf; do
            [ -f "$conf" ] || continue
            name="$(basename "$conf" | sed "s/^${svc}-//;s/-am.conf//")"
            before="$(md5sum "$conf" | cut -d" " -f1)"
            python3 - "$conf" "$AWG_OBFUSCATION" "$(dirname "$STATE_TOOL")" <<'PY' | "$PY" "$EXPORT" --publish "$conf"
import sys
path, block = sys.argv[1], sys.argv[2]
txt = open(path, encoding="utf-8").read().splitlines()
preset = None
if any(line.strip().startswith("# awg-client-preset = ") for line in txt):
    sys.path.insert(0, sys.argv[3])
    import client_testa
    preset = client_testa.saved_preset(txt)
    if preset:
        block = client_testa.render(block, preset, saved=txt)
obf = {"Jc","Jmin","Jmax","S1","S2","S3","S4","H1","H2","H3","H4","I1","I2","I3","I4","I5",
       "HeaderProtectionKey","ContentPaddingAddition","RekeyAfterTime","RekeyTimeout",
       "RejectAfterTime","KeepaliveTimeout","MaxHandshakeAttempts","RandomTrailers","DisableCookies"}
out, in_iface = [], False
for line in txt:
    key = line.split("=", 1)[0].strip() if "=" in line else ""
    if line.strip().startswith("[Interface]"):
        in_iface = True; out.append(line); continue
    if line.strip().startswith("[Peer]"):
        if in_iface:
            # Хвостовые пустые строки [Interface] убираем ПЕРЕД вставкой:
            # иначе каждый прогон regen-all добавлял бы ещё одну, файл
            # менялся бы без единого содержательного изменения, и владелец
            # думал бы, что клиентам пора раздавать конфиги заново.
            while out and not out[-1].strip():
                out.pop()
            out.append("")
            out.extend(block.splitlines()); out.append("")
        in_iface = False; out.append(line); continue
    if preset and in_iface:
        if key == "MTU": continue
        if line.strip() == "# awg-client-preset = " + preset: out.append("MTU = 1280")
    if key in obf:
        continue
    out.append(line)
if [x for x in out if x.strip()] == [x for x in txt if x.strip()]:
    sys.stdout.buffer.write(open(path, "rb").read())
else:
    sys.stdout.write("\n".join(out) + "\n")
PY
            after="$(md5sum "$conf" | cut -d" " -f1)"
            if [ "$before" = "$after" ]; then
                same=$((same+1))
            else
                changed=$((changed+1)); changed_list="$changed_list $svc/$name"
                log "изменён: $svc/$name"
            fi
        done
    done
    # Итог важнее перечисления: после обновления слоя нужно знать не «что-то
    # происходило», а придётся ли людям заново импортировать конфиги.
    if [ "$changed" != 0 ]; then
        log "Конфиги клиентов: $same без изменений, $changed изменено"
        log "   Заново скачать конфиг нужно:$changed_list"
    elif [ "$missed" = 0 ]; then
        log "Конфиги клиентов: $same без изменений — переимпорт не нужен"
    else
        log "Конфиги клиентов: $same без изменений"
    fi
    # Ненулевой код: часть клиентов осталась на прежнем профиле. Обе вызывающих
    # стороны это уже разбирают — install.sh печатает «повтори вручную», бот
    # отвечает отказом, — и до сих пор обеим сообщалось об успехе.
    if [ "$missed" != 0 ]; then
        err "Слоёв пропущено: $missed — конфиги их клиентов НЕ пересобраны"
        return 1
    fi
    return 0
}

# ── временные клиенты ────────────────────────────────────────────────────────
expire_check() {
    [ -f "$EXPIRY_FILE" ] || return 0
    local now name svc when rc=0
    now="$(date +%s)"
    # del_client атомарно заменяет таблицу только после отзыва.
    while IFS=$'\t' read -r name svc when || [ -n "$name" ]; do
        [ -n "$name" ] || continue
        if ! [[ "$when" =~ ^[0-9]{1,12}$ ]]; then
            err "Повреждён срок клиента $name"
            rc=1
        elif [ "$now" -ge "$when" ]; then
            ( del_client "$name" "$svc" ) </dev/null || rc=1
        fi
    done < "$EXPIRY_FILE"
    return "$rc"
}

# Замок берётся на уровне диспетчера, а не внутри функций: expire_check зовёт
# del_client, и второй flock на том же файле дал бы самодедлок.
# Читающие команды (list, overview) оставлены без замка сознательно — иначе
# бот вис бы на всё время восстановления.
case "${1:-}" in
    add|activate|repair-exports|del|regen-all)
        lock_wait 60 "изменение клиентов" \
            || die "занято другой операцией (восстановление? обфускация?) — повтори" ;;
    expire-check)
        # Пропустить тик безопасно: следующий придёт через пять минут, а
        # ожидание кончилось бы SIGTERM по TimeoutStartSec посреди правки.
        lock_try "проверка сроков" \
            || { log "состояние слоя занято — пропускаю тик"; exit 0; } ;;
esac

# A watchdog may be about to restore the previous roster after a crash.
case "${1:-}" in
    add|activate|repair-exports|del|regen-all|expire-check)
        if [[ -f /var/lib/awg3-update/pending.json && ${AWG_RECOVERY_OWNER:-} != awg3 ]]; then
            die "Сначала завершите откат обновления AWG (awg3-update --recover)"
        fi ;;
esac

case "${1:-}" in
    repair-exports|activate)
        [ ! -e "$AWG_DIR/.restore-in-progress" ] && [ ! -e "$AWG_DIR/.migrate-in-progress" ] \
            || die "Сначала завершите восстановление или миграцию" ;;
esac

case "${1:-}" in
    repair-exports) "$PY" "$EXPORT" --repair-tree "$CLIENT_DIR" ;;
    activate)
        [ "$#" = 3 ] || die "awg-client activate NAME SERVICE"
        activate_saved "$2" "$3" ;;
    add)
        [ $# -ge 2 ] || die "укажи имя: add <имя> [awg2|awg3|awg31] [--ttl 2h] [--client-preset default|testa|testb|testc]"
        name="$2"; svc=""; ttl=""; preset=""
        shift 2
        while [ $# -gt 0 ]; do
            case "$1" in
                --client-preset)
                    [[ -z "$preset" && "${2:-}" =~ ^(default|testa|testb|testc)$ ]] || die "Укажите один --client-preset default|testa|testb|testc"
                    preset="$2"; shift 2 ;;
                --ttl) [ -n "${2:-}" ] && [ -z "$ttl" ] || die "Укажите один срок --ttl"; ttl="$2"; shift 2 ;;
                awg2|awg3|awg31|2|3|31|3.1) svc="$1"; shift ;;
                # молчаливое игнорирование незнакомого слова прячет опечатки:
                # запрос на несуществующий слой должен быть ошибкой, а не сюрпризом
                *) die "неизвестный аргумент '$1' (сервисы: awg2|awg3|awg31, срок: --ttl 2h)" ;;
            esac
        done
        [ ! -e "$AWG_DIR/.restore-in-progress" ] || die "Сначала завершите восстановление"
        add_client "$name" "$svc" "$ttl" "${preset:-default}" ;;
    del)
        [ $# -ge 2 ] || die "укажи имя: del <имя> [awg2|awg3|awg31]"
        del_client "$2" "${3:-}" ;;
    list)         list_clients "${2:-}" ;;
    regen-all)    regen_all "${2:-}" ;;
    expire-check) expire_check ;;
    # Справка — это ШАПКА файла, а не все его комментарии: ниже по файлу
    # идут заметки для читателя кода, и владелец получал их вместо справки,
    # начиная с обрубленного шебанга.
    *) awk 'NR==1||/^# *SPDX-/{next} /^#/{sub(/^# ?/,"");print;next} {exit}' "$0"; exit 0 ;;
esac
