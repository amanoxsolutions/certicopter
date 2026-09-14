# Nutanix Provider

Renews the SSL certificate of a **Nutanix Prism** cluster (Element or Central) and installs it on
the cluster, using the **v4 `clustermgmt` API** and an **IAM API key**.

API reference: <https://developers.nutanix.com/api-reference?namespace=clustermgmt&version=v4.2>

## Why this provider was rewritten

The original executor used the legacy PrismGateway v1 endpoint
(`/PrismGateway/services/rest/v1/keys/pem/import`). It is kept for reference in
`SSL_Certificate_App/archive/nutanix_v1_executor.py`.

v1, v2 and v3 support **HTTP Basic authentication only** — there is no token option anywhere in
those versions. API keys arrived with v4, which is the reason for the move.

**Minimum versions: Prism Central 2025.2 / Prism Element 7.3.** Older clusters answer **HTTP 404**
on these endpoints. That looks like a wrong path or a permission problem but is a version problem.

## Authentication: API key only

The v4 endpoints accept both `basicAuthScheme` and `apiKeyAuthScheme`. Certicopter deliberately
implements **only the API key**: a username/password pair is a standing credential for an account a
human can also log in with, while an API key belongs to a non-interactive service account and can be
revoked on its own. Not offering the fallback keeps a deployment from quietly staying on the weaker
scheme. The key travels in the `X-Ntnx-Api-Key` header.

## Setting up the service account (do it this way)

In Prism Central, under **Admin Center → IAM**:

1. **Create a service account.** Ordinary user accounts *cannot* be used with API-key
   authentication — this is a hard v4 constraint, not a policy choice.
2. **Generate an API key** on that service account. It is shown **once** at creation and cannot be
   read back afterwards, so paste it straight into `NUTANIX_SYSTEM_<n>_API_KEY`.
3. **Define a custom role** containing:
   - *View Cluster SSL Certificate* (the GET)
   - *Update Cluster SSL Certificate* (the PUT)
   - *View Cluster* — only needed when `cluster_ext_id` is left empty, so the executor can read the
     cluster list to find the target. Setting the UUID explicitly makes this operation unnecessary.
4. **Create an authorization policy** that grants that role on the target cluster(s), and assign the
   policy to the service account.

A custom role with just those operations is sufficient — verified in practice. Do **not** fall back
to Prism Admin or Super Admin: those are the smallest *built-in* roles that cover the update, but
they carry far more than certificate management.

## Configuration

| Field | Required | Notes |
|-------|----------|-------|
| `domain` | yes | FQDN the certificate is issued for. May be a managed Prism Element. |
| `prism_central` | no | Prism Central the API call goes through. Empty = same as `domain`. |
| `api_key` | yes | From the service account above. |
| `cluster_ext_id` | no | Cluster UUID. Resolved at runtime when empty. |

### Why `domain` and `prism_central` are separate

v1 used one host for two jobs: the box to talk to *and* the name the certificate is for. v4 splits
them. **Every call goes to Prism Central** — the IAM service account and its API key only exist
there. Pointing the call at a managed Prism Element gets a 401 with a v3-style *"Intent Gateway
Login Required"*, because the Element does not know that account.

A useful consequence: the target cluster never has to be reachable from the container. Certbot
solves the challenge over Route53 and the push goes through Prism Central, so only the Prism
Centrals need a network path.

### How the cluster UUID is resolved

Set `cluster_ext_id` explicitly in production: the UUID is stable, it saves an API call and the
`View Cluster` permission, and it cannot drift when another cluster is registered later.

Left empty, the executor resolves it, and **never guesses** — installing on the wrong cluster would
replace the wrong certificate:

1. `domain` equals `prism_central` → the cluster carrying the `PRISM_CENTRAL` function, or the only
   cluster present (talking to a Prism Element directly).
2. Otherwise → the cluster whose **name is the FQDN**, whose **name is the host label** of the FQDN
   (`CLUSTER01` ↔ `cluster01.example.com`), or that carries the FQDN somewhere in its `network`
   object.

A resolution has to be unambiguous. On zero or multiple matches it aborts and logs every cluster it
saw as `name=uuid`, so the right UUID can be copied straight out of the log.

## What it does (flow)

Per instance (`nutanix_executor.NutanixCertificateManager.execute_certificate_renewal`):

1. Resolve `clusterExtId` — **before** issuing. A certificate that cannot be installed is wasted and
   counts against the Let's Encrypt rate limit.
2. Issue a Let's Encrypt certificate for `domain` via Certbot (DNS-01), key type RSA.
3. **GET** `/api/clustermgmt/v4.2/config/clusters/{clusterExtId}/ssl-certificate` — purely to obtain
   the **ETag**.
4. **PUT** the same path with the certificate material.
5. Poll the task until it succeeds or fails.

## Endpoint details that shape the code

**The update is conditional.** Without an `If-Match` header the server answers **HTTP 428**
(Precondition Required); with a stale ETag it answers **HTTP 412** (Precondition Failed). That is why
every push begins with a GET it otherwise has no use for.

**`NTNX-Request-Id`** is a required header and acts as an idempotence token, so a request can be
retried safely after a network error. The executor sends a fresh UUID per attempt.

**The payload is Base64**, not multipart: `privateKey`, `publicCertificate` and `caChain` each carry
the Base64-encoded PEM, plus a required `privateKeyAlgorithm` (`RSA_2048`, matching the key Certbot
issues). No `passphrase` is sent — Certbot writes an unencrypted private key, so there is nothing to
decrypt.

**The update is asynchronous.** A successful call returns **HTTP 202** with a task reference, not a
result. The executor polls the `Location` response header when present; not every Prism Central
sends one, so it falls back to `data.extId` from the body and builds the URL itself. Task ids look
like `QmFzZTY0RW5jb2RlZA==:330eb767-…` — the colon and padding must be percent-encoded or the path
is cut short. The `prism` namespace version moves independently of `clustermgmt`, so it probes
`v4.3 → v4.2 → v4.1` and remembers what answered. Nothing below v4.1 is tried: these endpoints did
not exist before that.

## Rate limits

| Endpoint | Documented limit | Enforced in the executor |
|----------|------------------|--------------------------|
| Update SSL Certificate (PUT) | 1 per minute | 65 s between calls |
| Get SSL Certificate (GET) | 5 per minute | 13 s between calls |

The limits apply regardless of cluster size. The executor throttles **per Prism Central**, not per
cluster: the documentation does not say whether the limit counts per resource, per endpoint or per
account, and under-throttling costs a failed renewal while over-throttling costs seconds in a job
that runs monthly. Different Prism Centrals do not block each other.

If a `429` still comes back — the limit is enforced server-side and other clients share it — the
executor waits out `Retry-After` and retries once, reusing the same `NTNX-Request-Id` so the
idempotence token prevents a double apply.
