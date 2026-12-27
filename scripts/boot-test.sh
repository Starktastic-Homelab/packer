#!/bin/bash
# Checks a freshly booted clone of the storage template (build-boot-test.pkr.hcl). Runs as root, changes nothing that
# outlives the clone. Every check runs; exit 1 and one "FAILED: <check>" line for each that did not pass.

root=${BOOT_TEST_ROOT:-} # a path prefix, for scripts/tests/test_boot_test.py only

checks=(
  cloud-init system dns kernel no-upgrade
  lvm-activation lvm-units lvm-online holds
  nftables targetctl iscsi-target
)

check() {
  case $1 in
    cloud-init) timeout 300 cloud-init status --wait ;;
    system)
      [ "$(timeout 120 systemctl is-system-running --wait)" = running ] || {
        systemctl --failed --no-legend --plain
        return 1
      }
      ;;
    dns) getent hosts deb.debian.org ;;
    # The clone must run the kernel that a later reboot would pick.
    kernel) [ "$root/boot/vmlinuz-$(uname -r)" = "$(printf '%s\n' "$root"/boot/vmlinuz-* | sort -V | tail -1)" ] ;;
    # Proxmox writes the line unless ciupgrade is 0. A missing file fails too.
    no-upgrade)
      local data=$root/var/lib/cloud/instance/user-data.txt
      [ -s "$data" ] && ! grep -q '^package_upgrade: true' "$data"
      ;;
    lvm-activation) [ "$(lvmconfig --type full global/event_activation)" = event_activation=0 ] ;;
    lvm-units)
      [ "$(systemctl is-enabled lvm2-monitor.service)" = masked ] &&
        [ "$(systemctl is-enabled blk-availability.service)" = masked ]
      ;;
    lvm-online) [ -z "$(find "$root/run/lvm/vgs_online" "$root/run/lvm/pvs_online" -mindepth 1 2>/dev/null)" ] ;;
    holds) [ "$(apt-mark showhold | grep -cxE 'lvm2|python3-rtslib-fb|targetcli-fb')" = 3 ] ;;
    nftables) [ "$(systemctl is-enabled nftables)" = enabled ] ;;
    targetctl) [ "$(systemctl is-active rtslib-fb-targetctl)" = active ] ;;
    # The running kernel must have the target's modules.
    iscsi-target) modprobe iscsi_target_mod && modprobe target_core_iblock && timeout 60 targetcli ls ;;
    *) return 1 ;;
  esac
}

failed=0
for name in "${checks[@]}"; do
  if check "$name"; then
    echo "ok: $name"
  else
    echo "FAILED: $name"
    failed=1
  fi
done
exit "$failed"
