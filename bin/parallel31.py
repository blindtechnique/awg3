#!/usr/bin/env python3
"""Add an independent userspace layer without reconfiguring existing interfaces."""
import argparse
import signal
import bot_upgrade
import fcntl
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import subprocess
import sys
import tempfile
from contextlib import ExitStack

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "obfuscation"))
import awg3_obfuscate as gen

DEST = Path("/opt/awg3")
ETC = Path("/etc/amnezia/amneziawg")
LOCK = Path("/run/awg3.lock")
UNITS = Path("/etc/systemd/system")
BIN = Path("/usr/local/bin")
PRIMARY = [("awg3", "awg3", "3", "SUBNET2")]
# (client service, interface, key prefix, previous subnet key)
TARGETS = [("awg31", "awg31", "31", "SUBNET3")]


def run(*args, check=True, data=None):
    return subprocess.run(args, check=check, input=data, text=True, stdout=subprocess.PIPE)


def read_state(path):
    values = {}
    for line in path.read_text().splitlines():
        key, sep, raw = line.partition("=")
        if sep and re.fullmatch(r"[A-Z][A-Z0-9_]*", key):
            values[key] = " ".join(shlex.split(raw, comments=True))
    return values


def atomic(path, data, mode=0o600):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(data)
            f.flush()
            os.fchmod(f.fileno(), mode)
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def replace(stack, path, data, mode=0o600):
    if path.is_symlink():
        raise ValueError(f"Не заменяю символьную ссылку {path}")
    if path.exists():
        stack.callback(atomic, path, path.read_bytes(), path.stat().st_mode & 0o777)
    else:
        stack.callback(path.unlink, missing_ok=True)
    atomic(path, data, mode)


def settings(prefix, iface, port, net):
    base = str(net.network_address).rsplit(".", 1)[0]
    return {"IFACE"+prefix: iface, "PORT"+prefix: port, "SUBNET"+prefix: base}


def allocate(old, requested, layers):
    used = {22, 53, 80, 443} | {int(v) for k, v in old.items() if "PORT" in k and v.isdigit()}
    for line in run("ss", "-Hlun").stdout.splitlines():
        used.add(int(line.split()[-2].rsplit(":", 1)[1]))
    networks = [ipaddress.ip_network(v + ".0/24") for k, v in old.items() if "SUBNET" in k and v]
    for row in json.loads(run("ip", "-j", "-4", "route", "show", "table", "all").stdout):
        dst = row.get("dst", "default")
        if dst != "default":
            networks.append(ipaddress.ip_network(dst, strict=False))
    links = {r["ifname"] for r in json.loads(run("ip", "-j", "link", "show").stdout)}
    ports = requested.split(",") if requested else ["auto"] * len(layers)
    if len(ports) != len(layers):
        raise ValueError("Нужно UDP-портов для 3.1: " + str(len(layers)))
    result = []
    for (svc, iface, prefix, source), raw in zip(layers, ports):
        if iface in links or iface in old.values() or Path("/run/amneziawg", iface+".sock").exists():
            raise ValueError(f"Интерфейс {iface} уже используется")
        if raw == "auto":
            free = sorted(set(range(20000, 60000)) - used)
            if not free:
                raise ValueError("Нет свободного UDP-порта")
            port = secrets.choice(free)
        else:
            port = int(raw)
        if not 1 <= port <= 65535 or port in used:
            raise ValueError(f"Недопустимый или занятый UDP-порт {port}")
        used.add(port)
        base = ipaddress.ip_network(old[source] + ".0/24")
        pool = base.supernet(new_prefix=16)
        candidates = list(pool.subnets(new_prefix=24))
        index = candidates.index(base) + 1
        net = next((n for n in candidates[index:] + candidates[:index]
                    if n.is_private and not any(n.overlaps(other) for other in networks)), None)
        if net is None:
            raise ValueError(f"Нет свободной /24 в {pool}")
        networks.append(net)
        result.append((svc, iface, prefix, port, net))
    return result


def deploy(stack, dest):
    # Leave the existing AWG2 generator, timers and unit overrides in place.
    names = [
        "awg-upstream-check.sh",
        "awg-backup.sh",
        "awg-doctor.sh",
        "awg-export.py",
        "awg-obfuscation.sh",
        "awg-selftest.py",
        "awg_stats.py",
        "awg-client.sh",
        "awg-datapath.sh",
        "awg-uapi.py",
        "awg-menu.sh",
        "awg-port.sh",
    ]
    for name in names:
        replace(stack, dest / name, (ROOT / "bin" / name).read_bytes(), 0o755)
    replace(stack, dest / "awg3_obfuscate.py",
            (ROOT / "obfuscation/awg3_obfuscate.py").read_bytes(), 0o755)
    replace(stack, dest / "install.sh", (ROOT / "install.sh").read_bytes(), 0o755)
    replace(stack, dest / ".branch", (bot_upgrade.BRANCH + "\n").encode(), 0o644)
    replace(stack, dest / ".url", (bot_upgrade.INSTALL_URL + "\n").encode(), 0o644)
    if (ROOT / ".git").exists():
        rev = run("git", "-C", ROOT, "rev-parse", "--short=12", "HEAD", check=False)
        if rev.returncode == 0:
            replace(stack, dest / ".rev", rev.stdout.encode(), 0o644)


def prepare_runtime(stack, units, bindir):
    # Stage the pinned engine first. Atomic replacement leaves live processes running.
    with tempfile.TemporaryDirectory() as tmp:
        candidate = Path(tmp) / "engine"
        run("bash", ROOT / "install.sh", "--prepare-go31", candidate)
        if candidate.exists():
            replace(stack, bindir / "amneziawg-go", candidate.read_bytes(), 0o755)
    unit = units / "awg3@.service"
    if not unit.exists():
        stack.callback(run, "systemctl", "daemon-reload")
        replace(stack, unit, (ROOT / "systemd" / unit.name).read_bytes(), 0o644)
        run("systemctl", "daemon-reload")


def choose(title, choices, default):
    values = list(choices)
    print(title)
    for index, value in enumerate(values, 1):
        print(f"  {index}) {value}")
    while True:
        answer = input(f"Выбор [{default}] ").strip() or default
        if answer in values:
            return answer
        if answer.isdecimal() and 1 <= int(answer) <= len(values):
            return values[int(answer) - 1]
        print("Выберите номер или название из списка.")


def options(args):
    interactive = sys.stdin.isatty() and not args.plan and not args.defaults
    def option(value, title, choices, default):
        if value is not None:
            return value
        return choose(title, choices, default) if interactive else default

    preset = option(args.preset31, "Обфускация AWG 3.1. Для полного набора функций выберите medium или выше.",
                    gen.PRESETS, "medium")
    template = option(args.template31, "Мимикрия пакетов 3.1", ["auto", *gen.TEMPLATES], "auto")
    fp = option(args.fp31, "Профиль браузера 3.1", gen.BFP, "chrome")
    cookies = option(args.cookies31, "DisableCookies. Значение on отключает cookie-ответы при нагрузке.",
                     ["on", "off"], "on")
    host = args.host31
    if host is None and interactive:
        host = input("Домен для мимикрии 3.1 (Enter для автоматического выбора) ").strip()
    if host and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{0,252}", host):
        raise ValueError("Укажите доменное имя без схемы и пути")
    return preset, "" if template == "auto" else template, fp, cookies, host or ""


def merge_state(original, fields):
    if any(not re.fullmatch(r"[a-zA-Z0-9._-]*", str(value)) for value in fields.values()):
        raise ValueError("Недопустимое значение для файла состояния")
    lines = [line for line in original.splitlines(keepends=True)
             if line.partition("=")[0] not in fields]
    return "".join(lines) + "\n" + "".join(f"{k}='{v}'\n" for k, v in fields.items())


def stop_new(unit):
    run("systemctl", "disable", "--now", unit)
    run("systemctl", "reset-failed", unit, check=False)


def read_profile_flag(path, key):
    return bot_upgrade.field(path.read_text(), "AWG_" + key)


def install(args, etc=ETC, dest=DEST, units=UNITS, bindir=BIN):
    services = etc / "services.env"
    old = read_state(services)
    if any((etc / name).exists() for name in (".restore-in-progress", ".migrate-in-progress")):
        raise ValueError("Сначала завершите восстановление или миграцию")
    if not old.get("WAN") or old.get("LAYER3", "0") not in ("0", "1"):
        raise ValueError("Проверьте WAN и LAYER3 в services.env")
    primary = old.get("LAYER3", "0") == "0"
    existing = etc / "obfuscation3.env"
    if primary:
        if old.get("LAYER2") != "1" or not (etc / "obfuscation.env").is_file() or not (
                etc / (old.get("IFACE2", "awg2") + ".conf")).is_file():
            raise ValueError("Не найден действующий профиль AWG2")
        # Old 2-only installations reserve unused placeholders for awg3.
        old = {k: v for k, v in old.items() if k not in ("IFACE3", "SUBNET3", "PORT3")}
    elif not existing.is_file() or old.get("KMOD3") == "1":
        raise ValueError("Проверьте сохранённый профиль awg3 и режим userspace")
    already = old.get("LAYER31") == "1" or (
        not primary and read_profile_flag(existing, "RandomTrailers") == "on")
    interactive = sys.stdin.isatty() and not args.defaults and not args.plan
    if already:
        if old.get("LAYER31") != "1":
            iface = old.get("IFACE3", "awg3")
            if not all((etc / (iface + ext)).is_file() for ext in (".conf", ".env", ".v3")):
                raise ValueError(f"Неполный слой 3.1 ({iface})")
        else:
            if primary or not all((etc / ("obfuscation31." + ext)).is_file() for ext in ("env", "meta")):
                raise ValueError("Неполный профиль 3.1")
            for _, iface, _, _ in TARGETS:
                if not all((etc / (iface + ext)).is_file() for ext in (".conf", ".env", ".v3")):
                    raise ValueError(f"Неполный слой 3.1 ({iface})")
        svc = "awg31" if old.get("LAYER31") == "1" else "awg3"
        print(f"3.1 уже настроен ({svc}). Ключи, порты и профили сохраняются.")
        if not args.plan:
            edits = bot_upgrade.prepare(dest, units, interactive)
            with ExitStack() as stack:
                deploy(stack, dest)
                bot_upgrade.apply(edits, stack, replace, run)
                stack.pop_all()
        return
    if old.get("LAYER31", "0") != "0" or any(k in old for k in ("IFACE31", "PORT31", "SUBNET31", "MTU31")):
        raise ValueError("В services.env уже есть параметры 3.1. Проверьте состояние перед добавлением")
    layers = PRIMARY if primary else TARGETS
    targets = allocate(old, args.ports31, layers)
    mtu = int(old.get("MTU3") or 1380)
    state = dict(LAYER3=1, MTU3=mtu, KMOD3=0) if primary else dict(LAYER31=1, MTU31=mtu)
    profile_name = "obfuscation3" if primary else "obfuscation31"
    paths = [etc / (profile_name + ".env"), etc / (profile_name + ".meta")]
    for svc, iface, prefix, port, net in targets:
        state.update(settings(prefix, iface, port, net))
        paths.extend(etc / (iface + ext) for ext in (".conf", ".env", ".v3"))
        clients = Path(old.get("CLIENT_DIR") or dest / "clients") / svc
        if clients.is_symlink() or not clients.is_dir() or any(clients.iterdir()):
            paths.append(clients)
        unit = "awg3@" + iface
        if run("systemctl", "is-enabled", unit, check=False).returncode == 0 or \
                run("systemctl", "is-active", "--quiet", unit, check=False).returncode == 0:
            raise ValueError(f"Служба {unit} уже используется")
        print(f"{svc}   {iface}   UDP {port}   {net}   MTU {mtu}")
    for path in paths:
        if os.path.lexists(path):
            raise ValueError(f"Уже существует {path}. Перезапись запрещена")
    preset, template, fp, cookies, host = options(args)
    print(f"Профиль 3.1, {preset}, мимикрия {template or 'auto'}, {fp}. RandomTrailers=on, DisableCookies={cookies}.")
    print("Действующие туннели сохраняются.")
    if args.plan:
        bot_upgrade.prepare(dest, units, False)
        print("Только план. Автоматический порт при установке может измениться.")
        print("При необходимости будет собран закреплённый amneziawg-go.")
        return
    edits = bot_upgrade.prepare(dest, units, interactive)
    profile = gen.generate(preset=preset, template=template, fp=fp, custom_host=host,
                           mtu=mtu, random_trailers="on", disable_cookies=cookies)
    native = gen.to_interface_block(profile, v3=False)
    native_keys = {gen.UAPI_NAMES[k] for k in gen.IFACE_KEYS_20}
    extra = "\n".join(line for line in gen.to_uapi(profile).splitlines()
                      if line.partition("=")[0] not in native_keys)
    meta = f"META_PRESET={preset}\nMETA_TEMPLATE={template}\nMETA_FP={fp}\nMETA_HOST={host}\nMETA_MTU={mtu}\n"
    with ExitStack() as rollback:
        prepare_runtime(rollback, units, bindir)
        deploy(rollback, dest)
        replace(rollback, paths[0], (gen.to_env(profile) + "\n").encode())
        replace(rollback, paths[1], meta.encode())
        for svc, iface, prefix, port, net in targets:
            key = run("awg", "genkey").stdout.strip()
            if not key or not run("awg", "pubkey", data=key + "\n").stdout.strip():
                raise ValueError("Не удалось создать ключ нового интерфейса")
            conf = (f"[Interface]\nPrivateKey = {key}\nAddress = {net[1]}/24\n"
                    f"ListenPort = {port}\nMTU = {mtu}\n{native}\n")
            env = f"SUBNET={net}\nPORT={port}\nMTU={mtu}\n"
            env += "NAT=1\nWAN=" + shlex.quote(old["WAN"])
            for ext, text in ((".conf", conf), (".env", env+"\n"), (".v3", extra+"\n")):
                replace(rollback, etc / (iface + ext), text.encode())
            unit = "awg3@" + iface
            rollback.callback(stop_new, unit)
            run("systemctl", "enable", "--now", unit)
            run("systemctl", "is-active", "--quiet", unit)
            addresses = json.loads(run("ip", "-j", "-4", "addr", "show", "dev", iface).stdout)
            if not any(a["local"] == str(net[1]) and a["prefixlen"] == 24
                       for link in addresses for a in link["addr_info"]):
                raise ValueError(f"{iface}: нет адреса {net[1]}/24")
            if run("awg", "show", iface, "listen-port").stdout.strip() != str(port):
                raise ValueError(f"{iface}: не подтверждён UDP-порт {port}")
            run("iptables", "-w", "-t", "nat", "-C", "POSTROUTING", "-s", str(net),
                "-o", old["WAN"], "-j", "MASQUERADE")
            helper = dest / "awg-uapi.py"
            run(sys.executable, helper, "verify", iface, etc / (iface + ".v3"))
        updated = merge_state(services.read_text(), state).encode()
        replace(rollback, services, updated)
        bot_upgrade.apply(edits, rollback, replace, run)
        saved = dest / "install-state.env"
        if primary and saved.is_file():
            data = merge_state(saved.read_text(), dict(AWG_VER="both", AWG_PRESET3=preset,
                                                       AWG_TEMPLATE3=template))
            replace(rollback, saved, data.encode())
        rollback.pop_all()
    print("Сервисы для новых клиентов — " + ", ".join(t[0] for t in targets))
    print("Слой 3.1 добавлен. Откройте указанные UDP-порты в сетевом экране сервера.")


def interrupted(signum, _frame):
    raise InterruptedError(f"Сигнал {signum}, установка прервана")


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--add31", action="store_true")
    action.add_argument("--refresh-bot", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--update", action="store_true")
    parser.add_argument("--defaults", action="store_true", help="без вопросов, оставить всех администраторов")
    parser.add_argument("--template31", choices=["auto", *gen.TEMPLATES])
    parser.add_argument("--fp31", choices=gen.BFP)
    parser.add_argument("--cookies31", choices=["on", "off"])
    parser.add_argument("--host31")
    parser.add_argument("--plan", action="store_true")
    parser.add_argument("--ports31", help="UDP-порты по порядку через запятую, по умолчанию auto")
    parser.add_argument("--preset31", choices=gen.PRESETS)
    args = parser.parse_args()
    if args.refresh_bot and args.plan:
        parser.error("--plan требует --add31")
    if os.geteuid():
        parser.error("Запустите от root")
    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGHUP, interrupted)
    os.umask(0o077)
    try:
        if args.plan:
            install(args)
        else:
            with LOCK.open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if args.refresh_bot:
                    edits = bot_upgrade.prepare(DEST, UNITS, sys.stdin.isatty() and not args.defaults)
                    with ExitStack() as stack:
                        bot_upgrade.apply(edits, stack, replace, run)
                        stack.pop_all()
                else:
                    install(args)
    except (EOFError, OSError, KeyError, ValueError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f"Ошибка обновления: {exc}\n")


if __name__ == "__main__":
    main()
