#!/usr/bin/env python3
"""Try to create one Always Free instance in Oracle Cloud (OCI).

Order: VM.Standard.A1.Flex (2 OCPU / 12 GB) first, then VM.Standard.E2.1.Micro.
Exits 0 whether or not capacity was found; writes `created=true` to
$GITHUB_OUTPUT when an instance was launched. Any unexpected error
(bad key, wrong OCID, ...) makes the script fail, so GitHub emails you.
"""
import os
import sys
import time

import oci

REGION = os.environ.get("OCI_REGION", "ap-osaka-1")
INSTANCE_NAME = os.environ.get("INSTANCE_NAME", "vpn")
SUBNET_NAME_PREFIX = os.environ.get("SUBNET_NAME_PREFIX", "public subnet")
OPEN_TCP_PORTS = [443]

SHAPES = [
    # (shape, ocpus, memory_gb) - totals stay inside the Always Free limits
    ("VM.Standard.A1.Flex", 2, 12),
    ("VM.Standard.E2.1.Micro", None, None),
]

# Errors that only mean "try again later"
RETRYABLE_TEXT = ("out of host capacity", "out of capacity", "too many requests")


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
            print(f"Instance '{INSTANCE_NAME}' already exists ({inst.lifecycle_state}); nothing to do.")
            set_output("exists", "true")
            return

    subnets = [
        s for s in network.list_subnets(compartment).data
        if s.display_name.lower().startswith(SUBNET_NAME_PREFIX) and s.lifecycle_state == "AVAILABLE"
    ]
    if not subnets:
        sys.exit(f"No subnet whose name starts with '{SUBNET_NAME_PREFIX}' was found.")
    subnet = subnets[0]

    ads = [ad.name for ad in identity.list_availability_domains(compartment).data]

    first_try = True
    for shape, ocpus, mem in SHAPES:
        images = [
            i for i in compute.list_images(
                compartment,
                operating_system="Canonical Ubuntu",
                operating_system_version="22.04",
                shape=shape,
                sort_by="TIMECREATED",
                sort_order="DESC",
            ).data
            if "Minimal" not in i.display_name
        ]
        if not images:
            print(f"[{shape}] no Ubuntu 22.04 image found, skipping")
            continue
        image = images[0]

        for ad in ads:
            details = oci.core.models.LaunchInstanceDetails(
                availability_domain=ad,
                compartment_id=compartment,
                display_name=INSTANCE_NAME,
                shape=shape,
                shape_config=(
                    oci.core.models.LaunchInstanceShapeConfigDetails(ocpus=ocpus, memory_in_gbs=mem)
                    if ocpus else None
                ),
                source_details=oci.core.models.InstanceSourceViaImageDetails(
                    image_id=image.id, boot_volume_size_in_gbs=50
                ),
                create_vnic_details=oci.core.models.CreateVnicDetails(
                    subnet_id=subnet.id, assign_public_ip=True
                ),
                metadata={"ssh_authorized_keys": ssh_key},
            )
            if not first_try:
                time.sleep(40)  # avoid "Too many requests for the tenant"
            first_try = False
            try:
                inst = compute.launch_instance(details).data
            except oci.exceptions.ServiceError as e:
                msg = (e.message or "").lower()
                if e.status in (429, 500) or any(t in msg for t in RETRYABLE_TEXT):
                    print(f"[{shape} @ {ad}] no capacity / rate limited: {e.message}")
                    continue
                if e.code == "LimitExceeded":
                    print(f"[{shape} @ {ad}] free-tier limit reached: {e.message}")
                    continue
                raise

            print(f"LAUNCHED {shape} in {ad}: {inst.id}")
            set_output("created", "true")
            set_output("shape", shape)
            finish(compute, network, compartment, inst, subnet)
            return

    print("No capacity this round. Will try again on the next schedule.")


def finish(compute, network, compartment, inst, subnet):
    """Wait for RUNNING, report the public IP, open port 443 in the subnet's security list."""
    try:
        oci.wait_until(compute, compute.get_instance(inst.id), "lifecycle_state", "RUNNING",
                       max_wait_seconds=600)
    except Exception as e:  # still fine, it is provisioning
        print(f"Instance not RUNNING yet: {e}")

    ip = "unknown"
    try:
        for att in compute.list_vnic_attachments(compartment, instance_id=inst.id).data:
            vnic = network.get_vnic(att.vnic_id).data
            if vnic.public_ip:
                ip = vnic.public_ip
    except Exception as e:
        print(f"Could not read public IP: {e}")
    print(f"PUBLIC IP: {ip}")
    set_output("ip", ip)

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
                print(f"Opened TCP {OPEN_TCP_PORTS} in security list {sl.display_name}")
    except Exception as e:
        print(f"Could not update security list (do it by hand): {e}")


if __name__ == "__main__":
    main()
