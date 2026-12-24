#!/bin/sh
# Installs or updates the service. Run with sudo from a copy of the repository.
# Safe to repeat: the configuration and the data in /var/lib/vuqube are kept.
set -eu

APP=/opt/vuqube
DATA=/var/lib/vuqube
PACKAGES="python3-aiohttp python3-paho-mqtt python3-serial python3-sgp4 ca-certificates"

if [ "$(id -u)" -ne 0 ]; then
    echo "Run this with sudo." >&2
    exit 1
fi
SOURCE=$(cd "$(dirname "$0")/.." && pwd)
if [ ! -f "$SOURCE/vuqube/cli.py" ]; then
    echo "$SOURCE is not a copy of the repository." >&2
    exit 1
fi

missing=
for package in $PACKAGES; do
    if [ "$(dpkg-query -W -f '${db:Status-Status}' "$package" 2>/dev/null)" != installed ]; then
        missing="$missing $package"
    fi
done
if [ -n "$missing" ]; then
    apt-get update
    # shellcheck disable=SC2086
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends $missing
fi

if ! id vuqube >/dev/null 2>&1; then
    useradd --system --user-group --home-dir "$DATA" --no-create-home \
        --shell /usr/sbin/nologin vuqube
fi
usermod --append --groups dialout vuqube
install -d -o vuqube -g vuqube -m 0700 "$DATA"

# The new program is complete before it takes the place of the old one.
install -d -m 0755 "$APP"
rm -rf "$APP/new" "$APP/old"
mkdir "$APP/new"
cp -R "$SOURCE/vuqube/." "$APP/new/"
find "$APP/new" -name __pycache__ -type d -prune -exec rm -rf {} +
chown -R root:root "$APP/new"
if [ -d "$APP/vuqube" ]; then
    mv "$APP/vuqube" "$APP/old"
fi
mv "$APP/new" "$APP/vuqube"
rm -rf "$APP/old"
# The service may not write here, and compiling at every start is slow.
/usr/bin/python3 -I -m compileall -q "$APP/vuqube"
chmod -R u=rwX,go=rX "$APP/vuqube"

cat >/usr/local/bin/vuqube <<'WRAPPER'
#!/bin/sh
PYTHONPATH=/opt/vuqube exec /usr/bin/python3 -P -m vuqube.cli "$@"
WRAPPER
chmod 0755 /usr/local/bin/vuqube

install -m 0644 "$SOURCE/deploy/vuqube.service" /etc/systemd/system/vuqube.service
systemctl daemon-reload
systemctl enable --quiet vuqube.service
systemctl restart vuqube.service
echo "Installed. State of the service: $(systemctl is-active vuqube.service || true)"
echo "Its log:              journalctl -u vuqube"
echo "Show the access token: sudo vuqube token"
