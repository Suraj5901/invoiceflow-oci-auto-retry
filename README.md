# InvoiceFlow OCI A1 Capacity Retry

This repository provides a GitHub Actions workflow to retry an Oracle Cloud Infrastructure Ampere A1 Flex launch in Mumbai (ap-mumbai-1) when OCI reports temporary host-capacity shortage.

## Behaviour

- Attempts 2 OCPU / 12 GB RAM, then 1 OCPU / 6 GB if OCI reports A1 capacity shortage.
- Uses an explicitly configured Ubuntu ARM64 image, the existing public subnet, and the configured availability domain.
- Checks for an existing instance with the same display name before launching.
- Declares success only when the instance lifecycle state is RUNNING.
- Retries capacity and HTTP 429 conditions on the next scheduled workflow run.

## Important

- Capacity is not guaranteed. This workflow cannot create capacity or bypass OCI quotas.
- This script launches through the OCI Compute API directly. It does NOT update the saved Resource Manager stack named invoiceflow-server-stack. Do not Apply that stack after a VM is created until Terraform state is reconciled.
- Verify Always Free eligibility and storage usage in the OCI console before launching.
- Disable this workflow after the instance reaches RUNNING.
- Never commit credentials, private keys, or passwords. Do not paste private keys into chat, issues, or pull requests.

## Required GitHub Actions repository secrets

Open Settings → Secrets and variables → Actions → New repository secret and add:

| Secret | Description |
|---|---|
| OCI_USER_OCID | OCID of the OCI API signing user |
| OCI_FINGERPRINT | Fingerprint of that user's API signing key |
| OCI_TENANCY_OCID | Your tenancy OCID |
| OCI_PRIVATE_KEY | Full PEM contents of the OCI API private key |
| OCI_PRIVATE_KEY_PASSPHRASE | Passphrase only if the key is encrypted |
| OCI_COMPARTMENT_OCID | Compartment where the VM will be created |
| OCI_SUBNET_OCID | OCID of the existing public subnet |
| OCI_IMAGE_OCID | OCID of an Ubuntu 24.04 ARM64 image in Mumbai |
| OCI_AVAILABILITY_DOMAIN | Exact availability-domain name for your home region |
| OCI_SSH_PUBLIC_KEY | One-line SSH public key (never the private key) |

The workflow currently requests a 100 GB boot volume. OCI documents a 200 GB total Always Free block-volume allowance (boot and block volumes combined) and a 47 GB minimum boot volume. Review actual usage and eligibility in your own OCI console before proceeding.

## Run

1. Add all required repository secrets.
2. Open Actions → OCI A1 capacity retry → Run workflow.
3. If host capacity is unavailable, the next scheduled run tries again every 30 minutes.
4. Once the VM reaches RUNNING, disable the workflow under Actions.

## Terraform state warning

A VM launched directly by this script will not automatically appear in the saved Resource Manager stack's Terraform state. Keep the stack dormant unless you explicitly reconcile its state.
