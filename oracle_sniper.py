#!/usr/bin/env python3
"""Safe, idempotent OCI A1 capacity retry for the configured Mumbai compartment."""
from __future__ import annotations

import atexit
import os
import sys
import tempfile
import time

import oci


class RetryLater(Exception):
    pass


def required(name):
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value


def log(message):
    print(message, flush=True)


def clients():
    # The OCI Python SDK client validates a key_file path even when a signer
    # is supplied. Materialize the GitHub secret into a private temp file.
    region = os.getenv("OCI_REGION", "ap-mumbai-1").strip()
    user = required("OCI_USER_OCID")
    fingerprint = required("OCI_FINGERPRINT")
    tenancy = required("OCI_TENANCY_OCID")
    key_content = required("OCI_PRIVATE_KEY")
    passphrase = os.getenv("OCI_PRIVATE_KEY_PASSPHRASE", "").strip() or None

    fd, key_path = tempfile.mkstemp(prefix="oci-api-key-", suffix=".pem")
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as key_file:
        key_file.write(key_content)
        if not key_content.endswith("\n"):
            key_file.write("\n")
    atexit.register(lambda: os.path.exists(key_path) and os.unlink(key_path))

    config = {
        "user": user,
        "fingerprint": fingerprint,
        "tenancy": tenancy,
        "region": region,
        "key_file": key_path,
    }
    if passphrase:
        config["pass_phrase"] = passphrase

    signer = oci.signer.Signer(
        tenancy=tenancy,
        user=user,
        fingerprint=fingerprint,
        private_key_file_location=key_path,
        pass_phrase=passphrase,
    )
    return (
        oci.identity.IdentityClient(config, signer=signer),
        oci.core.ComputeClient(config, signer=signer),
        oci.core.VirtualNetworkClient(config, signer=signer),
    )


def verify_subnet(vcn, subnet_id):
    subnet = vcn.get_subnet(subnet_id).data
    if subnet.lifecycle_state != "AVAILABLE":
        raise RuntimeError(f"Subnet is not AVAILABLE: {subnet.lifecycle_state}")
    if subnet.prohibit_public_ip_on_vnic:
        raise RuntimeError("Subnet prohibits public IP assignment; use the existing public subnet.")


def find_existing(compute, compartment, name):
    for instance in compute.list_instances(compartment_id=compartment, limit=100).data:
        if instance.display_name == name and instance.lifecycle_state not in ("TERMINATED", "TERMINATING"):
            return instance
    return None


def wait_running(compute, instance_id, timeout=600):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        instance = compute.get_instance(instance_id).data
        if instance.lifecycle_state != last:
            log(f"Instance lifecycle state: {instance.lifecycle_state}")
            last = instance.lifecycle_state
        if instance.lifecycle_state == "RUNNING":
            return instance
        if instance.lifecycle_state in ("TERMINATED", "TERMINATING"):
            raise RuntimeError(f"Instance entered {instance.lifecycle_state}; launch is not successful.")
        time.sleep(20)
    raise RetryLater("Instance has not reached RUNNING yet; next scheduled run will check the same instance.")


def public_ip(compute, vcn, compartment, instance_id):
    attachments = compute.list_vnic_attachments(
        compartment_id=compartment, instance_id=instance_id
    ).data
    for item in attachments:
        address = vcn.get_vnic(item.vnic_id).data.public_ip
        if address:
            return address
    return "not assigned yet"


def shape_configs():
    result = []
    for item in os.getenv("OCI_SHAPE_CONFIGS", "2:12,1:6").split(","):
        cpu, memory = item.strip().split(":", 1)
        result.append((float(cpu), float(memory)))
    if not result:
        raise RuntimeError("No shape configurations defined.")
    return result


def is_capacity_error(exc):
    text = (str(getattr(exc, "code", "")) + " " + str(getattr(exc, "message", ""))).lower()
    return "capacity" in text or "out of host" in text


def main():
    compartment = required("OCI_COMPARTMENT_OCID")
    subnet_id = required("OCI_SUBNET_OCID")
    image_id = required("OCI_IMAGE_OCID")
    availability_domain = required("OCI_AVAILABILITY_DOMAIN")
    ssh_key = required("OCI_SSH_PUBLIC_KEY")
    name = os.getenv("OCI_INSTANCE_NAME", "invoiceflow-a1-free").strip()
    boot_volume_gb = int(os.getenv("OCI_BOOT_VOLUME_GB", "100"))

    identity, compute, vcn = clients()

    log("Preflight 1/2: verifying API user identity...")
    user_info = identity.get_user(required("OCI_USER_OCID")).data
    log(f"API identity verified for OCI user: {user_info.name}")

    log("Preflight 2/2: verifying public subnet access...")
    verify_subnet(vcn, subnet_id)
    log("Subnet access verified.")

    existing = find_existing(compute, compartment, name)
    if existing:
        log(f"Found existing instance {name}; verifying it is RUNNING.")
        instance = wait_running(compute, existing.id)
        log(f"SUCCESS: {name} is RUNNING. Public IP: {public_ip(compute, vcn, compartment, instance.id)}")
        return 0

    for ocpus, memory_gb in shape_configs():
        log(f"Trying VM.Standard.A1.Flex: {ocpus:g} OCPU / {memory_gb:g} GB.")
        details = oci.core.models.LaunchInstanceDetails(
            compartment_id=compartment,
            availability_domain=availability_domain,
            display_name=name,
            shape="VM.Standard.A1.Flex",
            shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(
                ocpus=ocpus, memory_in_gbs=memory_gb
            ),
            source_details=oci.core.models.InstanceSourceViaImageDetails(
                source_type="image",
                image_id=image_id,
                boot_volume_size_in_gbs=boot_volume_gb,
            ),
            create_vnic_details=oci.core.models.CreateVnicDetails(
                subnet_id=subnet_id, assign_public_ip=True
            ),
            metadata={"ssh_authorized_keys": ssh_key},
        )

        try:
            launched = compute.launch_instance(
                details, retry_strategy=oci.retry.NoneRetryStrategy()
            ).data
        except oci.exceptions.ServiceError as exc:
            if getattr(exc, "status", None) == 429 or getattr(exc, "code", "") == "TooManyRequests":
                raise RetryLater("OCI rate limit (429); next scheduled run will retry.") from exc
            if is_capacity_error(exc):
                log(f"Capacity unavailable for {ocpus:g} OCPU/{memory_gb:g} GB; trying next size.")
                continue
            if getattr(exc, "code", "") == "LimitExceeded":
                raise RuntimeError("OCI quota/limit exceeded. Stop and inspect Always Free quotas.") from exc
            raise

        log("OCI accepted launch; waiting for RUNNING state.")
        instance = wait_running(compute, launched.id)
        log(f"SUCCESS: {name} is RUNNING. Public IP: {public_ip(compute, vcn, compartment, instance.id)}")
        return 0

    raise RetryLater("No configured A1 size has capacity. Next scheduled run will retry.")


if __name__ == "__main__":
    try:
        sys.exit(main())
    except RetryLater as exc:
        log(str(exc))
        sys.exit(2)
    except oci.exceptions.ServiceError as exc:
        log(
            "OCI service error: "
            f"status={getattr(exc, 'status', 'unknown')}, "
            f"code={getattr(exc, 'code', 'unknown')}, "
            f"operation={getattr(exc, 'operation_name', 'unknown')}, "
            f"request_id={getattr(exc, 'request_id', 'unknown')}, "
            f"message={str(getattr(exc, 'message', ''))[:300]}"
        )
        sys.exit(1)
    except Exception as exc:
        log(f"ERROR {type(exc).__name__}: {str(exc)[:300]}")
        sys.exit(1)
