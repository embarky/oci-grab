#!/usr/bin/env python3
"""One-off network setup for the proxy nodes (idempotent, safe to re-run):
  * IPv6: Oracle-allocated /56 on the VCN, a /64 on the public subnet, ::/0 route to the internet gateway
  * Security list: TCP 443, UDP 443 and UDP 20000-30000 (Hysteria2 port hopping) for IPv4 and IPv6,
    SSH (22) and ICMPv6 for IPv6, and IPv6 egress
  * One IPv6 address on every vpn-* instance
Addresses are not printed (this repository is public); look them up on the server or in the console.
"""
import ipaddress
import os
import sys
import time

import oci

REGION = os.environ.get("OCI_REGION", "ap-osaka-1")
VCN_NAME = os.environ.get("VCN_NAME", "vpn-vcn")
SUBNET_PREFIX = "public subnet"
HOP_RANGE = (20000, 30000)


def env(name):
    v = os.environ.get(name, "").strip()
    if not v:
        sys.exit(f"Missing secret/env: {name}")
    return v


def log(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


M = oci.core.models


def port_rule(proto, source, lo, hi, desc):
    pr = M.PortRange(min=lo, max=hi)
    return M.IngressSecurityRule(
        protocol=proto, source=source, source_type="CIDR_BLOCK", description=desc,
        tcp_options=M.TcpOptions(destination_port_range=pr) if proto == "6" else None,
        udp_options=M.UdpOptions(destination_port_range=pr) if proto == "17" else None)


def covers(rule, proto, source, lo, hi):
    if rule.protocol != proto or rule.source != source:
        return False
    opts = rule.tcp_options if proto == "6" else rule.udp_options
    if opts is None or opts.destination_port_range is None:
        return True  # all ports
    r = opts.destination_port_range
    return r.min <= lo and hi <= r.max


def main():
    config = {
        "user": env("OCI_USER_OCID"), "tenancy": env("OCI_TENANCY_OCID"),
        "fingerprint": env("OCI_FINGERPRINT"), "key_content": env("OCI_PRIVATE_KEY"),
        "region": REGION,
    }
    oci.config.validate_config(config)
    comp = config["tenancy"]
    net = oci.core.VirtualNetworkClient(config)
    compute = oci.core.ComputeClient(config)

    vcn = next(v for v in net.list_vcns(comp).data if v.display_name == VCN_NAME)
    subnet = next(s for s in net.list_subnets(comp, vcn_id=vcn.id).data
                  if s.display_name.lower().startswith(SUBNET_PREFIX))

    # 1. IPv6 on the VCN
    if not vcn.ipv6_cidr_blocks:
        log("Adding Oracle-allocated IPv6 prefix to the VCN")
        net.add_ipv6_vcn_cidr(vcn.id, add_vcn_ipv6_cidr_details=M.AddVcnIpv6CidrDetails(is_oracle_gua_allocation_enabled=True))
        for _ in range(60):
            time.sleep(5)
            vcn = net.get_vcn(vcn.id).data
            if vcn.ipv6_cidr_blocks and vcn.lifecycle_state == "AVAILABLE":
                break
        else:
            sys.exit("VCN IPv6 prefix did not appear")
    log("VCN has an IPv6 prefix")

    # 2. IPv6 /64 on the subnet
    subnet = net.get_subnet(subnet.id).data
    if not (subnet.ipv6_cidr_blocks or subnet.ipv6_cidr_block):
        vcn_net = ipaddress.ip_network(vcn.ipv6_cidr_blocks[0])
        sub64 = str(next(vcn_net.subnets(new_prefix=64)))
        log("Adding a /64 to the public subnet")
        net.add_ipv6_subnet_cidr(subnet.id, M.AddSubnetIpv6CidrDetails(ipv6_cidr_block=sub64))
        for _ in range(60):
            time.sleep(5)
            subnet = net.get_subnet(subnet.id).data
            if (subnet.ipv6_cidr_blocks or subnet.ipv6_cidr_block) and subnet.lifecycle_state == "AVAILABLE":
                break
        else:
            sys.exit("Subnet IPv6 prefix did not appear")
    log("Subnet has an IPv6 prefix")

    # 3. ::/0 route to the internet gateway
    rt = net.get_route_table(subnet.route_table_id).data
    igw = next(g for g in net.list_internet_gateways(comp, vcn_id=vcn.id).data)
    if not any(r.destination == "::/0" for r in rt.route_rules):
        rules = list(rt.route_rules) + [M.RouteRule(destination="::/0", destination_type="CIDR_BLOCK",
                                                    network_entity_id=igw.id, description="IPv6 default")]
        net.update_route_table(rt.id, M.UpdateRouteTableDetails(route_rules=rules))
        log("Added ::/0 route")
    log("Route table OK")

    # 4. Security list rules
    wanted = []
    for src in ("0.0.0.0/0", "::/0"):
        wanted += [("6", src, 443, 443, "proxy tcp 443"),
                   ("17", src, 443, 443, "proxy udp 443"),
                   ("17", src, HOP_RANGE[0], HOP_RANGE[1], "hysteria2 port hopping")]
    wanted.append(("6", "::/0", 22, 22, "ssh over ipv6"))
    for sl_id in subnet.security_list_ids:
        sl = net.get_security_list(sl_id).data
        ingress, egress = list(sl.ingress_security_rules), list(sl.egress_security_rules)
        changed = False
        for proto, src, lo, hi, desc in wanted:
            if not any(covers(r, proto, src, lo, hi) for r in ingress):
                ingress.append(port_rule(proto, src, lo, hi, desc))
                changed = True
        if not any(r.protocol == "58" and r.source == "::/0" for r in ingress):
            ingress.append(M.IngressSecurityRule(protocol="58", source="::/0", source_type="CIDR_BLOCK",
                                                 description="ICMPv6"))
            changed = True
        if not any(r.destination == "::/0" and r.protocol == "all" for r in egress):
            egress.append(M.EgressSecurityRule(protocol="all", destination="::/0",
                                               destination_type="CIDR_BLOCK", description="IPv6 egress"))
            changed = True
        if changed:
            net.update_security_list(sl_id, M.UpdateSecurityListDetails(
                ingress_security_rules=ingress, egress_security_rules=egress))
            log("Security list updated")
    log("Security list OK")

    # 5. IPv6 address on each vpn-* instance
    for inst in compute.list_instances(comp).data:
        if not inst.display_name.startswith("vpn") or inst.lifecycle_state != "RUNNING":
            continue
        for att in compute.list_vnic_attachments(comp, instance_id=inst.id).data:
            if att.lifecycle_state != "ATTACHED":
                continue
            if net.list_ipv6s(vnic_id=att.vnic_id).data:
                log(f"{inst.display_name}: already has IPv6")
                continue
            net.create_ipv6(M.CreateIpv6Details(vnic_id=att.vnic_id))
            log(f"{inst.display_name}: IPv6 address assigned")
    log("Done")


if __name__ == "__main__":
    main()
