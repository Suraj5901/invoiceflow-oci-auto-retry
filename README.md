# InvoiceFlow OCI A1 Capacity Retry

A GitHub Actions workflow to check OCI host capacity and retry launching an Oracle Cloud Infrastructure Ampere A1 Flex instance in Mumbai (ap-mumbai-1).

## Behaviour

- Scheduled four times per hour using UTC cron: minutes 11, 26, 41, and 56.
- During each run, requests an OCI Compute Capacity Report for the configured A1 Flex sizes.
- Launches only sizes reported as AVAILABLE; it skips sizes reported as OUT_OF_HOST_CAPACITY or otherwise unavailable.
- Tries 2 OCPU / 12 GB, 1 OCPU / 6 GB, and 1 OCPU / 4 GB.
- If no size is available, waits 60 seconds and checks again for up to 12 minutes.
- If a capacity report says AVAILABLE but launch loses the race and returns an out-of-capacity response, it tries the next available size and then checks again.
- If OCI returns HTTP 429 (TooManyRequests), stops API calls immediately and defers to the next scheduled run.
- Checks for an existing instance before each retry cycle and reports success only when the instance is RUNNING.

A capacity report is a point-in-time indication, not a reservation. Capacity can change between the report and the launch request. More retries cannot guarantee that OCI will have capacity.

## Important

- This workflow cannot create capacity or bypass OCI quotas.
- It launches through the OCI Compute API directly. It does NOT update the saved Resource Manager stack named \`invoiceflow-server-stack\`. Do not Apply that stack after a VM is created until Terraform state is reconciled.
- Verify Always Free eligibility and storage usage in the OCI console before launching.
- Disable this workflow after the instance reaches RUNNING.
- Never commit credentials, private keys, or passwords. Do not paste private keys into issues, pull requests, or chat.

## Required GitHub Actions repository secrets

Open **Settings → Secrets and variables → Actions → New repository secret** and add:

| Secret | Description |
|---|---|
| \`OCI_USER_OCID\` | OCID of the OCI API signing user |
| \`OCI_FINGERPRINT\` | Fingerprint of that user's API signing key |
| \`OCI_TENANCY_OCID\` | Your tenancy OCID |
| \`OCI_PRIVATE_KEY\` | Full PEM contents of the OCI API private key |
| \`OCI_PRIVATE_KEY_PASSPHRASE\` | Passphrase only if the key is encrypted |
| \`OCI_COMPARTMENT_OCID\` | Root compartment OCID |
| \`OCI_SUBNET_OCID\` | OCID of the existing public subnet |
| \`OCI_IMAGE_OCID\` | OCID of an Ubuntu 24.04 ARM64 image in Mumbai |
| \`OCI_AVAILABILITY_DOMAIN\` | Exact availability-domain name for the home region |
| \`OCI_SSH_PUBLIC_KEY\` | One-line SSH public key (never the private key) |

The workflow requests a 100 GB boot volume. Confirm that this fits your tenancy's remaining Always Free block-volume allowance before launch.

## Run

1. Add all required repository secrets.
2. Open **Actions → OCI A1 capacity retry → Run workflow** for a manual attempt.
3. Otherwise, scheduled runs continue automatically every 15 minutes.
4. Once the VM reaches RUNNING, disable the workflow under Actions.

## Terraform state warning

A VM launched directly by this script will not automatically appear in the saved Resource Manager stack's Terraform state. Keep the stack dormant unless you explicitly reconcile its state.
