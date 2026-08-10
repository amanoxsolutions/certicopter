# Archived executors

Code kept for reference only. Nothing in here is imported or wired into the application
(`CERTIFICATE_MANAGER_MAP`, `renew_system_certificates.py` and `setup.sh` no longer reference it).

## `rubrik_executor.py`
The original Rubrik provider that renewed a Rubrik cluster's web server certificate via the
**on-prem CDM REST API** (`/api/v1/certificate`, `web_signed_cert`).

**Replaced by** `rubrik_rsc_executor.py` (provider `rubrik_rsc`), which does the same through
**Rubrik Security Cloud (RSC) GraphQL** (`addGlobalCertificate` → `setWebSignedCertificate`).
Kept here in case the CDM-REST path is ever needed again for a non-RSC-managed cluster.
