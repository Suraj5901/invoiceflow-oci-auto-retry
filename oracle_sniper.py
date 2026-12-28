
#!/usr/bin/env python3
"""Safe, idempotent OCI A1 capacity retry for the configured Mumbai compartment."""
from __future__ import annotations
import os, sys, time
import oci

class RetryLater(Exception):
    pass

def required(name):
    value=os.getenv(name,"").strip()
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value

def log(message):
    print(message,flush=True)

def clients():
    region=os.getenv("OCI_REGION","ap-mumbai-1").strip()
    user=required("OCI_USER_OCID")
    fingerprint=required("OCI_FINGERPRINT")
    tenancy=required("OCI_TENANCY_OCID")
    key=required("OCI_PRIVATE_KEY")
    phrase=os.getenv("OCI_PRIVATE_KEY_PASSPHRASE","").strip() or None
    config={"user":user,"fingerprint":fingerprint,"tenancy":tenancy,"region":region}
    signer=oci.signer.Signer(
        tenancy=tenancy,user=user,fingerprint=fingerprint,
        private_key_file_location=None,pass_phrase=phrase,private_key_content=key)
    return oci.core.ComputeClient(config,signer=signer),oci.core.VirtualNetworkClient(config,signer=signer)

def verify_subnet(vcn,subnet_id):
    subnet=vcn.get_subnet(subnet_id).data
    if subnet.lifecycle_state!="AVAILABLE":
        raise RuntimeError(f"Subnet is not AVAILABLE: {subnet.lifecycle_state}")
    if subnet.prohibit_public_ip_on_vnic:
        raise RuntimeError("Subnet prohibits public IP assignment; use the existing public subnet.")

def find_existing(compute,compartment,name):
    for instance in compute.list_instances(compartment_id=compartment,limit=100).data:
        if instance.display_name==name and instance.lifecycle_state not in ("TERMINATED","TERMINATING"):
            return instance
    return None

def wait_running(compute,instance_id,timeout=600):
    deadline=time.monotonic()+timeout
    last=None
    while time.monotonic()<deadline:
        inst=compute.get_instance(instance_id).data
        if inst.lifecycle_state!=last:
            log(f"Instance lifecycle state: {inst.lifecycle_state}")
            last=inst.lifecycle_state
        if inst.lifecycle_state=="RUNNING":
            return inst
        if inst.lifecycle_state in ("TERMINATED","TERMINATING"):
            raise RuntimeError(f"Instance entered {inst.lifecycle_state}; launch is not successful.")
        time.sleep(20)
    raise RetryLater("Instance has not reached RUNNING yet; next scheduled run will check the same instance.")

def public_ip(compute,vcn,compartment,instance_id):
    attachments=compute.list_vnic_attachments(compartment_id=compartment,instance_id=instance_id).data
    for item in attachments:
        addr=vcn.get_vnic(item.vnic_id).data.public_ip
        if addr:
            return addr
    return "not assigned yet"

def shape_configs():
    result=[]
    for item in os.getenv("OCI_SHAPE_CONFIGS","2:12,1:6").split(","):
        cpu,mem=item.strip().split(":",1)
        result.append((float(cpu),float(mem)))
    if not result:
        raise RuntimeError("No shape configurations defined.")
    return result

def is_capacity_error(exc):
    text=(str(getattr(exc,"code",""))+" "+str(getattr(exc,"message",""))).lower()
    return "capacity" in text or "out of host" in text

def main():
    compartment=required("OCI_COMPARTMENT_OCID")
    subnet_id=required("OCI_SUBNET_OCID")
    image_id=required("OCI_IMAGE_OCID")
    ad=required("OCI_AVAILABILITY_DOMAIN")
    ssh=required("OCI_SSH_PUBLIC_KEY")
    name=os.getenv("OCI_INSTANCE_NAME","invoiceflow-a1-free").strip()
    boot=int(os.getenv("OCI_BOOT_VOLUME_GB","100"))
    compute,vcn=clients()
    verify_subnet(vcn,subnet_id)

    existing=find_existing(compute,compartment,name)
    if existing:
        log(f"Found existing instance {name}; verifying it is RUNNING.")
        inst=wait_running(compute,existing.id)
        log(f"SUCCESS: {name} is RUNNING. Public IP: {public_ip(compute,vcn,compartment,inst.id)}")
        return 0

    for cpu,mem in shape_configs():
        log(f"Trying VM.Standard.A1.Flex: {cpu:g} OCPU / {mem:g} GB.")
        details=oci.core.models.LaunchInstanceDetails(
            compartment_id=compartment,availability_domain=ad,display_name=name,
            shape="VM.Standard.A1.Flex",
            shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(ocpus=cpu,memory_in_gbs=mem),
            source_details=oci.core.models.InstanceSourceViaImageDetails(
                source_type="image",image_id=image_id,boot_volume_size_in_gbs=boot),
            create_vnic_details=oci.core.models.CreateVnicDetails(subnet_id=subnet_id,assign_public_ip=True),
            metadata={"ssh_authorized_keys":ssh})
        try:
            launched=compute.launch_instance(details,retry_strategy=oci.retry.NoneRetryStrategy()).data
        except oci.exceptions.ServiceError as exc:
            if getattr(exc,"status",None)==429 or getattr(exc,"code","")=="TooManyRequests":
                raise RetryLater("OCI rate limit (429); next scheduled run will retry.") from exc
            if is_capacity_error(exc):
                log(f"Capacity unavailable for {cpu:g} OCPU/{mem:g} GB; trying next size.")
                continue
            if getattr(exc,"code","")=="LimitExceeded":
                raise RuntimeError("OCI quota/limit exceeded. Stop and inspect Always Free quotas.") from exc
            raise
        log("OCI accepted launch; waiting for RUNNING state.")
        inst=wait_running(compute,launched.id)
        log(f"SUCCESS: {name} is RUNNING. Public IP: {public_ip(compute,vcn,compartment,inst.id)}")
        return 0
    raise RetryLater("No configured A1 size has capacity. Next scheduled run will retry.")

if __name__=="__main__":
    try:
        sys.exit(main())
    except RetryLater as exc:
        log(str(exc)); sys.exit(2)
    except oci.exceptions.ServiceError as exc:
        log(f"OCI error {getattr(exc,'code','unknown')}: {str(getattr(exc,'message',''))[:300]}")
        sys.exit(1)
    except Exception as exc:
        log(f"ERROR {type(exc).__name__}: {str(exc)[:300]}")
        sys.exit(1)
