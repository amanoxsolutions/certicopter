# API Endpoints Documentation

This document provides a comprehensive overview of all API endpoints used in the Certicopter project for managing SSL certificates across different systems.

## Nutanix Endpoints

v4 `clustermgmt` API. Requires Prism Central 2025.2 / Prism Element 7.3 — older versions answer
HTTP 404. See `docs/nutanix_provider.md`.

### Base URL
```
https://{prism_central}:9440/api/clustermgmt/v4.2/config/clusters
```

All calls go to **Prism Central**, even when the certificate is for a managed cluster. Every request
carries `X-Ntnx-Api-Key` — the legacy v1 endpoints supported HTTP Basic only, which is why this
provider moved.

### Endpoints

1. **List Clusters** (only when `cluster_ext_id` is not configured)
   - **URL**: `/` (the base URL)
   - **Method**: GET
   - **Parameters**: `$limit` (100; the maximum)
   - **Purpose**: Resolves the target cluster's UUID by name or FQDN
   - **Permission**: *View Cluster*

2. **Get SSL Certificate**
   - **URL**: `/{clusterExtId}/ssl-certificate`
   - **Method**: GET
   - **Purpose**: Read the current certificate — used to obtain the **ETag** the update requires
   - **Permission**: *View Cluster SSL Certificate*
   - **Rate limit**: 5 requests per minute

3. **Update SSL Certificate**
   - **URL**: `/{clusterExtId}/ssl-certificate`
   - **Method**: PUT
   - **Headers**:
     - `If-Match: {etag}` — without it the server answers HTTP 428, with a stale one HTTP 412
     - `NTNX-Request-Id: {uuid}` — idempotence token, makes a retry safe
   - **Body** (JSON, Base64-encoded PEM):
     - `privateKey`, `publicCertificate`, `caChain`
     - `privateKeyAlgorithm: RSA_2048`
   - **Response**: HTTP **202** plus a task reference — the operation is asynchronous
   - **Permission**: *Update Cluster SSL Certificate*
   - **Rate limit**: 1 request per minute

## Palo Alto Networks Endpoints

### Base URL
```
https://{domain}/api
```

### Endpoints

0. **Generate API Key** — run **once, by hand**; Certicopter never calls this
   - **URL**: `/api`
   - **Method**: POST
   - **Parameters**: `type=keygen`, `user`, `password`
   - **Response**: `<response status="success"><result><key>{api_token}</key></result></response>`
   - **Purpose**: Mints the PAN-OS API key. Certicopter takes the key only, so the account password
     stays out of the secret store. Idempotent — the same credentials and device master key always
     return the same key. See `docs/paloalto_provider.md`.

1. **Get Certificate Information**
   - **URL**: `/api`
   - **Method**: GET
   - **Parameters**:
     - `key`: API token
     - `type`: config
     - `action`: get
     - `xpath`: /config/shared/certificate
   - **Purpose**: Retrieves current certificate information

2. **Import Certificate**
   - **URL**: `/api`
   - **Method**: POST
   - **Parameters**:
     - `key`: API token
     - `type`: import
     - `category`: keypair
     - `certificate-name`: {certificate_name}
     - `format`: pem
     - `passphrase`: {passphrase}
   - **Files**: Certificate file
   - **Purpose**: Imports a new SSL certificate

3. **Discover profile references** (find which profiles use the old certificate)
   - **URL**: `/api`
   - **Method**: GET
   - **Parameters**:
     - `key`: API token
     - `type`: config
     - `action`: get
     - `xpath`: `/config/shared/ssl-tls-service-profile` and `/config/devices/entry[@name='localhost.localdomain']/vsys`
   - **Purpose**: The profile name/location is **not** hardcoded. Certicopter reads the shared and
     per-vsys `ssl-tls-service-profile` trees and finds every profile whose `<certificate>` equals the
     old certificate. See `paloalto_executor.find_domain_profile_references`.

4. **Update Certificate** (repoint each discovered profile)
   - **URL**: `/api`
   - **Method**: POST
   - **Parameters**:
     - `key`: API token
     - `type`: config
     - `action`: set
     - `xpath`: the discovered profile entry, e.g. `/config/shared/ssl-tls-service-profile/entry[@name='{profile}']` (or the vsys-scoped equivalent)
     - `element`: `<certificate>{new_certificate_name}</certificate>`
   - **Purpose**: Activates the new certificate on the profile(s) that used the old one. Doing this
     **before** the delete also removes the reference that would otherwise cause the delete to fail
     with `code="10"` (`cannot be deleted because of references`).

5. **Delete Certificate**
   - **URL**: `/api`
   - **Method**: POST
   - **Parameters**:
     - `key`: API token
     - `type`: config
     - `action`: delete
     - `xpath`: /config/shared/certificate/entry[@name='{certificate_name}']
   - **Purpose**: Deletes an old certificate (only succeeds once no profile references it)

6. **Commit Changes**
   - **URL**: `/api`
   - **Method**: GET
   - **Parameters**:
     - `key`: API token
     - `type`: "commit",
     - `cmd`: `<commit><partial><admin><member>{username}</member></admin></partial></commit>`
   - **Purpose**: Commits Certicopter's own changes. Falls back to a full `<commit></commit>` when no
     username is configured, which also promotes unfinished changes by other administrators.

## VMware vSphere Endpoints

### Base URL
```
https://{domain}
```

### Endpoints

1. **Create Session**
   - **URL**: `/api/session`
   - **Method**: POST
   - **Headers**:
     - `Accept: application/json`
     - `Content-Type: application/json`
     - `Authorization: Base {base64_encoded_credentials}`
   - **Purpose**: Creates a new session and returns session ID

2. **Update Certificate**
   - **URL**: `/api/vcenter/certificate-management/vcenter/tls`
   - **Method**: PUT
   - **Headers**:
     - `vmware-api-session-id`: {session_id}
   - **Body**: JSON with:
     - `cert`: Certificate file content
     - `key`: Private key file content
     - `root_cert`: Root certificate file content
   - **Purpose**: Updates the vCenter TLS certificate

## Rubrik Endpoints

### Base URL
```
https://{domain}
```

### Endpoints

1. **Get Certificates**
   - **URL**: `/api/v1/certificate`
   - **Method**: GET
   - **Headers**:
     - `Authorization: Bearer {api_token}`
     - `Content-Type: application/json`
   - **Purpose**: Retrieves all certificates

2. **Create Certificate**
   - **URL**: `/api/v1/certificate`
   - **Method**: POST
   - **Headers**:
     - `Authorization: Bearer {api_token}`
     - `Content-Type: application/json`
   - **Body**: JSON with:
     - `hasKey`: true
     - `name`: {certificate_name}
     - `pemFile`: Certificate file content
     - `privateKey`: Private key file content
   - **Purpose**: Creates a new certificate

3. **Update Cluster Settings**
   - **URL**: `/api/v1/cluster/me/security/web_signed_cert`
   - **Method**: PUT
   - **Headers**:
     - `Authorization: Bearer {api_token}`
     - `Content-Type: application/json`
   - **Body**: JSON with:
     - `certificateId`: {new_certificate_id}
   - **Purpose**: Updates the cluster's web certificate

4. **Delete Certificate**
   - **URL**: `/api/v1/certificate/{certificate_id}`
   - **Method**: DELETE
   - **Headers**:
     - `Authorization: Bearer {api_token}`
   - **Purpose**: Deletes a certificate

## HYCU Endpoints

### Base URL
```
https://{domain}:8443
```

### Endpoints

1. **Get Network Information**
   - **URL**: `/rest/v1.0/networks`
   - **Method**: GET
   - **Headers**:
     - `Authorization: Bearer {api_token}`
     - `Content-Type: application/json`
   - **Purpose**: Retrieves network configuration

2. **Get Certificates**
   - **URL**: `/rest/v1.0/certificate`
   - **Method**: GET
   - **Headers**:
     - `Authorization: Bearer {api_token}`
     - `Content-Type: application/json`
   - **Purpose**: Retrieves all certificates

3. **Create Certificate**
   - **URL**: `/rest/v1.0/certificate`
   - **Method**: POST
   - **Headers**:
     - `Authorization: Bearer {api_token}`
     - `Content-Type: application/json`
   - **Body**: JSON with:
     - `name`: {certificate_name}
     - `privateKey`: Private key file content
     - `certificate`: Certificate file content
   - **Purpose**: Creates a new certificate

4. **Update Network Certificate**
   - **URL**: `/rest/v1.0/networks/{uuid}`
   - **Method**: PATCH
   - **Headers**:
     - `Authorization: Bearer {api_token}`
     - `Content-Type: application/json`
   - **Body**: JSON with:
     - `dns`: {dns_ip_addresses}
     - `certificateUuid`: {new_certificate_id}
   - **Purpose**: Updates the network's SSL certificate

5. **Delete Certificate**
   - **URL**: `/rest/v1.0/certificate/{certificate_id}`
   - **Method**: DELETE
   - **Headers**:
     - `Authorization: Bearer {api_token}`
   - **Purpose**: Deletes a certificate

## VAMax Loadbalancer Endpoints

### Base URL
```
https://{domain}:9443
```

### Endpoints

1. **Get Certificate Information**
   - **URL**: `/lbadmin/ajax/get_ssl.php`
   - **Method**: GET
   - **Parameters**:
     - `t`: "cert"
     - `v`: {certificate_index}
   - **Authentication**: Basic Auth
   - **Purpose**: Retrieves certificate information for a specific index

2. **Upload New Certificate**
   - **URL**: `/lbadmin/config/sslcert.php`
   - **Method**: POST
   - **Parameters**:
     - `action`: "newcert"
     - `cert_action`: "upload"
     - `upload_type`: "pem"
     - `label`: {certificate_name}
   - **Files**:
     - `ssl_upload_file`: Certificate file
   - **Authentication**: Basic Auth
   - **Purpose**: Uploads a new SSL certificate

3. **Update Security Settings**
   - **URL**: `/lbadmin/config/secure.php`
   - **Method**: POST
   - **Parameters**:
     - `action`: "edit"
     - `applianceSecurityMode`: "custom"
     - `wui_https_only`: "on"
     - `wui_https_port`: "9443"
     - `wui_https_cert`: {certificate_name}
     - `wui_https_ciphers`: "ECDHE-ECDSA-AES256-GCM-SHA384:ECDHE-ECDSA-AES128-GCM-SHA256:DHE-RSA-AES256-GCM-SHA384:DHE-RSA-AES128-GCM-SHA256:ECDHE-RSA-AES256-GCM-SHA384:ECDHE-RSA-AES128-GCM-SHA256"
     - `go`: "Update"
   - **Authentication**: Basic Auth
   - **Purpose**: Updates the security settings with new certificate

4. **Delete Certificate**
   - **URL**: `/lbadmin/config/sslcert.php`
   - **Method**: POST
   - **Parameters**:
     - `action`: "remove"
     - `filterunused`: "all"
     - `cert_name[{certificate_index}]`: {certificate_name}
   - **Authentication**: Basic Auth
   - **Purpose**: Initiates certificate deletion

5. **Confirm Certificate Deletion**
   - **URL**: `/lbadmin/config/sslcert.php`
   - **Method**: POST
   - **Parameters**:
     - `action`: "remove_confirm"
     - `l`: "e"
     - `cert_name[{certificate_index}]`: {certificate_name}
   - **Authentication**: Basic Auth
   - **Purpose**: Confirms and completes certificate deletion

## Common Authentication Methods

1. **Basic Authentication**
   - Used by: vSphere, VAMax Loadbalancer
   - Format: `Basic {base64_encoded_username:password}`

2. **Bearer Token Authentication**
   - Used by: Rubrik, HYCU
   - Format: `Bearer {api_token}`

3. **API Key Authentication**
   - Used by: Palo Alto Networks (`key` parameter), Nutanix (`X-Ntnx-Api-Key` header)
   - Format: URL parameter `key={api_token}`

## Common Response Codes

- `200`: Success
- `201`: Created
- `202`: Accepted
- `204`: No Content
- `400`: Bad Request
- `401`: Unauthorized
- `403`: Forbidden
- `404`: Not Found
- `500`: Internal Server Error 