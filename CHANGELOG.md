# Changelog

Notable changes per merge, newest first. Entries state what changed and, where the change is
breaking, what has to be done about it. The reasoning behind a provider's design lives in its page
under `docs/`, not here.

Categories: **Added**, **Changed**, **Fixed**, **Security**, **Breaking**.

## Unreleased — provider hardening

### Breaking

- **Nutanix now uses the v4 `clustermgmt` API and authenticates with an IAM API key.** The fields
  `username` and `password` are gone; `api_key` is required, `prism_central` and `cluster_ext_id`
  are new. Re-run `setup.sh` to regenerate `config.json`, then fill the new variables. Requires
  **Prism Central 2025.2 / Prism Element 7.3** or newer — older versions answer HTTP 404. See
  [docs/nutanix_provider.md](docs/nutanix_provider.md).
- **Palo Alto no longer generates an API key from a username and password.** The `password` field is
  gone and `api_token` is required; mint the key once with a `type=keygen` call. `username` remains
  but is no longer a credential — it names the admin so the commit can be scoped to them. See
  [docs/paloalto_provider.md](docs/paloalto_provider.md).

### Security

- **TLS certificates of target systems are now verified.** Previously every provider passed
  `verify=False` — except for two of Palo Alto's seven calls, which had no `verify` argument at all
  and therefore did verify, so the import failed on a firewall without a trusted certificate with an
  error that looked like a network problem. A system that does not serve a trusted certificate yet
  will now fail; set `CERTICOPTER_INSECURE_BOOTSTRAP=<provider>` for that run until Certicopter has
  installed one.
- **Palo Alto commits are scoped to their own administrator** when `username` is set. A plain
  `<commit/>` promoted the entire candidate configuration, including unfinished changes left behind
  by other administrators. Without `username` the full commit still happens, but is logged as a
  warning.
- Credentials are no longer written to the log by `execute_test` — the Nutanix executor logged the
  username and password, the Palo Alto executor the API key.

### Added

- `CERTICOPTER_SKIP_CONNECTION_CHECK` skips the reachability check, so issuance can be validated
  from a host that cannot reach the target system.
- `EXTRA_PIP_PACKAGES` build argument injects the Certbot DNS plugin at build time, leaving
  `requirements.txt` generic.
- Provider documentation for Nutanix and Palo Alto; a *Runtime switches* section in the README.

### Changed

- The container image is built in two stages on a digest-pinned `python:3.13-slim` base and runs
  rootless under an arbitrary UID in group 0, so it needs no custom SCC on restricted platforms.
  Roughly 233 MB instead of about 1 GB.
- Nutanix calls are throttled to the documented rate limits (1 update/min, 5 reads/min per Prism
  Central) and a `429` is retried once, honouring `Retry-After`.
- The target cluster (Nutanix) and the API token (Palo Alto) are validated **before** a certificate
  is issued. Both previously failed only at the push, wasting a certificate against the Let's
  Encrypt rate limit.
- The reachability check now tests the host that is actually contacted. For Nutanix v4 that is Prism
  Central, not the cluster the certificate is for.

### Fixed

- Palo Alto wrote the encrypted private key to the system `/etc/letsencrypt`, which is not writable
  under an arbitrary UID. It now uses the configured certificate folder.
