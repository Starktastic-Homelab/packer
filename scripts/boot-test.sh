#!/bin/bash
# Checks a freshly booted clone of the storage template (build-boot-test.pkr.hcl). Runs as root, changes nothing that
# outlives the clone. Every check runs; exit 1 and one "FAILED: <check>" line for each that did not pass.

# Both are set by scripts/tests/test_boot_test.py only: a path prefix, and the seconds one check may take.
export root=${BOOT_TEST_ROOT:-}
limit=${BOOT_TEST_TIMEOUT:-300}

checks=(
  cloud-init system dns kernel no-upgrade
  lvm-activation lvm-units lvm-online holds
  nftables targetctl iscsi-target
)

# shellcheck disable=SC2329 # the loop below calls it through `bash -c`
check() {
  case $1 in
    # Exit 2 is done with recoverable errors. Every clone has one: Proxmox writes the deprecated `user: <name>`.
    cloud-init)
      cloud-init status --wait >/dev/null || [ $? -eq 2 ] || {
        cloud-init status --long
        return 1
      }
      cloud-init status --long || [ $? -eq 2 ]
      ;;
    system)
      [ "$(systemctl is-system-running --wait)" = running ] || {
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
      [ -s "$data" ] || return 1
      grep -q '^package_upgrade: true' "$data"
      [ $? -eq 1 ] # 1 is "no such line"; anything else is a broken grep
      ;;
    lvm-activation) [ "$(lvmconfig --type full global/event_activation)" = event_activation=0 ] ;;
    lvm-units)
      [ "$(systemctl is-enabled lvm2-monitor.service)" = masked ] &&
        [ "$(systemctl is-enabled blk-availability.service)" = masked ]
      ;;
    lvm-online)
      local online
      online=$(find "$root/run/lvm/vgs_online" "$root/run/lvm/pvs_online" -mindepth 1 2>/dev/null)
      [ $? -le 1 ] && [ -z "$online" ] # 1 is "no such directory"
      ;;
    holds) [ "$(apt-mark showhold | grep -cxE 'lvm2|python3-rtslib-fb|targetcli-fb')" = 3 ] ;;
    nftables) [ "$(systemctl is-enabled nftables)" = enabled ] ;;
    targetctl) [ "$(systemctl is-active rtslib-fb-targetctl)" = active ] ;;
    # The running kernel must have the target's modules.
    iscsi-target) modprobe iscsi_target_mod && modprobe target_core_iblock && targetcli ls ;;
    *) return 1 ;;
  esac
}

export -f check

failed=0
for name in "${checks[@]}"; do
  if timeout -k 10 "$limit" bash -c "check $name"; then
    echo "ok: $name"
  else
    echo "FAILED: $name"
    failed=1
  fi
done
exit "$failed"
