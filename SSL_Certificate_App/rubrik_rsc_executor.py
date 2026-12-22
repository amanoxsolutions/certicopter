# Standard library imports
import logging
import logging.config

# Local imports
import rsc_client
from certbot_utils import *
from certificatemanager_abc import CertificateManager

# Load logging configuration
logging.config.fileConfig("logging.ini")
logger = logging.getLogger("rubrik_rsc")

### RSC-based manager for a Rubrik appliance's own web server (TLS) certificate. ###
# Replaces the CDM-REST rubrik_executor for deployments managed through Rubrik Security Cloud.
# Flow: issue a Let's Encrypt certificate for the appliance's FQDN, import it into the RSC global
# certificate store (addGlobalCertificate), then set it as the cluster's web server certificate
# (setWebSignedCertificate).
#
# RSC credentials come from the global RSC_* environment variables (see rsc_client). Per instance
# we only need the appliance FQDN and the RSC cluster UUID.

ADD_GLOBAL_CERTIFICATE = """
mutation AddGlobalCertificateMutation($input: AddGlobalCertificateInput!) {
  addGlobalCertificate(input: $input) {
    certificate {
      certificateId
      certificateFid
      clusters { clusterUuid name cdmCertUuid }
    }
    clusterErrors { clusterUuid error isTimedOut }
  }
}
"""

SET_WEB_SIGNED_CERTIFICATE = """
mutation SetWebSignedCertificateMutation($input: SetWebSignedCertificateInput!) {
  setWebSignedCertificate(input: $input) {
    status
    error { message }
  }
}
"""

DELETE_GLOBAL_CERTIFICATE = """
mutation DeleteCertV2Mutation($input: DeleteGlobalCertificateInput!) {
  deleteGlobalCertificate(input: $input) {
    clusterUuids
    clusterErrors { clusterUuid error isTimedOut }
  }
}
"""

GLOBAL_CERTIFICATE_LIST = """
query GlobalCertificateListQuery($first: Int, $input: GlobalCertificatesQueryInput!) {
  globalCertificates(input: $input, first: $first) {
    edges {
      node {
        certificateId
        certificateFid
        name
      }
    }
  }
}
"""

CLUSTER_LIST = """
query ClusterListQuery($sortBy: ClusterSortByEnum, $sortOrder: SortOrder, $filter: ClusterFilterInput) {
  clusterList: clusterConnection(sortBy: $sortBy, sortOrder: $sortOrder, filter: $filter) {
    nodes { id name type }
  }
}
"""

# Prefix used to name (and later recognise/clean up) the certificates Certicopter creates.
CERT_NAME_PREFIX = "certicopter-"


class RubrikRscCertificateManager(CertificateManager):

    @staticmethod
    def get_required_parameters():
        return ["domain", "cluster_name"]

    def __init__(self, domain, cluster_name):
        self.domain = domain
        # RSC cluster name of the Rubrik appliance (e.g. "rb11"). The cluster UUID is resolved at
        # runtime via ClusterListQuery, so no hardcoded IDs are needed in the config.
        self.cluster_name = cluster_name
        logger.debug(f"Rubrik RSC cluster name: {self.cluster_name}")

    def resolve_cluster_uuid(self, client):
        result = client.run("ClusterListQuery", CLUSTER_LIST, {"sortBy": "ClusterName", "sortOrder": "ASC"})
        nodes = result.get("clusterList", {}).get("nodes", [])
        for node in nodes:
            if node.get("name") == self.cluster_name:
                return node.get("id")
        raise RuntimeError(f"Rubrik cluster '{self.cluster_name}' not found via ClusterListQuery")

    ### Logic how to renew the web server certificate for a Rubrik appliance via RSC ###

    def execute_certificate_renewal(self):

        try:
            # Get the SSL certificate from Let's Encrypt with Certbot
            create_instance_certificate(domain=self.domain, key_type="rsa", additional_domains=self.additional_domains)

            # The appliance's web certificate needs the full chain plus the private key
            fullChain_path, key_path = certificate_paths(
                domain=self.domain,
                requested_paths=["fullChain_path", "key_path"]
            )
            loaded_files = load_certificate_files("text", fullChain_path=fullChain_path, key_path=key_path)

            self.post_new_certificate(
                certificate_pem=loaded_files.get("fullChain_path"),
                private_key_pem=loaded_files.get("key_path")
            )

        except Exception as e:
            logger.error(f"Unexpected error happened for {self.domain}. Error message: {e}")
            raise

    ### Different tasks are handled by the below functions that are needed for the execute function ###

    def post_new_certificate(self, certificate_pem, private_key_pem):
        client = rsc_client.from_env()

        # Resolve the appliance's cluster UUID from its name (no hardcoded IDs)
        cluster_uuid = self.resolve_cluster_uuid(client)
        logger.debug(f"Resolved cluster '{self.cluster_name}' to UUID {cluster_uuid}")

        # Distinctive, unique name so we can later recognise and clean up our own old certificates.
        certificate_name = f"{CERT_NAME_PREFIX}{generate_certificate_name(domain=self.domain)}"

        # Import the new certificate into the RSC global certificate store
        add_variables = {
            "input": {
                "name": certificate_name,
                "certificate": certificate_pem,
                "privateKey": private_key_pem,
                "clusters": [{"clusterUuid": cluster_uuid, "isTrusted": False}]
            }
        }
        add_result = client.run("AddGlobalCertificateMutation", ADD_GLOBAL_CERTIFICATE, add_variables)

        certificate = add_result.get("addGlobalCertificate", {}).get("certificate", {}) or {}
        logger.info(f"addGlobalCertificate certificate object for {self.domain}: {certificate}")

        certificate_fid = certificate.get("certificateFid")

        # setWebSignedCertificate operates on the CDM cluster and expects the *cluster-scoped* cert id
        # (cdmCertUuid), NOT the global certificateFid. Pick the cdmCertUuid for our cluster.
        cdm_cert_uuid = None
        for cluster in certificate.get("clusters", []) or []:
            if cluster.get("clusterUuid") == cluster_uuid:
                cdm_cert_uuid = cluster.get("cdmCertUuid")
                break

        assign_id = cdm_cert_uuid or certificate_fid
        if not assign_id:
            logger.error(f"Import returned neither cdmCertUuid nor certificateFid for {self.domain}. Response:\n{add_result}")
            raise RuntimeError(f"addGlobalCertificate failed for {self.domain}")
        logger.info(f"Assign id for {self.domain}: {assign_id} (cdmCertUuid={cdm_cert_uuid}, certificateFid={certificate_fid})")

        # Assign the imported certificate as the cluster's web server certificate
        set_variables = {
            "input": {
                "id": cluster_uuid,
                "certificatePayload": {"certificateId": assign_id}
            }
        }
        logger.info(f"Assigning certificate {assign_id} as web certificate for cluster {cluster_uuid}")
        set_result = client.run("SetWebSignedCertificateMutation", SET_WEB_SIGNED_CERTIFICATE, set_variables)

        set_payload = set_result.get("setWebSignedCertificate", {}) or {}
        logger.info(f"setWebSignedCertificate response for {self.domain}: {set_payload}")

        error = set_payload.get("error")
        if error:
            logger.error(f"Couldn't assign the web certificate for {self.domain}. Error: {error}")
            raise RuntimeError(f"setWebSignedCertificate failed for {self.domain}")

        status = set_payload.get("status")
        logger.info(f"Web server certificate assigned for {self.domain} (status: {status})")

        # Best-effort cleanup: delete our previously created certificates (now unused after the swap)
        self.cleanup_old_certificates(client, keep_certificate_fid=certificate_fid)

    def cleanup_old_certificates(self, client, keep_certificate_fid):
        # Find Certicopter-created certificates (by our name prefix) and delete the stale ones.
        # Runs after the new certificate is assigned, so the in-use certificate is never deleted.
        name_prefix = f"{CERT_NAME_PREFIX}{self.domain}_"

        list_variables = {
            "first": 100,
            "input": {
                "searchText": name_prefix,
                "clusterIds": [],
                "statuses": None,
                "isTrustedAny": False,
                "renewalStatuses": [],
                "isCa": False,
                "isRubrikManaged": False,
                "issuerTypes": [],
                "cdmUsages": None,
                "keyTypes": None,
                "rscUsages": None,
                "usageLocations": None
            }
        }

        try:
            list_result = client.run("GlobalCertificateListQuery", GLOBAL_CERTIFICATE_LIST, list_variables)
        except Exception as e:
            logger.warning(f"Could not list certificates for cleanup ({self.domain}): {e}")
            return

        edges = list_result.get("globalCertificates", {}).get("edges", [])
        for edge in edges:
            node = edge.get("node", {})
            name = node.get("name", "")
            old_certificate_fid = node.get("certificateFid")

            # Only touch our own certificates, and never the one we just assigned.
            if not old_certificate_fid or old_certificate_fid == keep_certificate_fid or not name.startswith(name_prefix):
                continue

            try:
                client.run("DeleteCertV2Mutation", DELETE_GLOBAL_CERTIFICATE, {"input": {"certificateId": old_certificate_fid}})
                logger.info(f"Deleted old certificate {name} ({old_certificate_fid})")
            except Exception as e:
                logger.warning(f"Could not delete old certificate {name} ({old_certificate_fid}): {e}")
