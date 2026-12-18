#!/usr/bin/env python3
"""Keep trying to create one Always Free instance in OCI (default: VM.Standard.E2.1.Micro).

Each run loops for RUN_MINUTES, one launch attempt every INTERVAL seconds
(longer back-off when Oracle answers "Too many requests").
Writes `created=true` to $GITHUB_OUTPUT on success. Unexpected errors
(bad key, wrong OCID, ...) make the run fail, so GitHub emails you.
"""
import os
import sys
import time

import oci

REGION = os.environ.get("OCI_REGION", "ap-osaka-1")
INSTANCE_NAME = os.environ.get("INSTANCE_NAME", "vpn")
SUBNET_NAME_PREFIX = os.environ.get("SUBNET_NAME_PREFIX", "public subnet")
SHAPE = os.environ.get("SHAPE", "VM.Standard.E2.1.Micro")
OCPUS = float(os.environ.get("OCPUS", "2"))          # only used for *.Flex shapes
MEMORY_GB = float(os.environ.get("MEMORY_GB", "12"))  # only used for *.Flex shapes
IS_FLEX = SHAPE.endswith(".Flex")
LABEL = f"{SHAPE} {OCPUS:g} OCPU / {MEMORY_GB:g} GB" if IS_FLEX else SHAPE
RUN_MINUTES = float(os.environ.get("RUN_MINUTES", "50"))
INTERVAL = int(os.environ.get("INTERVAL", "75"))          # seconds between tries
BACKOFF_MAX = 300                                          # seconds, after 429s
OPEN_TCP_PORTS = [443]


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

    # Already have one? Then nothing to do.
    for inst in oci.pagination.list_call_get_all_results(
        compute.list_instances, compartment, display_name=INSTANCE_NAME
    ).data:
        if inst.lifecycle_state in ("PROVISIONING", "STARTING", "RUNNING", "STOPPED", "STOPPING"):
            log(f"Instance '{INSTANCE_NAME}' already exists ({inst.lifecycle_state}); nothing to do.")
            set_output("exists", "true")
            return

    subnets = [
        s for s in network.list_subnets(compartment).data
        if s.display_name.lower().startswith(SUBNET_NAME_PREFIX) and s.lifecycle_state == "AVAILABLE"
    ]
    if not subnets:
        sys.exit(f"No subnet whose name starts with '{SUBNET_NAME_PREFIX}' was found.")
    subnet = subnets[0]

    ad = identity.list_availability_domains(compartment).data[0].name

    images = [
        i for i in compute.list_images(
            compartment,
            operating_system="Canonical Ubuntu",
            operating_system_version="22.04",
            shape=SHAPE,
            sort_by="TIMECREATED",
            sort_order="DESC",
        ).data
        if "Minimal" not in i.display_name
    ]
    if not images:
        sys.exit(f"No Ubuntu 22.04 image found for {SHAPE}.")
    image = images[0]

    details = oci.core.models.LaunchInstanceDetails(
        availability_domain=ad,
        compartment_id=compartment,
        display_name=INSTANCE_NAME,
        shape=SHAPE,
        shape_config=(oci.core.models.LaunchInstanceShapeConfigDetails(
            ocpus=OCPUS, memory_in_gbs=MEMORY_GB) if IS_FLEX else None),
        source_details=oci.core.models.InstanceSourceViaImageDetails(
            image_id=image.id, boot_volume_size_in_gbs=50),
        create_vnic_details=oci.core.models.CreateVnicDetails(
            subnet_id=subnet.id, assign_public_ip=True),
        metadata={"ssh_authorized_keys": ssh_key},
    )

    deadline = time.time() + RUN_MINUTES * 60
    wait, attempt = INTERVAL, 0
    while True:
        attempt += 1
        try:
            inst = compute.launch_instance(details).data
        except oci.exceptions.ServiceError as e:
            msg = (e.message or "").lower()
            if e.status == 429 or "too many requests" in msg:
                wait = min(wait * 2, BACKOFF_MAX)
                log(f"#{attempt} rate limited, next try in {wait}s")
            elif e.status == 500 or "capacity" in msg:
                wait = INTERVAL
                log(f"#{attempt} out of capacity")
            elif e.code == "LimitExceeded":
                log(f"#{attempt} free-tier limit reached: {e.message}")
                wait = INTERVAL
            else:
                raise
        else:
            log(f"LAUNCHED {LABEL}: {inst.id}")
            set_output("created", "true")
            set_output("shape", LABEL)
            finish(compute, network, compartment, inst, subnet)
            return

        if time.time() + wait > deadline:
            log(f"No capacity after {attempt} tries this run. Next run will continue.")
            return
        time.sleep(wait)


def finish(compute, network, compartment, inst, subnet):
    """Wait for RUNNING, report the public IP, open port 443 in the subnet's security list."""
    try:
        oci.wait_until(compute, compute.get_instance(inst.id), "lifecycle_state", "RUNNING",
                       max_wait_seconds=600)
    except Exception as e:  # still fine, it is provisioning
        log(f"Instance not RUNNING yet: {e}")

    ip = "unknown"
    try:
        for att in compute.list_vnic_attachments(compartment, instance_id=inst.id).data:
            vnic = network.get_vnic(att.vnic_id).data
            if vnic.public_ip:
                ip = vnic.public_ip
    except Exception as e:
        log(f"Could not read public IP: {e}")
    set_output("ip", ip)  # goes into the issue only, not printed in the log

    try:
        for sl_id in subnet.security_list_ids:
            sl = network.get_security_list(sl_id).data
            rules = list(sl.ingress_security_rules)
            changed = False
            for port in OPEN_TCP_PORTS:
                has = any(
                    r.protocol == "6" and r.source == "0.0.0.0/0" and r.tcp_options
                    and r.tcp_options.destination_port_range
                    and r.tcp_options.destination_port_range.min <= port <= r.tcp_options.destination_port_range.max
                    for r in rules
                )
                if not has:
                    rules.append(oci.core.models.IngressSecurityRule(
                        protocol="6", source="0.0.0.0/0",
                        tcp_options=oci.core.models.TcpOptions(
                            destination_port_range=oci.core.models.PortRange(min=port, max=port)),
                        description=f"proxy {port}",
                    ))
                    changed = True
            if changed:
                network.update_security_list(
                    sl_id, oci.core.models.UpdateSecurityListDetails(ingress_security_rules=rules))
                log(f"Opened TCP {OPEN_TCP_PORTS} in security list {sl.display_name}")
    except Exception as e:
        log(f"Could not update security list (do it by hand): {e}")


if __name__ == "__main__":
    main()
