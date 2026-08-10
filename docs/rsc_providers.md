# Rubrik Security Cloud (RSC) Providers

Two providers talk to **Rubrik Security Cloud** (RSC, formerly Polaris) via its **GraphQL** API
(`https://<tenant>.my.rubrik.com/api/graphql`) instead of a per-appliance REST API:

- **`rubrik_rsc`** — renews a Rubrik **appliance's own web server certificate** (replaces the archived
  CDM-REST `rubrik` provider).
- **`nutanix_rsc`** — pushes an **already-issued Prism Central certificate** into the Rubrik Nutanix
  data source, so Rubrik keeps trusting the Prism Central it backs up.

Shared GraphQL client: `SSL_Certificate_App/rsc_client.py`.

## Authentication (shared, global)

RSC uses a **service account**. Create one in RSC → *Settings → Users & Access → Service Accounts*,
assign a role that can manage Nutanix data sources + cluster/global certificates, and download the JSON.
`rsc_client.from_env()` reads these **global** env vars (not per instance):

| Env var | From the service account JSON |
|---------|-------------------------------|
| `RSC_CLIENT_ID` | `client_id` |
| `RSC_CLIENT_SECRET` | `client_secret` |
| `RSC_ACCESS_TOKEN_URI` | `access_token_uri` |
| `RSC_GRAPHQL_URL` | `https://<tenant>.my.rubrik.com/api/graphql` |

`rsc_client.run(operation_name, query, variables)` exchanges the credentials for a bearer token and
POSTs the GraphQL request. GraphQL returns HTTP 200 even for logical errors, so `run()` also checks the
`errors` array and raises on it. `setup.sh` appends these four placeholders to the env template
automatically when a `_rsc` provider is selected.

## `rubrik_rsc` — Rubrik appliance web certificate

**Config (per instance):** `RUBRIK_RSC_SYSTEM_<n>_DOMAIN` (the appliance FQDN, e.g. `rb11.example.ch`),
`RUBRIK_RSC_SYSTEM_<n>_CLUSTER_NAME` (the RSC cluster name, e.g. `rb11`). No hardcoded UUIDs.

**Flow** (`rubrik_rsc_executor.py`):
1. Issue a Let's Encrypt certificate for the appliance FQDN (RSA), load full chain + private key.
2. `ClusterListQuery` → resolve the cluster **name → UUID**.
3. `addGlobalCertificate` (name `certicopter-<domain>_<timestamp>`, certificate + `privateKey`,
   scoped to the cluster UUID).
4. `setWebSignedCertificate` → assign the imported cert as the cluster's web certificate.
5. Cleanup: `GlobalCertificateListQuery` → `deleteGlobalCertificate` for our previous certs.

**Identifier quirks (important, learned the hard way):**
- `addGlobalCertificate` returns a numeric `certificateId` (e.g. `6`) **and** a `certificateFid`
  (UUID) **and** per-cluster `clusters[].cdmCertUuid`.
- `setWebSignedCertificate.input.certificatePayload.certificateId` actually wants the **cluster-scoped
  `cdmCertUuid`** — passing the numeric id or the global `certificateFid` fails with
  `INVALID_ARGUMENT: fid ... does not exist`.
- `deleteGlobalCertificate.input.certificateId` wants the **`certificateFid`** (UUID), not the numeric id.
- `setWebSignedCertificate.input.id` is the **cluster UUID** (from `ClusterListQuery`).

**Cleanup safety:** only certs whose name starts with `certicopter-<domain>_` are deleted, and never
the one just assigned (compared by `certificateFid`). Runs after the assign, so the active cert is never
deleted.

## `nutanix_rsc` — Prism Central certificate into Rubrik

**This provider does NOT issue or install a certificate.** The Prism Central certificate is issued and
installed by the regular **`nutanix`** provider (same domain), which runs earlier in the same execution.
`nutanix_rsc` only reads that certificate from disk and pushes it to Rubrik. → The Prism Central must be
configured under **both** `nutanix` (issues + installs) and `nutanix_rsc` (pushes). Reusing avoids a
second issuance (rate limits).

**Config (per instance):** `NUTANIX_RSC_SYSTEM_<n>_DOMAIN` (Prism Central FQDN),
`NUTANIX_RSC_SYSTEM_<n>_USERNAME`, `NUTANIX_RSC_SYSTEM_<n>_PASSWORD` (PC admin). Everything else is
resolved at runtime — no hardcoded IDs.

**Flow** (`nutanix_rsc_executor.py`):
1. Read the leaf `cert.pem` for the domain from disk (issued by the `nutanix` run). If missing → clear
   error telling you to configure a `nutanix` instance for the same domain.
2. `NutanixTopLevelDescendantsQuery` (typeFilter `NUTANIX_PRISM_CENTRAL`) → resolve the PC
   **hostname → `fid`** (node `id`).
3. `GetNutanixClusterUnderMultiPrismCentralQuery` → for each Prism Element under the PC, read
   `nutanixClusterId` (node `id`) and `cdmClusterId` (node `cluster.id`) — i.e. the existing
   PE→Rubrik-CDM mapping already stored in Rubrik.
4. `updateMultiClusterPc` with `caCerts` = the new leaf, `fid`, PC hostname/credentials, and the
   `prismElementCdmTuple` from step 3.

**Assumptions (match the observed environment):** the Prism Central credentials are reused for every
Prism Element (no per-cluster credentials), and the existing PE→CDM mapping is preserved (Rubrik does
not allow changing it). If a PE ever needs different credentials, extend the tuple building.

## setup.sh behaviour

- Providers are ordered so **`nutanix` is asked before `nutanix_rsc`**, and `nutanix_rsc` is **only
  offered when at least one `nutanix` instance was configured** (it depends on a Nutanix cert existing).
- When any `_rsc` provider is chosen, the global `RSC_*` credential block is appended to the env template
  once.
- Each provider prompt is preceded by a one-line description (`describe_provider`).

## GraphQL operations used

| Operation | Type | Where |
|-----------|------|-------|
| `ClusterListQuery` | query | `rubrik_rsc` (name → cluster UUID) |
| `AddGlobalCertificateMutation` | mutation | `rubrik_rsc` (import cert+key) |
| `SetWebSignedCertificateMutation` | mutation | `rubrik_rsc` (assign web cert) |
| `GlobalCertificateListQuery` | query | `rubrik_rsc` (find old certs) |
| `DeleteCertV2Mutation` (`deleteGlobalCertificate`) | mutation | `rubrik_rsc` (cleanup) |
| `NutanixTopLevelDescendantsQuery` | query | `nutanix_rsc` (PC hostname → fid) |
| `GetNutanixClusterUnderMultiPrismCentralQuery` | query | `nutanix_rsc` (PE → CDM mapping) |
| `UpdateMultiNutanixPrismCentralMutation` (`updateMultiClusterPc`) | mutation | `nutanix_rsc` (push cert) |

## Troubleshooting

- **`INVALID_ARGUMENT: fid <x> ... CertificatePayload.CertificateId ... does not exist`** — wrong
  identifier for `setWebSignedCertificate`. It must be the cluster-scoped `cdmCertUuid` from the
  `addGlobalCertificate` response (`clusters[].cdmCertUuid`), not the numeric id or `certificateFid`.
- **`Rubrik cluster '<name>' not found via ClusterListQuery`** — `CLUSTER_NAME` doesn't match the RSC
  display name exactly.
- **`No certificate found on disk for Prism Central <domain>`** (`nutanix_rsc`) — the domain isn't
  configured as a `nutanix` instance, so no cert was issued before the push. Add it under `nutanix`.
- **`Prism Central '<domain>' not found via NutanixTopLevelDescendantsQuery`** — the `DOMAIN` doesn't
  match the Prism Central's hostname/name in RSC.
- **GraphQL schema drift:** if a mutation/field is rejected, re-capture the exact request from the RSC
  web UI (browser DevTools → Network → `graphql` calls → Payload) and update the query constant.
