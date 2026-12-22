#!/usr/bin/env bash
# Install the 3x-ui management panel and move the existing Reality inbound into it.
#  * Panel listens on 127.0.0.1 only (reach it through an SSH tunnel); port is also closed in the OCI security list
#  * The current VLESS Reality settings (UUID, keys, short id, target) are imported unchanged,
#    so existing clients keep working
#  * The standalone Xray service is stopped and disabled (its config is kept as a backup)
#  * Hysteria2 is not touched
#  * On any failure the old Xray service is restored
# Usage: curl -fsSL https://raw.githubusercontent.com/embarky/oci-grab/main/install-panel.sh | sudo bash
set -euo pipefail
[ "$(id -u)" -eq 0 ] || { echo "Run with sudo"; exit 1; }

PANEL_PORT=2053
OLD_CFG=/usr/local/etc/xray/config.json
LOGIN_FILE=/root/x-ui-login.txt
[ -f "$OLD_CFG" ] || { echo "No existing Xray config at $OLD_CFG"; exit 1; }

rollback() {
  echo "!! Something failed - restoring the original Xray service"
  systemctl stop x-ui 2>/dev/null || true
  systemctl disable x-ui 2>/dev/null || true
  systemctl enable --now xray 2>/dev/null || true
  systemctl is-active xray || true
}

# ---------- 1. Download and install 3x-ui ----------
case "$(uname -m)" in
  x86_64) ARCH=amd64 ;;
  aarch64|arm64) ARCH=arm64 ;;
  *) echo "Unsupported arch $(uname -m)"; exit 1 ;;
esac
apt-get install -y -qq sqlite3 >/dev/null 2>&1 || true
cd /root
rm -rf x-ui/ x-ui-linux-"$ARCH".tar.gz
echo "==> Downloading 3x-ui"
curl -fsSL -o x-ui-linux-"$ARCH".tar.gz "https://github.com/MHSanaei/3x-ui/releases/latest/download/x-ui-linux-$ARCH.tar.gz"
tar zxf x-ui-linux-"$ARCH".tar.gz
chmod +x x-ui/x-ui x-ui/bin/xray-linux-* x-ui/x-ui.sh
if [ -f x-ui/x-ui.service ]; then SVC=x-ui/x-ui.service
elif [ -f x-ui/x-ui.service.debian ]; then SVC=x-ui/x-ui.service.debian
else SVC=""; fi
systemctl stop x-ui 2>/dev/null || true
rm -rf /usr/local/x-ui
mv x-ui /usr/local/
cp /usr/local/x-ui/x-ui.sh /usr/bin/x-ui
if [ -n "$SVC" ]; then cp -f "/usr/local/$SVC" /etc/systemd/system/x-ui.service
else curl -fsSL -o /etc/systemd/system/x-ui.service https://raw.githubusercontent.com/MHSanaei/3x-ui/main/x-ui.service.debian; fi
systemctl daemon-reload
echo "==> 3x-ui installed: $(/usr/local/x-ui/x-ui -v 2>/dev/null || echo '?')"

# ---------- 2. Panel credentials, port, path, listen on localhost ----------
U="admin$(openssl rand -hex 3)"
P="$(openssl rand -base64 18 | tr -d '/+=' | cut -c1-20)"
BASE="/$(openssl rand -hex 8)/"
XUI=/usr/local/x-ui/x-ui
$XUI setting -username "$U" -password "$P" -port "$PANEL_PORT" -webBasePath "$BASE" >/dev/null
if grep -q listenIP <<<"$($XUI setting -h 2>&1 || true)"; then
  $XUI setting -listenIP 127.0.0.1 >/dev/null
fi
DB=/etc/x-ui/x-ui.db
if [ -f "$DB" ] && command -v sqlite3 >/dev/null; then
  sqlite3 "$DB" "DELETE FROM settings WHERE key='webListen'; INSERT INTO settings(key,value) VALUES('webListen','127.0.0.1');" 2>/dev/null || true
fi

# ---------- 3. Hand port 443 over: stop the standalone Xray, start the panel ----------
cp -n "$OLD_CFG" "$OLD_CFG.bak-before-panel" || true
trap rollback ERR
systemctl disable --now xray
systemctl enable x-ui >/dev/null 2>&1
systemctl restart x-ui
for _ in $(seq 1 20); do
  grep -q "127.0.0.1:$PANEL_PORT " <<<"$(ss -ltn)" && break
  sleep 1
done
if ! grep -q "127.0.0.1:$PANEL_PORT " <<<"$(ss -ltn)"; then
  if grep -q ":$PANEL_PORT " <<<"$(ss -ltn)"; then
    echo "!! Panel is not bound to 127.0.0.1 - adding a firewall rule so only localhost can reach it"
    iptables -C INPUT -p tcp --dport "$PANEL_PORT" ! -i lo -j DROP 2>/dev/null || iptables -I INPUT -p tcp --dport "$PANEL_PORT" ! -i lo -j DROP
    netfilter-persistent save >/dev/null 2>&1 || true
  else
    echo "!! Panel did not start"; false
  fi
fi
echo "==> Panel running on port $PANEL_PORT (local only)"

# ---------- 4. Import the existing Reality inbound through the panel API ----------
python3 - "$OLD_CFG" "$PANEL_PORT" "$BASE" "$U" "$P" <<'PY'
import json, sys, secrets, urllib.request, urllib.parse, http.cookiejar
cfg, port, base, user, pw = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4], sys.argv[5]
c = json.load(open(cfg))
ib = next(x for x in c["inbounds"] if x.get("protocol") == "vless")
ss = ib["streamSettings"]; rs = ss["realitySettings"]
tkey = "target" if "target" in rs else "dest"
client = ib["settings"]["clients"][0]
import glob, subprocess
pub = ""
xbin = glob.glob("/usr/local/x-ui/bin/xray-linux-*")[0]
out = subprocess.run([xbin, "x25519", "-i", rs["privateKey"]], capture_output=True, text=True).stdout
for line in out.splitlines():
    if "Public" in line or "Password" in line:
        pub = line.split(":", 1)[1].strip()
stream = {
    "network": "tcp", "security": "reality",
    "realitySettings": {
        "show": False, "xver": 0, tkey: rs[tkey], "serverNames": rs["serverNames"],
        "privateKey": rs["privateKey"], "minClientVer": "", "maxClientVer": "", "maxTimediff": 0,
        "shortIds": rs["shortIds"],
        "settings": {"publicKey": pub, "fingerprint": "chrome", "serverName": "", "spiderX": "/"},
    },
    "tcpSettings": {"acceptProxyProtocol": False, "header": {"type": "none"}},
    "sockopt": {"tcpFastOpen": True},
}
settings = {
    "clients": [{
        "id": client["id"], "flow": client.get("flow", "xtls-rprx-vision"), "email": "family",
        "limitIp": 0, "totalGB": 0, "expiryTime": 0, "enable": True, "tgId": "",
        "subId": secrets.token_hex(8), "comment": "existing family config", "reset": 0,
    }],
    "decryption": "none", "fallbacks": [],
}
sniff = {"enabled": True, "destOverride": ["http", "tls", "quic"], "metadataOnly": False, "routeOnly": False}
body = {
    "up": 0, "down": 0, "total": 0, "remark": "osaka-reality", "enable": True, "expiryTime": 0,
    "listen": "", "port": 443, "protocol": "vless",
    "settings": settings, "streamSettings": stream, "sniffing": sniff,
}
root = f"http://127.0.0.1:{port}{base}"
jar = http.cookiejar.CookieJar()
op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
HDR = {"X-Requested-With": "XMLHttpRequest", "Accept": "application/json"}

def call(path, data=None, csrf=None):
    h = dict(HDR)
    if csrf: h["X-CSRF-Token"] = csrf
    if data is not None:
        h["Content-Type"] = "application/json"
        data = json.dumps(data).encode()
    req = urllib.request.Request(root + path, data, h)
    try:
        return json.loads(op.open(req, timeout=20).read() or b"{}")
    except urllib.error.HTTPError as e:
        return {"success": False, "msg": "HTTP %s on %s" % (e.code, path)}

def token():
    for p in ("csrf-token", "panel/csrf-token"):
        r = call(p)
        if r.get("success") and r.get("obj"):
            return r["obj"]
    return None

import urllib.error
lr = call("login", {"username": user, "password": pw}, token())
if not lr.get("success"):
    sys.exit("login failed: %s" % lr)
t = token()
existing = call("panel/api/inbounds/list")
if any(x.get("port") == 443 for x in existing.get("obj") or []):
    print("==> A port-443 inbound already exists in the panel, not adding another")
    sys.exit(0)
body["settings"], body["streamSettings"], body["sniffing"] = settings, stream, sniff
ar = call("panel/api/inbounds/add", body, t)
if not ar.get("success"):
    sys.exit("add inbound failed: %s" % ar)
print("==> Reality inbound imported (user 'family')")
PY

# ---------- 5. Check that the panel's Xray now serves 443 ----------
listening443() { grep -Eq ":443 .*xray" <<<"$(ss -ltnp)"; }
for _ in $(seq 1 15); do listening443 && break; sleep 1; done
if ! listening443; then systemctl restart x-ui; sleep 6; fi
listening443 || { echo "!! Xray is not listening on 443 after import"; false; }
trap - ERR

umask 077
cat >"$LOGIN_FILE" <<EOF
3x-ui panel login (keep private)
Username: $U
Password: $P
Path:     $BASE
Open an SSH tunnel from your Mac:
  ssh -i <your key> -L 8080:127.0.0.1:$PANEL_PORT ubuntu@<server ip>
then browse to:
  http://localhost:8080$BASE
EOF

echo
echo "================ DONE ================"
printf '%-16s %s\n' x-ui "$(systemctl is-active x-ui)" hysteria-server "$(systemctl is-active hysteria-server)" "old xray" "$(systemctl is-active xray || true)"
ss -ltnp | grep -E ":(443|$PANEL_PORT) " || true
echo
cat "$LOGIN_FILE"
echo
echo "(Saved in $LOGIN_FILE - this login is yours only, don't send it to anyone.)"
echo "Send Claude everything above EXCEPT the Username/Password lines."
