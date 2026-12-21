#!/usr/bin/env bash
# One-shot proxy node setup for an Ubuntu 22.04 VPS (made for Oracle Cloud Always Free).
#   - BBR congestion control, 2 GB swap (for 1 GB machines), automatic security updates
#   - Xray  VLESS + Reality   on TCP 443
#   - Hysteria2 (salamander)  on UDP 443, self-signed cert pinned on the client
#   - BitTorrent traffic blocked
# Secrets are generated on the server and only printed to this terminal and saved in
# /root/node-info.txt (root-only). Nothing is sent anywhere.
# Usage:  curl -fsSL https://raw.githubusercontent.com/embarky/oci-grab/main/setup-node.sh | sudo bash
set -euo pipefail

[ "$(id -u)" -eq 0 ] || { echo "Run with sudo"; exit 1; }
export DEBIAN_FRONTEND=noninteractive
SNI="${SNI:-www.microsoft.com}"      # site Reality imitates
HY_SNI="bing.com"
NAME="${NODE_NAME:-oracle-osaka}"
INFO=/root/node-info.txt

step() { echo -e "\n==> $*"; }

step "Packages"
apt-get update -y -q
apt-get install -y -q curl openssl iptables-persistent unattended-upgrades uuid-runtime >/dev/null

step "Automatic security updates"
cat >/etc/apt/apt.conf.d/20auto-upgrades <<'EOF'
APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Unattended-Upgrade "1";
EOF

step "BBR"
cat >/etc/sysctl.d/99-bbr.conf <<'EOF'
net.core.default_qdisc=fq
net.ipv4.tcp_congestion_control=bbr
net.core.rmem_max=16777216
net.core.wmem_max=16777216
EOF
sysctl --system >/dev/null
sysctl -n net.ipv4.tcp_congestion_control

step "Swap"
if ! grep -q /swapfile <<<"$(swapon --show)"; then
  fallocate -l 2G /swapfile && chmod 600 /swapfile && mkswap /swapfile >/dev/null && swapon /swapfile
  grep -q '^/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' >>/etc/fstab
fi
swapon --show

step "Firewall: allow TCP/UDP 443"
iptables -C INPUT -p tcp --dport 443 -j ACCEPT 2>/dev/null || iptables -I INPUT 1 -p tcp --dport 443 -j ACCEPT
iptables -C INPUT -p udp --dport 443 -j ACCEPT 2>/dev/null || iptables -I INPUT 1 -p udp --dport 443 -j ACCEPT
netfilter-persistent save >/dev/null

step "Xray"
bash -c "$(curl -fsSL https://github.com/XTLS/Xray-install/raw/main/install-release.sh)" @ install >/dev/null
UUID=$(xray uuid)
KEYS=$(xray x25519)
PRIV=$(echo "$KEYS" | awk -F': *' 'tolower($1) ~ /private/ {print $2; exit}')
PUB=$(echo "$KEYS"  | awk -F': *' 'tolower($1) ~ /public|password/ {print $2; exit}')
SID=$(openssl rand -hex 8)
[ -n "$PRIV" ] && [ -n "$PUB" ] || { echo "Could not read x25519 keys:"; echo "$KEYS"; exit 1; }
cat >/usr/local/etc/xray/config.json <<EOF
{
  "log": {"loglevel": "warning"},
  "inbounds": [{
    "listen": "0.0.0.0", "port": 443, "protocol": "vless",
    "settings": {"clients": [{"id": "$UUID", "flow": "xtls-rprx-vision"}], "decryption": "none"},
    "streamSettings": {
      "network": "tcp", "security": "reality",
      "realitySettings": {"dest": "$SNI:443", "serverNames": ["$SNI"], "privateKey": "$PRIV", "shortIds": ["$SID"]}
    },
    "sniffing": {"enabled": true, "destOverride": ["http", "tls", "quic"]}
  }],
  "outbounds": [{"protocol": "freedom", "tag": "direct"}, {"protocol": "blackhole", "tag": "block"}],
  "routing": {"rules": [{"type": "field", "protocol": ["bittorrent"], "outboundTag": "block"}]}
}
EOF
xray run -test -config /usr/local/etc/xray/config.json >/dev/null
systemctl enable xray >/dev/null 2>&1; systemctl restart xray

step "Hysteria2"
bash <(curl -fsSL https://get.hy2.sh/) >/dev/null
mkdir -p /etc/hysteria
openssl req -x509 -nodes -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 \
  -keyout /etc/hysteria/server.key -out /etc/hysteria/server.crt \
  -subj "/CN=$HY_SNI" -days 36500 2>/dev/null
HY_PW=$(openssl rand -hex 16)
OBFS_PW=$(openssl rand -hex 16)
cat >/etc/hysteria/config.yaml <<EOF
listen: :443
tls:
  cert: /etc/hysteria/server.crt
  key: /etc/hysteria/server.key
auth:
  type: password
  password: $HY_PW
obfs:
  type: salamander
  salamander:
    password: $OBFS_PW
masquerade:
  type: proxy
  proxy:
    url: https://$HY_SNI
    rewriteHost: true
EOF
chown -R hysteria:hysteria /etc/hysteria 2>/dev/null || true
chmod 600 /etc/hysteria/server.key /etc/hysteria/config.yaml
systemctl enable hysteria-server >/dev/null 2>&1; systemctl restart hysteria-server
PIN=$(openssl x509 -noout -fingerprint -sha256 -in /etc/hysteria/server.crt | cut -d= -f2)

step "Checks"
sleep 2
IP=$(curl -fsS4 --max-time 10 https://api.ipify.org || curl -fsS4 --max-time 10 https://ifconfig.me)
systemctl is-active xray hysteria-server || true
grep -q ":443 " <<<"$(ss -tlnp)" && echo "TCP 443 listening (Xray)"
grep -q ":443 " <<<"$(ss -ulnp)" && echo "UDP 443 listening (Hysteria2)"

VLESS="vless://$UUID@$IP:443?encryption=none&flow=xtls-rprx-vision&security=reality&sni=$SNI&fp=chrome&pbk=$PUB&sid=$SID&type=tcp#$NAME-reality"
HY2="hysteria2://$HY_PW@$IP:443/?sni=$HY_SNI&obfs=salamander&obfs-password=$OBFS_PW&insecure=1&pinSHA256=$PIN#$NAME-hy2"

umask 077
cat >"$INFO" <<EOF
Server IP: $IP

VLESS + Reality (TCP 443):
$VLESS

Hysteria2 (UDP 443):
$HY2

Clash Meta / mihomo proxies:
proxies:
  - name: $NAME-reality
    type: vless
    server: $IP
    port: 443
    uuid: $UUID
    network: tcp
    tls: true
    udp: true
    flow: xtls-rprx-vision
    servername: $SNI
    client-fingerprint: chrome
    reality-opts:
      public-key: $PUB
      short-id: $SID
  - name: $NAME-hy2
    type: hysteria2
    server: $IP
    port: 443
    password: $HY_PW
    obfs: salamander
    obfs-password: $OBFS_PW
    sni: $HY_SNI
    skip-cert-verify: true
    fingerprint: $(echo "$PIN" | tr -d ':' | tr 'A-F' 'a-f')
EOF

echo
echo "=================== DONE ==================="
cat "$INFO"
echo "============================================"
echo "Saved to $INFO (view again with: sudo cat $INFO)"
echo "Keep these links private: anyone who has them can use your server."
