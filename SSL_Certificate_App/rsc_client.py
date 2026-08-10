# Standard library imports
import logging
import logging.config
import os

# Third party imports
import requests

# Load logging configuration
logging.config.fileConfig("logging.ini")
logger = logging.getLogger("rsc_client")

### Minimal client for the Rubrik Security Cloud (RSC) GraphQL API. ###
# RSC is a SaaS GraphQL API (not the on-prem CDM REST API). Authentication uses an RSC
# *service account*: the downloaded JSON gives a client_id, client_secret and an
# access_token_uri. We exchange those for a bearer token and send it on every GraphQL call.
#
# Required environment variables (global, shared by all RSC operations - not per instance):
#   RSC_CLIENT_ID          - service account client id
#   RSC_CLIENT_SECRET      - service account client secret
#   RSC_ACCESS_TOKEN_URI   - "access_token_uri" from the service account JSON
#   RSC_GRAPHQL_URL        - e.g. https://<tenant>.my.rubrik.com/api/graphql

class RSCClient:

    def __init__(self, client_id, client_secret, access_token_uri, graphql_url):
        self.client_id = client_id
        self.client_secret = client_secret
        self.access_token_uri = access_token_uri
        self.graphql_url = graphql_url
        self._access_token = None

    def _get_access_token(self):
        # Exchange the service account credentials for a short lived bearer token.
        if self._access_token:
            return self._access_token

        response = requests.post(
            self.access_token_uri,
            json={"client_id": self.client_id, "client_secret": self.client_secret},
            headers={"Content-Type": "application/json"}
        )

        if response.status_code != 200:
            logger.error(f"Couldn't obtain an RSC access token. Response:\n{response.text}")
            raise RuntimeError("RSC authentication failed")

        self._access_token = response.json().get("access_token")
        if not self._access_token:
            logger.error(f"RSC token response did not contain an access_token:\n{response.text}")
            raise RuntimeError("RSC authentication returned no token")

        logger.debug("Obtained RSC access token")
        return self._access_token

    def run(self, operation_name, query, variables):
        # Execute a GraphQL query/mutation and return the "data" object.
        token = self._get_access_token()

        response = requests.post(
            self.graphql_url,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json"
            },
            json={"operationName": operation_name, "query": query, "variables": variables}
        )

        if response.status_code != 200:
            logger.error(f"RSC call {operation_name} failed with HTTP {response.status_code}:\n{response.text}")
            raise RuntimeError(f"RSC call {operation_name} failed")

        payload = response.json()

        # GraphQL returns HTTP 200 even for logical errors - they live in the "errors" array.
        if payload.get("errors"):
            logger.error(f"RSC call {operation_name} returned errors:\n{payload['errors']}")
            raise RuntimeError(f"RSC call {operation_name} returned errors")

        logger.debug(f"RSC call {operation_name} succeeded")
        return payload.get("data", {})


def from_env():
    # Build an RSCClient from the global RSC_* environment variables.
    required = ["RSC_CLIENT_ID", "RSC_CLIENT_SECRET", "RSC_ACCESS_TOKEN_URI", "RSC_GRAPHQL_URL"]
    missing = [name for name in required if not os.getenv(name)]
    if missing:
        raise ValueError(f"Missing required RSC environment variables: {', '.join(missing)}")

    return RSCClient(
        client_id=os.getenv("RSC_CLIENT_ID"),
        client_secret=os.getenv("RSC_CLIENT_SECRET"),
        access_token_uri=os.getenv("RSC_ACCESS_TOKEN_URI"),
        graphql_url=os.getenv("RSC_GRAPHQL_URL")
    )
