# InvoiceFlow OCI A1 Capacity Retry

A GitHub Actions workflow that retries an Oracle Cloud Infrastructure Ampere A1 Flex launch in Mumbai (ap-mumbai-1).

## Retry behaviour

- Scheduled four times per hour in Asia/Kolkata: minutes 11, 26, 41, and 56.
- During each scheduled run, retries host-capacity failures once per minute for up to 12 minutes.
- Attempts 2 OCPU / 12 GB RAM, then 1 OCPU / 6 GB RAM.
- If OCI returns HTTP 429 (TooManyRequests), stops making API calls in that run and defers to the next scheduled window instead of hammering the API.
- Checks for an existing instance before each capacity retry cycle.
- Reports success only when the instance lifecycle state is RUNNING.

GitHub may delay or drop scheduled events during periods of high load. More retries cannot guarantee that OCI will have A1 host capacity.

## Important

- This workflow cannot create capacity or bypass OCI quotas.
- It launches through the OCI Compute API directly. It does NOT update the saved Resource Manager stack named `invoiceflow-server-stack`. Do not Apply that stack after a VM is created until Terraform state is reconciled.
- Verify Always Free eligibility and storage usage in the OCI console before launching.
- Disable this workflow after the instance reaches RUNNING.
- Never commit credentials, private keys, or passwords. Do not paste private keys into issues, pull requests, or chat.

## Required GitHub Actions repository secrets

Open **Settings → Secrets and variables → Actions → New repository secret** and add:

| Secret | Description |
|---|---|
| `OCI_USER_OCID` | OCID of the OCI API signing user |
| `OCI_FINGERPRINT` | Fingerprint of that user's API signing key |
| `OCI_TENANCY_OCID` | Your tenancy OCID |
| `OCI_PRIVATE_KEY` | Full PEM contents of the OCI API private key |
| `OCI_PRIVATE_KEY_PASSPHRASE` | Passphrase only if the key is encrypted |
| `OCI_COMPARTMENT_OCID` | Compartment where the VM will be created |
| `OCI_SUBNET_OCID` | OCID of the existing public subnet |
| `OCI_IMAGE_OCID` | OCID of an Ubuntu 24.04 ARM64 image in Mumbai |
| `OCI_AVAILABILITY_DOMAIN` | Exact availability-domain name for your home region |
| `OCI_SSH_PUBLIC_KEY` | One-line SSH public key (never the private key) |

The workflow requests a 100 GB boot volume. Confirm that this fits your tenancy's available Always Free block-volume allowance before launching.

## Run manually

1. Add all required repository secrets.
2. Open **Actions → OCI A1 capacity retry → Run workflow**.
3. Scheduled runs then continue automatically at the configured India-time schedule.
4. Once the VM reaches RUNNING, disable the workflow under Actions.

## Terraform state warning

A VM launched directly by this script will not automatically appear in the saved Resource Manager stack's Terraform state. Keep the stack dormant unless you explicitly reconcile its state.
