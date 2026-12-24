#!/bin/sh
# Builds a ready-to-flash image for a balenaFin with a Compute Module 3 or 3+:
# Raspberry Pi OS Lite (Debian, 64 bit), SSH, DHCP on Ethernet, and this program.
# Runs on macOS or Linux with Docker. See docs/image.md.
#
#   deploy/image/build.sh USER PASSWORD [HOSTNAME]
set -eu

USAGE="usage: deploy/image/build.sh USER PASSWORD [HOSTNAME]"
USER_NAME=${1:?$USAGE}
PASSWORD=${2:?$USAGE}
HOST_NAME=${3:-vuqube}
LATEST=https://downloads.raspberrypi.com/raspios_lite_arm64_latest

cd "$(dirname "$0")/../.."
CACHE=${CACHE:-dist/cache}
mkdir -p "$CACHE"
CACHE=$(cd "$CACHE" && pwd)

URL=$(curl -fsSI "$LATEST" | tr -d '\r' | sed -n 's/^[Ll]ocation: //p')
BASE=$(basename "$URL")
curl -fsS -o "$CACHE/$BASE.sha256" "$URL.sha256"
[ -f "$CACHE/$BASE" ] || curl -f -o "$CACHE/$BASE" "$URL"
(cd "$CACHE" && shasum -a 256 -c "$BASE.sha256")

docker run --rm --privileged --platform linux/arm64 \
    -e BASE="$BASE" -e USER_NAME="$USER_NAME" -e PASSWORD="$PASSWORD" -e HOST_NAME="$HOST_NAME" \
    -v "$CACHE:/cache:ro" -v "$PWD:/source:ro" -v "$PWD/dist:/out" \
    debian:trixie-slim sh /source/deploy/image/customise.sh
(cd dist && shasum -a 256 vuqube-balenafin.img.xz | tee vuqube-balenafin.img.xz.sha256)
