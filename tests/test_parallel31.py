import os
import shutil
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bin"))
import parallel31 as p


class Independent(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.d = Path(tmp.name)
        self.dest = self.d / "opt"
        self.dest.mkdir()
        self.services = self.d / "services.env"
        self.services.write_text("WAN=eth0\nENDPOINT=example.org\nLAYER2=1\nLAYER3=1\n"
                                 "SUBNET3=10.29.10\nPORT3=32123\nIFACE3=awg3\n")
        self.units = self.d / "units"
        self.bindir = self.d / "bin"
        self.units.mkdir()
        self.bindir.mkdir()
        self.restarts = 0
        self.fail_bot = False
        engine = self.d / "amneziawg-go"
        engine.write_text('#!/bin/sh\necho "amneziawg-go v3.1.20261116"\n')
        engine.chmod(0o700)
        env = patch.dict(os.environ, PATH=str(self.d) + ":" + os.environ["PATH"])
        env.start()
        self.addCleanup(env.stop)
        for name in ("obfuscation.env", "obfuscation3.env", "awg2.conf", "awg3.conf", "awg3.v3"):
            (self.d / name).write_text("unchanged\n")
        for svc in ("awg2", "awg3"):
            folder = self.dest / "clients" / svc
            folder.mkdir(parents=True)
            (folder / (svc + "-new-am.conf")).write_text("legacy client must stay unchanged")
        self.active = set()
        self.fail = False
        stub = patch.object(p, "run", self.run_command)
        stub.start()
        self.addCleanup(stub.stop)
        self.args = SimpleNamespace(plan=False, ports31=None, preset31="medium", defaults=True,
                                    template31=None, fp31=None, cookies31=None, host31=None)

    def run_command(self, *a, **kw):
        rc, out = 0, ""
        if a[0] == "git":
            out = "123456abcdef\n"
        elif a[0] == "bash":
            self.assertEqual(a[2], "--prepare-go31")
            Path(a[3]).write_bytes(b"staged engine")
        elif a[0] == "ip":
            out = '[{"dst":"10.29.11.0/24"}]' if "route" in a else "[]"
            if "addr" in a:
                net = p.read_state(self.d / (a[-1] + ".env"))["SUBNET"].split(".0/")[0]
                out = '[{"addr_info":[{"local":"' + net + '.1","prefixlen":24}]}]'
        elif a[0] == "iptables":
            self.assertEqual(a[-4:], ("-o", "eth0", "-j", "MASQUERADE"))
        elif a[0] == "ss":
            out = "UNCONN 0 0 *:32124 *:*\n"
        elif a[0] == "awg":
            out = "sample\n"
            if a[1] == "show":
                out = p.read_state(self.d / (a[2] + ".env"))["PORT"]
        elif a[0] == "systemctl":
            unit = a[-1]
            if a[1] == "daemon-reload":
                pass
            elif a[1] == "restart":
                self.assertEqual(unit, "awg-bot")
                self.restarts += 1
                if self.fail_bot and self.restarts == 1:
                    raise subprocess.CalledProcessError(1, a)
            elif a[1] in ("enable", "disable", "reset-failed"):
                self.assertIn(unit, ["awg3@" + t[1] for t in p.TARGETS + p.PRIMARY])
                if a[1] == "enable":
                    self.active.add(unit)
                else:
                    self.active.discard(unit)
            else:
                self.assertIn(a[1], ("is-active", "is-enabled"))
                rc = int(unit not in self.active)
        else:
            self.assertEqual(a[2], "verify")
            if self.fail:
                raise subprocess.CalledProcessError(1, a)
        if rc and kw.get("check", True):
            raise subprocess.CalledProcessError(rc, a)
        return subprocess.CompletedProcess(a, rc, out)

    def install(self):
        p.install(self.args, self.d, self.dest, self.units, self.bindir)

    def snapshot(self):
        return {f: f.read_bytes() for f in self.d.rglob("*") if f.is_file()}

    def legacy(self, inline=False):
        self.services.write_text("WAN='eth0'\nENDPOINT='example.org'\nLAYER2='1'\nLAYER3='0'\n"
                                 "IFACE2='oldwg'\nSUBNET2='10.29.10'\nPORT2='32123'\nMTU2='1400'\n"
                                 "DNS='1.1.1.1, 9.9.9.9'\nIFACE3='awg3'\nSUBNET3='10.29.11'\nPORT3=''\n")
        (self.d / "awg2.conf").rename(self.d / "oldwg.conf")
        for name in ("obfuscation3.env", "awg3.conf", "awg3.v3"):
            (self.d / name).unlink()
        shutil.rmtree(self.dest / "clients/awg3")
        (self.dest / "bot").mkdir()
        (self.dest / "bot/awg_bot.py").write_text("old")
        (self.dest / "install-state.env").write_text("AWG_VER='2'\nAWG_PRESET='low'\n"
                                                    "AWG_BOT_TOKEN='stale'\nAWG_BOT_ADMINS='99'\n")
        self.envfile = self.dest / "bot.env"
        config = "AWG_BOT_TOKEN=123:fake\nAWG_BOT_ADMINS=11,22\n"
        if inline:
            unit = "".join("Environment=" + line for line in config.splitlines(True))
        else:
            self.envfile.write_text(config + "AWG_INSTALL_SH_URL=custom\nEXTRA=keep\n")
            unit = "EnvironmentFile=" + str(self.envfile) + "\n"
        (self.units / "awg-bot.service").write_text("[Service]\n" + unit + "Restart=always\n")

    def test_upgrade_from_awg2(self):
        self.legacy()
        before = self.snapshot()
        old = p.read_state(self.services)
        self.args.defaults = False
        self.args.cookies31 = "off"
        with patch.object(sys.stdin, "isatty", return_value=True), patch(
                "builtins.input", side_effect=["tls", "firefox", "example.org", "", "y", "22,33,33"]):
            self.install()
        self.assertEqual(self.active, {"awg3@awg3"})
        self.assertEqual(self.restarts, 0)
        state = p.read_state(self.services)
        for key in ("WAN", "DNS", "ENDPOINT", "IFACE2", "SUBNET2", "PORT2", "MTU2", "LAYER2"):
            self.assertEqual(state[key], old[key])
        self.assertEqual(state["LAYER3"], "1")
        self.assertEqual(state["SUBNET3"], "10.29.12")
        self.assertIn("disable_cookies=0", (self.d / "awg3.v3").read_text())
        self.assertEqual(p.read_state(self.envfile), dict(AWG_BOT_TOKEN="123:fake", AWG_BOT_ADMINS="11,22,33",
                                                        AWG_INSTALL_SH_URL="custom", EXTRA="keep"))
        self.assertEqual(self.envfile.stat().st_mode & 0o777, 0o600)
        saved = p.read_state(self.dest / "install-state.env")
        self.assertEqual(saved["AWG_VER"], "both")
        self.assertEqual(saved["AWG_PRESET"], "low")
        self.assertNotIn("AWG_BOT_TOKEN", saved)
        for path, data in before.items():
            if path.name not in ("services.env", "install-state.env", "bot.env", "awg_bot.py"):
                self.assertEqual(path.read_bytes(), data)
        after = self.snapshot()
        self.args.defaults = True
        self.install()
        self.assertEqual(after, self.snapshot())

    def test_official_updates_follow_beta(self):
        self.legacy()
        self.envfile.write_text(self.envfile.read_text().replace(
            "custom", "https://raw.githubusercontent.com/blindtechnique/awg3/main/install.sh"))
        self.install()
        url = "https://raw.githubusercontent.com/blindtechnique/awg3/beta/install.sh"
        self.assertEqual(p.read_state(self.envfile)["AWG_INSTALL_SH_URL"], url)
        self.assertEqual((self.dest / ".branch").read_text().strip(), "beta")
        self.assertEqual((self.dest / ".url").read_text().strip(), url)
        self.assertEqual(p.read_state(self.envfile)["AWG_BOT_ADMINS"], "11,22")

    def test_bot_failure_restores_running_install(self):
        self.legacy(inline=True)
        self.active.add("awg-bot")
        self.fail_bot = True
        (self.bindir / "amneziawg-go").write_bytes(b"previous engine")
        before = self.snapshot()
        with self.assertRaises(subprocess.CalledProcessError):
            self.install()
        self.assertEqual(self.active, {"awg-bot"})
        self.assertEqual(self.restarts, 2)
        self.assertEqual(self.snapshot(), before)

    def test_installer_from_old_vps(self):
        # Run the real shell entry point with a terminal. Redirect absolute paths
        # into the fixture and stub external services, including the UAPI socket.
        import re
        import pty
        self.legacy(inline=True)
        repo = self.d / "repo"
        for folder in ("bin", "bot", "obfuscation", "systemd"):
            shutil.copytree(ROOT / folder, repo / folder, ignore=shutil.ignore_patterns("__pycache__"))
        installer = repo / "install.sh"
        installer.write_text((ROOT / "install.sh").read_text()
                             .replace("/etc/amnezia/amneziawg", str(self.d))
                             .replace("/etc/systemd/system", str(self.units))
                             .replace("/opt/awg3", str(self.dest))
                             .replace('$(id -u)', '0'))
        helper = repo / "bin/parallel31.py"
        data = helper.read_text().replace("if os.geteuid():", "if False:")
        for key, path in {"ETC": self.d, "DEST": self.dest, "UNITS": self.units,
                          "LOCK": self.d / "lock", "BIN": self.bindir}.items():
            data = re.sub("^" + key + " = Path.*$", key + " = Path(" + repr(str(path)) + ")",
                          data, flags=re.M)
        helper.write_text(data)
        (helper.parent / "awg-uapi.py").write_text("import sys\nassert sys.argv[1] == 'verify'\n")
        for name, body in {
            "systemctl": r'''echo "$*" >> calls
case "$1 $2 $3" in
  "is-active --quiet awg-bot") exit 0 ;;
  "is-active --quiet awg3@"*) test -f "$3" ;;
  "is-enabled "*) exit 1 ;;
  "enable --now awg3@"*) touch "$3" ;;
  "daemon-reload  "|"restart "*) exit 0 ;;
  *) exit 94 ;;
esac''',
            "ip": r'''case "$*" in
  *"addr show dev "*) . "./$6.env"; printf '[{"addr_info":[{"local":"%s.1","prefixlen":24}]}]\n' "${SUBNET%.0/24}" ;;
  *) echo '[]' ;;
esac''',
            "ss": "exit 0", "iptables": "exit 0",
            "awg": '''if [ "$1" = show ]; then . "./$2.env"; echo "$PORT"; else echo sample; fi''',
        }.items():
            stub = self.d / name
            stub.write_text("#!/bin/sh\n" + body + "\n")
            stub.chmod(0o700)
        # Keep a regression in the prompt from reaching the regular system installer.
        installer.write_text(installer.read_text().replace("deploy_files() {", "deploy_files() { exit 95;"))
        command = ["bash", str(installer)]
        before = self.snapshot()
        plan = subprocess.run(command + ["--add31", "--plan"], cwd=self.d, text=True,
                              capture_output=True, timeout=20)
        self.assertEqual(plan.returncode, 0, plan.stderr)
        self.assertFalse((self.d / "obfuscation3.env").exists())
        self.assertEqual(self.services.read_bytes(), before[self.services])
        master, slave = pty.openpty()
        try:
            # Separate session prevents reads from the developer's controlling terminal.
            with subprocess.Popen(command + ["--update"], cwd=self.d, stdin=slave,
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                  start_new_session=True, text=True) as proc:
                try:
                    os.write(master, b"y\nmedium\nauto\nchrome\non\n\n\ny\n33\n")
                    output, _ = proc.communicate(timeout=25)
                finally:
                    if proc.poll() is None:
                        proc.kill()
        finally:
            os.close(master)
            os.close(slave)
        self.assertEqual(proc.returncode, 0, output)
        self.assertNotIn("123:fake", output)
        self.assertIn("Оставить всех", output)
        self.assertIn("Добавить ещё", output)
        self.assertEqual(p.read_state(self.envfile)["AWG_BOT_ADMINS"], "11,22,33")
        self.assertNotIn("awg-quick@", (self.d / "calls").read_text())
        self.assertEqual((self.d / "calls").read_text().count("restart awg-bot"), 1)
        self.assertEqual(p.read_state(self.envfile)["AWG_BOT_TOKEN"], "123:fake")
        self.assertNotIn("123:fake", (self.units / "awg-bot.service").read_text())
        client = self.dest / "awg-client.sh"
        client.write_text(client.read_text().replace("/etc/amnezia/amneziawg", str(self.d))
                          .replace("/opt/awg3", str(self.dest)))
        result = subprocess.run(["bash", client, "add", "phone", "3.1"], cwd=self.d, text=True,
                                env=dict(os.environ, AWG_LOCK=str(self.d / "lock")),
                                capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        conf = self.dest / "clients/awg3/awg3-phone-am.conf"
        self.assertIn("RandomTrailers = on", conf.read_text())
        self.assertIn("DisableCookies = on", conf.read_text())
        self.assertIn("DNS = 1.1.1.1, 9.9.9.9", conf.read_text())
        self.assertIn("enable --now awg3@awg3", (self.d / "calls").read_text())
        self.assertIn("random_trailers=1", (self.d / "awg3.v3").read_text())
        for f in (self.d / "obfuscation.env", self.d / "oldwg.conf",
                  self.dest / "clients/awg2/awg2-new-am.conf"):
            self.assertEqual(f.read_bytes(), before[f])

    def test_admin_removal_needs_confirmation(self):
        with patch("builtins.input", side_effect=["n", "33", "", ""]):
            self.assertEqual(p.bot_upgrade.choose_admins("11,22"), "11,22")
        with patch("builtins.input", side_effect=["", ""]):
            self.assertEqual(p.bot_upgrade.choose_admins("11,22"), "11,22")

    def test_plan_conflicts_and_rollback(self):
        old = self.snapshot()
        self.args.plan = True
        self.install()
        self.args.plan = False
        for port in ("32123", "32124"):
            self.args.ports31 = ",".join([port] * len(p.TARGETS))
            with self.assertRaises(ValueError):
                self.install()
        self.args.ports31 = None
        self.fail = True
        with self.assertRaises(subprocess.CalledProcessError):
            self.install()
        self.assertFalse(self.active)
        self.assertEqual(old, self.snapshot())

    def test_independent(self):
        old = self.snapshot()
        self.install()
        current = self.snapshot()
        self.install()
        self.assertEqual(current, self.snapshot())
        self.assertTrue(self.services.read_bytes().startswith(old.pop(self.services)))
        self.assertIn("10.29.12", self.services.read_text())
        for name in ("systemctl", "ip", "awg"):
            stub = self.d / name
            stub.write_text("#!/bin/sh\n" + ("echo sample" if name == "awg" else "exit 1") + "\n")
            stub.chmod(0o700)
        env = dict(os.environ, AWG_DIR=str(self.d), AWG_LOCK=str(self.d / "lock"),
                   PATH=str(self.d) + ":" + os.environ["PATH"])
        def shell(script, *args):
            result = subprocess.run(["bash", script, *args], cwd=self.d, env=env,
                                    text=True, capture_output=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
        for action in ("--reapply", "--regenerate"):
            shell(ROOT / "bin/awg-obfuscation.sh", "--v31", action)
        client = self.dest / "client"
        client.write_text((ROOT / "bin/awg-client.sh").read_text().replace(
            "/etc/amnezia/amneziawg", str(self.d)).replace(str(p.DEST), str(self.dest)))
        (self.d / "server_host").write_text("example.org\n")
        for svc, iface, _, _ in p.TARGETS:
            self.assertIn("random_trailers=1", (self.d / (iface + ".v3")).read_text())
            shell(client, "add", "new", svc)
        shell(ROOT / "bin/awg-obfuscation.sh", "--v31", "--regenerate", "--preset", "high", "--apply")
        shell(client, "regen-all", "awg31")
        clients = [path for path in self.d.rglob("*-am.conf") if path not in old]
        self.assertEqual(len(clients), len(p.TARGETS))
        for cfg in clients:
            self.assertTrue(cfg.with_name(cfg.name.replace("-am.conf", ".vpn")).is_file())
            self.assertIn("RandomTrailers = on", cfg.read_text())
            self.assertIn("DisableCookies = on", cfg.read_text())
        for path, data in old.items():
            self.assertEqual(path.read_bytes(), data)


if __name__ == "__main__":
    unittest.main()
