#!/usr/bin/env python3
"""scripts/boot-test.sh against fake commands: a good image passes, and each check fails on its own.

Run: python3 scripts/tests/test_boot_test.py
"""

import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "boot-test.sh"

# command -> the body of its fake; the answers of a good image
GOOD = {
    "cloud-init": "echo status: done",
    "systemctl": """case "$*" in
  "is-system-running --wait") echo running ;;
  "is-enabled lvm2-monitor.service" | "is-enabled blk-availability.service") echo masked; exit 1 ;;
  "is-enabled nftables") echo enabled ;;
  "is-active rtslib-fb-targetctl") echo active ;;
  --failed*) echo some.service ;;
  *) echo "unexpected: systemctl $*" >&2; exit 9 ;;
esac""",
    "getent": "echo 192.0.2.1 deb.debian.org",
    "uname": "echo 6.12.110-amd64",
    "lvmconfig": "echo event_activation=0",
    "apt-mark": "printf '%s\\n' lvm2 python3-rtslib-fb targetcli-fb",
    "modprobe": "exit 0",
    "targetcli": "echo o- /",
}


class BootTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root, self.bin = Path(tmp.name) / "root", Path(tmp.name) / "bin"
        self.bin.mkdir()
        # .99 sorts after .110 as text: the newest kernel needs a version sort.
        for name in ("boot/vmlinuz-6.12.99-amd64", "boot/vmlinuz-6.12.110-amd64"):
            self.file(name, "")
        self.user_data("package_upgrade: false\n")
        for name, body in GOOD.items():
            self.fake(name, body)

    def file(self, rel, text):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def user_data(self, text):
        self.file("var/lib/cloud/instance/user-data.txt", "#cloud-config\nhostname: x\n" + text)

    def fake(self, name, body):
        path = self.bin / name
        path.write_text(f"#!/bin/sh\n{body}\n")
        path.chmod(0o755)

    def systemctl(self, good, bad):
        self.assertIn(good, GOOD["systemctl"])
        self.fake("systemctl", GOOD["systemctl"].replace(good, bad))

    def check(self, *failed, limit="30"):
        done = subprocess.run(["bash", str(SCRIPT)], capture_output=True, text=True, timeout=60,
                              env={"PATH": f"{self.bin}:{os.environ['PATH']}", "BOOT_TEST_ROOT": str(self.root),
                                   "BOOT_TEST_TIMEOUT": limit})
        self.assertEqual(re.findall(r"(?m)^FAILED: (.*)$", done.stdout), list(failed), done.stdout + done.stderr)
        self.assertEqual(done.returncode, 1 if failed else 0)
        return done.stdout

    def test_good_image_passes(self):
        self.check()

    def test_each_check_fails_alone(self):
        modprobe = '[ "$1" != %s ]'
        cases = [
            ("cloud-init", lambda: self.fake("cloud-init", "echo status: error; exit 1")),
            ("system", lambda: self.systemctl("echo running", "echo degraded; exit 1")),
            ("dns", lambda: self.fake("getent", "exit 2")),
            ("kernel", lambda: self.fake("uname", "echo 6.12.99-amd64")),
            ("no-upgrade", lambda: self.user_data("package_upgrade: true\n")),
            ("no-upgrade", lambda: (self.root / "var/lib/cloud/instance/user-data.txt").unlink()),
            ("lvm-activation", lambda: self.fake("lvmconfig", "echo event_activation=1")),
            ("lvm-units", lambda: self.systemctl('"is-enabled lvm2-monitor.service" | ', "")),
            ("lvm-units", lambda: self.systemctl(' | "is-enabled blk-availability.service"', "")),
            ("lvm-online", lambda: self.file("run/lvm/vgs_online/retained", "")),
            ("lvm-online", lambda: self.file("run/lvm/pvs_online/1", "")),
            ("holds", lambda: self.fake("apt-mark", "printf '%s\\n' lvm2 targetcli-fb")),
            ("nftables", lambda: self.systemctl("echo enabled", "echo disabled; exit 1")),
            ("targetctl", lambda: self.systemctl("echo active", "echo inactive; exit 3")),
            ("iscsi-target", lambda: self.fake("modprobe", modprobe % "iscsi_target_mod")),
            ("iscsi-target", lambda: self.fake("modprobe", modprobe % "target_core_iblock")),
            ("iscsi-target", lambda: self.fake("targetcli", "exit 1")),
        ]
        for i, (name, spoil) in enumerate(cases):
            with self.subTest(case=i, check=name):
                self.setUp()
                spoil()
                self.check(name)
        # Every check of the script is in the list above.
        listed = re.search(r"(?ms)^checks=\((.*?)\)", SCRIPT.read_text())[1].split()
        self.assertEqual(sorted(listed), sorted({name for name, _ in cases}))

    def test_all_failures_are_named(self):
        self.fake("getent", "exit 2")
        self.fake("apt-mark", "exit 0")
        self.check("dns", "holds")

    def test_a_degraded_system_names_its_units(self):
        self.systemctl("echo running", "echo degraded; exit 1")
        self.assertIn("some.service", self.check("system"))

    def test_missing_command_fails(self):
        (self.bin / "targetcli").unlink()
        self.check("iscsi-target")

    def test_a_broken_tool_is_not_an_empty_answer(self):
        self.fake("grep", "exit 127")
        self.check("no-upgrade", "holds")
        self.setUp()
        self.fake("find", "exit 127")
        self.check("lvm-online")

    def test_a_hung_check_is_named_and_the_rest_still_run(self):
        self.fake("lvmconfig", "exec sleep 100")
        self.fake("apt-mark", "exit 0")
        self.check("lvm-activation", "holds", limit="2")

    def test_recoverable_cloud_init_errors_pass_and_are_shown(self):
        # Proxmox writes `user: <name>`, which cloud-init calls deprecated: exit 2 on every good clone.
        self.fake("cloud-init", """case "$*" in
  "status --wait") exit 2 ;;
  "status --long") echo DEPRECATED; exit 2 ;;
esac""")
        self.assertIn("DEPRECATED", self.check())

    def test_no_upgrade_line_passes(self):
        self.user_data("")
        self.check()


if __name__ == "__main__":
    unittest.main()
