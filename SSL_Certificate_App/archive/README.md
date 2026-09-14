# Archived executors

Code kept for reference only. Nothing in here is imported or wired into the application
(`CERTIFICATE_MANAGER_MAP`, `renew_system_certificates.py` and `setup.sh` no longer reference it).

## `rubrik_executor.py`
The original Rubrik provider that renewed a Rubrik cluster's web server certificate via the
**on-prem CDM REST API** (`/api/v1/certificate`, `web_signed_cert`).

**Replaced by** `rubrik_rsc_executor.py` (provider `rubrik_rsc`), which does the same through
**Rubrik Security Cloud (RSC) GraphQL** (`addGlobalCertificate` → `setWebSignedCertificate`).
Kept here in case the CDM-REST path is ever needed again for a non-RSC-managed cluster.

## `nutanix_v1_executor.py`
The original Nutanix provider, talking to the legacy **PrismGateway v1** API
(`/PrismGateway/services/rest/v1/keys/pem/import`) with a multipart upload of key, cert and CA chain,
authenticated by **HTTP Basic only** — v1, v2 and v3 have no API-key option.

**Replaced by** the rewritten `nutanix_executor.py` (same provider name `nutanix`), which uses the
**v4 clustermgmt API** (`/api/clustermgmt/v4.2/config/clusters/{clusterExtId}/ssl-certificate`).
The v4 path supports API-key authentication, addresses the cluster by UUID instead of host name,
takes Base64 PEM material in a JSON body, and is conditional (`If-Match` ETag) and asynchronous
(HTTP 202 plus a task to poll).

Note the file name differs from the live one on purpose: both would otherwise be
`nutanix_executor.py` and only tell apart by directory. Kept for reference because the v4 endpoints
require **Prism Central 2025.2 / Prism Element 7.3** — against an older cluster they return HTTP 404,
and this is what the provider looked like before the move.
