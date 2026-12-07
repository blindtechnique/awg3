#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
awg_bot.py — Telegram-бот управления сервером AmneziaWG.
Полностью кнопочный (единственная команда /start). Старается жить одним
сообщением: каждое нажатие РЕДАКТИРУЕТ текущее сообщение, а не шлёт новое.
Файлы (конфиги/QR/бэкап) — отдельными сообщениями (их редактировать нельзя).
"""

import asyncio
from pathlib import Path
import tempfile
import glob
import html
import json
import os
import re
import shlex
import socket
import subprocess
import sys
import time

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import (
    Message, FSInputFile, CallbackQuery,
    InlineKeyboardMarkup, InlineKeyboardButton,
)

TOKEN = os.environ.get("AWG_BOT_TOKEN", "")
ADMINS = {int(x) for x in os.environ.get("AWG_BOT_ADMINS", "").replace(" ", "").split(",") if x}
CLIENT_SH = os.environ.get("AWG_CLIENT_SH", "/usr/local/bin/awg-client")
DOCTOR_SH = os.environ.get("AWG_DOCTOR_SH", "/usr/local/bin/awg-doctor")
OBF_SH = os.environ.get("AWG_OBF_SH", "/usr/local/bin/awg-obfuscation")
BACKUP_SH = os.environ.get("AWG_BACKUP_SH", "/usr/local/bin/awg-backup")
CLIENT_DIR = os.environ.get("AWG_CLIENT_DIR", "/opt/awg3/clients")
STATS_PY = os.environ.get("AWG_STATS_PY", "/opt/awg3/awg_stats.py")
EXPORT_PY = os.environ.get("AWG_EXPORT_PY", "/opt/awg3/awg-export.py")
VENV_PY = os.environ.get("AWG_VENV_PY", "/opt/awg3/venv/bin/python")
SERVICES_ENV = os.environ.get("AWG_SERVICES_ENV", "/etc/amnezia/amneziawg/services.env")
STATUS_FILE = os.environ.get("AWG_UPDATE_STATUS", "/opt/awg3/az-update-status.json")
INSTALL_SH_URL = os.environ.get(
    "AWG_INSTALL_SH_URL",
    "https://raw.githubusercontent.com/blindtechnique/awg3/main/install.sh")
LOG_DIR = "/var/log"

if not TOKEN or not ADMINS:
    print("AWG_BOT_TOKEN и AWG_BOT_ADMINS обязательны (systemd Environment=)", file=sys.stderr)
    sys.exit(1)


NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
PY = VENV_PY if os.path.exists(VENV_PY) else "python3"
bot = Bot(TOKEN)
dp = Dispatcher(storage=MemoryStorage())
_pending_restore = set()


class Flow(StatesGroup):
    name = State()




UPDATE_UNIT = "az-awg-update"
UPDATE_LOG = f"{LOG_DIR}/az-awg-update.log"
UPDATE_STATUS = STATUS_FILE + ".safe"
UPDATE_ROOT = Path("/opt/awg3")
UPDATE_CLI = "/usr/local/bin/awg3-update"
OFFICIAL = "https://raw.githubusercontent.com/blindtechnique/awg3/"
UPDATE_LABELS = {
    "starting": "⏳ Загружаю обновление и готовлю резервную копию.",
    "updating": "⏳ Копия проверена. Обновляю сервер.",
    "checking": "🔎 Проверяю настройки, службы и туннели.",
    "recovering": "↩️ Проверка или установка не прошла. Возвращаю предыдущую версию.",
    "ok": "✅ Обновление установлено. Проверка пройдена.",
    "rolled_back": "↩️ Обновление отменено. Предыдущая версия восстановлена и проверена.",
    "recovery_failed": "🚨 Откат или повторная проверка не завершились успешно. Проверьте сервер по SSH.",
    "unknown": "⚠️ Нет подтверждения успешного обновления. Проверьте журнал на сервере.",
}
FINAL_CODES = {"ok": 0, "rolled_back": 2, "recovery_failed": 3}


def save_update(data):
    data = dict(data, time=int(time.time()))
    with tempfile.NamedTemporaryFile("w", dir=Path(UPDATE_STATUS).parent, delete=False) as f:
        json.dump(data, f)
    try:
        os.replace(f.name, UPDATE_STATUS)
    finally:
        Path(f.name).unlink(missing_ok=True)


def read_update():
    try:
        data = json.loads(Path(UPDATE_STATUS).read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def update_text(data):
    if not data:
        return "Пока нет сведений об обновлении через бота."
    phase = data.get("phase")
    if phase not in FINAL_CODES and phase != "unknown" and not unit_active(UPDATE_UNIT):
        phase = "unknown"
    lines = [UPDATE_LABELS.get(phase, UPDATE_LABELS["unknown"])]
    if data.get("time"):
        lines.append(time.strftime("%d.%m.%Y %H:%M:%S UTC", time.gmtime(data["time"])))
    if data.get("backup"):
        lines.append("Архив на VPS\n<code>" + html.escape(str(data["backup"])) + "</code>")
    lines.append("Журнал на VPS\n<code>" + UPDATE_LOG + "</code>")
    return "\n\n".join(lines)


def start_update():
    # A separate service keeps the running Python process alive when the bot
    # is replaced or rolled back. systemd also rejects concurrent starts.
    if not (UPDATE_ROOT / "bot.env").is_file():
        return "Не найден bot.env. Сначала обновите сервер по SSH."
    if unit_active(UPDATE_UNIT):
        return "Обновление уже выполняется. Откройте результат через несколько минут."
    try:
        fd = os.open(UPDATE_LOG, os.O_CREAT | os.O_APPEND | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        try:
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
    except OSError:
        return "Не удалось открыть журнал обновления на VPS."
    rc, _, _ = run(["systemd-run", "--collect", "--unit=" + UPDATE_UNIT,
                    "-p", "Type=exec", "-p", f"EnvironmentFile={UPDATE_ROOT}/bot.env",
                    "-p", "StandardOutput=append:" + UPDATE_LOG,
                    "-p", "StandardError=append:" + UPDATE_LOG,
                    "--", sys.executable, os.path.abspath(__file__), "--update-worker"], timeout=30)
    if rc:
        return "Не удалось подтвердить запуск. Проверьте на VPS командой systemctl status az-awg-update."
    return "⏳ Обновление запущено. Бот может перезапуститься. Итог придёт отдельным сообщением."


def run_update():
    # Credentials are read by systemd, never passed on the command line or to git.
    env = {k: v for k, v in os.environ.items() if k not in ("AWG_BOT_TOKEN", "AWG_BOT_ADMINS")}
    env["AWG_UPDATE_RESULT"] = UPDATE_STATUS

    def execute(args):
        return subprocess.run(args, stdin=subprocess.DEVNULL, env=env).returncode

    if INSTALL_SH_URL.startswith(OFFICIAL) and INSTALL_SH_URL.endswith("/install.sh"):
        # Prefer the channel recorded by the last installation over an old bot URL.
        branch_file = UPDATE_ROOT / ".branch"
        branch = (branch_file.read_text().strip() if branch_file.is_file()
                  else INSTALL_SH_URL[len(OFFICIAL):-len("/install.sh")])
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]*", branch):
            raise ValueError("Недопустимая ветка")
        return execute([UPDATE_CLI, branch])
    # Keep explicitly configured mirrors. Never fall back to plain --update.
    with tempfile.TemporaryDirectory() as work:
        script = Path(work) / "install.sh"
        if execute(["curl", "-fsSL", "-o", str(script), "--", INSTALL_SH_URL]):
            return 1
        if "# AWG_SAFE_UPDATE_API=1" not in script.read_text().splitlines() or execute(["bash", "-n", str(script)]):
            print("Установщик не подтвердил поддержку отката и отчёта для бота.", flush=True)
            return 1
        return execute(["bash", str(script), "--safe-update"])


async def notify_update(text):
    pending = set(ADMINS)
    for attempt in range(30):
        for admin in list(pending):
            try:
                await bot.send_message(admin, text, parse_mode="HTML")
            except Exception:
                continue
            pending.remove(admin)
        if not pending:
            return
        if attempt < 29:
            await asyncio.sleep(10)
    print("Не всем администраторам удалось отправить результат. Он доступен в меню.", flush=True)


async def update_worker():
    save_update({"phase": "starting"})
    try:
        rc = await asyncio.to_thread(run_update)
    except (OSError, ValueError) as exc:
        print("Ошибка запуска обновления — " + type(exc).__name__, flush=True)
        rc = 1
    data = read_update()
    # A failed download or invalid argument can also exit with 2 or 3.
    # Require both the installer's explicit outcome and the corresponding exit code.
    if FINAL_CODES.get(data.get("phase")) != rc:
        data["phase"] = "unknown"
        rc = 1
    save_update(data)
    await notify_update(update_text(data))
    return rc


async def worker_main():
    try:
        return await update_worker()
    finally:
        await bot.session.close()


def is_admin(cid: int) -> bool:
    return cid in ADMINS


def run(cmd: list, timeout: int = 180, env: dict = None) -> tuple:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True,
                           timeout=timeout, stdin=subprocess.DEVNULL, env=env)
        return p.returncode, p.stdout.strip(), p.stderr.strip()
    except subprocess.TimeoutExpired:
        return 1, "", "timeout"
    except Exception as e:  # noqa: BLE001
        return 1, "", str(e)




def stats(*a) -> str:
    rc, out, err = run([PY, STATS_PY, *a])
    return out or err or "нет данных"


def server_host() -> str:
    """Адрес, который видят клиенты: домен или IP из плана сервисов."""
    try:
        for line in open(SERVICES_ENV, encoding="utf-8"):
            if line.startswith("ENDPOINT="):
                h = line.split("=", 1)[1].strip().strip("'\"")
                if h:
                    return h
    except OSError:
        pass
    try:
        return socket.gethostname()
    except Exception:  # noqa: BLE001
        return "server"


# ── фоновые долгие операции (systemd-run: переживают рестарт бота) ──────────

def obf_env() -> dict:
    """awg-obfuscation.sh применяет профиль к конфигу своего слоя. Имена
    интерфейсов берём из services.env: они выбираются при установке."""
    env = dict(os.environ)
    i2, i3 = "awg2", "awg3"
    try:
        for line in open(SERVICES_ENV, encoding="utf-8"):
            line = line.strip()
            if line.startswith("IFACE2="):
                i2 = line.split("=", 1)[1].strip("'\"")
            elif line.startswith("IFACE3="):
                i3 = line.split("=", 1)[1].strip("'\"")
    except OSError:
        pass
    env["AWG_IFACE2"] = i2
    env["AWG_IFACE3"] = i3
    return env


# пресеты те же, что предлагает установщик; router и low объявлены без
# header protection, паддинга и таймингов — на слое 3.0 это значит, что он
# обфусцирует ровно как 2.0
OBF_PRESETS = ("router", "low", "medium", "high", "paranoid")
# исход операции пишется сюда: /run очищается при перезагрузке, и старый
# результат не притворится свежим
OBF_RESULT_FILE = "/run/awg-obf-reconf.result"
OBF_WEAK_FOR_V3 = ("router", "low")


def layer_client_count(v3: bool):
    """Сколько клиентов потеряют доступ при смене профиля этого слоя.

    None — определить не удалось. Это не то же самое, что «клиентов нет»:
    awg_names отбрасывает код возврата, и любая ошибка `awg-client list` дала
    бы успокоительный ноль ровно тогда, когда со слоем что-то не так."""
    rc, out, _ = run([CLIENT_SH, "list", "awg3" if v3 else "awg2"])
    if rc != 0:
        return None
    return len({s.strip() for s in out.splitlines() if NAME_RE.match(s.strip())})


def obf_apply_cmd(v3: bool, preset: str = "", tpl: str = "", parallel=False) -> list:
    """Команда для transient-юнита: сменить профиль слоя и перевыпустить конфиги.

    Пути к конфигам не передаём: awg-obfuscation.sh сам читает services.env и
    берёт интерфейс своего слоя.

    regen-all не выполняется, если профиль не лёг на сервер вовсе: иначе
    клиентам раздались бы конфиги от профиля, которого там нет. А вот при коде 3
    («в файлы легло, до туннеля не доехало») он нужен: конфиг сервера уже
    изменился, и клиенты обязаны за ним последовать.

    Исход пишется в файл, а не в лог: юнит запущен с --collect и до опроса не
    доживает, а хвост лога забивает regen-all — по строке на каждый конфиг.
    """
    parts = [shlex.quote(OBF_SH)]
    if v3:
        parts.append("--v3")
    # --regenerate обязателен даже при смене пресета. Без него host, MTU и fp
    # берутся из дефолтов скрипта, и первая же смена профиля из бота стирает
    # Endpoint и MTU, записанные установщиком. Явный --preset при этом сильнее
    # сохранённого — ради этого и делался приоритет флагов.
    if parallel:
        # Ignore legacy interface overrides. --v31 resolves only its own targets.
        parts = [shlex.quote(OBF_SH), "--v31"]
    parts.append("--regenerate")
    if preset:
        parts += ["--preset", shlex.quote(preset)]
        if tpl and tpl != "auto":
            parts += ["--template", shlex.quote(tpl)]
    parts.append("--apply")
    r = shlex.quote(OBF_RESULT_FILE)
    return ["bash", "-c", "\n".join([
        ": > " + r,
        " ".join(parts),
        "rc=$?",
        'if [ "$rc" = 0 ]; then ph=applied',
        'elif [ "$rc" = 3 ]; then ph=unconfirmed',
        "else echo result=apply_failed > " + r + "; exit 1",
        "fi",
        "if " + shlex.quote(CLIENT_SH) + " regen-all " + ("awg31" if parallel else "awg3" if v3 else "awg2") + "; then echo result=$ph > " + r,
        "else echo result=regen_failed > " + r + "; exit 1",
        "fi",
    ])]


def obf_result() -> str:
    """Исход операции — из файла, а не из хвоста лога.

    regen-all печатает по строке на каждый клиентский конфиг, и предупреждения
    обфускатора гарантированно выпадают из окна лога. Кода возврата тоже не
    остаётся — юнит запущен с --collect и до опроса не доживает."""
    try:
        for line in open(OBF_RESULT_FILE, encoding="utf-8"):
            if line.startswith("result="):
                return line.split("=", 1)[1].strip()
    except OSError:
        pass
    return ""


def obf_result_note(res: str, ver: str, logf: str) -> str:
    if res == "applied":
        return (f"✅ Профиль слоя {ver} применён, конфиги клиентов пересозданы.\n"
                f"⚠️ Каждому клиенту слоя {ver} нужно заново скачать и импортировать "
                f"конфиг.\nПорты и ключи не менялись.")
    if res == "unconfirmed":
        return (f"⚠️ Профиль записан и конфиги пересозданы, но демон не подтвердил "
                f"параметры awg3 — туннель может работать как 2.0.\nЛог: {logf}")
    if res == "regen_failed":
        return (f"❌ Сервер уже на новом профиле, а конфиги клиентов пересоздать не "
                f"удалось: клиенты слоя {ver} сейчас без связи.\n"
                f"Повтори вручную: <code>awg-client regen-all</code>\nЛог: {logf}")
    if res == "apply_failed":
        return (f"❌ Профиль не применён. Конфиги клиентов НЕ трогались.\nЛог: {logf}")
    return (f"❓ Операция завершилась, но исход неизвестен (юнит убит?).\n"
            f"Проверь состояние: 🩺 Диагностика.\nЛог: {logf}")


def unit_active(unit: str) -> bool:
    rc, out, _ = run(["systemctl", "is-active", unit], timeout=10)
    return out.strip() in ("active", "activating")


def start_bg_unit(unit: str, cmd: list, logfile: str) -> tuple:
    """Запустить команду фоновым transient-юнитом с логом в файл.
    systemd-run --collect убирает юнит после завершения (даже failed)."""
    if unit_active(unit):
        return 1, "", "операция уже выполняется"
    open(logfile, "w").close()
    full = ["systemd-run", "--collect", f"--unit={unit}",
            "-p", f"StandardOutput=append:{logfile}",
            "-p", f"StandardError=append:{logfile}", "--"] + cmd
    return run(full, timeout=30)


def log_tail(logfile: str, lines: int = 14, width: int = 3200) -> str:
    try:
        data = open(logfile, encoding="utf-8", errors="ignore").read()
    except OSError:
        return "(лог пуст)"
    tail = "\n".join(data.splitlines()[-lines:])
    return tail[-width:] if tail else "(лог пуст)"


def read_status() -> dict:
    try:
        return json.load(open(STATUS_FILE, encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def write_status_flag(**kw):
    try:
        cur = read_status()
        cur.update(kw)
        json.dump(cur, open(STATUS_FILE, "w", encoding="utf-8"), ensure_ascii=False)
    except Exception:  # noqa: BLE001
        pass


async def watch_unit(c: CallbackQuery, unit: str, logfile: str, title: str,
                     done_note: str, back_cb: str = "upd:menu",
                     poll: float = 4.0, max_minutes: int = 95):
    """Живой прогресс: редактируем одно сообщение хвостом лога, пока юнит жив."""
    started = time.time()
    while unit_active(unit):
        if time.time() - started > max_minutes * 60:
            await show(c, f"{title}\n⚠️ Превышен лимит {max_minutes} мин — "
                          "смотри лог на сервере.", kb([back(back_cb)]))
            return
        await show(c, f"{title}\n<pre>{html.escape(log_tail(logfile))}</pre>",
                   kb([back(back_cb)]), stamp=True)
        await asyncio.sleep(poll)
    # юнит завершился (--collect убрал его; результат — по логу/статусу)
    await show(c, f"{title}\n<pre>{html.escape(log_tail(logfile))}</pre>\n\n{done_note}",
               kb([back(back_cb)]), stamp=True)



def kb(rows) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t, callback_data=d) for t, d in row] for row in rows])


def back(cb="menu:main"):
    return [("⬅️ Назад", cb)]


async def show(c: CallbackQuery, text: str, markup: InlineKeyboardMarkup, stamp: bool = False):
    """Редактировать текущее сообщение (жить одним сообщением). Если нельзя
    (текст не изменился / предыдущее — не текстовое после файла) — послать новое."""
    if stamp:
        text = f"{text}\n\n<i>обновлено {time.strftime('%H:%M:%S')}</i>"
    try:
        await c.message.edit_text(text, parse_mode="HTML", reply_markup=markup)
    except TelegramBadRequest:
        try:
            await c.message.answer(text, parse_mode="HTML", reply_markup=markup)
        except Exception:  # noqa: BLE001
            pass


# ── меню ──────────────────────────────────────────────────────────────────────

def endpoint_header(l2, l3):
    # Read on every menu opening so a standalone address change needs no bot restart.
    default = server_host()
    custom = {}
    try:
        with open(SERVICES_ENV, encoding="utf-8") as stream:
            for line in stream:
                key, _, value = line.partition("=")
                if key in ("AWG_ENDPOINT2", "AWG_ENDPOINT3", "AWG_ENDPOINT31"):
                    custom[key] = value.strip().strip("'\"")
    except OSError:
        pass
    rows = [("2.0", "2", l2), (primary_version(), "3", l3), ("3.1", "31", has_parallel31())]
    hosts = [(label, custom.get("AWG_ENDPOINT" + slot) or default) for label, slot, on in rows if on]
    if not any(custom.values()):
        return " · <code>" + html.escape(default) + "</code>"
    return "".join(f"\nAWG {label} · <code>{html.escape(host)}</code>" for label, host in hosts)


def menu_header() -> str:
    # в шапке показываем, какие слои реально подняты
    _l2, _l3 = layers_available()
    ver = " + ".join(v for v, enabled in (("2.0", _l2), (primary_version(), _l3)) if enabled)
    if has_parallel31():
        ver += " + 3.1"
    return (f"🔐 <b>AmneziaWG {ver}</b>{endpoint_header(_l2, _l3)}\n"
            "Выбери действие:")


def main_menu() -> InlineKeyboardMarkup:
    return kb([
        [("👥 Клиенты", "clients:menu")],
        [("ℹ️ Информация", "info:server"), ("🩺 Диагностика", "doctor:run")],
        [("🔄 Обновление", "upd:menu")],
        [("🛡 Обфускация", "obf:menu")],
        [("💾 Бэкап", "backup:run"), ("♻️ Восстановить", "restore:ask")],
    ])


def upd_menu() -> InlineKeyboardMarkup:
    return kb([
        [("🔎 Проверить обновления", "upd:check")],
        [("🛡 Безопасное обновление AWG", "upd:awg")],
        [("📋 Результат обновления", "upd:result")],
        [("🛠 Перенастроить обфускацию", "reconf:preset")],
        back(),
    ])


def has_awg_layer() -> bool:
    """Наш слой AmneziaWG 2.0 установлен."""
    return os.path.exists(SERVICES_ENV)


def has_parallel31():
    try:
        with open(SERVICES_ENV, encoding="utf-8") as stream:
            return any(line.strip() in ("LAYER31=1", "LAYER31='1'", 'LAYER31="1"')
                       for line in stream)
    except OSError:
        return False


def layers_available() -> tuple:
    """(есть_2_0, есть_3_0) по services.env.

    Слои независимы: 2.0 живёт на kernel-модуле, 3.0 — на userspace-демоне
    amneziawg-go, у каждого свои интерфейсы, порты и профиль обфускации.
    Установщик мог поднять любой из них или оба сразу.
    """
    l2, l3 = True, False
    try:
        for line in open(SERVICES_ENV, encoding="utf-8"):
            line = line.strip()
            if line.startswith("LAYER2="):
                l2 = line.split("=", 1)[1].strip("'\"") == "1"
            elif line.startswith("LAYER3="):
                l3 = line.split("=", 1)[1].strip("'\"") == "1"
    except OSError:
        pass
    return l2, l3


# человекочитаемые названия сервисов обоих слоёв
def primary_version():
    try:
        with open(os.path.join(os.path.dirname(SERVICES_ENV), "obfuscation3.env"), encoding="utf-8") as stream:
            for line in stream:
                key, _, value = line.partition("=")
                if key == "AWG_RandomTrailers" and value.strip().strip("'\"") == "on":
                    return "3.1"
        return "3.0"
    except OSError:
        return "3.x"


def service_title(svc):
    version = {"awg2": "2.0", "awg31": "3.1"}.get(svc)
    if svc == "awg3":
        version = primary_version()
    return "AmneziaWG " + version if version else svc


SVC_TAG = {"awg2": "🔒²", "awg3": "🔒³", "awg31": "🔒³·¹"}


def render_doctor(out: str, err: str = "") -> str:
    """awg-doctor --json → аккуратный экран в стиле остальных.

    Сырой вывод скрипта в чат не годится: там ANSI-раскраска, которая в Telegram
    превращается в мусор вида «[1;32m», и никакой структуры. Поэтому берём JSON
    и рисуем сами — разделы жирным, статусы кружками, итог отдельной строкой.
    """
    try:
        data = json.loads(out)
    except (ValueError, TypeError):
        # скрипт не смог даже стартовать (слой не установлен и т.п.)
        msg = (err or out or "").strip() or "не удалось получить результат"
        return f"🩺 <b>Диагностика</b>\n\n{html.escape(msg[:1500])}"

    icon = {"OK": "🟢", "FAIL": "🔴", "WARN": "🟡"}
    lines, first = [], True
    for ch in data.get("checks", []):
        st, text = ch.get("status", ""), html.escape(ch.get("text", ""))
        if st == "SECTION":
            lines.append(("" if first else "\n") + f"<b>{text}</b>")
            first = False
        else:
            lines.append(f"{icon.get(st, '•')} {text}")

    problems = data.get("problems", 0)
    total = sum(1 for ch in data.get("checks", []) if ch.get("status") != "SECTION")
    warns = sum(1 for ch in data.get("checks", []) if ch.get("status") == "WARN")
    if problems:
        tail = f"🔴 <b>Проблем: {problems}</b> из {total} проверок"
    elif warns:
        tail = f"🟡 <b>Всё работает</b>, замечаний: {warns}"
    else:
        tail = f"🟢 <b>Всё в порядке</b> — {total} проверок пройдено"
    return "🩺 <b>Диагностика</b>\n\n" + "\n".join(lines) + "\n\n" + tail


def render_selftest(out: str) -> str:
    """awg-selftest → тот же стиль: файл строкой, замечания под ним."""
    body = []
    for ln in (out or "").splitlines():
        s = ln.strip()
        if not s:
            continue
        if s.startswith("✓"):
            body.append("🟢 " + html.escape(s[1:].strip()))
        elif s.startswith("✗"):
            body.append("🔴 " + html.escape(s[1:].strip()))
        elif s.startswith(("конфигов с проблемами", "проверено")):
            body.append("\n<b>" + html.escape(s) + "</b>")
        else:
            body.append("   <i>" + html.escape(s) + "</i>")
    if not body:
        body = ["клиентских конфигов не найдено"]
    return "📄 <b>Проверка выдаваемых конфигов</b>\n\n" + "\n".join(body)[:3500]


def clients_menu() -> InlineKeyboardMarkup:
    rows = []
    _l2, _l3 = layers_available()
    # подпись зависит от того, какие слои подняты
    _lbl = "➕ AmneziaWG " + " / ".join(v for v, enabled in (("2.0", _l2), (primary_version(), _l3)) if enabled)
    if has_parallel31():
        _lbl += " / 3.1"
    rows.append([(_lbl, "awg:menu")])
    rows.append([("⏳ Временный клиент", "temp:menu")])
    rows.append([("📋 Список клиентов", "clients:list")])
    rows.append(back())
    return kb(rows)


def client_menu(svc: str, name: str) -> InlineKeyboardMarkup:
    return kb([
        [("ℹ️ Информация", f"clinfo:{svc}:{name}")],
        [("📥 Скачать конфиг", f"cldl:{svc}:{name}")],
        [("🗑 Удалить", f"cldel:{svc}:{name}")],
        [("⬅️ К списку", "clients:list")],
    ])


# ── списки ────────────────────────────────────────────────────────────────────

def awg_names(svc: str) -> list:
    rc, out, _ = run([CLIENT_SH, "list", svc])
    return [s.strip() for s in out.splitlines() if NAME_RE.match(s.strip())]


# ── отправка артефактов (отдельными сообщениями) ─────────────────────────────

def profile_note(path: str) -> str:
    with open(path, encoding="utf-8") as conf:
        fields = {k.strip(): v.strip() for line in conf
                  for k, sep, v in [line.partition("=")] if sep}
    flags = [f"{k}={fields[k]}" for k in ("RandomTrailers", "DisableCookies")
             if fields.get(k) in ("on", "off")]
    if flags:
        return ("\n\nAmneziaWG 3.1 · " + ", ".join(flags) +
                ". Нужен совместимый клиент, например AmneziaVPN 5.0.1.5+.")
    if any(fields.get(k) for k in ("HeaderProtectionKey", "ContentPaddingAddition",
                                    "RekeyAfterTime", "RekeyTimeout", "RejectAfterTime",
                                    "KeepaliveTimeout", "MaxHandshakeAttempts")):
        return ("\n\nAmneziaVPN 5.0.1.5+ может показать «version 3.1». "
                "В этом профиле RandomTrailers и DisableCookies отсутствуют.")
    return ""


def svc_is_v3(svc: str) -> bool:
    """Слой 3.0: у него отдельные сервисы и отдельный профиль обфускации."""
    return svc in ("awg3", "awg31")


CLIENT_PRESETS = {
    "testa": "TestA · QUIC Initial (МТС)",
    "testb": "TestB · DNS-ответ, 128 байт",
    "testc": "TestC · Случайные 64 байта",
}


def preset_note(preset):
    return " · " + CLIENT_PRESETS[preset].split(" · ")[0] if preset in CLIENT_PRESETS else ""


def endpoint_note(path: str) -> str:
    # The user may have kept older files. Show exactly what this attachment uses.
    with open(path, encoding="utf-8") as conf:
        for line in conf:
            match = re.fullmatch(r"(?i)\s*Endpoint\s*=\s*([a-z0-9._:\[\]-]+:\d+)\s*(?:#.*)?", line.strip())
            if match:
                return "\nEndpoint = " + match[1]
    return ""


async def send_awg_files(chat: int, svc: str, name: str):
    # Use one private snapshot throughout asynchronous delivery. Historical
    # QR paths can be ambiguous even when the original .conf is correct.
    original = Path(CLIENT_DIR) / svc / f"{svc}-{name}-am.conf"
    if not original.is_file() or original.is_symlink():
        await bot.send_message(chat, "Конфиг клиента не найден. Обновите список.")
        return False
    with tempfile.TemporaryDirectory() as tmp:
        base = os.path.join(tmp, f"{svc}-{name}")
        conf = base + "-am.conf"
        rc, _, _ = run([sys.executable, EXPORT_PY, original.as_posix(), "--name", f"{svc}-{name}",
                        "--outdir", tmp, "--snapshot"])
        if rc or not os.path.isfile(conf) or not os.path.isfile(base + ".vpn"):
            await bot.send_message(chat, "Не удалось проверить экспорт. Запустите awg-client repair-exports.")
            return False
        await send_snapshot(chat, svc, name, conf, base + ".conf.png", base + ".vpn")


async def send_snapshot(chat, svc, name, conf, qr, vpn):
    if os.path.exists(conf):
        with open(conf, encoding="utf-8") as stream:
            markers = {line.strip() for line in stream if line.lstrip().startswith("# awg-client-preset")}
            preset = next((preset_note(key) for key in CLIENT_PRESETS
                           if "# awg-client-preset = " + key in markers), "")
        await bot.send_document(
            chat, FSInputFile(conf, filename=f"{name}.conf"),
            caption=f"📄 {svc}/{name} — AmneziaWG" + preset + endpoint_note(conf)
                    + (profile_note(conf) if svc_is_v3(svc) else ""))
    # getsize > 0 — страховка от битого нулевого PNG: send_photo на пустом файле
    # роняет хендлер целиком, и пользователь остаётся с «⏳ Создаю…» навсегда.
    if os.path.exists(qr) and os.path.getsize(qr) > 0:
        # Telegram may rescale a photo. Keep the original module grid available
        # for dense profiles and fall back to a document if the photo is refused.
        original = os.path.getsize(conf) > 2953
        try:
            await bot.send_photo(chat, FSInputFile(qr),
                                 caption="📱 QR — отсканируй в приложении AmneziaWG")
        except TelegramBadRequest:
            original = True
        if original:
            try:
                await bot.send_document(
                    chat, FSInputFile(qr, filename=f"{name}-QR.png"),
                    caption="QR без сжатия. Если фото не читается, откройте этот PNG в полном размере. "
                            "Он содержит приватный ключ, как и файл .conf.")
            except TelegramBadRequest:
                await bot.send_message(chat, "Telegram отклонил PNG. Используйте файл .conf или ссылку.")
    else:
        # Молча пропасть QR не должен: экспортёр теперь не падает на слишком
        # длинном конфиге, а просто не делает картинку — объясняем, что дальше.
        await bot.send_message(
            chat, "ℹ️ QR недоступен. Проверьте размер конфига и библиотеку QR. "
                  "Импортируй файл .conf или ссылку vpn:// ниже.")
    if os.path.exists(vpn):
        with open(vpn, encoding="utf-8") as stream:
            uri = stream.read().strip()
        if len(uri) > 4096:
            await bot.send_document(chat, FSInputFile(vpn, filename=f"{name}-vpn.txt"),
                                    caption="🔗 Скопируй ссылку vpn:// целиком из файла в AmneziaVPN.")
            return
        await bot.send_message(chat, "🔗 <b>Ссылка vpn:// для приложения Amnezia</b>", parse_mode="HTML")
        await bot.send_message(chat, f"<code>{html.escape(uri)}</code>", parse_mode="HTML")


# ── /start ───────────────────────────────────────────────────────────────────

@dp.message(Command("start"))
async def cmd_start(m: Message, state: FSMContext):
    if not is_admin(m.chat.id):
        return await m.answer("⛔️ Доступ запрещён.")
    await state.clear()
    await m.answer(menu_header(), parse_mode="HTML", reply_markup=main_menu())


# ── ввод имени клиента ───────────────────────────────────────────────────────

@dp.message(Flow.name, F.text)
async def on_name(m: Message, state: FSMContext):
    if not is_admin(m.chat.id):
        return
    name = m.text.strip()
    if not NAME_RE.match(name):
        return await m.answer("Имя: 1–32 символа (буквы, цифры, _ , -). Ещё раз:")
    data = await state.get_data()
    await state.clear()
    mid = data.get("_mid")
    try:
        await m.delete()                     # убрать введённое имя — меньше сообщений
    except Exception:  # noqa: BLE001
        pass

    async def upd(text, markup=None):        # редактируем исходное сообщение диалога
        if mid:
            try:
                return await bot.edit_message_text(text, m.chat.id, mid,
                                                   parse_mode="HTML", reply_markup=markup)
            except Exception:  # noqa: BLE001
                pass
        await m.answer(text, parse_mode="HTML", reply_markup=markup)

    kind = data.get("kind")
    if kind in ("awg", "temp_awg"):
        svc = data["svc"]; ttl = data.get("ttl")
        await upd(f"⏳ Создаю <b>{html.escape(name)}</b> ({svc})…")
        cmd = [CLIENT_SH, "add", name, svc] + (["--ttl", ttl] if ttl else [])
        preset = data.get("preset")
        if preset in CLIENT_PRESETS:
            cmd.extend(["--client-preset", preset])
        rc, out, err = run(cmd)
        if rc != 0:
            return await upd(f"❌ {html.escape(err or out)}", main_menu())
        if await send_awg_files(m.chat.id, svc, name) is False:
            return await upd("Клиент создан, но выдача файлов не завершена. Повторите скачивание.", main_menu())
        await upd(f"✅ <b>{html.escape(name)}</b> ({svc}) готов" + preset_note(preset)
                  + (f" · удалится через {ttl}" if ttl else ""))
    await m.answer(menu_header(), parse_mode="HTML", reply_markup=main_menu())


async def ask_name(c: CallbackQuery, state: FSMContext, **data):
    await state.set_state(Flow.name)
    data["_mid"] = c.message.message_id      # чтобы дальше редактировать это же сообщение
    await state.set_data(data)
    await show(c, "✍️ Введи имя клиента (буквы, цифры, _ , -):",
               kb([[("✖️ Отмена", "menu:main")]]))


# ── все callbacks (через show() — редактирование одного сообщения) ───────────

@dp.callback_query()
async def on_cb(c: CallbackQuery, state: FSMContext):
    if not is_admin(c.message.chat.id):
        return await c.answer("⛔️", show_alert=True)
    d = c.data or ""
    await c.answer()

    if d == "menu:main":
        await state.clear()
        return await show(c, menu_header(), main_menu())

    if d == "info:server":
        return await show(c, stats("server"),
                          kb([[("🔄 Обновить", "info:server")], back()]), stamp=True)

    if d == "clients:menu":
        return await show(c, "👥 <b>Клиенты</b>", clients_menu())

    if d == "clients:list" or d.startswith("clients:list:"):
        page = int(d.rsplit(":", 1)[1]) if d.rsplit(":", 1)[1].isdigit() else 0
        items = []
        for svc in ("awg2", "awg3", "awg31"):
            items += [(svc, n) for n in awg_names(svc)]
        rows = []
        size = 60
        page = min(page, max(0, (len(items) - 1) // size))
        for svc, n in items[page * size:(page + 1) * size]:
            rows.append([(f"{SVC_TAG[svc]} {n}", f"cli:{svc}:{n}")])
        nav = []
        if page:
            nav.append(("←", f"clients:list:{page - 1}"))
        if len(items) > (page + 1) * size:
            nav.append(("→", f"clients:list:{page + 1}"))
        if nav:
            rows.append(nav)
        if not rows:
            rows = [[("(клиентов нет)", "clients:menu")]]
        rows.append(back("clients:menu"))
        _l2, _l3 = layers_available()
        legend = "Выбери клиента:"
        if _l2 and _l3:
            legend += "\n🔒² AmneziaWG 2.0   🔒³ " + service_title("awg3")
        if has_parallel31():
            legend += "\n🔒³·¹ Отдельный профиль 3.1"
        return await show(c, legend, kb(rows))

    if d.startswith("cli:"):
        _, svc, name = d.split(":", 2)
        return await show(c, f"👤 <b>{html.escape(name)}</b>\n{service_title(svc)}",
                          client_menu(svc, name))

    if d.startswith("clinfo:"):
        _, svc, name = d.split(":", 2)
        # имя уникально внутри слоя: одинаковые имена в 2.0 и 3.0 — норма,
        # поэтому статистику всегда просим с указанием слоя
        return await show(c, stats("client", name, svc),
                          kb([[("🔄 Обновить", f"clinfo:{svc}:{name}")],
                              [("⬅️ Назад", f"cli:{svc}:{name}")]]), stamp=True)

    if d.startswith("cldl:"):
        _, svc, name = d.split(":", 2)
        await show(c, f"📥 Отправляю конфиг <b>{html.escape(name)}</b>…",
                   kb([[("⬅️ Назад", f"cli:{svc}:{name}")]]))
        await send_awg_files(c.message.chat.id, svc, name)
        return await c.message.answer(menu_header(), parse_mode="HTML",
                                      reply_markup=main_menu())

    if d.startswith("cldel:"):
        _, svc, name = d.split(":", 2)
        return await show(c, f"🗑 Удалить <b>{html.escape(name)}</b> ({service_title(svc)})?\n"
                          "<i>Клиент потеряет доступ сразу.</i>",
                          kb([[("❌ Удалить", f"cldelok:{svc}:{name}")],
                              [("⬅️ Отмена", f"cli:{svc}:{name}")]]))

    if d.startswith("cldelok:"):
        _, svc, name = d.split(":", 2)
        rc, out, err = run([CLIENT_SH, "del", name, svc])
        txt = (f"🗑 Удалён: {html.escape(name)}" if rc == 0
               else f"❌ {html.escape(err or out)[:500]}")
        return await show(c, txt, kb([[("⬅️ К списку", "clients:list")], back()]))

    if d == "awg:menu":
        _l2, _l3 = layers_available()
        if has_parallel31():
            rows = [[(service_title(svc), "awgsvc:" + svc)] for svc, enabled in
                    (("awg2", _l2), ("awg3", _l3), ("awg31", True)) if enabled]
            return await show(c, "Выберите независимый профиль", kb(rows + [back("clients:menu")]))
        if _l2 and _l3:
            return await show(c, "Версия протокола:\n"
                                 f"<i>{primary_version()} — header protection, content padding и"
                                 " рандомные тайминги; нужны свежие клиенты.\n"
                                 "2.0 — работает с любыми, включая старые.</i>",
                              kb([[("AmneziaWG 2.0", "awgsvc:awg2")],
                                  [(service_title("awg3"), "awgsvc:awg3")],
                                  back("clients:menu")]))
        d = "awgsvc:" + ("awg3" if _l3 else "awg2")

    if d == "temp:menu":
        _l2, _l3 = layers_available()
        rows = []
        if _l2:
            rows.append([("🔒² AmneziaWG 2.0", "temptype:awg2")])
        if _l3:
            rows.append([("🔒³ " + service_title("awg3"), "temptype:awg3")])
        if has_parallel31():
            rows.append([("🔒³·¹ AmneziaWG 3.1", "temptype:awg31")])
        rows.append(back("clients:menu"))
        return await show(c, "Временный клиент — слой:", kb(rows))

    if d.startswith("temptype:"):
        svc = d.split(":", 1)[1]
        return await show(c, "Время жизни (авто-удаление):", kb([
            [("1 час", f"tempad:{svc}:1h"), ("6 часов", f"tempad:{svc}:6h")],
            [("1 день", f"tempad:{svc}:1d"), ("7 дней", f"tempad:{svc}:7d")],
            [("30 дней", f"tempad:{svc}:30d")], back("temp:menu")]))

    if d.startswith(("awgsvc:", "tempad:", "awgpreset:")):
        parts = d.split(":")
        action = parts[0]
        if len(parts) != {"awgsvc": 2, "tempad": 3, "awgpreset": 4}[action]:
            return
        svc = parts[1]
        ttl = parts[2] if action != "awgsvc" else ""
        if svc not in SVC_TAG or ttl not in ("", "1h", "6h", "1d", "7d", "30d"):
            return
        if action == "tempad" and not ttl:
            return
        legacy = svc == "awg3" and primary_version() != "3.1"
        if action != "awgpreset" and not legacy:
            prefix = f"awgpreset:{svc}:{ttl}:"
            previous = "temptype:" + svc if ttl else ("awg:menu" if has_parallel31() or all(layers_available()) else "clients:menu")
            rows = [[("По настройкам слоя", prefix + "default")]]
            rows.extend([(label, prefix + key)] for key, label in CLIENT_PRESETS.items())
            return await show(c, service_title(svc) + (f" · {ttl}" if ttl else "") +
                              "\n\nВыберите маскировку нового клиента. У каждого TestA свой пакет QUIC. "
                              "Он сохраняется при повторной выдаче. Для TestA/B/C Jc = 0, MTU = 1280. "
                              "Настройки сервера и других клиентов сохранятся.", kb(rows + [back(previous)]))
        preset = parts[3] if action == "awgpreset" else "default"
        if preset != "default" and (legacy or preset not in CLIENT_PRESETS):
            return
        return await ask_name(c, state, kind="temp_awg" if ttl else "awg", svc=svc, ttl=ttl, preset=preset)

    if d == "upd:menu":
        return await show(c, "🔄 <b>Обновление</b>", upd_menu())

    if d == "upd:check":
        await show(c, "🔎 Сверяю версии с апстримом…", kb([back("upd:menu")]))
        rc, out, err = await asyncio.get_event_loop().run_in_executor(
            None, lambda: run(["/opt/awg3/awg-upstream-check.sh"], timeout=90))
        body = html.escape((out or err or "").strip()[-3000:]) or "(пусто)"
        head = ("🔎 <b>Проверка обновлений</b>\n"
                + ("Есть что обновить — кнопка «Безопасное обновление AWG»."
                   if rc == 10 else "Всё актуально.")
                + "\n\n")
        return await show(c, head + f"<pre>{body}</pre>", kb([
            [("🛡 Безопасное обновление AWG", "upd:awg")], back("upd:menu")]))

    if d == "upd:result":
        return await show(c, update_text(read_update()),
                          kb([[("🔄 Обновить статус", "upd:result")], back("upd:menu")]))
    if d in ("upd:awg", "updawg:go"):
        return await show(c, "🛡 <b>Безопасное обновление AWG</b>\n\n"
                          "Сначала сохраню и проверю бэкап. После установки проверю настройки, "
                          "клиентов и туннели. При ошибке верну предыдущую версию и повторю проверку.\n\n"
                          "Возможен короткий разрыв связи. Итог получат администраторы.",
                          kb([[("✅ Обновить с откатом при ошибке", "updawg:safe")], back("upd:menu")]))
    if d == "updawg:safe":
        message = await asyncio.to_thread(start_update)
        return await show(c, message, kb([[("📋 Результат обновления", "upd:result")], back("upd:menu")]))

    # ── перенастройка обфускации кнопками (порты и клиентские ключи не меняются)
    #    reconf:*  — слой 2.0, reconf3:* — слой 3.0. Шаги и вид меню одинаковые.
    if d == "reconf:preset":
        _l2, _l3 = layers_available()
        if _l3 and _l2:
            # оба слоя: сперва спрашиваем, какому менять профиль
            return await show(c, "🛠 <b>Перенастройка обфускации</b>\nКакой слой:",
                              kb([[("AmneziaWG 2.0", "reconf:preset:2")],
                                  [(service_title("awg3"), "reconf3:preset")],
                                  back("upd:menu")]))
        if _l3 and not _l2:
            d = "reconf3:preset"
    if d in ("reconf:preset", "reconf:preset:2", "reconf3:preset"):
        p = "reconf3" if d.startswith("reconf3") else "reconf"
        ttl = " " + primary_version() if p == "reconf3" else ""
        # Для слоя 3.0 «поменьше шума» значит не то, что для 2.0: router и low
        # объявлены с header_protection=False, content_padding=None и
        # timings=False. Выбрав их, владелец получает слой 3.0 без единого
        # признака 3.0 — и потом ищет поломку там, где её нет.
        hint = ("\n\n⚠️ <b>router</b> и <b>low</b> — без header protection, "
                "паддинга и таймингов: без опций 3.1 слой работает как 2.0.\n"
                "Полный набор функций начинается с <b>medium</b>." if p == "reconf3" else "")
        return await show(c, f"🛠 <b>Перенастройка обфускации{ttl}</b>\n"
                          f"Интенсивность:{hint}",
                          kb([[("router", f"{p}:p:router"), ("low", f"{p}:p:low")],
                              [("medium", f"{p}:p:medium"), ("high", f"{p}:p:high")],
                              [("paranoid", f"{p}:p:paranoid")], back("obf:menu")]))
    if d.startswith("reconf:p:") or d.startswith("reconf3:p:"):
        p, _, preset = d.split(":", 2)
        return await show(c, f"Пресет <b>{preset}</b>. Мимикрия:",
                          kb([[("авто", f"{p}:t:{preset}:auto"),
                               ("quic", f"{p}:t:{preset}:quic"),
                               ("tls", f"{p}:t:{preset}:tls")],
                              [("web", f"{p}:t:{preset}:web"),
                               ("voip", f"{p}:t:{preset}:voip"),
                               ("dns", f"{p}:t:{preset}:dns")],
                              [("mixed", f"{p}:t:{preset}:mixed")],
                              back(f"{p}:preset")]))
    if d.startswith("obf:31:"):
        return await show(c, "Эта кнопка устарела. Для добавления 3.1 с сохранением клиентов "
                          "запустите install.sh --add31 на сервере.", kb([back("obf:menu")]))
    if d.startswith("reconf:t:") or d.startswith("reconf3:t:") \
            or d in ("obf:regen", "obf:regen:3"):
        # Шаг подтверждения. Раньше выбор шаблона применял профиль СРАЗУ, и одно
        # случайное нажатие отключало всех клиентов слоя без единого вопроса.
        # Кнопка «новые сигнатуры» делала то же самое и вовсе без экрана: она
        # зовёт --regenerate, а тот сам ставит APPLY=1 и перезапускает интерфейс.
        if d.startswith("obf:regen"):
            v3 = d.endswith(":3"); preset = ""; tpl = ""
            go = "obf:regen:go:3" if v3 else "obf:regen:go"
            btn, home = "🎲 Да, перевыпустить сигнатуры", "obf:menu"
        else:
            p, _, preset, tpl = d.split(":", 3)
            v3 = p == "reconf3"
            go = f"{p}:go:{preset}:{tpl}"
            btn, home = "✅ Да, сменить профиль", f"{p}:preset"
        ver, other = ("awg3", "2.0") if v3 else ("2.0", "awg3")
        n = layer_client_count(v3)
        who = (f"<b>{n}</b>" if n is not None
               else "<b>не удалось определить</b> — проверь <code>awg-client list</code>")
        if preset:
            what = f"Новый профиль: <b>{preset}</b> / {tpl}"
            weak = ("\n⚠️ Пресет <b>{}</b> объявлен без header protection. Слой awg3 "
                    "сохранит выбранные опции 3.1.".format(preset)
                    if v3 and preset in OBF_WEAK_FOR_V3 else "")
        else:
            what = ("Пресет остаётся прежним. Параметры генерируются заново "
                    "(I-пакеты и H-диапазоны).")
            weak = ""
        return await show(
            c,
            f"⚠️ <b>Смена профиля обфускации — слой {ver}</b>\n"
            f"{what}{weak}\n\n"
            f"Параметры обфускации обязаны совпадать на сервере и у клиента, "
            f"поэтому <b>все выданные конфиги слоя {ver} перестанут работать</b>.\n"
            f"• затронуто клиентов: {who}\n"
            f"• конфиги пересоздадутся сами, но каждому придётся заново скачать "
            f"свой (Клиенты → имя → Скачать конфиг)\n"
            f"• туннель слоя {ver} на время операции разорвётся\n"
            f"• слой {other} продолжит работать: его профиль не меняется",
            kb([[(btn, go)], back(home)]))

    if d.startswith("reconf:go:") or d.startswith("reconf3:go:") \
            or d.startswith("obf:regen:go"):
        if d.startswith("obf:regen:go"):
            v3 = d.endswith(":3"); preset = ""; tpl = ""
        else:
            p, _, preset, tpl = d.split(":", 3)
            v3 = p == "reconf3"
        ver = "awg3" if v3 else "2.0"
        # Операция долгая: смена профиля перезапускает интерфейс, а regen-all
        # на сотне клиентов идёт минутами. В обработчике callback её держать
        # нельзя — Telegram оборвёт запрос, а бот всё это время глухой.
        # Юнит заодно служит замком: второй админ получит отказ, а не гонку.
        unit = "awg-obf-reconf"
        logf = f"{LOG_DIR}/awg-obf-reconf.log"
        rc, _, err = start_bg_unit(unit, obf_apply_cmd(v3, preset, tpl), logf)
        if rc != 0:
            return await show(c, f"❌ {html.escape(err)[:400]}", kb([back("obf:menu")]))
        title = (f"🛠 <b>Меняю профиль {ver} на {preset}/{tpl}…</b>" if preset
                 else f"🎲 <b>Перевыпускаю сигнатуры слоя {ver}…</b>")
        await watch_unit(c, unit, logf, title, "", back_cb="obf:menu")
        return await show(c, f"🛠 <b>Слой {ver}</b>\n"
                          f"<pre>{html.escape(log_tail(logf))}</pre>\n\n"
                          f"{obf_result_note(obf_result(), ver, logf)}",
                          kb([back("obf:menu")]), stamp=True)

    if d in ("doctor:run", "doctor:deep", "doctor:selftest"):
        deep = d == "doctor:deep"
        if d == "doctor:selftest":
            await show(c, "🩺 Проверяю выдаваемые конфиги…", kb([back()]))
            rc, out, err = run([PY, "/opt/awg3/awg-selftest.py", "--all"],
                               timeout=120)
            body = render_selftest(out or err)
        else:
            await show(c, "🩺 Проверяю связность…" +
                       ("\n<i>глубокая проверка поднимает клиента в namespace, "
                        "это до минуты</i>" if deep else ""), kb([back()]))
            rc, out, err = run(["/usr/local/bin/awg-doctor", "--json"]
                               + (["--deep"] if deep else []), timeout=240)
            body = render_doctor(out, err)
        rows = [[("🔄 Ещё раз", d)]]
        if d != "doctor:deep":
            rows.append([("🔬 Глубокая проверка", "doctor:deep")])
        if d != "doctor:selftest":
            rows.append([("📄 Проверить конфиги клиентов", "doctor:selftest")])
        rows.append(back())
        return await show(c, body, kb(rows), stamp=True)

    if d.startswith("parallel31:"):
        if not has_parallel31():
            return await show(c, "Отдельный слой 3.1 не установлен", kb([back("obf:menu")]))
        action = d.split(":", 1)[1]
        if action == "show":
            _, out, err = run([OBF_SH, "--v31", "--show"])
            rows = [[(p, "parallel31:ask:" + p)] for p in ("router", "low", "medium", "high", "paranoid")]
            rows.append([("Обновить сигнатуры", "parallel31:ask:keep")])
            rows.append(back("obf:menu"))
            return await show(c, "<b>Отдельный слой 3.1</b>\n<code>" +
                              html.escape((out or err)[:3300]) + "</code>\nВыберите новый пресет", kb(rows))
        step, _, preset = action.partition(":")
        if preset not in ("router", "low", "medium", "high", "paranoid", "keep"):
            return
        if step == "ask":
            return await show(c, "Изменится только отдельный профиль 3.1. "
                              "Всем его клиентам нужно будет заново импортировать конфиги.",
                              kb([[("Да, сменить профиль 3.1", "parallel31:go:" + preset)],
                                  back("parallel31:show")]))
        if step != "go":
            return
        cmd = obf_apply_cmd(True, "" if preset == "keep" else preset, parallel=True)
        logf = f"{LOG_DIR}/awg-obf-reconf.log"
        rc, _, err = start_bg_unit("awg-obf-reconf", cmd, logf)
        if rc:
            return await show(c, html.escape(err)[:400], kb([back("obf:menu")]))
        await watch_unit(c, "awg-obf-reconf", logf, "Обновляю отдельный профиль 3.1", "", back_cb="obf:menu")
        return await show(c, obf_result_note(obf_result(), "3.1", logf), kb([back("obf:menu")]))

    if d == "obf:menu":
        # у слоёв 2.0 и 3.0 отдельные профили (obfuscation.env / obfuscation3.env):
        # разные интерфейсы, разные датапасы. Если стоят оба — показываем оба ряда.
        _l2, _l3 = layers_available()
        # «Сменить» раньше вело на obf:regen, который пресет НЕ меняет — он
        # лишь перевыпускает сигнатуры внутри прежнего пресета. Смена пресета
        # жила в меню обновлений, где её никто не искал.
        rows = []
        if _l2:
            rows.append([("👁 Показать 2.0", "obf:show"), ("🎲 Новые сигнатуры 2.0", "obf:regen")]
                        if _l3 else [("👁 Показать", "obf:show"),
                                     ("🎲 Новые сигнатуры", "obf:regen")])
        if has_parallel31():
            rows.append([("Отдельный профиль 3.1", "parallel31:show")])
        if _l3:
            rows.append([("👁 Показать awg3", "obf:show:3"),
                         ("🎲 Новые сигнатуры awg3", "obf:regen:3")])
        rows.append([("🛠 Сменить пресет", "reconf:preset")])
        rows.append(back())
        return await show(c, "🛡 Обфускация:", kb(rows))
    if d in ("obf:show", "obf:show:3"):
        v3 = d.endswith(":3")
        rc, out, err = run([OBF_SH] + (["--v3"] if v3 else []) + ["--show"], env=obf_env())
        head = f"🛡 <b>{service_title('awg3')}</b>\n" if v3 else ""
        return await show(c, f"{head}<code>{html.escape((out or err)[:3500])}</code>",
                          kb([back("obf:menu")]))
    if d == "backup:run":
        if c.message.chat.id <= 0:
            return await show(c, "Получить ключи можно только в личном чате.", kb([back()]))
        await show(c, "💾 Создаю бэкап…", kb([back()]))
        rc, out, err = run([BACKUP_SH, "backup", "--telegram"], timeout=300)
        path = out.splitlines()[-1].strip() if out else ""
        if rc == 0 and os.path.exists(path):
            await bot.send_document(c.message.chat.id, FSInputFile(path, filename=os.path.basename(path)),
                                    caption="Копия содержит приватные ключи. Храните её в защищённом месте. Настройки бота сохраняются отдельно.")
            return await show(c, "✅ Бэкап отправлен.", kb([back()]))
        return await show(c, f"❌ {html.escape(err or out)[:800]}", kb([back()]))

    if d == "restore:ask":
        _pending_restore.add(c.message.chat.id)
        return await show(c, "♻️ Пришли подписанный .tar.gz этого сервера. Для старых копий, .enc и переноса используй SSH.",
                          kb([[("✖️ Отмена", "menu:main")]]))


# ── приём файла бэкапа ───────────────────────────────────────────────────────

@dp.message(F.document)
async def on_document(m: Message):
    if not is_admin(m.chat.id) or m.chat.id not in _pending_restore:
        return
    fn = (m.document.file_name or "").lower()
    if not fn.endswith((".tar.gz", ".tgz")):
        return await m.answer("Нужен .tar.gz от «Бэкап».")
    _pending_restore.discard(m.chat.id)
    if m.chat.id <= 0:
        return await m.answer("Восстановление доступно только в личном чате.")
    with tempfile.TemporaryDirectory() as work:
        dst = os.path.join(work, "backup.tar.gz")
        f = await bot.get_file(m.document.file_id)
        await bot.download_file(f.file_path, dst)
        note = await m.answer("Проверяю подпись и состав копии перед восстановлением…")
        rc, out, err = run([BACKUP_SH, "restore", dst, "--telegram"], timeout=300)
    await note.edit_text("✅ Восстановлено." if rc == 0 else f"❌ {html.escape(err or out)[:800]}",
                         parse_mode="HTML")
    await m.answer(menu_header(), parse_mode="HTML", reply_markup=main_menu())


# Compatibility with completion markers left by the previous bot.
async def report_pending():
    """После рестарта бота (перезагрузка сервера / обновление слоя) — отчитаться
    о завершившихся фоновых операциях. Флаг reported ставится ТОЛЬКО после
    успешной отправки: сразу после ребута сеть может быть не готова, поэтому
    ждём и повторяем — иначе отчёт потеряется навсегда."""
    st = read_status()
    # (сообщение, каким флагом пометить после успешной отправки)
    jobs = []
    if st.get("awg_upd") == "ok" and not st.get("awg_reported"):
        jobs.append(("✅ <b>Код сервера обновлён</b>, бот перезапущен. "
                     "Клиенты и обфускация не менялись.",
                     dict(awg_reported=True, awg_upd=None)))
    elif st.get("awg_upd") == "fail" and not st.get("awg_reported"):
        jobs.append(("❌ <b>Обновление кода сервера не удалось.</b> "
                     "Лог: /var/log/az-awg-update.log",
                     dict(awg_reported=True, awg_upd=None)))
    if not jobs:
        return
    for text, flag in jobs:
        sent = False
        for attempt in range(30):                 # до ~5 минут ожидания сети
            for admin in ADMINS:
                try:
                    await bot.send_message(admin, text, parse_mode="HTML")
                    sent = True
                except Exception:  # noqa: BLE001
                    pass
            if sent:
                write_status_flag(**flag)          # помечаем ТОЛЬКО после отправки
                break
            await asyncio.sleep(10)


async def main():
    from aiogram.types import BotCommand
    await bot.set_my_commands([BotCommand(command="start", description="Меню")])
    print(f"AmneziaWG bot up. Admins: {sorted(ADMINS)}")
    # в фоне: ретраи ожидания сети не должны задерживать старт polling
    asyncio.create_task(report_pending())
    await dp.start_polling(bot)


if __name__ == "__main__":
    if sys.argv[1:] == ["--update-worker"]:
        sys.exit(asyncio.run(worker_main()))
    asyncio.run(main())
