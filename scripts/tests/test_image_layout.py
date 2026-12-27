#!/usr/bin/env python3
"""Offline layout tests for the base, k3s and storage images (ADR 0017).

Run: python3 scripts/tests/test_image_layout.py

Stdlib only: HCL, shell and workflow files are checked as text. Building an
image still needs a real `packer build`; these tests pin the layout around it.
"""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ROLES = ("base", "k3s", "storage")
CLONES = ("k3s", "storage")
GPU_PACKAGES = {
    "build-essential",
    "dkms",
    "linux-headers-amd64",
    "firmware-misc-nonfree",
    "intel-media-va-driver-non-free",
    "vainfo",
}


def read(rel):
    return (ROOT / rel).read_text()


def shell_commands(text):
    """Logical command lines: comments dropped, backslash continuations joined."""
    text = re.sub(r"\s*\\\n\s*", " ", text)
    lines = [line.strip() for line in text.splitlines()]
    return [line for line in lines if line and not line.startswith("#")]


def installs(rel):
    packages = set()
    for line in shell_commands(read(rel)):
        if re.match(r"apt(-get)? install\b", line):
            packages |= {w for w in line.split()[2:] if not w.startswith("-")}
    return packages


def provisioners(rel):
    """Provisioner block bodies of a build file, in order."""
    text = read(rel).split('post-processor "manifest"')[0]
    return text.split('provisioner "')[1:]


def setting(key, value):
    return rf'(?m)^\s*{re.escape(key)}\s*=\s*{re.escape(value)}\s*$'


def workflow_jobs(text):
    body = text.split("\njobs:\n", 1)[1]
    parts = re.split(r"(?m)^  ([\w-]+):\n", body)
    return dict(zip(parts[1::2], parts[2::2]))


class TestImageLayout(unittest.TestCase):
    def test_old_single_image_files_are_gone(self):
        for rel in ("source.pkr.hcl", "build.pkr.hcl", "scripts/bootstrap.sh", "scripts/delete_builder_user.sh"):
            self.assertFalse((ROOT / rel).exists(), rel)

    def test_vm_ids_and_names(self):
        variables = read("variables.pkr.hcl")
        for name, default in (("base_vm_id", "900"), ("k3s_vm_id", "901"), ("storage_vm_id", "902"),
                              ("vm_name_prefix", '"packer"')):
            self.assertRegex(variables, rf'variable "{name}" {{\s*default\s*=\s*{default}\s*}}')
        self.assertNotIn('variable "vm_id"', variables)
        config = read("config.pkr.hcl")
        self.assertIn('debian = regex("debian-\\\\d+\\\\.\\\\d+\\\\.\\\\d+", var.iso_name)', config)
        self.assertIn('role => "${var.vm_name_prefix}-${role}-${local.debian}-${local.stamp}"', config)
        # One copy of the role list: the template map; every other per-role local iterates it.
        roles = re.search(r"(?m)^\s*templates\s*=\s*\{(.*)\}\s*$", config)
        self.assertEqual(re.findall(r"(\w+)\s*=\s*var\.(\w+)_vm_id", roles[1]), [(r, r) for r in ROLES])
        self.assertIn("for role, _ in local.templates :", config)
        self.assertNotRegex(config, r"for \w+ in \[")

    def test_sources_and_manifests(self):
        sources = sorted(p.name for p in ROOT.glob("source-*.pkr.hcl"))
        self.assertEqual(sources, ["source-base.pkr.hcl", "source-clone.pkr.hcl"])
        base = read("source-base.pkr.hcl")
        self.assertIn('source "proxmox-iso" "base" {', base)
        self.assertRegex(base, setting("vm_id", "var.base_vm_id"))
        self.assertRegex(base, setting("vm_name", "local.vm_name.base"))
        self.assertIn('sources = ["source.proxmox-iso.base"]', read("build-base.pkr.hcl"))
        clone = read("source-clone.pkr.hcl")
        self.assertEqual(re.findall(r'(?m)^source "([\w-]+)" "(\w+)" \{', clone), [("proxmox-clone", "clone")])
        for key in ("vm_id", "vm_name", "template_description"):
            self.assertNotRegex(clone, rf"(?m)^\s*{key}\s*=")  # set per build: a build cannot override them
        for role in CLONES:
            build = read(f"build-{role}.pkr.hcl")
            with self.subTest(role=role):
                self.assertNotIn("sources =", build)
                block = re.search(r'(?ms)^  source "source\.proxmox-clone\.clone" \{\n(.*?)^  \}', build)
                self.assertIsNotNone(block)
                self.assertRegex(block[1], setting("name", f'"{role}"'))
                self.assertRegex(block[1], setting("vm_id", f"var.{role}_vm_id"))
                self.assertRegex(block[1], setting("vm_name", f"local.vm_name.{role}"))
                self.assertIn(f"Debian 13 {role} template", block[1])
                self.assertRegex(block[1], setting("clone_vm_id", "var.base_vm_id"))
                # Terraform sets upgrade = false for k3s itself; the storage VM inherits the template's ciupgrade.
                self.assertEqual("cloud_init_disable_upgrade_packages" in block[1], role == "storage")
        self.assertRegex(read("build-storage.pkr.hcl"), setting("cloud_init_disable_upgrade_packages", "true"))
        for role in ROLES:
            manifest = read(f"build-{role}.pkr.hcl").split('post-processor "manifest"')[1]
            with self.subTest(role=role):
                self.assertRegex(manifest, setting("vm_name", f"local.vm_name.{role}"))
                self.assertRegex(manifest, setting("git_tag", f"local.git_tag.{role}"))
                # Packer 1.16 names manifest builds after the source label (hashicorp/packer#12482); readers
                # select by this role instead.
                self.assertRegex(manifest, setting("role", "source.name"))
                gpu_pair = "i915_sriov_version" in manifest and "i915_sriov_kernel_series" in manifest
                self.assertEqual(gpu_pair, role == "k3s", role)
        hcl = "".join(p.read_text() for p in sorted(ROOT.glob("*.pkr.hcl")))
        self.assertEqual(hcl.count("regex(\"(\\\\d+"), 1)  # the git_tag regex lives once, in config.pkr.hcl
        self.assertIn("git_tag = { for role, name in local.vm_name :", read("config.pkr.hcl"))

    def test_preseed_has_no_compiler(self):
        lines = re.findall(r"(?m)^d-i pkgsel/include string (.*)$", read("http/preseed.cfg.tmpl"))
        self.assertEqual(lines, ["qemu-guest-agent openssh-server"])

    def test_clone_sources_inject_key(self):
        source = read("source-clone.pkr.hcl")
        self.assertRegex(source, setting("ssh_username", "var.builder_creds.username"))
        self.assertNotRegex(source, r"ssh_password|ssh_private_key_file|ssh_agent_auth|ssh_keypair_name")
        self.assertNotRegex(source, r"(?m)^\s*clone_vm_id\s*=")  # set per build: a build cannot override it
        self.assertRegex(source, setting("task_timeout", '"10m"'))
        self.assertRegex(source, setting("cloud_init", "true"))
        self.assertRegex(source, setting("cloud_init_storage_pool", "var.disk_storage_pool"))
        # proxmox-clone re-applies hardware from its own config, with plugin defaults otherwise.
        for key, value in (("os", '"l26"'), ("machine", '"q35"'), ("cpu_type", "var.cpu_type"),
                           ("cores", "var.cores"), ("memory", "var.memory"),
                           ("scsi_controller", "var.scsi_controller"), ("qemu_agent", "true")):
            self.assertRegex(source, setting(key, value))
        self.assertRegex(source, r'network_adapters \{\n\s+model\s+= "virtio"\n\s+bridge = var.network_adapter_bridge\n')
        self.assertNotIn("disks {", source)  # clone keeps the base disk; declared disks are appended

    def test_seal_contents(self):
        for role in ROLES:
            blocks = provisioners(f"build-{role}.pkr.hcl")
            with self.subTest(role=role):
                self.assertEqual([b for b in blocks if "scripts/seal.sh" in b], [blocks[-1]])
                seal = blocks[-1]
                self.assertRegex(seal, setting("skip_clean", "true"))  # it deletes the logged-in user
                self.assertRegex(seal, setting("BUILDER_USER", "var.builder_creds.username"))
                self.assertEqual(bool(re.search(setting("CLONE_BUILD", '"1"'), seal)), role in CLONES)
        script = read("scripts/seal.sh")
        order = [
            "truncate -s 0 /etc/machine-id",
            "rm -f /var/lib/dbus/machine-id",
            "ln -s /etc/machine-id /var/lib/dbus/machine-id",
            "cloud-init clean --logs",
            'userdel -r -f "$BUILDER_USER"',
            'if getent passwd "$BUILDER_USER" >/dev/null; then',
            'rm -f /etc/sudoers.d/"$BUILDER_USER"',
        ]
        positions = [script.index(s) for s in order]
        self.assertEqual(positions, sorted(positions))
        self.assertRegex(script, r'if getent passwd "\$BUILDER_USER" >/dev/null; then\n(?:  .*\n)*  exit 1\nfi\n')
        self.assertEqual(script.count("90-cloud-init-users"), 1)
        self.assertRegex(script, r'if \[ "\$\{CLONE_BUILD:-0\}" = 1 \]; then\n  rm -f /etc/sudoers.d/90-cloud-init-users\nfi\n')

    def test_clone_scripts_wait_for_cloud_init(self):
        for role in CLONES:
            commands = shell_commands(read(f"scripts/{role}.sh"))
            first_apt = next(i for i, c in enumerate(commands) if re.match(r"apt(-get|-mark)? ", c))
            wait = next(i for i, c in enumerate(commands) if c.startswith("cloud-init status --wait"))
            self.assertLess(wait, first_apt, role)

    def test_gpu_stack_only_in_k3s(self):
        self.assertLessEqual(GPU_PACKAGES | {"nfs-common"}, installs("scripts/k3s.sh"))
        self.assertIn("cloud-init", installs("scripts/base.sh"))
        for script in ("base", "storage", "seal"):
            rel = f"scripts/{script}.sh"
            with self.subTest(script=script):
                self.assertFalse(GPU_PACKAGES & installs(rel))
                self.assertNotIn("i915", read(rel))
                self.assertNotIn("modemmanager", read(rel))
        # A baked open-iscsi would give every clone the same IQN (ADR 0017).
        for path in sorted((ROOT / "scripts").glob("*.sh")):
            self.assertNotIn("open-iscsi", path.read_text(), path.name)

    def test_storage_script(self):
        commands = shell_commands(read("scripts/storage.sh"))
        self.assertLessEqual({"targetcli-fb", "lvm2", "nftables", "prometheus-node-exporter", "restic", "python3-apt"},
                             installs("scripts/storage.sh"))
        # Recommends pull node-exporter-collectors -> ipmitool -> openipmi, a unit that fails without IPMI.
        self.assertIn("apt install -y --no-install-recommends targetcli-fb lvm2 nftables prometheus-node-exporter"
                      " restic python3-apt", commands)
        self.assertNotIn("openipmi", installs("scripts/storage.sh"))
        self.assertIn("systemctl enable nftables", commands)
        self.assertIn("apt-mark hold python3-rtslib-fb targetcli-fb", commands)
        # The storage VM carries no compiler: the script fails if one is installed.
        loop = commands.index("for pkg in build-essential gcc; do")
        self.assertIn("exit 1", commands[loop:commands.index("done", loop)])
        # A broken restic package fails the build, not the first backup. A bare command: set -e does not stop on
        # the left side of &&. After autoremove: it runs the binary the image keeps.
        self.assertIn("/usr/bin/restic version", commands)
        self.assertLess(commands.index("apt autoremove -y"), commands.index("/usr/bin/restic version"))

    def test_storage_image_has_no_targetctl_dropin(self):
        # Ansible's storage_vm role owns the targetctl drop-in, network ordering included.
        self.assertEqual([p for p in ROOT.rglob("10-lvm.conf") if ".git" not in p.parts], [])
        self.assertNotIn("10-lvm.conf", read("scripts/storage.sh"))
        self.assertNotIn('provisioner "file"', read("build-storage.pkr.hcl"))

    def test_storage_lvm_stock_activation_off(self):
        commands = shell_commands(read("scripts/storage.sh"))

        def at(pred):
            return next(i for i, c in enumerate(commands) if pred(c))
        install = at(lambda c: c.startswith("apt install ") and " lvm2 " in c)
        edit = at(lambda c: "event_activation = 0" in c and "/etc/lvm/lvm.conf" in c)
        check = at(lambda c: "lvmconfig global/event_activation" in c and "event_activation=0" in c)
        mask = commands.index("systemctl mask lvm2-monitor.service blk-availability.service")
        rebuild = commands.index("update-initramfs -u -k all")
        verify = at(lambda c: c.startswith("for initrd in /boot/initrd.img-*"))
        self.assertIn("apt-mark hold lvm2", commands)
        self.assertLess(install, edit)
        self.assertLess(edit, check)
        self.assertLess(check, rebuild)
        self.assertLess(rebuild, verify)
        self.assertLess(install, mask)
        script = read("scripts/storage.sh")
        self.assertIn("unmkinitramfs", script)
        self.assertIn("-path '*/etc/lvm/lvm.conf'", script)  # both unmkinitramfs layouts
        self.assertIn("cmp -s", script)  # each initrd's lvm.conf equals the checked one
        self.assertFalse([c for c in commands if "vgchange" in c])  # the image never activates a VG

    def test_boot_test_build(self):
        build = read("build-boot-test.pkr.hcl")
        for key, value in (("name", '"boot-test"'), ("clone_vm_id", "var.storage_vm_id"),
                           ("vm_id", "var.boot_test_vm_id"), ("vm_name", '"${var.vm_name_prefix}-boot-test"'),
                           ("script", '"scripts/boot-test.sh"'),
                           ("timeout", '"10m"'), ("keep_input_artifact", "false")):
            self.assertRegex(build, setting(key, value))
        self.assertIn('post-processor "artifice"', build)  # packer then deletes the clone of a green test
        self.assertNotIn('post-processor "manifest"', build)  # it must never become a manifest entry
        self.assertNotRegex(build, r"(?m)^\s*tags\s*=")  # ansible's inventory groups VMs by tag
        self.assertNotIn("seal.sh", build)
        self.assertRegex(read("variables.pkr.hcl"), r'variable "boot_test_vm_id" {[^}]*default\s*=\s*903\s*}')
        storage = workflow_jobs(read(".github/workflows/build.yml"))["storage"]
        order = [storage.index(s) for s in ("-only='proxmox-clone.storage'", "-only='proxmox-clone.boot-test'",
                                            "id: get-manifest")]
        self.assertEqual(order, sorted(order))  # a red test fails the job before its manifest is handed on
        self.assertNotIn("continue-on-error", storage)
        self.assertIn("timeout-minutes: 35\n", storage)  # above packer's own limits, so packer deletes the clone

    def test_build_workflow_order(self):
        text = read(".github/workflows/build.yml")
        jobs = workflow_jobs(text)
        self.assertEqual(set(jobs), {"base", "k3s", "storage", "create-release", "push-manifest"})
        self.assertRegex(text, r"(?m)^concurrency:\n  group: \S+\n  cancel-in-progress: false\n")
        self.assertIn("packer build -force -only='proxmox-iso.base' .", jobs["base"])
        self.assertNotIn("needs:", jobs["base"])
        for role in CLONES:
            self.assertIn("    needs: base\n", jobs[role])
            self.assertIn(f"packer build -force -only='proxmox-clone.{role}' .", jobs[role])
        for role in CLONES:  # push-manifest reads every clone build's manifest (D16)
            self.assertIn("    outputs:\n      manifest: ${{ steps.get-manifest.outputs.file }}\n", jobs[role])
        get_manifest = [re.split(r"\n      - name: Get Packer build manifest\n", jobs[role])[1] for role in CLONES]
        self.assertEqual(get_manifest[0], get_manifest[1])
        push = jobs["push-manifest"]
        needs = re.search(r"(?m)^    needs: \[(.*)\]$", push)
        self.assertIsNotNone(needs)
        self.assertEqual([n.strip() for n in needs.group(1).split(",")], list(CLONES))
        self.assertIn("    if: ${{ !cancelled() && contains(needs.*.result, 'success') }}\n", push)
        # The release tag stays the k3s entry's.
        self.assertIn("    needs: k3s\n", jobs["create-release"])
        self.assertIn('select(.custom_data.role=="k3s")', jobs["create-release"])
        self.assertNotIn("select(.name", jobs["create-release"])  # Packer may write the source label as .name
        self.assertNotIn(".builds[0]", text)  # select by name, never by index

    def test_image_test_runs_in_ci(self):
        for test in ("test_image_layout.py", "test_merge_manifest.py"):
            self.assertIn(f"python3 scripts/tests/{test}", read(".github/workflows/validate.yml"))

    def test_docs_only_push_builds_nothing(self):
        def ignored(name, event):
            block = re.search(rf"(?m)^  {event}:\n(?:    .*\n)*?    paths-ignore:\n((?:      - .*\n)+)",
                              read(f".github/workflows/{name}"))
            return re.findall(r"- '([^']*)'", block.group(1)) if block else []
        build = ignored("build.yml", "push")
        self.assertEqual(build, ["**/*.md", "docs/**", "renovate.json"])
        # Pull requests still run validate.yml on docs: test_docs_name_current_files reads them.
        for path in ("**/*.md", "docs/**"):
            self.assertNotIn(path, ignored("validate.yml", "pull_request"))

    def test_pkrvars_keys_unchanged(self):
        text = read("debian.auto.pkrvars.hcl")
        self.assertEqual(
            re.findall(r"(?m)^(\w+)\s*=", text), ["iso_name", "i915_sriov_version", "i915_sriov_kernel_series"]
        )
        self.assertRegex(
            text, r"# renovate: datasource=github-releases depName=strongtz/i915-sriov-dkms\ni915_sriov_version = "
        )

    def test_docs_name_current_files(self):
        docs = ["README.md", "CLAUDE.md"] + sorted(str(p.relative_to(ROOT)) for p in (ROOT / "docs").rglob("*")
                                                   if p.suffix in (".md", ".svg"))
        for rel in docs:
            for old in ("bootstrap.sh", "delete_builder_user.sh", "source.pkr.hcl", "build.pkr.hcl",
                        "proxmox-iso.debian-13", "template VM 900"):
                self.assertNotIn(old, read(rel), f"{rel}: {old}")
        for vmid in ("900", "901", "902"):
            self.assertIn(vmid, read("README.md"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
