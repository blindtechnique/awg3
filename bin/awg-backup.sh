#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
# awg-backup.sh — бэкап и восстановление сервера AmneziaWG.
#
#   awg-backup backup [файл] [--encrypt]   создать архив
#   awg-backup restore <файл>              восстановить (.enc распознаётся сам)
#
# В архиве: ключи сервера, профили обфускации, план сервисов, ВСЕ клиентские
# конфиги и накопленная статистика. Приватные ключи клиентов существуют только
# в их конфигах — без этого каталога восстановленный сервер работает, но всех
# клиентов пришлось бы выдавать заново.
#
# --encrypt: архив шифруется (AES-256, PBKDF2). Бот умеет присылать бэкап в
# чат, а значит копия навсегда оседает в переписке — наружу лучше отдавать
# уже зашифрованный файл.
set -euo pipefail

AWG_DIR=/etc/amnezia/amneziawg
# Метка незавершённого восстановления — по образцу .migrate-in-progress из
# az-awg2. Ставится до первой разрушающей записи, снимается только если
# сервисы поднялись; её видит awg-doctor.
RESTORE_MARK="$AWG_DIR/.restore-in-progress"
DEST=/opt/awg3
OUT_DIR="${AWG_BACKUP_DIR:-/root}"

log() { printf '\033[1;36m[awg-backup]\033[0m %s\n' "$*" >&2; }
err() { printf '\033[1;31m[awg-backup]\033[0m %s\n' "$*" >&2; }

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
        2) err "нет flock (пакет util-linux): $2 идёт без защиты от таймеров" ;;
        *) err "не открыть замок $AWG_LOCK: $2 идёт без защиты от таймеров" ;;
    esac
}
# Для ручных операций: ждём. Отдельный код 1 именно на «не дождались» — у
# `flock -w` на команде код 1 неотличим от отказа самой команды.
lock_wait() {  # lock_wait <секунд> <что защищаем>
    local o=0
    _lock_open || o=$?
    [ "$o" = 0 ] || { _lock_excuse "$o" "$2"; return 0; }
    flock -w "$1" 9 && return 0
    err "$2: за $1 с не удалось взять $AWG_LOCK — идёт другая операция"
    return 1
}
# Для таймеров: не ждём ни секунды. У oneshot-юнитов TimeoutStartSec по
# умолчанию 90 с, и ожидание кончилось бы SIGTERM посреди правки файлов.
lock_try() {  # lock_try <что защищаем>
    local o=0
    _lock_open || o=$?
    [ "$o" = 0 ] || { _lock_excuse "$o" "$1"; return 0; }
    flock -n 9
}
# Скобки и здесь обязательны, но по другой причине, чем в _lock_open:
# `exec` БЕЗ команды применяет перенаправления к самой оболочке НАВСЕГДА,
# так что `exec 9>&- 2>/dev/null` тихо уводил в /dev/null весь дальнейший
# stderr скрипта — вместе с сообщениями о неподнявшихся сервисах.
lock_drop() { { exec 9>&-; } 2>/dev/null || true; }


do_backup() {
    local out="${1:-}"
    local rc=0
    [ -n "$out" ] || out="${OUT_DIR}/awg-backup-$(date +%Y%m%d-%H%M%S).tar.gz"
    local stage; stage="$(mktemp -d)"
    # Счёт клиентских конфигов обязан идти под замком: иначе параллельный
    # `awg-client add` даёт ложное «в архив попало N из N+1».
    lock_wait 60 "снятие бэкапа" || return 1
    log "Сбор файлов…"
    mkdir -p "$stage/amneziawg" "$stage/clients" "$stage/state"

    cp "$AWG_DIR"/*.conf "$AWG_DIR"/*.env "$AWG_DIR"/*.v3 "$AWG_DIR"/*.meta \
        "$stage/amneziawg/" 2>/dev/null || true
    if [ ! -s "$AWG_DIR/services.env" ] || ! cmp -s "$AWG_DIR/services.env" "$stage/amneziawg/services.env"; then
        err "Не удалось сохранить services.env с адресами, портами и маскировкой"
        return 1
    fi
    [ -d "$DEST/clients" ] && cp -r "$DEST/clients/." "$stage/clients/" 2>/dev/null || true
    cp "$DEST/expiry.tsv" "$DEST/install-state.env" "$stage/state/" 2>/dev/null || true
    # stats.db копировать простым cp НЕЛЬЗЯ. База открыта в режиме WAL
    # (awg_stats.py: PRAGMA journal_mode=WAL), свежие записи живут в
    # stats.db-wal, а сам файл базы остаётся заголовком в 4 КиБ. Копия одного
    # лишь stats.db открывается с «no such table» — теряется не часть
    # статистики, а вся схема. Проверено опытом, а не рассуждением.
    #
    # Берём снимок через backup API sqlite: он корректен при живом писателе и
    # даёт один самодостаточный файл. Системный python3, а не venv: venv
    # создаётся только вместе с ботом, а sqlite3 есть в стандартной библиотеке.
    if [ -f "$DEST/stats.db" ]; then
        if ! python3 - "$DEST/stats.db" "$stage/state/stats.db" <<'PYBK'
import sqlite3, sys
src = sqlite3.connect(sys.argv[1], timeout=15)
dst = sqlite3.connect(sys.argv[2])
src.backup(dst)
dst.close(); src.close()
PYBK
        then
            # Намеренно НЕ rc=1. Архив со всеми клиентскими ключами, но без
            # статистики — это хороший архив; бот отдаёт файл только при
            # нулевом коде, и ронять выдачу из-за потерянных счётчиков значит
            # менять мелкую потерю на отсутствие бэкапа вообще. Ключи — другое
            # дело, они невосстановимы, и там код ненулевой.
            err "снимок stats.db не снят — статистика в архив не попала (ключи на месте)"
        fi
    fi

    # Считаем то, что уехало. В az-awg2 этот же `[ -d ] && cp || true` годами
    # был ложен из-за неверного DEST, и архив молча уходил без клиентских
    # ключей. Здесь путь верный, но конструкция та же — значит и проверка
    # нужна та же: только счёт отличает «клиентов нет» от «не скопировались».
    local n_src n_dst
    if [ -d "$DEST/clients" ]; then
        # `|| true` обязателен: под pipefail отказ find роняет присваивание, а
        # значит и весь прогон — ровно в том случае, который надо сообщить.
        n_src="$(find "$DEST/clients" -name '*.conf' 2>/dev/null | wc -l || true)"
        n_dst="$(find "$stage/clients" -name '*.conf' 2>/dev/null | wc -l || true)"
        if [ "$n_dst" != "$n_src" ]; then
            err "в архив попало $n_dst клиентских конфигов из $n_src в $DEST/clients"
            err "приватные ключи клиентов есть ТОЛЬКО там — такой архив их не восстановит"
            rc=1
        elif [ "$n_src" != 0 ]; then
            log "клиентских конфигов в архиве: $n_src"
        fi
    else
        log "$DEST/clients нет — клиентов ещё не выдавали"
    fi

    echo "awg3 backup $(date -u +%FT%TZ)" > "$stage/MANIFEST"
    # Дальше только упаковка уже снятого — держать замок на время tar значит
    # зря ронять тики таймеров на десятки секунд.
    lock_drop
    umask 077
    tar -czf "$out" -C "$stage" .
    rm -rf "$stage"
    chmod 600 "$out"

    if [ -n "${BACKUP_PASS:-}" ]; then
        if command -v openssl >/dev/null 2>&1; then
            if openssl enc -aes-256-cbc -pbkdf2 -iter 200000 -salt \
                -in "$out" -out "$out.enc" -pass env:BACKUP_PASS 2>/dev/null; then
                shred -u "$out" 2>/dev/null || rm -f "$out"
                out="$out.enc"; chmod 600 "$out"
                log "Архив зашифрован (AES-256, PBKDF2)"
            else
                err "не удалось зашифровать — оставляю открытый архив"
            fi
        else
            err "openssl не найден — архив остаётся незашифрованным"
        fi
    fi

    log "Готово: $out ($(du -h "$out" | cut -f1))"
    echo "$out"
    # Неполный архив не должен уезжать в чат как хороший: бот отдаёт файл
    # только при нулевом коде.
    return "$rc"
}

# Раздел архива бывает пуст законно (нет своих custom*.sh, нет lua-файлов
# knot) — тогда копировать нечего и молчать правильно. А вот отказ копирования
# непустого раздела — это половина восстановленного состояния, и раньше он
# уходил в /dev/null вместе с законным «нечего копировать».
_restore_part() {  # _restore_part <каталог в архиве> <куда> <что это>
    [ -d "$1" ] || return 0
    [ -n "$(ls -A "$1" 2>/dev/null || true)" ] || return 0
    cp -r "$1/." "$2/" || { err "не восстановлено: $3 ($1 → $2)"; rc=1; }
    return 0
}

do_restore() {
    local file="$1"
    local orig="$1"          # путь владельца, а не расшифрованная копия в /tmp
    [ -f "$file" ] || { err "файл не найден: $file"; exit 1; }
    # rc — накопитель: прогон не обрывается на первом отказе (файлы уже
    # частично подменены), но код возврата обязан быть ненулевым. Бот печатает
    # «✅ Восстановлено.» ровно по rc = 0 (awg_bot.py:882) — до сих пор эта
    # галочка приходила всегда, даже когда не перезапускалось ничего.
    # svc — отдельно: только он решает судьбу метки, она про «файлы новые,
    # сервисы старые».
    local rc=0 svc=0

    # зашифрованный архив расшифровываем во временный файл
    if [ "$file" != "${file%.enc}" ]; then
        if [ -z "${BACKUP_PASS:-}" ] && (exec </dev/tty) 2>/dev/null; then
            read -rsp "Пароль архива: " BACKUP_PASS < /dev/tty; echo >&2
            # export обязателен: openssl читает пароль ИЗ ОКРУЖЕНИЯ
            # (-pass env:…), а read создаёт обычную переменную оболочки.
            # Без него введённый с клавиатуры правильный пароль давал
            # «No environment variable BACKUP_PASS» и, с заглушённым stderr,
            # сообщение «неверный пароль или битый архив». То есть
            # восстановление зашифрованного архива в интерактиве не работало
            # никогда — работал только путь BACKUP_PASS=… в окружении.
            # На стороне создания архива export уже стоит, ниже по файлу.
            export BACKUP_PASS
        fi
        [ -n "${BACKUP_PASS:-}" ] || { err "нужен пароль для $file"; exit 2; }
        # НЕ local: тело trap в одинарных кавычках вычисляется в момент выхода
        # ОБОЛОЧКИ, когда do_restore давно вернулась и её local уже уничтожен.
        # Под set -u trap падал на «unbound variable»: расшифрованный архив с
        # приватными ключами сервера и ВСЕХ клиентов оставался лежать в /tmp, а
        # скрипт отдавал 1 сразу после строки «Восстановление завершено» — тот,
        # кто читает код возврата, видел отказ на успешном восстановлении.
        # ${_dec:-} — на случай выхода до присваивания: trap исполняется всегда.
        _dec="$(mktemp /tmp/awg-restore.XXXXXX.tar.gz)"
        trap 'rm -f "${_dec:-}"' EXIT
        openssl enc -d -aes-256-cbc -pbkdf2 -iter 200000 \
            -in "$file" -out "$_dec" -pass env:BACKUP_PASS 2>/dev/null \
            || { err "неверный пароль или битый архив"; exit 2; }
        file="$_dec"
    fi

    local stage; stage="$(mktemp -d)"
    log "Распаковка…"
    tar -xzf "$file" -C "$stage"
    [ -f "$stage/MANIFEST" ] || { err "не похоже на бэкап awg3"; exit 1; }

    # Замок берём после проверки архива и ДО первой разрушающей записи: если
    # его не дождались, не тронуто ещё ничего и метка не поставлена.
    lock_wait 120 "восстановление" || return 1
    if grep -Eq "^LAYER31=['\"]?1" "$AWG_DIR/services.env" 2>/dev/null &&
       ! grep -Eq "^LAYER31=['\"]?1" "$stage/amneziawg/services.env" 2>/dev/null; then
        err "В архиве нет действующего слоя 3.1. Восстановление остановлено до изменения файлов."
        return 1
    fi
    mkdir -p "$AWG_DIR" "$DEST/clients"
    # Метка ставится ДО первой разрушающей записи. Имя с точки: cp по маске *
    # её не затрёт и в следующий архив она не уедет.
    {
        printf 'MARK_STARTED=%s\n' "$(date -u +%FT%TZ 2>/dev/null || echo '?')"
        printf 'MARK_ARCHIVE=%s\n' "$orig"
    } > "$RESTORE_MARK"
    # Адрес сервера — единственное поле services.env, которое принадлежит
    # МАШИНЕ, а не установке. Архив приносит адрес прежней машины, и порядок
    # «сначала install.sh, потом restore» означает, что свежий адрес всегда
    # записывается ПЕРЕД восстановлением и всегда им перекрывался — молча.
    # После этого на мёртвый адрес уезжали не только восстановленные конфиги,
    # но и все НОВЫЕ: awg-client берёт хост только отсюда.
    local ep_local ep_arch
    ep_local="$( . "$AWG_DIR/services.env" 2>/dev/null || true; printf '%s' "${ENDPOINT:-}" )"
    _restore_part "$stage/amneziawg" "$AWG_DIR" "серверные конфиги и профили"
    ep_arch="$( . "$AWG_DIR/services.env" 2>/dev/null || true; printf '%s' "${ENDPOINT:-}" )"
    if [ -n "$ep_local" ] && [ -n "$ep_arch" ] && [ "$ep_local" != "$ep_arch" ]; then
        # Побеждает местное: оно записано установщиком на ЭТОЙ машине и
        # соответствует реальности, архивное — свойство машины, которой больше
        # нет. Асимметрия и решает: эта ошибка видна на экране и лечится
        # напечатанной тут же командой, обратная — невидима, отравляет каждого
        # нового клиента и лечится командой, о которой владелец не знает.
        sed -i "s|^ENDPOINT=.*|ENDPOINT='$ep_local'|" "$AWG_DIR/services.env"
        err "адрес сервера оставлен нынешний: $ep_local"
        err "Общий адрес в архиве был $ep_arch. Индивидуальные адреса слоёв восстановлены."
        err "Проверьте сохранённые файлы. Если адрес изменился, их нужно обновить и раздать заново."
        err "Для выбора адреса и пересборки файлов запустите bash /opt/awg3/install.sh --endpoints"
    fi
    # Каталог клиентских ключей: пустой он означает не отказ копирования, а
    # архив без ключей — и тот, кто на него рассчитывает, обязан это узнать.
    if [ -n "$(ls -A "$stage/clients" 2>/dev/null || true)" ]; then
        cp -r "$stage/clients/." "$DEST/clients/" || {
            err "не скопированы клиентские конфиги в $DEST/clients"; rc=1; }
    else
        err "в архиве нет клиентских конфигов — приватные ключи клиентов"
        err "существуют только там, восстановить выданные конфиги нечем."
        rc=1
    fi
    _restore_part "$stage/state" "$DEST" "сроки и состояние установки"
    # Тот же адрес лежит в архиве ВТОРОЙ копией — в install-state.env, и она
    # приезжает сюда строкой выше, уже после починки services.env. Сама по себе
    # она безобидна: awg-client берёт хост только из services.env. Опасен
    # следующий прогон install.sh — endpoint_final читает
    # ${AWG_ENDPOINT:-${ENDPOINT:-}}, то есть state ПЕРВЫМ, и обычное
    # обновление тихо возвращает адрес мёртвой машины в services.env. Починка
    # выше отменяется задним числом, через неделю и без единой строки в выводе.
    if [ -n "$ep_local" ] && [ -f "$DEST/install-state.env" ]; then
        local ep_state
        ep_state="$( . "$DEST/install-state.env" 2>/dev/null || true; printf '%s' "${AWG_ENDPOINT:-}" )"
        if [ -n "$ep_state" ] && [ "$ep_state" != "$ep_local" ]; then
            sed -i "s|^AWG_ENDPOINT=.*|AWG_ENDPOINT='$ep_local'|" "$DEST/install-state.env" \
                || { err "в install-state.env остался архивный адрес $ep_state"
                     err "следующий прогон install.sh вернёт его в services.env"; rc=1; }
        fi
    fi
    # Токен и список админов бота — та же беда, что с адресом, и лечится так же.
    # install-state.env приезжает из архива целиком, а живой bot.env в архив не
    # попадает и здесь не обновляется. Сами по себе расхождения молчат, но
    # следующий обычный прогон install.sh сорсит state и зовёт _deploy_bot,
    # который перепишет bot.env архивными значениями: отозванный у BotFather
    # токен убьёт бота, а удалённый ранее chat_id вернёт человеку доступ к меню
    # вместе с кнопкой «Бэкап» — она отдаёт в чат архив со всеми ключами.
    # Между restore и install.sh может пройти неделя.
    #
    # Побеждает живой bot.env: он и есть то, с чем бот работает сейчас. Если
    # его нет (переезд на новую машину, бот ещё не поставлен) — спорить не с
    # чем, архивное значение остаётся.
    if [ -f "$DEST/bot.env" ] && [ -f "$DEST/install-state.env" ]; then
        local k live st
        for k in AWG_BOT_TOKEN AWG_BOT_ADMINS; do
            live="$(sed -n "s/^$k=//p" "$DEST/bot.env" 2>/dev/null | head -1 | tr -d "'\"")"
            [ -n "$live" ] || continue
            st="$( . "$DEST/install-state.env" 2>/dev/null || true; eval "printf '%s' \"\${$k:-}\"" )"
            [ "$st" = "$live" ] && continue
            # Ключа может не быть вовсе (state от прежних версий): sed по
            # несуществующей строке молча ничего не делает, и живое значение
            # потерялось бы — _deploy_bot получил бы пустой список админов.
            if grep -q "^$k=" "$DEST/install-state.env" 2>/dev/null; then
                sed -i "s|^$k=.*|$k='$live'|" "$DEST/install-state.env" \
                    || { err "в install-state.env остался архивный $k"; rc=1; continue; }
            else
                printf "%s='%s'\n" "$k" "$live" >> "$DEST/install-state.env" \
                    || { err "не дописан $k в install-state.env"; rc=1; continue; }
            fi
            err "$k взят из работающего bot.env, а не из архива"
        done
    fi
    # Осиротевшие журналы прежней базы. Без этого sqlite при следующем
    # открытии проигрывает старый -wal ПОВЕРХ положенного файла и отдаёт
    # данные прежней установки вместо восстановленных — молча, без ошибки.
    # Проверено опытом: архив на 7 записей, после восстановления читается 500
    # прежних. Удалять их можно только под замком, из-под живого поллера — нет.
    # Но только если база ИЗ АРХИВА действительно легла. Архив без stats.db —
    # штатный путь: при отказе снимка do_backup говорит об этом и намеренно НЕ
    # роняет код возврата. Тогда этот rm сносит журналы ЖИВОЙ базы, а сам файл
    # stats.db остаётся четырёхкилобайтным заголовком — вся схема живёт в -wal.
    # После такого sqlite отвечает «no such table» на всё: уничтожается не часть
    # статистики, а вся база, молча и на операции, которую запускают ради
    # спасения данных.
    if [ -f "$stage/state/stats.db" ]; then
        rm -f "$DEST/stats.db-wal" "$DEST/stats.db-shm"
    fi
    chmod 600 "$AWG_DIR"/* 2>/dev/null || true
    rm -rf "$stage"
    # Отпускаем ДО перезапуска: сервисы состояния слоя не трогают, а держать
    # замок ещё и на них значило бы ронять тики таймеров без пользы.
    lock_drop

    log "Перезапуск сервисов…"
    # Без services.env оба флага берут умолчание 0, и весь блок ниже
    # становится пустым: не поднимается ни один интерфейс, и раньше об этом
    # не печаталось ни строки.
    if [ -f "$AWG_DIR/services.env" ]; then
        # shellcheck disable=SC1090
        . "$AWG_DIR/services.env" 2>/dev/null || { err "services.env битый"; rc=1; }
    else
        err "services.env не восстановлен — перезапускать нечего и нечем,"
        err "сервер остался на прежней конфигурации."
        rc=1; svc=1
    fi
    # 2>/dev/null снято сознательно: только так причина отказа доезжает до
    # бота — он показывает stderr исключительно при ненулевом коде.
    _svc() {  # _svc <что сломается, если не встанет> <юнит>
        local why="$1"; shift
        systemctl restart "$@" || {
            err "не перезапущено: $* — $why"
            err "  смотри: journalctl -u $1 -n 30 --no-pager"
            rc=1; svc=1
        }
    }
    if [ "${LAYER2:-0}" = 1 ]; then
        _svc "тоннель 2.0 не поднят, не подключится никто" "awg-quick@${IFACE2:-awg2}"
    fi
    if [ "${LAYER3:-0}" = 1 ]; then
        if [ "${KMOD3:-0}" = 1 ]; then u3="awg-quick@${IFACE3:-awg3}"; else u3="awg3@${IFACE3:-awg3}"; fi
        _svc "тоннель 3.0 не поднят" "$u3"
    fi
    if [ "${LAYER31:-0}" = 1 ]; then
        systemctl enable "awg3@$IFACE31" || rc=1
        _svc "тоннель 3.1 не поднят" "awg3@$IFACE31"
    fi
    if [ "$svc" = 0 ]; then rm -f "$RESTORE_MARK"; fi
    log "Восстановление завершено. Проверка: awg-doctor"
    if [ "$rc" != 0 ]; then
        err "восстановление доехало НЕ полностью — что именно, сказано выше."
        [ "$svc" = 0 ] || err "метка $RESTORE_MARK оставлена: awg-doctor напомнит."
    fi
    return "$rc"
}

# --encrypt может стоять и вторым, и третьим аргументом
if [ "${2:-}" = "--encrypt" ] || [ "${3:-}" = "--encrypt" ]; then
    if [ -z "${BACKUP_PASS:-}" ]; then
        if (exec </dev/tty) 2>/dev/null; then
            read -rsp "Пароль для архива: " BACKUP_PASS < /dev/tty; echo >&2
        else
            err "нужен пароль: BACKUP_PASS=… awg-backup backup --encrypt"; exit 2
        fi
    fi
    export BACKUP_PASS
fi

case "${1:-}" in
    backup)  do_backup "$(printf '%s' "${2:-}" | grep -v '^--' || true)" ;;
    restore) [ $# -ge 2 ] || { err "укажи файл: restore <файл>"; exit 2; }; do_restore "$2" ;;
    # Справка — это ШАПКА файла, а не все его комментарии: ниже по файлу
    # идут заметки для читателя кода, и владелец получал их вместо справки,
    # начиная с обрубленного шебанга.
    *) awk 'NR==1||/^# *SPDX-/{next} /^#/{sub(/^# ?/,"");print;next} {exit}' "$0"; exit 0 ;;
esac
