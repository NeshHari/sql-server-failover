#!/usr/bin/env bash
# Moves /var, the logs and /home to the second disk, and /tmp to memory, with the mount options that
# CIS asks for. The new volumes are used after a restart.
set -euo pipefail
dnf -q -y install lvm2 rsync
pvcreate -q /dev/vdb
vgcreate -q split /dev/vdb

move() { # move NAME SIZE FOLDER OPTIONS
  lvcreate -q -y -n "$1" -L "$2" split
  mkfs.xfs -q "/dev/split/$1"
  mkdir -p "/mnt/new$3"
  echo "/dev/split/$1 $3 xfs defaults,$4 0 0" >>/etc/fstab
}
move var 10G /var nodev,nosuid
move home 1G /home nodev,nosuid
move var_tmp 2G /var/tmp nodev,nosuid,noexec
move var_log 3G /var/log nodev,nosuid,noexec
move var_log_audit 2G /var/log/audit nodev,nosuid,noexec
echo 'tmpfs /tmp tmpfs defaults,nodev,nosuid,noexec,size=1G 0 0' >>/etc/fstab
echo 'tmpfs /dev/shm tmpfs defaults,nodev,nosuid,noexec 0 0' >>/etc/fstab

# Outer folders first, so that each disk lands inside the one around it.
for place in var:/var home:/home var_tmp:/var/tmp var_log:/var/log var_log_audit:/var/log/audit; do
  mkdir -p "/mnt/new${place#*:}"
  mount "/dev/split/${place%:*}" "/mnt/new${place#*:}"
done
# 24 means that a temporary file disappeared while it was being copied, which is fine.
rsync -aAXH /var /home /mnt/new/ || [[ $? == 24 ]]
umount -R /mnt/new/var /mnt/new/home
touch /etc/split-disk-done
