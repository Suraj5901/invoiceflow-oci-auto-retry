#!/usr/bin/env python3
"""Retry an OCI A1 Flex launch in the configured Mumbai compartment.

All credentials are read from environment variables. Never commit credentials.
This script creates a Compute instance directly; it does not update Terraform
Resource Manager stack state.
"""
from __future__ import annotations

import os
import sys
import time
from typing import Any

import oci


def required(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value


def log(message: str) -> None:
    print(message, flush=True)


def load_client() -> tuple[Any, Any]:
    config = {
        "user": required("OCI_USER_OCID"),
        "fingerprint": required("OCI_FINGERPRINT"),
        "tenancy": required("OCI_TENANCY_OCID"),
        "region": os.getenv("OCI_REGION", "ap-mumbai-1"),
        "key_content": required("OCI_PRIVATE_KEY"),
    }
    passphrase = os.getenv("OCI_PRIVATE_KEY_PASSPHRASE", "").strip()
    if passphrase:
        config["pass_phrase"] = passphrase
    signer = oci.signer.Signer(
        tenancy=config["tenancy"],
        user=config["user"],
        fingerprint=config["fingerprint"],
        private_key_file_location=None,
        pass_phrase=config.get("pass_phrase"),
        private_key_content=config["key_content"],
    )
    return oci.core.ComputeClient(config, signer=signer), oci.core.VirtualNetworkClient(config, signer=signer)


def find_existing(compute: Any, compartment_id: str, display_name: str) -> Any | None:
    response = compute.list_instances(compartment_id=compartment_id, limit=100)
    for instance in response.data:
        if instance.display_name == display_name and instance.lifecycle_state not in ("TERMINATED", "TERMINATING"):
            return instance
    return None


def get_public_subnet(vcn: Any, compartment_id: str, explicit_subnet_id: str) -> str:
    if explicit_subnet_id:
        subnet = vcn.get_subnet(explicit_subnet_id).data
        if subnet.lifecycle_state != "AVAILABLE" or not subnet.prohibit_public_ip_on_vnic:
            return explicit_subnet_id
        raise RuntimeError("Configured subnet is not suitable for public IP assignment.")
    raise RuntimeError("Set OCI_SUBNET_OCID to the existing invoiceflow-public-subnet OCID.")


def discover_image(compute: Any, compartment_id: str, image_id: str) -> str:
    if image_id:
        return image_id
    images = compute.list_images(
        compartment_id=compartment_id,
        operating_system="Canonical Ubuntu",
        operating_system_version="24.04",
        shape="VM.Standard.A1.Flex",
        sort_by="TIMECREATED",
        sort_order="DESC",
        limit=30,
    ).data
    for image in images:
        if "aarch64" in (image.display_name or "").lower() or "arm" in (image.display_name or "").lower():
            return image.id
    raise RuntimeError("Could not find Ubuntu 24.04 ARM image; set OCI_IMAGE_OCID explicitly.")


def wait_until_running(compute: Any, instance_id: str, timeout_seconds: int = 900) -> Any:
    deadline = time.monotonic() + timeout_seconds
    last_state = ""
    while time.monotonic() < deadline:
        instance = compute.get_instance(instance_id).data
        if instance.lifecycle_state != last_state:
            log(f"Instance state: {instance.lifecycle_state}")
            last_state = instance.lifecycle_state
        if instance.lifecycle_state == "RUNNING":
            return instance
        if instance.lifecycle_state in ("TERMINATED", "TERMINATING"):
            raise RuntimeError(f"Instance entered {instance.lifecycle_state}; not a successful launch.")
        time.sleep(20)
    raise TimeoutError("Instance did not reach RUNNING within the wait window; workflow will retry safely.")


def main() -> int:
    compartment = required("OCI_COMPARTMENT_OCID")
    subnet_id = get_public_subnet(
        None, compartment, required("OCI_SUBNET_OCID")
    )
    display_name = os.getenv("OCI_INSTANCE_NAME", "invoiceflow-a1-free").strip()
    shape = os.getenv("OCI_SHAPE", "VM.Standard.A1.Flex")
    ssh_key = required("OCI_SSH_PUBLIC_KEY")
    memory_gb = int(os.getenv("OCI_MEMORY_GB", "12"))
    ocpus = int(os.getenv("OCI_OCPUS", "2"))
    boot_gb = int(os.getenv("OCI_BOOT_VOLUME_GB", "100"))
    compute, vcn = load_client()

    existing = find_existing(compute, compartment, display_name)
    if existing:
        if existing.lifecycle_state == "RUNNING":
            log(f"SUCCESS: matching instance already RUNNING (id redacted): {display_name}")
            return 0
        log(f"Matching instance exists in state {existing.lifecycle_state}; waiting for it.")
        wait_until_running(compute, existing.id)
        log("SUCCESS: existing instance is RUNNING.")
        return 0

    image_id = discover_image(compute, compartment, os.getenv("OCI_IMAGE_OCID", "").strip())
    ad = os.getenv("OCI_AVAILABILITY_DOMAIN", "").strip()
    if not ad:
        ads = oci.identity.IdentityClient(
            {"region": os.getenv("OCI_REGION", "ap-mumbai-1")},
            signer=compute.base_client.signer,
        ).list_availability_domains(compartment).data
        if not ads:
            raise RuntimeError("No availability domain returned for this compartment.")
        ad = ads[0].name

    details = oci.core.models.LaunchInstanceDetails(
        compartment_id=compartment,
        availability_domain=ad,
        display_name=display_name,
        shape=shape,
        shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(
            ocpus=ocpus, memory_in_gbs=memory_gb
        ),
        source_details=oci.core.models.InstanceSourceViaImageDetails(
            source_type="image",
            image_id=image_id,
            boot_volume_size_in_gbs=boot_gb,
        ),
        create_vnic_details=oci.core.models.CreateVnicDetails(
            subnet_id=subnet_id,
            assign_public_ip=True,
        ),
        metadata={"ssh_authorized_keys": ssh_key},
    )
    log(f"Attempting {shape} ({ocpus} OCPU/{memory_gb} GB) in {os.getenv('OCI_REGION', 'ap-mumbai-1')}.")
    response = compute.launch_instance(
        details,
        retry_strategy=oci.retry.NoneRetryStrategy(),
    )
    instance_id = response.data.id
    log("OCI accepted the launch request; waiting for RUNNING state.")
    instance = wait_until_running(compute, instance_id)
    vnic_attachments = compute.list_vnic_attachments(compartment, instance_id).data
    public_ip = "not-yet-assigned"
    if vnic_attachments:
        vnic = vcn.get_vnic(vnic_attachments[0].vnic_id).data
        public_ip = vnic.public_ip or public_ip
    log(f"SUCCESS: {display_name} is RUNNING. Public IP: {public_ip}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except oci.exceptions.ServiceError as exc:
        code = str(getattr(exc, "code", ""))
        message = str(getattr(exc, "message", ""))
        if code == "TooManyRequests" or getattr(exc, "status", None) == 429:
            log("OCI rate limit reached (429); retry on a later scheduled run.")
            sys.exit(2)
        if "capacity" in (code + " " + message).lower():
            log("A1 host capacity unavailable; retry on a later scheduled run.")
            sys.exit(2)
        if code == "LimitExceeded":
            log("OCI quota/limit exceeded. Check Always Free limits; stopping retries.")
            sys.exit(3)
        log(f"OCI service error: {code or 'unknown'}; {message[:300]}")
        sys.exit(1)
    except TimeoutError as exc:
        log(str(exc))
        sys.exit(2)
    except Exception as exc:
        log(f"ERROR: {type(exc).__name__}: {str(exc)[:300]}")
        sys.exit(1)
