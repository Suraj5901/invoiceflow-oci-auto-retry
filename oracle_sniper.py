#!/usr/bin/env python3
"""OCI A1 capacity-aware retry for InvoiceFlow."""
from __future__ import annotations

import atexit
import os
import sys
import tempfile
import time

import oci


class RetryLater(Exception):
    """A retryable condition; the next scheduled workflow run can try again."""


def required(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value


def log(message: str) -> None:
    print(message, flush=True)


def clients():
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


def verify_subnet(vcn, subnet_id: str) -> None:
    subnet = vcn.get_subnet(subnet_id).data
    if subnet.lifecycle_state != "AVAILABLE":
        raise RuntimeError(f"Subnet is not AVAILABLE: {subnet.lifecycle_state}")
    if subnet.prohibit_public_ip_on_vnic:
        raise RuntimeError("Subnet prohibits public IP assignment; use the existing public subnet.")


def find_existing(compute, compartment: str, name: str):
    instances = compute.list_instances(compartment_id=compartment, limit=100).data
    for instance in instances:
        if instance.display_name == name and instance.lifecycle_state not in ("TERMINATED", "TERMINATING"):
            return instance
    return None


def wait_running(compute, instance_id: str, timeout: int = 600):
    deadline = time.monotonic() + timeout
    last_state = None
    while time.monotonic() < deadline:
        instance = compute.get_instance(instance_id).data
        if instance.lifecycle_state != last_state:
            log(f"Instance lifecycle state: {instance.lifecycle_state}")
            last_state = instance.lifecycle_state
        if instance.lifecycle_state == "RUNNING":
            return instance
        if instance.lifecycle_state in ("TERMINATED", "TERMINATING"):
            raise RuntimeError(f"Instance entered {instance.lifecycle_state}; launch is not successful.")
        time.sleep(20)
    raise RetryLater("Launch was accepted, but the instance has not reached RUNNING yet; next scheduled run will check it.")


def get_public_ip(compute, vcn, compartment: str, instance_id: str) -> str:
    attachments = compute.list_vnic_attachments(
        compartment_id=compartment, instance_id=instance_id
    ).data
    for attachment in attachments:
        address = vcn.get_vnic(attachment.vnic_id).data.public_ip
        if address:
            return address
    return "not assigned yet"


def shape_configs():
    result = []
    raw = os.getenv("OCI_SHAPE_CONFIGS", "2:12,1:6,1:4")
    for item in raw.split(","):
        cpu, memory = item.strip().split(":", 1)
        result.append((float(cpu), float(memory)))
    if not result:
        raise RuntimeError("No shape configurations defined.")
    return result


def is_capacity_error(exc: oci.exceptions.ServiceError) -> bool:
    text = (
        str(getattr(exc, "code", ""))
        + " "
        + str(getattr(exc, "message", ""))
    ).lower()
    return "capacity" in text or "out of host" in text


def is_rate_limit(exc: oci.exceptions.ServiceError) -> bool:
    return getattr(exc, "status", None) == 429 or getattr(exc, "code", "") == "TooManyRequests"


def get_capacity_statuses(compute, compartment: str, availability_domain: str, shapes):
    requested_shapes = [
        oci.core.models.CreateCapacityReportShapeAvailabilityDetails(
            instance_shape="VM.Standard.A1.Flex",
            instance_shape_config=oci.core.models.CapacityReportInstanceShapeConfig(
                ocpus=ocpus,
                memory_in_gbs=memory_gb,
            ),
        )
        for ocpus, memory_gb in shapes
    ]
    report_details = oci.core.models.CreateComputeCapacityReportDetails(
        compartment_id=compartment,
        availability_domain=availability_domain,
        shape_availabilities=requested_shapes,
    )
    report = compute.create_compute_capacity_report(
        report_details,
        retry_strategy=oci.retry.NoneRetryStrategy(),
    ).data

    statuses = {}
    for item in report.shape_availabilities:
        config = item.instance_shape_config
        key = (float(config.ocpus), float(config.memory_in_gbs))
        statuses[key] = (
            item.availability_status,
            item.available_count,
        )
    return statuses


def main() -> int:
    compartment = required("OCI_COMPARTMENT_OCID")
    subnet_id = required("OCI_SUBNET_OCID")
    image_id = required("OCI_IMAGE_OCID")
    availability_domain = required("OCI_AVAILABILITY_DOMAIN")
    ssh_public_key = required("OCI_SSH_PUBLIC_KEY")
    instance_name = os.getenv("OCI_INSTANCE_NAME", "invoiceflow-a1-free").strip()
    boot_volume_gb = int(os.getenv("OCI_BOOT_VOLUME_GB", "100"))
    retry_window = int(os.getenv("OCI_RETRY_WINDOW_SECONDS", "720"))
    retry_interval = int(os.getenv("OCI_RETRY_INTERVAL_SECONDS", "60"))
    shapes = shape_configs()

    identity, compute, vcn = clients()

    log("Preflight 1/2: verifying API user identity...")
    user_info = identity.get_user(required("OCI_USER_OCID")).data
    log(f"API identity verified for OCI user: {user_info.name}")

    log("Preflight 2/2: verifying public subnet access...")
    verify_subnet(vcn, subnet_id)
    log("Subnet access verified.")

    deadline = time.monotonic() + retry_window
    cycle = 0
    log(
        f"Starting capacity-aware retry window: up to {retry_window // 60} minutes; "
        f"capacity checks/retries every {retry_interval} seconds."
    )

    while time.monotonic() < deadline:
        cycle += 1
        log(f"Capacity retry cycle #{cycle}.")

        existing = find_existing(compute, compartment, instance_name)
        if existing:
            log(f"Found existing instance {instance_name}; verifying it is RUNNING.")
            instance = wait_running(compute, existing.id)
            log(f"SUCCESS: {instance_name} is RUNNING. Public IP: {get_public_ip(compute, vcn, compartment, instance.id)}")
            return 0

        log("Requesting OCI Compute Capacity Report for the configured A1 sizes...")
        statuses = get_capacity_statuses(
            compute, compartment, availability_domain, shapes
        )

        available_shapes = []
        for ocpus, memory_gb in shapes:
            status, count = statuses.get((ocpus, memory_gb), ("UNKNOWN", None))
            count_text = str(count) if count is not None else "unknown"
            log(
                f"Capacity report: {ocpus:g} OCPU/{memory_gb:g} GB = "
                f"{status}; available count = {count_text}."
            )
            if status == "AVAILABLE":
                available_shapes.append((ocpus, memory_gb))

        if not available_shapes:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            sleep_for = min(retry_interval, remaining)
            log(
                "Capacity report says none of the requested shapes are AVAILABLE. "
                f"Waiting {int(sleep_for)} seconds before checking again."
            )
            time.sleep(sleep_for)
            continue

        for ocpus, memory_gb in available_shapes:
            log(f"Capacity report says AVAILABLE; attempting {ocpus:g} OCPU/{memory_gb:g} GB.")
            details = oci.core.models.LaunchInstanceDetails(
                compartment_id=compartment,
                availability_domain=availability_domain,
                display_name=instance_name,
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
                    subnet_id=subnet_id,
                    assign_public_ip=True,
                ),
                metadata={"ssh_authorized_keys": ssh_public_key},
            )

            try:
                launched = compute.launch_instance(
                    details,
                    retry_strategy=oci.retry.NoneRetryStrategy(),
                ).data
            except oci.exceptions.ServiceError as exc:
                if is_rate_limit(exc):
                    raise RetryLater(
                        "OCI returned HTTP 429 TooManyRequests. Stopping API calls; "
                        "the next scheduled run will retry after a cooldown."
                    ) from exc
                if is_capacity_error(exc):
                    log(
                        f"Capacity changed after the report for {ocpus:g} OCPU/"
                        f"{memory_gb:g} GB. Moving to the next reported-available size."
                    )
                    continue
                if getattr(exc, "code", "") == "LimitExceeded":
                    raise RuntimeError(
                        "OCI quota/limit exceeded. Stop retries and inspect Always Free quotas."
                    ) from exc
                raise

            log("OCI accepted the launch request. Waiting for RUNNING state.")
            instance = wait_running(compute, launched.id)
            log(f"SUCCESS: {instance_name} is RUNNING. Public IP: {get_public_ip(compute, vcn, compartment, instance.id)}")
            return 0

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        sleep_for = min(retry_interval, remaining)
        log(
            "Capacity report indicated availability but launch did not succeed. "
            f"Waiting {int(sleep_for)} seconds before checking again."
        )
        time.sleep(sleep_for)

    raise RetryLater(
        f"No launch succeeded during this {retry_window // 60}-minute retry window. "
        "The next scheduled workflow run will retry."
    )


if __name__ == "__main__":
    try:
        sys.exit(main())
    except RetryLater as exc:
        log(str(exc))
        sys.exit(2)
    except oci.exceptions.ServiceError as exc:
        if is_rate_limit(exc):
            log(
                "OCI rate limit (HTTP 429). Stopping this run to respect throttling; "
                "the next scheduled run will retry."
            )
            sys.exit(2)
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
