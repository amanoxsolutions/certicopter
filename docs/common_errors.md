# Common Errors and Solutions

## Authentication Issues
- **Problem**: Authentication failures when accessing services or APIs (401 error code)
- **Common Causes**:
  - Invalid or expired credentials
  - Missing or wrong environment variables
  - Incorrect API keys
- **Solutions**:
  - Verify credentials in `.env` or configuration files
  - Check if API keys are properly set
  - Ensure environment variables are loaded correctly
  - Check if the provided user has all necessary rights

## Overissued Certificates
- **Problem**: "Overissued" error when trying to solve certificate problems: 
    ```
    An unexpected error occurred:
    There were too many requests of a given type :: Error creating new cert :: Too many certificates already issued for: mydomain.com
    ```
- **Common Causes**:
  - Too many certificate requests in a short time
- **Solutions**:
  - Wait for rate limit reset before retrying
  - Add an additional domain for the issuance in the certbot command
  - If you are testing an instance implement the '--test-cert' flag so you don't run out of available certificate generations

## Networking and API Issues
- **Problem**: Blocked traffic or failed API calls
- **Common Causes**:
  - Firewall rules blocking outbound traffic
  - Network connectivity issues
  - API endpoint unavailability
- **Solutions**:
  - Verify firewall rules and network policies
  - Check API endpoint status
  - Ensure proper network configuration
  - Test connectivity to required endpoints

## Shell Variable Issues
- **Problem**: `$_` in shell scripts causing unexpected behavior
- **Common Causes**:
  - `$_` is part of a credential used in the environment variables
- **Solutions**:
  - Test script in different environments
  - Maybe adapt quotes from `" "` to `' '` or without any quotes (depending on how the environment variables get resolved)

## TLS verification
- **Problem**: `SSLError` / `CERTIFICATE_VERIFY_FAILED` when contacting a target system.
  - **Cause**: Certicopter verifies the target's certificate, and that system does not serve a
    trusted one yet — typical before the first run, or after a certificate lapsed.
  - **Solution**: set `CERTICOPTER_INSECURE_BOOTSTRAP=<provider>` for that run. Remove it once
    Certicopter has installed a certificate.

## Nutanix (`nutanix` provider)
See `docs/nutanix_provider.md` for the full guide.

- **Problem**: HTTP 404 on the SSL-certificate endpoints.
  - **Cause**: Prism Central older than 2025.2 / Prism Element older than 7.3 — the v4 endpoints do
    not exist there. It looks like a wrong path, but it is a version problem.
- **Problem**: HTTP 401 with `AUTHENTICATION_REQUIRED` / `Intent Gateway Login Required`.
  - **Cause**: the call reached a managed Prism Element, which does not know the IAM service account.
  - **Solution**: set `PRISM_CENTRAL` for that instance — every v4 call has to go to Prism Central.
- **Problem**: `Nutanix cluster UUID could not be resolved`.
  - **Cause**: no cluster matched the domain, or several did.
  - **Solution**: set `CLUSTER_EXT_ID` explicitly. The error lists every cluster it saw as
    `name=uuid`, so the right one can be copied from the log.
- **Problem**: HTTP 429.
  - **Cause**: the documented rate limits (1 update, 5 reads per minute) are enforced server-side and
    shared with other clients.

## Palo Alto Networks (`paloalto` provider)
See `docs/paloalto_provider.md` for the full guide.

- **Problem**: `API Error: Invalid Credential` (403).
  - **Cause**: the API key is not accepted — often it was invalidated (password change, account
    deletion, the API Key Certificate being introduced), or the value carries **quotes** from the
    `.env` file and they end up in the request.
  - **Solution**: mint a new key with `type=keygen` and store it without quotes.
- **Problem**: A new certificate is imported but the firewall keeps serving the old one.
  - **Cause**: no `ssl-tls-service-profile` referenced a certificate whose name starts with the
    domain, so there was nothing to repoint. Logged as a warning, not an error.
  - **Solution**: bind the profile to a certificate named after the domain once, by hand.

## Windows RDS (`rds` provider)
See `docs/rds_provider.md` for the full guide. Most common failures:

- **Problem**: `The RD Connection Broker server is not available.`
  - **Cause**: the WinRM double-hop — `Set-RDCertificate` cannot delegate credentials to its second hop.
  - **Solution**: use CredSSP (the `rds` executor does, just-in-time) **and** a **domain** account. Plain NTLM or a local admin account triggers this.
- **Problem**: `A Remote Desktop Services deployment does not exist on <fqdn>.`
  - **Cause**: connected as a **local** account (not recognized by the deployment), or the wrong `-ConnectionBroker` FQDN.
  - **Solution**: use a domain account and the exact broker FQDN (`[System.Net.Dns]::GetHostByName($env:computerName).HostName` on the broker).
- **Problem**: The renewal fails but the log only shows the generic `renew_system_certificates` error, no detail.
  - **Cause**: the executor's logger was not registered in `logging.ini` and got silenced by `fileConfig`.
  - **Solution**: add the logger to `logging.ini` (`[loggers] keys=…` + a `[logger_<name>]` section).
- **Problem**: Certicopter is skipped with a ping/ICMP warning.
  - **Cause**: ICMP blocked to the RDS server.
  - **Solution**: `check_instance_connection` already falls back to a TCP check on 5985 — ensure that port is reachable from the Certicopter host.

## Rubrik Security Cloud (`rubrik_rsc` / `nutanix_rsc`)
See `docs/rsc_providers.md` for the full guide.

- **Problem**: `INVALID_ARGUMENT: fid <x> ... CertificatePayload.CertificateId ... does not exist`
  - **Cause**: wrong identifier passed to `setWebSignedCertificate`.
  - **Solution**: use the cluster-scoped `cdmCertUuid` from the `addGlobalCertificate` response (`clusters[].cdmCertUuid`) — not the numeric `certificateId` nor the global `certificateFid`.
- **Problem**: `Rubrik cluster '<name>' not found via ClusterListQuery`
  - **Cause**: `RUBRIK_RSC_SYSTEM_n_CLUSTER_NAME` doesn't match the RSC display name.
  - **Solution**: use the exact cluster name shown in RSC (Cluster Settings / cluster list).
- **Problem**: `No certificate found on disk for Prism Central <domain>` (`nutanix_rsc`)
  - **Cause**: the Prism Central domain isn't configured as a `nutanix` instance, so no certificate was issued before the Rubrik push.
  - **Solution**: configure the same domain under `nutanix` (issues + installs) as well as `nutanix_rsc` (pushes).
- **Problem**: RSC calls fail with authentication errors.
  - **Cause**: missing/incorrect global `RSC_*` env vars.
  - **Solution**: fill `RSC_CLIENT_ID` / `RSC_CLIENT_SECRET` / `RSC_ACCESS_TOKEN_URI` / `RSC_GRAPHQL_URL` from the RSC service account JSON.

## VAMax loadbalancer — old-certificate cleanup
- **Problem**: Old certificates are never deleted (and/or the run seemed to loop).
  - **Common Causes**:
    - Wrong `get_ssl.php` path returning HTTP 404 (the enumeration endpoint is `/lbadmin/config/ajax/get_ssl.php`).
    - The confirm step needs a token `t` (parsed from the `action=remove` response; falls back to a timestamp).
  - **Solution**: fixed in `vamax_executor.py` — enumeration terminates robustly (no infinite loop), and all Certicopter-created old certs (name pattern `domain_DD-MM-YYYY_HH-MM-SS`, excluding the just-installed one) are batch-deleted. Manually uploaded / service certificates are never touched.