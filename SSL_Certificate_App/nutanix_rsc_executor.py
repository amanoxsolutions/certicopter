# Standard library imports
import logging
import logging.config

# Local imports
import rsc_client
from certbot_utils import *
from certificatemanager_abc import CertificateManager

# Load logging configuration
logging.config.fileConfig("logging.ini")
logger = logging.getLogger("nutanix_rsc")

### Manager that propagates an already-issued Prism Central certificate to Rubrik (RSC). ###
# IMPORTANT: this manager does NOT issue or install a certificate. The certificate for the Prism
# Central is issued and installed by the regular 'nutanix' provider (same domain), which runs
# earlier in the same execution. This manager only READS that certificate from disk and pushes it
# to the Rubrik Nutanix data source via updateMultiClusterPc, so backup/sync keeps trusting it.
#
# Requirement: a 'nutanix' instance for the SAME domain must be configured (and run) before this,
# otherwise no certificate is on disk to push.
#
# Everything except the Prism Central hostname + credentials is resolved at runtime (no hardcoded
# IDs): the Prism Central fid and the existing Prism-Element -> Rubrik-CDM mapping are read from RSC.
# The Prism Central credentials are reused for every Prism Element (no per-cluster credentials).

NUTANIX_TOP_LEVEL_DESCENDANTS = """
query NutanixTopLevelDescendantsQuery($first: Int!, $filter: [Filter!]!, $typeFilter: [HierarchyObjectTypeEnum!]) {
  nutanixTopLevelDescendants(filter: $filter, first: $first, typeFilter: $typeFilter) {
    edges {
      node {
        name
        objectType
        id
        ... on NutanixPrismCentral {
          hostName
        }
      }
    }
  }
}
"""

GET_NUTANIX_CLUSTERS_UNDER_PC = """
query GetNutanixClusterUnderMultiPrismCentralQuery($id: UUID!, $first: Int, $filter: [Filter!]) {
  hierarchyObject(fid: $id) {
    ... on NutanixPrismCentral {
      nutanixClusters(first: $first, filter: $filter) {
        edges {
          node {
            ... on NutanixCluster {
              id
              name
              cluster { id }
            }
          }
        }
      }
    }
  }
}
"""

UPDATE_MULTI_CLUSTER_PC = """
mutation UpdateMultiNutanixPrismCentralMutation($input: UpdateMultiClusterPcInput!) {
  updateMultiClusterPc(input: $input) {
    connectionStatus { status }
  }
}
"""


class NutanixRscCertificateManager(CertificateManager):

    @staticmethod
    def get_required_parameters():
        return ["domain", "username", "password"]

    def __init__(self, domain, username, password):
        self.domain = domain
        self.username = username
        self.password = password
        logger.debug(f"Prism Central for RSC data source update: {self.domain}")

    def execute_certificate_renewal(self):
        try:
            # Reuse the certificate already issued + installed on this Prism Central by the 'nutanix'
            # provider (same domain, earlier in this run). caCerts is the Prism Central's leaf cert.
            cert_path, = certificate_paths(domain=self.domain, requested_paths=["cert_path"])
            loaded_files = load_certificate_files("text", cert_path=cert_path)
            ca_certs = loaded_files.get("cert_path")

            self.post_new_certificate(ca_certs=ca_certs)

        except FileNotFoundError:
            logger.error(f"No certificate found on disk for Prism Central {self.domain}. Configure a 'nutanix' instance for this same domain so the certificate is issued before nutanix_rsc runs.")
            raise
        except Exception as e:
            logger.error(f"Unexpected error happened for {self.domain}. Error message: {e}")
            raise

    ### Runtime resolution of the RSC ids (no hardcoded values) ###

    def resolve_prism_central_fid(self, client):
        variables = {
            "first": 100,
            "filter": [
                {"field": "IS_RELIC", "texts": ["false"]},
                {"field": "IS_REPLICATED", "texts": ["false"]}
            ],
            "typeFilter": ["NUTANIX_PRISM_CENTRAL"]
        }
        result = client.run("NutanixTopLevelDescendantsQuery", NUTANIX_TOP_LEVEL_DESCENDANTS, variables)
        edges = result.get("nutanixTopLevelDescendants", {}).get("edges", [])
        for edge in edges:
            node = edge.get("node", {})
            if node.get("hostName") == self.domain or node.get("name") == self.domain:
                return node.get("id")
        raise RuntimeError(f"Prism Central '{self.domain}' not found via NutanixTopLevelDescendantsQuery")

    def resolve_prism_element_tuple(self, client, fid):
        variables = {
            "id": fid,
            "first": 100,
            "filter": [{"field": "NUTANIX_SHOW_ONLY_STANDALONE_CLUSTERS", "texts": ["false"]}]
        }
        result = client.run("GetNutanixClusterUnderMultiPrismCentralQuery", GET_NUTANIX_CLUSTERS_UNDER_PC, variables)
        prism_central = result.get("hierarchyObject") or {}
        edges = prism_central.get("nutanixClusters", {}).get("edges", [])

        prism_element_tuple = []
        for edge in edges:
            node = edge.get("node", {})
            nutanix_cluster_id = node.get("id")
            cdm_cluster_id = (node.get("cluster") or {}).get("id")
            if not nutanix_cluster_id or not cdm_cluster_id:
                logger.warning(f"Skipping Prism Element without ids under {self.domain}: {node}")
                continue
            # Reuse the Prism Central credentials for every Prism Element (no per-cluster credentials)
            prism_element_tuple.append({
                "nutanixClusterId": nutanix_cluster_id,
                "cdmClusterId": cdm_cluster_id,
                "username": self.username,
                "password": self.password
            })

        if not prism_element_tuple:
            raise RuntimeError(f"No Prism Element clusters found under Prism Central '{self.domain}'")
        return prism_element_tuple

    def post_new_certificate(self, ca_certs):
        client = rsc_client.from_env()

        # Resolve the Prism Central fid and its existing Prism-Element -> Rubrik-CDM mapping
        fid = self.resolve_prism_central_fid(client)
        logger.debug(f"Resolved Prism Central '{self.domain}' to fid {fid}")
        prism_element_tuple = self.resolve_prism_element_tuple(client, fid)
        logger.debug(f"Resolved {len(prism_element_tuple)} Prism Element cluster(s) under {self.domain}")

        variables = {
            "input": {
                "fid": fid,
                "hostname": self.domain,
                "username": self.username,
                "password": self.password,
                "caCerts": ca_certs,
                "isDrEnabled": False,
                "prismElementCdmTuple": prism_element_tuple
            }
        }

        result = client.run("UpdateMultiNutanixPrismCentralMutation", UPDATE_MULTI_CLUSTER_PC, variables)
        status = result.get("updateMultiClusterPc", {}).get("connectionStatus", {}).get("status")
        logger.info(f"Rubrik Nutanix data source updated for {self.domain} (connection status: {status})")
