# Standard library imports
import base64
import logging
import logging.config
import time
import uuid
from urllib.parse import quote

# Third party imports
import requests

# Local imports
from certificatemanager_abc import CertificateManager
from certbot_utils import *

# Load logging configuration
logging.config.fileConfig("logging.ini")
logger = logging.getLogger("nutanix")

# Module level, so instances sharing a Prism Central throttle against each other.
_last_call_at = {}

# Documented limits: 1 update/min, 5 reads/min. Margins added - a 429 costs a whole renewal.
RATE_LIMIT_SECONDS = {"update": 65, "read": 13}

def rate_limit_gate(kind, scope):

    # Keyed per Prism Central - the docs do not say what the limit counts against.
    interval = RATE_LIMIT_SECONDS[kind]
    key = (kind, scope)
    last = _last_call_at.get(key)

    if last is not None:
        wait = interval - (time.monotonic() - last)
        if wait > 0:
            logger.info(f"Rate limit for {kind} on {scope}: waiting {wait:.0f}s before the next call")
            time.sleep(wait)

    _last_call_at[key] = time.monotonic()

### Creating the NutanixCertificateManager object for managing the renewal of the SSL certificate ###

class NutanixCertificateManager(CertificateManager):
    # v4 clustermgmt API; see docs/nutanix_provider.md for the rewrite, setup and limits.
    # Needs Prism Central 2025.2 / Prism Element 7.3 - older answers HTTP 404.
    API_PATH = "api/clustermgmt/v4.2/config/clusters"
    # Prism Central listens on 9440. (Nutanix Cloud products use 443 - not what this provider targets.)
    DEFAULT_PORT = 9440
    # Certbot issues with key_type="rsa", which is a 2048-bit key.
    PRIVATE_KEY_ALGORITHM = "RSA_2048"
    # The update is asynchronous (202 + task reference), so poll until the task completes.
    TASK_POLL_SECONDS = 5
    TASK_TIMEOUT_SECONDS = 180
    # Task API lives in the prism namespace, whose version moves independently. Probe newest first;
    # nothing below v4.1 exists for these endpoints.
    TASK_API_VERSIONS = ("v4.3", "v4.2", "v4.1")
    # Remembered once a version answers, so later instances skip the probing.
    _task_api_version = None

    # Static method to return what the provider specific requirements are regarding needed parameters for the certificate renewal process
    @staticmethod
    def get_required_parameters():
        # prism_central and cluster_ext_id may be left empty; see docs/nutanix_provider.md.
        return ["domain", "prism_central", "api_key", "cluster_ext_id"]

    def __init__(self, domain, prism_central=None, api_key=None, cluster_ext_id=None):
        # Every call goes to Prism Central; the certificate is issued for `domain`.
        self.domain = domain
        # Empty prism_central means the certificate is for Prism Central itself.
        self.prism_central = (prism_central or "").strip() or domain
        self.api_key = api_key or None
        self.cluster_ext_id = cluster_ext_id or None
        # The target cluster is never contacted directly - only this endpoint is.
        self.connection_host = self.prism_central
        # Verify the target's TLS certificate unless this provider is listed in
        # CERTICOPTER_INSECURE_BOOTSTRAP (see certbot_utils.tls_verify).
        self.tls_verify = tls_verify("nutanix")

        # API key only, on purpose - the endpoints would accept HTTP Basic too. Rationale in the docs.
        if not self.api_key:
            logger.error(f"No API key for {self.domain}. This provider authenticates with a v4 IAM API key only - create a service account, attach an API key to it, and set the API_KEY env var for this system.")
            raise ValueError("Missing Nutanix API key")

        self.base_url = f"https://{self.prism_central}:{self.DEFAULT_PORT}/{self.API_PATH}"
        logger.debug(f"Connection url: {self.base_url}")
        if self.prism_central != self.domain:
            logger.info(f"Certificate for {self.domain} will be installed through Prism Central {self.prism_central}")

        self.headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            # v4 IAM API keys are bound to a service account and travel in their own header.
            "X-Ntnx-Api-Key": self.api_key,
        }

    ### Logic how to renew a certificate for Nutanix instances ###
    def execute_test(self):
        # Never log the key itself.
        logger.info(f"Nutanix instance parameters: Domain {self.domain}, authenticating with an API key.")

    def execute_certificate_renewal(self):

        try:
            # Resolve first: a certificate that cannot be installed is wasted and counts against
            # the Let's Encrypt rate limit.
            cluster_ext_id = self.resolve_cluster_ext_id()

            # Get the SSL certificate from Let's Encrypt with Certbot
            create_instance_certificate(domain=self.domain, key_type="rsa")

            # Open necessary files
            key_path, cert_path, caChain_path = certificate_paths(domain=self.domain, requested_paths=["key_path", "cert_path", "caChain_path"])
            loaded_files = load_certificate_files(read_mode="binary", key_path=key_path, cert_path=cert_path, caChain_path=caChain_path)

            # Post the new certificate with the opened files
            self.post_new_certificate(
                key_file=loaded_files.get("key_path"),
                cert_file=loaded_files.get("cert_path"),
                caChain_file=loaded_files.get("caChain_path"),
                cluster_ext_id=cluster_ext_id,
            )

        except Exception as e:
            logger.error(f"Unexpected error happened for {self.domain}. Error message: {e}")
            raise

    ### Different tasks are handled by the below functions that are needed for the execute function ###

    def post_new_certificate(self, key_file, cert_file, caChain_file, cluster_ext_id=None):
        # Normally resolved before issuance by execute_certificate_renewal; resolved here only when
        # post_new_certificate is called on its own.
        cluster_ext_id = cluster_ext_id or self.resolve_cluster_ext_id()

        # The update is conditional: the server answers HTTP-428 without an If-Match, and HTTP-412 if the
        # ETag no longer matches. So read the current certificate first purely to obtain its ETag.
        _, etag = self.get_ssl_certificate(cluster_ext_id)
        if not etag:
            logger.error(f"No ETag returned for {self.domain}; the update would be rejected with HTTP 428.")
            raise RuntimeError("Nutanix SSL certificate update failed: missing ETag")

        payload = {
            # v4 takes the PEM material Base64-encoded, unlike the v1 multipart upload.
            "privateKey": base64.b64encode(key_file).decode(),
            "publicCertificate": base64.b64encode(cert_file).decode(),
            "caChain": base64.b64encode(caChain_file).decode(),
            "privateKeyAlgorithm": self.PRIVATE_KEY_ALGORITHM,
        }
        # No "passphrase": Certbot writes an unencrypted private key, so there is nothing to decrypt.

        headers = {
            **self.headers,
            "If-Match": etag,
            # Idempotence token - lets the request be retried safely after a network error.
            "NTNX-Request-Id": str(uuid.uuid4()),
        }

        rate_limit_gate("update", self.prism_central)
        post_certificate_response = requests.put(
            url=f"{self.base_url}/{cluster_ext_id}/ssl-certificate",
            json=payload,
            headers=headers,
            verify=self.tls_verify,
        )

        # The limit is enforced server-side and shared with other clients, so retry once.
        if post_certificate_response.status_code == 429:
            retry_after = int(post_certificate_response.headers.get("Retry-After") or RATE_LIMIT_SECONDS["update"])
            logger.warning(f"{self.prism_central} rate-limited the update for {self.domain}; retrying in {retry_after}s")
            time.sleep(retry_after)
            # Same NTNX-Request-Id on purpose: it is an idempotence token, so the retry cannot apply twice.
            post_certificate_response = requests.put(
                url=f"{self.base_url}/{cluster_ext_id}/ssl-certificate",
                json=payload,
                headers=headers,
                verify=self.tls_verify,
            )
            _last_call_at[("update", self.prism_central)] = time.monotonic()

        if post_certificate_response.status_code != 202:
            logger.error(f"Couldn't post the certificate to {self.domain}. HTTP {post_certificate_response.status_code}:\n{post_certificate_response.text}")
            raise RuntimeError(f"Nutanix certificate update failed (HTTP {post_certificate_response.status_code})")

        logger.debug("Posting new certificate was accepted")
        self.wait_for_task(post_certificate_response)

    def resolve_cluster_ext_id(self):
        # v4 addresses a cluster by UUID, whereas v1 only needed the host name.
        if self.cluster_ext_id:
            return self.cluster_ext_id

        clusters = self.list_clusters()

        # Case 1: the certificate is for Prism Central itself, so the target is the cluster carrying
        # the PRISM_CENTRAL function.
        if self.prism_central == self.domain:
            candidates = [
                cluster for cluster in clusters
                if "PRISM_CENTRAL" in ((cluster.get("config") or {}).get("clusterFunction") or [])
            ]
            if len(candidates) == 1:
                logger.info(f"Resolved cluster UUID for {self.domain} from the PRISM_CENTRAL cluster")
                return candidates[0].get("extId")

            # Talking to a Prism Element directly: the list holds just that one cluster.
            if len(clusters) == 1:
                logger.info(f"Resolved cluster UUID for {self.domain} from the only cluster on this endpoint")
                return clusters[0].get("extId")

            self.raise_unresolved(clusters, f"{len(candidates)} cluster(s) carry the PRISM_CENTRAL function")

        # Case 2: a managed cluster - identify it by name or FQDN, as you would by eye in the list.
        matches = [cluster for cluster in clusters if self.cluster_matches_domain(cluster)]

        if len(matches) == 1:
            matched = matches[0]
            logger.info(f"Resolved cluster UUID for {self.domain} by matching cluster '{matched.get('name')}' on {self.prism_central}")
            return matched.get("extId")

        self.raise_unresolved(clusters, f"{len(matches)} cluster(s) match '{self.domain}'")

    def cluster_matches_domain(self, cluster):
        # Name is the FQDN, name is its host label, or the FQDN appears somewhere under `network` -
        # searched rather than read from a fixed field, whose shape differs between versions.
        domain = self.domain.strip().lower()
        host_label = domain.split(".")[0]
        name = (cluster.get("name") or "").strip().lower()

        if name and name in (domain, host_label):
            return True

        return self.contains_value(cluster.get("network"), domain)

    @staticmethod
    def contains_value(node, needle):
        if isinstance(node, str):
            return node.strip().lower() == needle
        if isinstance(node, dict):
            return any(NutanixCertificateManager.contains_value(value, needle) for value in node.values())
        if isinstance(node, list):
            return any(NutanixCertificateManager.contains_value(value, needle) for value in node)
        return False

    def raise_unresolved(self, clusters, reason):
        # List what was found so the operator can pick a UUID instead of guessing at the error.
        available = ", ".join(f"{cluster.get('name')}={cluster.get('extId')}" for cluster in clusters) or "none"
        logger.error(
            f"Could not determine the cluster UUID for {self.domain} via {self.prism_central}: {reason}. "
            f"Set the CLUSTER_EXT_ID env var for this system - installing on the wrong cluster would replace "
            f"the wrong certificate. Clusters seen: {available}"
        )
        raise RuntimeError("Nutanix cluster UUID could not be resolved")

    def list_clusters(self):
        # Needs the "View Cluster" operation; setting cluster_ext_id avoids this call entirely.
        # $limit maxes out at 100, so a very large Prism Central can still paginate.
        response = requests.get(
            url=self.base_url,
            params={"$limit": 100},
            headers=self.headers,
            verify=self.tls_verify,
        )
        if response.status_code != 200:
            logger.error(f"Couldn't list clusters on {self.prism_central}. HTTP {response.status_code}:\n{response.text}")
            raise RuntimeError(f"Nutanix cluster lookup failed (HTTP {response.status_code})")

        body = response.json()
        clusters = body.get("data") or []

        # Do not silently resolve against a truncated list - the right cluster could be on page 2.
        total_available = (body.get("metadata") or {}).get("totalAvailableResults")
        if isinstance(total_available, int) and total_available > len(clusters):
            logger.error(
                f"{self.prism_central} reports {total_available} clusters but only {len(clusters)} were returned on the "
                f"first page. Set the CLUSTER_EXT_ID env var for this system explicitly."
            )
            raise RuntimeError("Nutanix cluster list is paginated - cannot resolve the UUID safely")

        return clusters

    def wait_for_task(self, accepted_response):
        # Preferred: the Location header on the 202. Not every Prism Central sends it, so fall back to
        # the task reference in the body and build the URL from it.
        task_url = accepted_response.headers.get("Location")

        if not task_url:
            try:
                task_ext_id = ((accepted_response.json().get("data")) or {}).get("extId")
            except ValueError:
                task_ext_id = None

            if not task_ext_id:
                logger.warning(f"Neither a Location header nor a task id on the 202 for {self.domain} - cannot confirm the update completed.")
                return

            task_url = self.find_task_url(task_ext_id)
            if not task_url:
                logger.warning(f"Could not reach the task API for {self.domain} (task {task_ext_id}) - cannot confirm the update completed.")
                return

        if task_url.startswith("/"):
            task_url = f"https://{self.prism_central}:{self.DEFAULT_PORT}{task_url}"

        deadline = time.time() + self.TASK_TIMEOUT_SECONDS
        while time.time() < deadline:
            task_response = requests.get(url=task_url, headers=self.headers, verify=self.tls_verify)
            if task_response.status_code != 200:
                logger.warning(f"Task poll for {self.domain} returned HTTP {task_response.status_code} - not confirming the result.")
                return

            status = ((task_response.json().get("data") or {}).get("status") or "").upper()
            if status in ("SUCCEEDED", "COMPLETED"):
                logger.debug(f"Certificate update task for {self.domain} finished: {status}")
                return
            if status in ("FAILED", "CANCELED"):
                logger.error(f"Certificate update task for {self.domain} ended as {status}:\n{task_response.text}")
                raise RuntimeError(f"Nutanix certificate update task {status}")

            time.sleep(self.TASK_POLL_SECONDS)

        logger.warning(f"Certificate update task for {self.domain} did not finish within {self.TASK_TIMEOUT_SECONDS}s - check Prism.")

    def find_task_url(self, task_ext_id):
        # Probe the prism versions rather than hardcoding one; the first to answer is remembered.
        # Task ids carry a colon and "==" padding - without encoding the path is cut at the colon.
        encoded_id = quote(task_ext_id, safe="")

        versions = [self._task_api_version] if self._task_api_version else self.TASK_API_VERSIONS
        for version in versions:
            url = f"https://{self.prism_central}:{self.DEFAULT_PORT}/api/prism/{version}/config/tasks/{encoded_id}"
            try:
                response = requests.get(url=url, headers=self.headers, verify=self.tls_verify)
            except requests.RequestException as e:
                logger.debug(f"Task API probe for prism {version} failed: {e}")
                continue

            if response.status_code == 200:
                NutanixCertificateManager._task_api_version = version
                return url

            logger.debug(f"Task API prism {version} answered HTTP {response.status_code}")

        return None

    ### Not used for renewal process but can be helpful for debugging ###

    def get_ssl_certificate(self, cluster_ext_id=None):
        # Returns (data, etag). The ETag is what the conditional update needs.
        cluster_ext_id = cluster_ext_id or self.resolve_cluster_ext_id()

        rate_limit_gate("read", self.prism_central)
        response = requests.get(
            url=f"{self.base_url}/{cluster_ext_id}/ssl-certificate",
            headers=self.headers,
            verify=self.tls_verify,
        )

        if response.status_code != 200:
            logger.error(f"Couldn't retrieve certificate information from {self.domain}. HTTP {response.status_code}:\n{response.text}")
            raise RuntimeError(f"Nutanix get-ssl-certificate failed (HTTP {response.status_code})")

        return response.json().get("data"), response.headers.get("ETag")
