#!/usr/bin/env python3
"""Keep trying to create the Always Free instances listed in TARGETS in OCI
(currently two VM.Standard.E2.1.Micro, the Always Free maximum).

One launch attempt every INTERVAL seconds, alternating between the targets
that do not exist yet (matched by instance name); longer back-off when Oracle answers "Too many requests".
Each run loops for RUN_MINUTES. Nothing identifying (IP, OCIDs) is printed,
because this repository is public.

Outputs for the workflow:
  created  = labels of instances launched in this run
  done     = "true" when every wanted instance now exists
"""
import os
import sys
import time

import oci

REGION = os.environ.get("OCI_REGION", "ap-osaka-1")
SUBNET_NAME_PREFIX = os.environ.get("SUBNET_NAME_PREFIX", "public subnet")
RUN_MINUTES = float(os.environ.get("RUN_MINUTES", "50"))
INTERVAL = int(os.environ.get("INTERVAL", "150"))   # seconds between tries
BACKOFF_MAX = 300                                    # seconds, after 429s
OPEN_PORTS = [("6", 443), ("17", 443)]               # TCP 443 (Reality), UDP 443 (Hysteria2)

# (instance name, shape, ocpus, memory_gb)
TARGETS = [
    ("vpn-e2", "VM.Standard.E2.1.Micro", None, None),
    ("vpn-e2b", "VM.Standard.E2.1.Micro", None, None),
]
LIVE = ("PROVISIONING", "STARTING", "RUNNING", "STOPPED", "STOPPING")


def env(name):
    value = os.environ.get(name, "").strip()
    if not value:
        sys.exit(f"Missing secret/env: {name}")
    return value


def set_output(key, value):
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a") as f:
            f.write(f"{key}={value}\n")


def log(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def main():
    config = {
        "user": env("OCI_USER_OCID"),
        "tenancy": env("OCI_TENANCY_OCID"),
        "fingerprint": env("OCI_FINGERPRINT"),
        "key_content": env("OCI_PRIVATE_KEY"),
        "region": REGION,
    }
    oci.config.validate_config(config)
    ssh_key = env("SSH_PUBLIC_KEY")
    compartment = config["tenancy"]  # root compartment

    compute = oci.core.ComputeClient(config)
    network = oci.core.VirtualNetworkClient(config)
    identity = oci.identity.IdentityClient(config)

    existing_names = {
        i.display_name for i in oci.pagination.list_call_get_all_results(
            compute.list_instances, compartment).data
        if i.lifecycle_state in LIVE
    }
    todo = [t for t in TARGETS if t[0] not in existing_names]
    if not todo:
        log("All wanted instances already exist; nothing to do.")
        set_output("done", "true")
        return

    subnets = [
        s for s in network.list_subnets(compartment).data
        if s.display_name.lower().startswith(SUBNET_NAME_PREFIX) and s.lifecycle_state == "AVAILABLE"
    ]
    if not subnets:
        sys.exit(f"No subnet whose name starts with '{SUBNET_NAME_PREFIX}' was found.")
    subnet = subnets[0]
    ad = identity.list_availability_domains(compartment).data[0].name

    details = {}
    for name, shape, ocpus, mem in todo:
        images = [
            i for i in compute.list_images(
                compartment, operating_system="Canonical Ubuntu",
                operating_system_version="22.04", shape=shape,
                sort_by="TIMECREATED", sort_order="DESC").data
            if "Minimal" not in i.display_name
        ]
        if not images:
            sys.exit(f"No Ubuntu 22.04 image found for {shape}.")
        details[name] = oci.core.models.LaunchInstanceDetails(
            availability_domain=ad,
            compartment_id=compartment,
            display_name=name,
            shape=shape,
            shape_config=(oci.core.models.LaunchInstanceShapeConfigDetails(
                ocpus=ocpus, memory_in_gbs=mem) if ocpus else None),
            source_details=oci.core.models.InstanceSourceViaImageDetails(
                image_id=images[0].id, boot_volume_size_in_gbs=50),
            create_vnic_details=oci.core.models.CreateVnicDetails(
                subnet_id=subnet.id, assign_public_ip=True),
            metadata={"ssh_authorized_keys": ssh_key},
        )

    labels = {t[0]: f"{t[0]} ({t[1]} {t[2]} OCPU / {t[3]} GB)" if t[2] else f"{t[0]} ({t[1]})" for t in TARGETS}
    created = []
    deadline = time.time() + RUN_MINUTES * 60
    wait, attempt, turn = INTERVAL, 0, 0
    while todo:
        name = todo[turn % len(todo)][0]
        turn += 1
        attempt += 1
        try:
            compute.launch_instance(details[name])
        except oci.exceptions.ServiceError as e:
            msg = (e.message or "").lower()
            if e.status == 429 or "too many requests" in msg:
                wait = min(wait * 2, BACKOFF_MAX)
                log(f"#{attempt} {name}: rate limited, next try in {wait}s")
            elif e.status == 500 or "capacity" in msg:
                wait = INTERVAL
                log(f"#{attempt} {name}: out of capacity")
            elif e.code == "LimitExceeded":
                wait = INTERVAL
                log(f"#{attempt} {name}: free-tier limit reached")
            else:
                raise
        else:
            log(f"#{attempt} LAUNCHED {labels[name]}")
            created.append(labels[name])
            todo = [t for t in todo if t[0] != name]
            wait = INTERVAL

        if not todo or time.time() + wait > deadline:
            break
        time.sleep(wait)

    if created:
        open_ports(network, subnet)
        set_output("created", ", ".join(created))
    if not todo:
        set_output("done", "true")
        log("All wanted instances now exist.")
    else:
        log(f"{attempt} tries this run; still waiting for: {', '.join(t[0] for t in todo)}")


def open_ports(network, subnet):
    """Open TCP/UDP 443 to the world in the subnet's security list(s)."""
    try:
        for sl_id in subnet.security_list_ids:
            sl = network.get_security_list(sl_id).data
            rules = list(sl.ingress_security_rules)
            changed = False
            for proto, port in OPEN_PORTS:
                def covers(r):
                    opts = r.tcp_options if proto == "6" else r.udp_options
                    rng = opts.destination_port_range if opts else None
                    return (r.protocol == proto and r.source == "0.0.0.0/0"
                            and rng is not None and rng.min <= port <= rng.max)
                if any(covers(r) for r in rules):
                    continue
                pr = oci.core.models.PortRange(min=port, max=port)
                rules.append(oci.core.models.IngressSecurityRule(
                    protocol=proto, source="0.0.0.0/0",
                    tcp_options=oci.core.models.TcpOptions(destination_port_range=pr) if proto == "6" else None,
                    udp_options=oci.core.models.UdpOptions(destination_port_range=pr) if proto == "17" else None,
                    description=f"proxy {'tcp' if proto == '6' else 'udp'} {port}",
                ))
                changed = True
            if changed:
                network.update_security_list(
                    sl_id, oci.core.models.UpdateSecurityListDetails(ingress_security_rules=rules))
                log("Opened TCP/UDP 443 in the security list")
    except Exception as e:
        log(f"Could not update security list (do it by hand): {type(e).__name__}")


if __name__ == "__main__":
    main()
