from peer_stub import PEER
import importlib.util
import json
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
    def test_crypto_failure_precedes_partial_deployment(self):
        dest = Path("/opt/awg3")
        with patch.object(p.client_testa, "ensure_crypto", side_effect=RuntimeError("missing crypto")), \
                patch.object(p, "replace") as write:
            for action, args in ((p.deploy, (None, dest, self.d)),
                                 (p.refresh_client_tools, (dest, None))):
                with self.assertRaisesRegex(RuntimeError, "missing crypto"):
                    action(*args)
            write.assert_not_called()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.d = Path(tmp.name)
        self.dest = self.d / "opt"
        self.dest.mkdir()
        self.services = self.d / "services.env"
        self.services.write_text("WAN=eth0\nENDPOINT=example.org\nLAYER2=1\nLAYER3=1\n"
                                 "PORT2=32125\nSUBNET3=10.29.10\nPORT3=32123\nIFACE3=awg3\n")
        self.units = self.d / "units"
        self.bindir = self.d / "bin"
        self.units.mkdir()
        self.bindir.mkdir()
        local_bin = patch.object(p, "BIN", self.bindir)
        local_bin.start()
        self.addCleanup(local_bin.stop)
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
                "builtins.input", side_effect=["", "tls", "firefox", "example.org", "", "", "", "", "y", "22,33,33"]):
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

    def test_official_updates_follow_channel(self):
        self.legacy()
        self.envfile.write_text(self.envfile.read_text().replace(
            "custom", "https://raw.githubusercontent.com/blindtechnique/awg3/main/install.sh"))
        self.install()
        url = p.bot_upgrade.INSTALL_URL
        self.assertEqual(p.read_state(self.envfile)["AWG_INSTALL_SH_URL"], url)
        self.assertEqual((self.dest / ".branch").read_text().strip(), p.bot_upgrade.BRANCH)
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
        shutil.copyfile(ROOT / "update.sh", repo / "update.sh")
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
            "awg": PEER + '''if [ "$1" = show ]; then . "./$2.env"; echo "$PORT"; else echo sample; fi''',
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
                    os.write(master, b"y\n42131\nmedium\nauto\nchrome\non\n\n\n\nthree.example.org\n\ny\n33\n")
                    output, _ = proc.communicate(timeout=25)
                finally:
                    if proc.poll() is None:
                        proc.kill()
        finally:
            os.close(master)
            os.close(slave)
        self.assertEqual(proc.returncode, 0, output)
        updater = self.bindir / "awg3-update"
        self.assertEqual(updater.read_bytes(), (repo / "update.sh").read_bytes())
        self.assertTrue(os.access(updater, os.X_OK))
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
        self.assertIn("Endpoint = three.example.org:42131", conf.read_text())
        for action in ("--ports", "--endpoints", "--mimic31"):
            local = subprocess.run([sys.executable, "-B", self.dest / "parallel31.py", action, "--plan"],
                                   cwd=self.d, capture_output=True, text=True)
            self.assertEqual(local.returncode, 0, local.stderr)
        self.assertIn("RandomTrailers = on", conf.read_text())
        self.assertIn("DisableCookies = on", conf.read_text())
        self.assertIn("DNS = 1.1.1.1, 9.9.9.9", conf.read_text())
        self.assertIn("enable --now awg3@awg3", (self.d / "calls").read_text())
        self.assertIn("random_trailers=1", (self.d / "awg3.v3").read_text())
        for f in (self.d / "obfuscation.env", self.d / "oldwg.conf",
                  self.dest / "clients/awg2/awg2-new-am.conf"):
            self.assertEqual(f.read_bytes(), before[f])

    def test_endpoint_input(self):
        validate = p.client_endpoints.validate
        self.assertEqual(p.client_endpoints.validate("auto"), "")
        self.assertEqual(p.client_endpoints.validate("new.example.org"), "new.example.org")
        self.assertEqual(p.client_endpoints.validate("192.0.2.1"), "192.0.2.1")
        for bad in ("", "https://host", "host:123", "a/b", "a..b", "-bad", "1.2.3.999",
                    "vpn name", "$(id)", "host\nX=y", "x';id"):
            with self.assertRaises(ValueError, msg=bad):
                p.client_endpoints.validate(bad)

    def test_mimic_wire_name(self):
        import re
        import ssl
        host = "mask.example.org"
        packet = p.gen.mk_tls_client_hello(1380, host)
        data = b"".join(bytes.fromhex(h) if h else bytes(int(n))
                        for h, n in re.findall(r"<b 0x([0-9a-f]+)>|<r (\d+)>", packet))
        self.assertEqual(int.from_bytes(data[3:5], "big"), len(data)-5)
        seen = []
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.set_servername_callback(lambda sock, name, context: seen.append(name))
        incoming = ssl.MemoryBIO()
        incoming.write(data)
        with self.assertRaises(ssl.SSLError):  # No certificate on this parser.
            ctx.wrap_bio(incoming, ssl.MemoryBIO(), server_side=True).do_handshake()
        self.assertEqual(seen, [host])
        self.assertIn(b"\x04mask\x07example\x03org\x00".hex(), p.gen.mk_dns_query(1380, host))
        self.assertIn(host.encode().hex(), p.gen.mk_sip(1380, host))

    def test_addresses_mimic_and_ports(self):
        import runpy
        self.legacy()
        self.args.ports31 = "42131"
        self.args.endpoint2 = "two.example.org"
        self.args.endpoint31 = "three.example.org"
        self.install()
        (self.d / "oldwg.conf").write_text("[Interface]\nPrivateKey = keep\nListenPort = 32123\n")
        (self.d / "obfuscation.env").write_text("AWG_Jc=4\n")
        (self.dest / "clients/awg2/awg2-new-am.conf").unlink()
        stub = self.d / "awg"
        stub.write_text("#!/bin/sh\n" + PEER + "echo sample\n")
        stub.chmod(0o700)
        client = self.d / "client"
        (client.parent / "awg_state.py").write_bytes((ROOT / "bin/awg_state.py").read_bytes())
        client.write_text((ROOT / "bin/awg-client.sh").read_text().replace(
            "/etc/amnezia/amneziawg", str(self.d)).replace(str(p.DEST), str(self.dest)))
        (client.parent / "client_testa.py").write_bytes((ROOT / "bin/client_testa.py").read_bytes())
        def issue(service, name, endpoint, preset=None):
            args = ["--client-preset", preset] if preset else []
            result = subprocess.run(["bash", client, "add", name, service, *args], cwd=self.d, text=True,
                                    env=dict(os.environ, AWG_LOCK=str(self.d / "lock")),
                                    capture_output=True, timeout=20)
            self.assertEqual(result.returncode, 0, result.stderr)
            conf = self.dest / "clients" / service / (service + "-" + name + "-am.conf")
            self.assertIn("Endpoint = " + endpoint, conf.read_text())
            return conf

        def check_export(conf):
            base = conf.name[:-len("-am.conf")]
            uri = conf.with_name(base + ".vpn").read_text().strip()
            data = runpy.run_path(str(ROOT / "bin/awg-export.py"))["decode_vpn_uri"](uri)
            last = json.loads(data["containers"][0]["awg"]["last_config"])
            self.assertEqual(last["config"], conf.read_text())
            if "# awg-client-preset = " in conf.read_text():
                self.assertEqual(last["mtu"], "1280")
                self.assertEqual(last["Jc"], "0")
                self.assertIn("I1 = " + last["I1"], conf.read_text().splitlines())
            if importlib.util.find_spec("segno"):
                for ext, payload in ((".conf.png", conf.read_text()), (".vpn.png", uri)):
                    image = conf.with_name(base + ext)
                    if len(payload.encode()) > 2953:  # QR version 40-L byte capacity
                        self.assertFalse(image.exists())
                    else:
                        self.assertTrue(image.read_bytes().startswith(b"\x89PNG"))

        def configure(fn, *answers):
            with patch.object(sys.stdin, "isatty", return_value=True), patch("builtins.input", side_effect=answers):
                fn(self.args, self.d, self.dest)

        two = issue("awg2", "phone", "two.example.org:32123")
        three = issue("awg3", "tablet", "three.example.org:42131")
        before = self.snapshot()
        self.args.defaults = False
        self.args.endpoint2 = self.args.endpoint31 = None
        configure(p.configure_endpoints, "1", "", "2", "new.example.org", "да")
        self.assertEqual(two.read_bytes(), before[two])
        self.assertEqual(three.read_bytes(), before[three].replace(b"three.example.org", b"new.example.org"))
        check_export(three)
        issue("awg2", "next", "example.org:32123")
        issue("awg3", "next", "new.example.org:42131")
        marked = {}
        first = set()
        for svc, endpoint in (("awg2", "example.org:32123"), ("awg3", "new.example.org:42131")):
            for preset in ("testa", "testb", "testc"):
                path = issue(svc, preset, endpoint, preset)
                text = path.read_text()
                self.assertIn("# awg-client-preset = " + preset, text)
                self.assertIn("MTU = 1280\n", text)
                self.assertIn("Jc = 0\n", text)
                self.assertNotIn("\nI2 =", text)
                if preset == "testa":
                    first.add(next(line for line in text.splitlines() if line.startswith("I1 = ")))
                check_export(path)
                marked[path] = path.read_bytes()
        self.assertEqual(len(first), 2)
        original = self.snapshot()
        configure(p.configure_mimic, "mask.example.org", "y", "")
        self.assertEqual(self.snapshot(), original)
        configure(p.configure_mimic, "mask.example.org", "", "y")
        self.assertEqual(three.read_bytes(), original[three])
        encoded = b"mask.example.org".hex()
        self.assertIn(encoded, issue("awg3", "masked", "new.example.org:42131").read_text())
        configure(p.configure_mimic, "mask.example.org", "y", "y")
        self.assertIn(encoded, three.read_text())
        self.assertEqual(two.read_bytes(), before[two])
        self.assertEqual((self.d / "obfuscation3.env").read_bytes(), before[self.d / "obfuscation3.env"])
        check_export(three)
        configure(p.configure_mimic, "profile", "y", "y")
        self.assertNotIn(encoded, three.read_text())

        subprocess.run(["bash", client, "regen-all"], check=True, cwd=self.d,
                       env=dict(os.environ, AWG_LOCK=str(self.d / "lock")), capture_output=True)
        for path, data in marked.items():
            self.assertEqual(path.read_bytes(), data)
            check_export(path)

        live = {"oldwg": "32123", "awg3": "42131"}
        fail = False
        def runtime(*args, **kw):
            if args[:2] == ("awg", "show"):
                return subprocess.CompletedProcess(args, 0, live[args[2]])
            if args[:2] == ("awg", "set"):
                live[args[2]] = args[-1]
                if fail and args[-1] == "45132":
                    raise ValueError("bind failed")
                return subprocess.CompletedProcess(args, 0)
            return self.run_command(*args, **kw)
        original = self.snapshot()
        with patch.object(p, "run", runtime):
            configure(p.configure_ports, "45131", "", "")
            self.assertEqual(self.snapshot(), original)
            fail = True
            with self.assertRaisesRegex(ValueError, "bind failed"):
                configure(p.configure_ports, "45131", "45132", "да")
            self.assertEqual(live, {"oldwg": "32123", "awg3": "42131"})
            self.assertEqual(self.snapshot(), original)
            fail = False
            # Occupied and duplicate ports must prompt again.
            configure(p.configure_ports, "32124", "45131", "45131", "45132", "да")
        self.assertEqual(live, {"oldwg": "45131", "awg3": "45132"})
        for path, data in marked.items():
            self.assertEqual(path.read_bytes(), data.replace(b":32123", b":45131").replace(b":42131", b":45132"))
            check_export(path)
        for key, iface, path, old, new in (("2", "oldwg", two, b"32123", b"45131"),
                                           ("3", "awg3", three, b"42131", b"45132")):
            self.assertEqual(p.read_state(self.services)["PORT"+key], new.decode())
            self.assertIn(b"ListenPort = " + new, (self.d / (iface + ".conf")).read_bytes())
            self.assertEqual(path.read_bytes(), original[path].replace(b":" + old, b":" + new))
            check_export(path)
        self.assertEqual(p.read_state(self.d / "awg3.env")["PORT"], "45132")
        self.assertEqual(self.envfile.read_bytes(), before[self.envfile])
        issue("awg3", "moved", "new.example.org:45132")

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

    def test_parallel_settings_preserve_legacy(self):
        self.args.endpoint31 = "parallel.example.org"
        self.install()
        old = self.snapshot()
        self.args.defaults = False
        with patch.object(sys.stdin, "isatty", return_value=True), patch(
                "builtins.input", side_effect=["mask.example.org", "y"]):
            p.configure_mimic(self.args, self.d, self.dest)
        state = p.read_state(self.services)
        self.assertEqual(state["AWG_ENDPOINT31"], "parallel.example.org")
        self.assertEqual(state["AWG_MIMIC31_HOST"], "mask.example.org")
        self.assertNotIn("AWG_ENDPOINT3", state)
        self.assertNotIn("AWG_MIMIC3_HOST", state)
        for file in (self.d / "awg3.conf", self.d / "obfuscation3.env",
                     self.dest / "clients/awg3/awg3-new-am.conf"):
            self.assertEqual(file.read_bytes(), old[file])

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
            stub.write_text("#!/bin/sh\n" + (PEER + "echo sample" if name == "awg" else "exit 1") + "\n")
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
        (client.parent / "awg_state.py").write_bytes((ROOT / "bin/awg_state.py").read_bytes())
        client.write_text((ROOT / "bin/awg-client.sh").read_text().replace(
            "/etc/amnezia/amneziawg", str(self.d)).replace(str(p.DEST), str(self.dest)))
        (self.d / "server_host").write_text("example.org\n")
        (client.parent / "client_testa.py").write_bytes((ROOT / "bin/client_testa.py").read_bytes())
        for svc, iface, _, _ in p.TARGETS:
            self.assertIn("random_trailers=1", (self.d / (iface + ".v3")).read_text())
            shell(client, "add", "new", svc, "--client-preset", "testa")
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
