# Standard library imports
import re
import logging
import logging.config
from datetime import datetime

# Third party imports
import requests
from requests.auth import HTTPBasicAuth
from bs4 import BeautifulSoup

# Local imports
from certbot_utils import *
from certificatemanager_abc import CertificateManager

# Load logging configuration
logging.config.fileConfig("logging.ini")
logger = logging.getLogger("vamax")

### Creating the VAMaxCertificateManager object for managing the renewal of the SSL certificate ###

class VAMaxCertificateManager(CertificateManager):

    # Static method to return what the provider specific requirements are regarding needed parameters for the certificate renewal process
    @staticmethod
    def get_required_parameters():
        return ["domain", "username", "password"]

    def __init__(self, domain, username, password):
        self.domain = domain
        self.username = username
        self.password = password
        # Verify the target's TLS certificate unless this provider is listed in
        # CERTICOPTER_INSECURE_BOOTSTRAP (see certbot_utils.tls_verify).
        self.tls_verify = tls_verify("vamax")
        self.secure_url = f"https://{self.domain}:9443"
        logger.debug(f"Connection url: {self.secure_url}")
        self.url_get = f"{self.secure_url}/lbadmin/config/ajax/get_ssl.php"
        logger.debug(f"Get url: {self.url_get}")
        self.url_ssl_category = f"{self.secure_url}/lbadmin/config/sslcert.php"
        logger.debug(f"Post url: {self.url_ssl_category}")
        self.url_security_category = f"{self.secure_url}/lbadmin/config/secure.php"
        logger.debug(f"Change settings url: {self.url_security_category}")

        # If you want to use the VAMax API then initialize the following variables
        #self.api_token = os.environ.get(api_token_env_var)
        #self.api_token_encoded = b64encode(self.api_token.encode())
        #self.data = '{"lbcli":[{"action":"termination","function":"list", "type":"certificate"}]}'
        #self.url_api = f"{self.secure_url}/api/v2/"
        #self.headers_get = {
        #    "X-LB-APIKEY": self.api_token_encoded,
        #    "Content-Type": "application/json"
        #}
        #self.headers_post = {
        #    "X-LB-APIKEY": self.api_token_encoded,
        #    "Content-Type": "multipart/form-data"
        #}

    ### Logic how to renew a certificate for Nutanix instances ###
    def execute_test(self):
        logger.info(f"VAMax instance parameters: Domain: {self.domain}, User: {self.username} and Password: {self.password} is provided.")

    def execute_certificate_renewal(self):

        try:            
            # Get the SSL certificate from Let's Encrypt with Certbot
            create_instance_certificate(domain=self.domain, key_type="ecdsa")

            # Get the required paths
            key_path, cert_path, caChain_path, vamax_path = certificate_paths(domain=self.domain, requested_paths=["key_path", "cert_path", "caChain_path", "vamax_path"])

            # Concatenate the different certificates to match the requirements of VAMax
            concat_certificates_vamax(key_path=key_path, cert_path=cert_path, caChain_path=caChain_path, vamax_path=vamax_path)

            # Load all files to open their content
            loaded_files = load_certificate_files(read_mode="binary", vamax_path=vamax_path)
            vamax_file = loaded_files.get("vamax_path")

            # Generate a certificate name
            new_certificate_name = generate_certificate_name(domain=self.domain)

            ## Get certificate information if needed
            ##cert_info = self.get_certificate_information()
            ##logger.debug(f"Certificate information: {cert_info}")

            # Post the new certificate
            self.post_new_certificate(vamax_file=vamax_file, new_certificate_name=new_certificate_name)

            # Exchange the old with the new certificate
            self.exchange_old_with_new_certificate(new_certificate_name)

            # Find ALL old Certicopter certificates for this domain, EXCLUDING the one just installed
            old_certificates = self.get_deletable_certificates(new_certificate_name)

            # Delete them all in one batch (nothing happens if there are none)
            if old_certificates:
                self.delete_old_certificates(old_certificates)
            else:
                logger.info(f"No old certificates to delete for {self.domain}")

        except Exception as e:
            logger.error(f"Unexpected error happened for {self.domain}. Error message: {e}")
            raise   

    ### Different tasks are handled by the below functions that are needed for the execute function ###

    def post_new_certificate(self, vamax_file, new_certificate_name):
        params = {
             "action":"newcert",
             "cert_action":"upload",
             "upload_type":"pem",
             "label": new_certificate_name
        }

        files = {
            "ssl_upload_file": vamax_file
        }

        post_certificate_response = requests.post(url=self.url_ssl_category, params=params, files=files, auth=HTTPBasicAuth(self.username, self.password), verify=self.tls_verify)

        parsed_response = BeautifulSoup(post_certificate_response.text, "html.parser")

        success_message = "SSL Certificate uploaded successfully"

        if parsed_response.select_one("div.information.message div.text") and success_message in parsed_response.get_text():
            logger.debug("Posting certificate was successful")

        else:
            logger.error(f"Couldn't retrieve certificate information")
            raise
    
    def exchange_old_with_new_certificate(self, new_certificate_name):
        params = {
             "action":"edit",
             "applianceSecurityMode":"custom",
             "wui_https_only":"on",
             "wui_https_port":"9443",
             "wui_https_cert": new_certificate_name,
             "wui_https_ciphers":"ECDHE-ECDSA-AES256-GCM-SHA384:ECDHE-ECDSA-AES128-GCM-SHA256:DHE-RSA-AES256-GCM-SHA384:DHE-RSA-AES128-GCM-SHA256:ECDHE-RSA-AES256-GCM-SHA384:ECDHE-RSA-AES128-GCM-SHA256",
             "go":"Update"
        }

        exchange_certificate_response = requests.post(url=self.url_security_category, params=params, auth=HTTPBasicAuth(self.username, self.password), verify=self.tls_verify)
        
        parsed_response = BeautifulSoup(exchange_certificate_response.text, "html.parser")

        success_message = "Security configuration successfully updated"

        if parsed_response.select_one("div.information.message div.text") and success_message in parsed_response.get_text():
            logger.debug(f"Change old with new certificate was successful")

        else:
            logger.error(f"Couldn't change old with new certificate")
            raise

    def get_deletable_certificates(self, new_certificate_name):

        # Returns {index: name} of Certicopter-created certificates for this domain, EXCLUDING the
        # newly installed one. Only certificates matching our naming pattern (domain_DD-MM-YYYY_HH-MM-SS,
        # see generate_certificate_name) are considered, so manually uploaded or load-balanced service
        # certificates are never touched.
        deletable_certificates = {}

        # Matches names produced by generate_certificate_name() for this domain
        name_pattern = re.compile(rf"^{re.escape(self.domain)}_\d{{2}}-\d{{2}}-\d{{4}}_\d{{2}}-\d{{2}}-\d{{2}}$")

        # Hard upper bound so a changed/unmatched end-of-list message can never cause an infinite loop.
        MAX_CERT_INDEX = 256
        reached_end = False

        # Loop through all certificates returned by the instance (index 0..MAX_CERT_INDEX-1)
        for cert_idx in range(MAX_CERT_INDEX):
            params = {
                "t": "cert",
                "v": str(cert_idx)
            }

            # Get the certificate information of the certificate with the current iteration tag
            certificate_response_text = requests.get(url=self.url_get, params=params, auth=HTTPBasicAuth(self.username, self.password), verify=self.tls_verify).text

            # Log the first response once so the actual response format can be inspected if needed
            if cert_idx == 0:
                logger.debug(f"Sample get_ssl response (index 0): {certificate_response_text[:500]}")

            lower_text = certificate_response_text.lower()

            # End of the list: either the appliance says the certificate can't be found (matched
            # tolerantly, independent of exact wording/markup), or the response is not a certificate
            # entry (a real certificate always carries a <from> issuance-date tag).
            if "be found" in lower_text or "<from>" not in certificate_response_text:
                logger.debug(f"Reached end of the certificate list at index {cert_idx}")
                reached_end = True
                break

            # Extract this certificate's name from the "certs/<name>/" path in the response
            name_match = re.search(r"certs/(.+?)/", certificate_response_text)
            current_certificate_name = name_match.group(1) if name_match else None
            if not current_certificate_name:
                continue

            # SAFETY: never delete the certificate we just installed/activated
            if current_certificate_name == new_certificate_name:
                logger.debug(f"Skipping the newly installed certificate '{current_certificate_name}' at index {cert_idx}")
                continue

            # Only delete certificates that Certicopter created for this domain (name pattern match)
            if name_pattern.match(current_certificate_name):
                deletable_certificates[cert_idx] = current_certificate_name
                logger.debug(f"Marked old certificate for deletion: '{current_certificate_name}' at index {cert_idx}")

        if not reached_end:
            logger.warning(f"Stopped after {MAX_CERT_INDEX} indices without an end-of-list marker for {self.domain}")

        logger.debug(f"Found {len(deletable_certificates)} old certificate(s) to delete for {self.domain}")

        return deletable_certificates
    
    def delete_old_certificates(self, certificates):
        # Batch-delete all given certificates in a single operation (matching the GUI, which sends
        # all cert_name[index]=name pairs together). Batching avoids index shifting between deletions.
        # 'certificates' is a {index: name} mapping.
        if not certificates:
            return

        cert_name_params = {f"cert_name[{cert_idx}]": name for cert_idx, name in certificates.items()}

        # Step 1: initiate removal (returns a confirmation page that carries a token)
        remove_params = {
            "action": "remove",
            "certificatesearch": "",
            "filterunused": "all"
        }
        remove_params.update(cert_name_params)

        remove_response = requests.post(url=self.url_ssl_category, params=remove_params, auth=HTTPBasicAuth(self.username, self.password), verify=self.tls_verify)

        # The confirm step needs a token 't' (a unix-timestamp-like value). Parse it from the remove
        # response if present, otherwise fall back to the current timestamp.
        token_match = re.search(r"[?&]t=(\d+)", remove_response.text)
        confirm_token = token_match.group(1) if token_match else str(int(datetime.now().timestamp()))

        # Step 2: confirm the removal of all old certificates
        confirm_params = {
            "action": "remove_confirm",
            "t": confirm_token,
            "l": "e"
        }
        confirm_params.update(cert_name_params)

        requests.post(url=self.url_ssl_category, params=confirm_params, auth=HTTPBasicAuth(self.username, self.password), verify=self.tls_verify)
        logger.info(f"Requested deletion of {len(certificates)} old certificate(s) for {self.domain}: {list(certificates.values())} (token {confirm_token})")

    ### Implement this function if you want to work with the VAMax API ###
    #def get_certificate_information(self):
    #   response = requests.post(url=self.url_api, headers=self.headers_get, data=self.data, auth=HTTPBasicAuth(self.username, self.username), verify=self.tls_verify)
    #   return json.loads(response.text)


