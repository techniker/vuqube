#!/bin/sh
# Second half of build.sh: runs as root in a throwaway container and changes the image.
set -eu
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq --no-install-recommends xz-utils fdisk openssl >/dev/null

IMAGE=/tmp/image
ROOT=/mnt/root
xz -dc -T0 "/cache/$BASE" >"$IMAGE"

start() { sfdisk -d "$IMAGE" | sed -n "s/.*image$1 : start= *\([0-9]*\).*/\1/p"; }
size() { sfdisk -d "$IMAGE" | sed -n "s/.*image$1 :.*size= *\([0-9]*\).*/\1/p"; }
attach() { losetup --show -f -o $(($(start "$1") * 512)) --sizelimit $(($(size "$1") * 512)) "$IMAGE"; }
BOOT_LOOP=$(attach 1)
ROOT_LOOP=$(attach 2)
clean() {
    umount -R "$ROOT" 2>/dev/null || true
    losetup -d "$BOOT_LOOP" "$ROOT_LOOP" 2>/dev/null || true
}
trap clean EXIT

mkdir -p "$ROOT"
mount "$ROOT_LOOP" "$ROOT"
mount "$BOOT_LOOP" "$ROOT/boot/firmware"
mount -t proc proc "$ROOT/proc"
mount -t sysfs -o ro sys "$ROOT/sys"
mount --bind /dev "$ROOT/dev"
mount -t tmpfs tmpfs "$ROOT/run"
mount -t tmpfs tmpfs "$ROOT/tmp"

# The network of the container, and no services started while packages are installed.
mv "$ROOT/etc/resolv.conf" "$ROOT/etc/resolv.conf.image" 2>/dev/null || true
cp /etc/resolv.conf "$ROOT/etc/resolv.conf"
printf '#!/bin/sh\nexit 101\n' >"$ROOT/usr/sbin/policy-rc.d"
chmod +x "$ROOT/usr/sbin/policy-rc.d"

# User, SSH and host name. The SSH host keys are made at the first start, so every unit has its own.
HASH=$(openssl passwd -6 "$PASSWORD")
chroot "$ROOT" /usr/lib/userconf-pi/userconf "$USER_NAME" "$HASH"
chroot "$ROOT" systemctl enable ssh
printf 'PasswordAuthentication yes\nPermitRootLogin no\n' >"$ROOT/etc/ssh/sshd_config.d/10-login.conf"
echo "$HOST_NAME" >"$ROOT/etc/hostname"
sed -i "s/raspberrypi/$HOST_NAME/" "$ROOT/etc/hosts"
# This updater is for the Pi 4 and 5 and fails on others.
chroot "$ROOT" systemctl disable rpi-eeprom-update
# Everything is set here already, so nothing is left for cloud-init to do.
touch "$ROOT/etc/cloud/cloud-init.disabled"

# Ethernet by DHCP, tried for ever: the cable or the router may come later than the power.
cat >"$ROOT/etc/NetworkManager/system-connections/ethernet.nmconnection" <<'NM'
[connection]
id=ethernet
type=ethernet
autoconnect=true
autoconnect-retries=0

[ipv4]
method=auto
dhcp-timeout=2147483647

[ipv6]
method=auto
NM
chmod 600 "$ROOT/etc/NetworkManager/system-connections/ethernet.nmconnection"

# The balenaFin, without display, camera and sound.
CONFIG="$ROOT/boot/firmware/config.txt"
sed -i -e 's/^dtparam=audio=on/#&/' -e 's/^camera_auto_detect=1/#&/' \
    -e 's/^display_auto_detect=1/#&/' -e 's/^dtoverlay=vc4-kms-v3d/#&/' \
    -e 's/^max_framebuffers=2/#&/' "$CONFIG"
cat >>"$CONFIG" <<'CFG'

# balenaFin: clock, wireless, LED and power control
dtoverlay=balena-fin
# No display is connected
gpu_mem=16
CFG
test -f "$ROOT/boot/firmware/overlays/balena-fin.dtbo"

# This program, with its own installer.
mkdir "$ROOT/tmp/source"
cp -R /source/vuqube /source/deploy "$ROOT/tmp/source/"
chroot "$ROOT" /tmp/source/deploy/install.sh
chroot "$ROOT" systemctl is-enabled ssh vuqube NetworkManager
chroot "$ROOT" apt-get clean
rm -rf "$ROOT"/var/lib/apt/lists/* "$ROOT"/var/lib/vuqube/* "$ROOT/usr/sbin/policy-rc.d" "$ROOT/etc/resolv.conf"
mv "$ROOT/etc/resolv.conf.image" "$ROOT/etc/resolv.conf" 2>/dev/null || true
df -h "$ROOT" | tail -1

fstrim "$ROOT" || true
umount -R "$ROOT"
losetup -d "$BOOT_LOOP" "$ROOT_LOOP"
trap - EXIT
xz -T0 -4 -c "$IMAGE" >/out/vuqube-balenafin.img.xz.part
mv /out/vuqube-balenafin.img.xz.part /out/vuqube-balenafin.img.xz
