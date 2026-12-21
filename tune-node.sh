#!/usr/bin/env bash
# Speed tuning for a node set up with setup-node.sh (safe to re-run):
#   * Hysteria2 port hopping: UDP 20000-30000 -> 443 (IPv4 + IPv6)
#   * IPv6: enable DHCPv6 on the main interface, open 443/22 in ip6tables
#   * TCP Fast Open + a few TCP sysctls; Xray inbound with tcpFastOpen
# Usage: curl -fsSL https://raw.githubusercontent.com/embarky/oci-grab/main/tune-node.sh | sudo bash
set -euo pipefail
[ "$(id -u)" -eq 0 ] || { echo "Run with sudo"; exit 1; }

HOP_FROM=20000
HOP_TO=30000
IFACE=$(ip -4 route show default | awk '{print $5; exit}')
echo "==> Main interface: $IFACE"

# ---------- 1. Kernel / TCP tuning ----------
cat >/etc/sysctl.d/98-proxy-tune.conf <<'EOF'
net.ipv4.tcp_fastopen = 3
net.ipv4.tcp_slow_start_after_idle = 0
net.ipv4.tcp_notsent_lowat = 16384
net.ipv4.tcp_mtu_probing = 1
net.ipv4.ip_local_port_range = 32768 60999
net.ipv6.conf.all.disable_ipv6 = 0
net.ipv6.conf.default.disable_ipv6 = 0
EOF
sysctl -q -p /etc/sysctl.d/98-proxy-tune.conf
echo "==> TCP tuning applied (fastopen=$(sysctl -n net.ipv4.tcp_fastopen), cc=$(sysctl -n net.ipv4.tcp_congestion_control))"

# ---------- 2. IPv6 address via DHCPv6 ----------
MAC=$(cat "/sys/class/net/$IFACE/address")
cat >/etc/netplan/60-ipv6.yaml <<EOF
network:
  version: 2
  ethernets:
    $IFACE:
      match:
        macaddress: "$MAC"
      dhcp6: true
EOF
chmod 600 /etc/netplan/60-ipv6.yaml
netplan apply 2>/dev/null || true
for _ in $(seq 1 15); do
  grep -q inet6 <<<"$(ip -6 addr show dev "$IFACE" scope global)" && break
  sleep 2
done
if ! grep -q inet6 <<<"$(ip -6 addr show dev "$IFACE" scope global)"; then
  command -v dhclient >/dev/null && dhclient -6 -1 "$IFACE" 2>/dev/null || true
fi
IPV6=$(ip -6 addr show dev "$IFACE" scope global | awk '/inet6/{print $2; exit}' | cut -d/ -f1)
if [ -n "$IPV6" ]; then echo "==> IPv6 address: $IPV6"; else echo "!! No IPv6 address yet (was IPv6 assigned to the VNIC in the console?)"; fi

# ---------- 3. Firewall: IPv6 rules + port hopping ----------
add4() { iptables  -C "$@" 2>/dev/null || iptables  -I "$@"; }
add6() { ip6tables -C "$@" 2>/dev/null || ip6tables -I "$@"; }
add4 INPUT -p tcp --dport 443 -j ACCEPT
add4 INPUT -p udp --dport 443 -j ACCEPT
add6 INPUT -p tcp --dport 443 -j ACCEPT
add6 INPUT -p udp --dport 443 -j ACCEPT
add6 INPUT -p tcp --dport 22 -j ACCEPT
add6 INPUT -p ipv6-icmp -j ACCEPT
add6 INPUT -m state --state RELATED,ESTABLISHED -j ACCEPT
iptables  -t nat -C PREROUTING -i "$IFACE" -p udp --dport "$HOP_FROM:$HOP_TO" -j REDIRECT --to-ports 443 2>/dev/null \
  || iptables  -t nat -A PREROUTING -i "$IFACE" -p udp --dport "$HOP_FROM:$HOP_TO" -j REDIRECT --to-ports 443
ip6tables -t nat -C PREROUTING -i "$IFACE" -p udp --dport "$HOP_FROM:$HOP_TO" -j REDIRECT --to-ports 443 2>/dev/null \
  || ip6tables -t nat -A PREROUTING -i "$IFACE" -p udp --dport "$HOP_FROM:$HOP_TO" -j REDIRECT --to-ports 443
netfilter-persistent save >/dev/null 2>&1 || true
echo "==> Port hopping UDP $HOP_FROM-$HOP_TO -> 443 enabled (IPv4 + IPv6)"

# ---------- 4. Xray: TCP Fast Open on the inbound ----------
XCFG=/usr/local/etc/xray/config.json
if [ -f "$XCFG" ]; then
  cp -n "$XCFG" "$XCFG.bak-before-tune" || true
  python3 - "$XCFG" <<'PY'
import json, sys
p = sys.argv[1]
c = json.load(open(p))
for ib in c.get("inbounds", []):
    if ib.get("protocol") == "vless":
        ss = ib.setdefault("streamSettings", {})
        ss.setdefault("sockopt", {})["tcpFastOpen"] = True
json.dump(c, open(p, "w"), indent=2)
PY
  if /usr/local/bin/xray run -test -config "$XCFG" >/dev/null 2>&1; then
    systemctl restart xray
    echo "==> Xray TCP Fast Open enabled"
  else
    cp "$XCFG.bak-before-tune" "$XCFG"; systemctl restart xray
    echo "!! Xray config test failed, restored the previous config"
  fi
fi
systemctl restart hysteria-server.service 2>/dev/null || true

# ---------- 5. Check ----------
sleep 2
echo
echo "================ CHECK ================"
for s in xray hysteria-server; do printf '%-16s %s\n' "$s" "$(systemctl is-active $s 2>/dev/null)"; done
echo "-- listening on 443:"
ss -lntup | grep ':443 ' || true
echo "-- port hopping rules:"
iptables -t nat -S PREROUTING | grep REDIRECT || echo "(none)"
ip6tables -t nat -S PREROUTING | grep REDIRECT || echo "(none, ipv6)"
echo "-- IPv6 outbound test:"
if [ -n "$IPV6" ] && curl -6 -s -m 8 -o /dev/null -w '%{http_code}\n' https://www.google.com; then :; else echo "IPv6 outbound failed"; fi
echo
echo "IPv6 address for the client config: ${IPV6:-none}"
echo "Send the lines above (from CHECK) back to Claude."
