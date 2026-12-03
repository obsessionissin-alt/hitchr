#!/usr/bin/env bash
# Sets up, or updates, Hitchr on an Oracle Cloud "Always Free" Ubuntu 24.04 server (Ampere ARM or x86).
# Run by deploy.ps1 from the laptop; safe to run again (every step is idempotent).
#
#   sudo bash server_setup.sh <public-ip> [--rotate]
#
# What ends up on the server:
#   /opt/hitchr/repo            the GitHub repo (branch main), updated on every run
#   /opt/hitchr/venv            Python virtualenv for the API
#   /var/lib/hitchr/router      GraphHopper jar, config, graph, road tiles (built here from region.osm.pbf)
#   /etc/hitchr/hitchr.env      settings + secrets (access key, JWT secret, Mappls keys), root-only
#   /var/backups/hitchr         daily MongoDB backups, kept 14 days
#   services: mongod (127.0.0.1:27017), hitchr-router (127.0.0.1:8989), hitchr-api (127.0.0.1:8001),
#             caddy (public 80/443, HTTPS certificate for <ip-with-dashes>.sslip.io)
# --rotate makes a new access key and JWT secret (everyone is signed out).
set -euo pipefail

PUBLIC_IP="${1:-}"
ROTATE="${2:-}"
[[ "$PUBLIC_IP" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo "usage: sudo bash server_setup.sh <public-ip> [--rotate]"; exit 2; }
[[ $EUID -eq 0 ]] || { echo "Run with sudo."; exit 2; }

UPLOAD=/tmp/hitchr-upload
APP_USER=hitchr
APP_DIR=/opt/hitchr
REPO_URL=https://github.com/obsessionissin-alt/hitchr.git
BRANCH=main
REPO=$APP_DIR/repo
VENV=$APP_DIR/venv
BACKEND=$REPO/hitchr-campus/backend
ROUTER_HOME=/var/lib/hitchr/router
ENV_DIR=/etc/hitchr
ENV_FILE=$ENV_DIR/hitchr.env
BACKUPS=/var/backups/hitchr
GH_VERSION=11.1
GH_JAR=$ROUTER_HOME/download/graphhopper-web-$GH_VERSION.jar
GH_URL=https://github.com/graphhopper/graphhopper/releases/download/$GH_VERSION/graphhopper-web-$GH_VERSION.jar
GH_SHA256=8462f758d9ea49edaded557cec5c687a0a24f004ec371cd4daaeb0534824ea33
GH_PORT=8989
# Serving heap is fixed and pre-touched: it keeps memory use above Oracle's 20% "idle" threshold on a
# 12 GB server, so the free server is not reclaimed for being idle (see ORACLE_SETUP.md).
GH_HEAP=3g
GH_IMPORT_HEAP=2500m
API_PORT=8001
DB_NAME=hitchr_field
HOST="${PUBLIC_IP//./-}.sslip.io"

step() { echo; echo "==> $*"; }

. /etc/os-release
[[ "${VERSION_ID:-}" == "24.04" ]] || echo "WARNING: tested on Ubuntu 24.04, this is ${PRETTY_NAME:-unknown}."

# ------------------------------------------------------------------------------------------ packages
step "1/9 System packages"
export DEBIAN_FRONTEND=noninteractive
echo "iptables-persistent iptables-persistent/autosave_v4 boolean true" | debconf-set-selections
echo "iptables-persistent iptables-persistent/autosave_v6 boolean true" | debconf-set-selections
apt-get update -q
apt-get install -y -q git curl gnupg ca-certificates python3 python3-venv python3-pip \
    openjdk-21-jre-headless caddy iptables-persistent >/dev/null
if ! command -v mongod >/dev/null; then
    curl -fsSL https://www.mongodb.org/static/pgp/server-8.0.asc | gpg --dearmor --yes -o /usr/share/keyrings/mongodb-server-8.0.gpg
    echo "deb [ arch=amd64,arm64 signed-by=/usr/share/keyrings/mongodb-server-8.0.gpg ] https://repo.mongodb.org/apt/ubuntu noble/mongodb-org/8.0 multiverse" \
        > /etc/apt/sources.list.d/mongodb-org-8.0.list
    apt-get update -q
    apt-get install -y -q mongodb-org >/dev/null
fi
echo "ok: python $(python3 -V 2>&1 | cut -d' ' -f2), java $(java -version 2>&1 | head -1 | cut -d'"' -f2), mongod $(mongod --version | head -1 | awk '{print $3}'), caddy $(caddy version | cut -d' ' -f1)"

# ------------------------------------------------------------------------------------------ MongoDB
step "2/9 MongoDB (this server only, 1 GB cache)"
cat > /etc/mongod.conf <<'EOF'
# Written by hitchr server_setup.sh
storage:
  dbPath: /var/lib/mongodb
  wiredTiger:
    engineConfig:
      cacheSizeGB: 1
systemLog:
  destination: file
  logAppend: true
  path: /var/log/mongodb/mongod.log
net:
  port: 27017
  bindIp: 127.0.0.1
processManagement:
  timeZoneInfo: /usr/share/zoneinfo
EOF
systemctl enable mongod >/dev/null 2>&1
systemctl restart mongod
for _ in $(seq 1 30); do mongosh --quiet --eval 'db.runCommand({ping:1}).ok' >/dev/null 2>&1 && break; sleep 1; done
echo "ok: mongod running on 127.0.0.1:27017"

# ------------------------------------------------------------------------------------------ code
step "3/9 Code from GitHub ($BRANCH)"
id -u $APP_USER >/dev/null 2>&1 || useradd --system --create-home --home-dir /var/lib/hitchr --shell /usr/sbin/nologin $APP_USER
mkdir -p $APP_DIR $ROUTER_HOME/download $ROUTER_HOME/tiles $ROUTER_HOME/custom_models $BACKUPS $ENV_DIR
chown $APP_USER:$APP_USER $APP_DIR /var/lib/hitchr $ROUTER_HOME $ROUTER_HOME/download $ROUTER_HOME/tiles $ROUTER_HOME/custom_models
chmod 700 $BACKUPS $ENV_DIR
if [[ -d $REPO/.git ]]; then
    # The server copy is never edited by hand: always match GitHub exactly.
    sudo -u $APP_USER git -C $REPO fetch --quiet origin $BRANCH
    sudo -u $APP_USER git -C $REPO reset --quiet --hard origin/$BRANCH
else
    sudo -u $APP_USER git clone --quiet --branch $BRANCH $REPO_URL $REPO
fi
echo "ok: $(sudo -u $APP_USER git -C $REPO log --oneline -1)"

# ------------------------------------------------------------------------------------------ python
step "4/9 Python packages"
[[ -x $VENV/bin/python ]] || sudo -u $APP_USER python3 -m venv $VENV
# osmium is only for building road data on the laptop; the server receives the built tiles.
grep -v '^osmium' $BACKEND/requirements.txt > /tmp/hitchr-requirements.txt
sudo -u $APP_USER $VENV/bin/pip install -q --disable-pip-version-check -r /tmp/hitchr-requirements.txt
rm -f /tmp/hitchr-requirements.txt
echo "ok: $($VENV/bin/python -V)"

# ------------------------------------------------------------------------------------------ settings
step "5/9 Settings and secrets ($ENV_FILE)"
touch $ENV_FILE
chmod 600 $ENV_FILE
chown root:root $ENV_FILE
set_var() {  # set_var NAME VALUE: always (re)written
    sed -i "/^$1=/d" $ENV_FILE
    printf '%s=%s\n' "$1" "$2" >> $ENV_FILE
}
keep_var() {  # keep_var NAME VALUE: written only if missing (secrets survive updates)
    grep -q "^$1=" $ENV_FILE || printf '%s=%s\n' "$1" "$2" >> $ENV_FILE
}
if [[ "$ROTATE" == "--rotate" ]]; then
    echo "Rotating the access key and JWT secret: every phone is signed out."
    sed -i '/^FIELD_ACCESS_KEY=/d; /^JWT_SECRET=/d' $ENV_FILE
fi
# Lowercase letters and digits without look-alikes: easy to type on a phone.
keep_var FIELD_ACCESS_KEY "$(python3 -c "import secrets; a='abcdefghjkmnpqrstuvwxyz23456789'; print(''.join(secrets.choice(a) for _ in range(16)))")"
keep_var JWT_SECRET "$(python3 -c 'import secrets; print(secrets.token_urlsafe(48))')"
set_var ENV dev
set_var OTP_PROVIDER dev
set_var ENABLE_FIELD_CLIENT 1
set_var ENABLE_DEV_ENDPOINTS 0
set_var ENABLE_LEGACY_API 0
set_var FIREBASE_PROJECT_ID ""
set_var JWT_TTL_DAYS 7
set_var MONGO_URL mongodb://127.0.0.1:27017
set_var DB_NAME $DB_NAME
set_var HITCHR_ROUTER hybrid
set_var GRAPHHOPPER_URL http://127.0.0.1:$GH_PORT
set_var HITCHR_ROUTER_HOME $ROUTER_HOME
set_var HITCHR_TILES $ROUTER_HOME/tiles/tiles.sqlite
set_var PYTHONUNBUFFERED 1
if [[ -f $UPLOAD/mappls.env ]]; then
    for k in MAPPLS_REST_KEY MAPPLS_CLIENT_ID MAPPLS_CLIENT_SECRET; do sed -i "/^$k=/d" $ENV_FILE; done
    grep -E '^MAPPLS_(REST_KEY|CLIENT_ID|CLIENT_SECRET)=' $UPLOAD/mappls.env >> $ENV_FILE || true
    shred -u $UPLOAD/mappls.env 2>/dev/null || rm -f $UPLOAD/mappls.env
    echo "ok: Mappls keys updated (not shown)"
fi
grep -q '^MAPPLS_REST_KEY=.' $ENV_FILE || echo "NOTE: no Mappls keys: search uses OpenStreetMap places only."

# ------------------------------------------------------------------------------------------ router data
step "6/9 Road data and GraphHopper graph"
if [[ -f $UPLOAD/region.osm.pbf ]]; then install -o $APP_USER -g $APP_USER -m 644 $UPLOAD/region.osm.pbf $ROUTER_HOME/region.osm.pbf; fi
if [[ -f $UPLOAD/tiles.sqlite ]]; then
    systemctl stop hitchr-api 2>/dev/null || true   # the API keeps the tile file open
    install -o $APP_USER -g $APP_USER -m 644 $UPLOAD/tiles.sqlite $ROUTER_HOME/tiles/tiles.sqlite
fi
if [[ ! -f $ROUTER_HOME/region.osm.pbf || ! -f $ROUTER_HOME/tiles/tiles.sqlite ]]; then
    echo "Road data missing on the server: run deploy.ps1 once WITHOUT -SkipData."; exit 3
fi
if [[ ! -f $GH_JAR ]] || ! echo "$GH_SHA256  $GH_JAR" | sha256sum -c --quiet 2>/dev/null; then
    echo "Downloading GraphHopper $GH_VERSION ..."
    curl -fsSL -o $GH_JAR.part "$GH_URL"
    echo "$GH_SHA256  $GH_JAR.part" | sha256sum -c --quiet || { rm -f $GH_JAR.part; echo "GraphHopper jar checksum mismatch"; exit 4; }
    mv $GH_JAR.part $GH_JAR
    chown $APP_USER:$APP_USER $GH_JAR
fi
sed -e "s#@HOME@#$ROUTER_HOME#g" -e "s#@PORT@#$GH_PORT#g" -e "s#@ADMIN_PORT@#$((GH_PORT + 1))#g" \
    $BACKEND/scripts/router/graphhopper-config.yml > $ROUTER_HOME/config.yml
cp -f $BACKEND/scripts/router/*.json $ROUTER_HOME/custom_models/
chown -R $APP_USER:$APP_USER $ROUTER_HOME/config.yml $ROUTER_HOME/custom_models
GH_STAMP=$(cat $ROUTER_HOME/region.osm.pbf $GH_JAR $ROUTER_HOME/config.yml $(ls $ROUTER_HOME/custom_models/*.json | sort) | sha256sum | cut -d' ' -f1)
REBUILT=no
if [[ -f $ROUTER_HOME/graph-cache/properties && "$(cat $ROUTER_HOME/graph-cache.stamp 2>/dev/null)" == "$GH_STAMP" ]]; then
    echo "ok: graph up to date"
else
    echo "Building the routing graph (car, two_wheeler, foot): about 10-20 minutes ..."
    systemctl stop hitchr-router 2>/dev/null || true
    rm -rf $ROUTER_HOME/graph-cache
    if ! (cd $ROUTER_HOME && sudo -u $APP_USER java -Xmx$GH_IMPORT_HEAP -XX:+UseParallelGC -Dfile.encoding=UTF-8 \
            -jar $GH_JAR import $ROUTER_HOME/config.yml > $ROUTER_HOME/import.log 2>&1); then
        tail -n 25 $ROUTER_HOME/import.log; echo "GraphHopper import failed (log: $ROUTER_HOME/import.log)"; exit 5
    fi
    echo "$GH_STAMP" > $ROUTER_HOME/graph-cache.stamp
    REBUILT=yes
    echo "ok: graph built"
fi
rm -f $UPLOAD/region.osm.pbf $UPLOAD/tiles.sqlite

# ------------------------------------------------------------------------------------------ services
step "7/9 Services"
cat > /etc/systemd/system/hitchr-router.service <<EOF
[Unit]
Description=Hitchr router (GraphHopper, this server only)
After=network.target

[Service]
User=$APP_USER
WorkingDirectory=$ROUTER_HOME
ExecStart=/usr/bin/java -Xms$GH_HEAP -Xmx$GH_HEAP -XX:+AlwaysPreTouch -XX:+UseParallelGC -Dfile.encoding=UTF-8 -jar $GH_JAR server $ROUTER_HOME/config.yml
Restart=always
RestartSec=5
NoNewPrivileges=true

[Install]
WantedBy=multi-user.target
EOF
cat > /etc/systemd/system/hitchr-api.service <<EOF
[Unit]
Description=Hitchr API (FastAPI, single process: the matcher runs inside it)
After=network.target mongod.service hitchr-router.service
Wants=mongod.service hitchr-router.service

[Service]
User=$APP_USER
WorkingDirectory=$BACKEND
EnvironmentFile=$ENV_FILE
ExecStart=$VENV/bin/python -m uvicorn server:app --host 127.0.0.1 --port $API_PORT --proxy-headers --forwarded-allow-ips 127.0.0.1
Restart=always
RestartSec=3
NoNewPrivileges=true

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable hitchr-router hitchr-api >/dev/null 2>&1
if [[ $REBUILT == yes ]] || ! systemctl is-active --quiet hitchr-router; then systemctl restart hitchr-router; fi
echo "Waiting for the router ..."
for _ in $(seq 1 180); do curl -fs http://127.0.0.1:$GH_PORT/health >/dev/null 2>&1 && break; sleep 1; done
curl -fs http://127.0.0.1:$GH_PORT/health >/dev/null || { journalctl -u hitchr-router -n 30 --no-pager; echo "Router did not start"; exit 6; }
echo "ok: router up"
systemctl restart hitchr-api
for _ in $(seq 1 60); do curl -fs http://127.0.0.1:$API_PORT/api/health >/dev/null 2>&1 && break; sleep 1; done
curl -fs http://127.0.0.1:$API_PORT/api/health >/dev/null || { journalctl -u hitchr-api -n 40 --no-pager; echo "API did not start"; exit 7; }
echo "ok: API up"

# ------------------------------------------------------------------------------------------ HTTPS + firewall
step "8/9 HTTPS ($HOST) and firewall"
cat > /etc/caddy/Caddyfile <<EOF
# Written by hitchr server_setup.sh. Caddy gets and renews the HTTPS certificate by itself.
$HOST {
    encode gzip
    redir / /field 302
    reverse_proxy 127.0.0.1:$API_PORT
}
EOF
# Oracle's Ubuntu images block everything but SSH in iptables (on top of the cloud security list).
for p in 80 443; do
    iptables -C INPUT -p tcp --dport $p -m conntrack --ctstate NEW -j ACCEPT 2>/dev/null \
        || iptables -I INPUT 1 -p tcp --dport $p -m conntrack --ctstate NEW -j ACCEPT
done
netfilter-persistent save >/dev/null 2>&1 || true
systemctl enable caddy >/dev/null 2>&1
systemctl restart caddy
echo "Waiting for the HTTPS certificate (needs ports 80 and 443 open in the Oracle security list) ..."
OK_HTTPS=no
for _ in $(seq 1 90); do
    if curl -fs --max-time 5 https://$HOST/api/health >/dev/null 2>&1; then OK_HTTPS=yes; break; fi
    sleep 2
done
if [[ $OK_HTTPS == yes ]]; then echo "ok: https://$HOST is live"; else
    echo "WARNING: https://$HOST does not answer yet. Check the Oracle security list has ingress rules for TCP 80 and 443"
    echo "         (ORACLE_SETUP.md step 4), then: sudo journalctl -u caddy -n 30"
fi

# ------------------------------------------------------------------------------------------ backups
step "9/9 Daily backups ($BACKUPS, 14 days)"
cat > /etc/cron.daily/hitchr-backup <<EOF
#!/bin/sh
# Written by hitchr server_setup.sh: daily MongoDB backup, kept 14 days.
set -e
mongodump --quiet --uri=mongodb://127.0.0.1:27017 --db=$DB_NAME --gzip --archive="$BACKUPS/$DB_NAME-\$(date +%F).archive.gz"
find "$BACKUPS" -name '$DB_NAME-*.archive.gz' -mtime +14 -delete
EOF
chmod 755 /etc/cron.daily/hitchr-backup
echo "ok"

echo
echo "HITCHR_LINK=https://$HOST/field"
echo "Done. Memory in use: $(free -m | awk '/Mem:/ {printf "%d of %d MB (%d%%)", $3, $2, 100*$3/$2}')"
