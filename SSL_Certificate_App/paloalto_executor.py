# Standard library imports
import re
import requests
import logging
import logging.config
import xml.etree.ElementTree as ET

# Third party imports
import requests

# Local imports
import config_manager
from certbot_utils import *
from certificatemanager_abc import CertificateManager

# Load logging configuration
logging.config.fileConfig("logging.ini")
logger = logging.getLogger("paloalto")

# PAN-OS default device name in the config tree. Standalone firewalls use this; adjust if a box was
# explicitly renamed. Used to build vsys xpaths when discovering ssl-tls-service-profile references.
DEVICE_NAME = "localhost.localdomain"

### Creating the PaloAltoCertificateManager object for managing the renewal of the SSL certificate ###

class PaloAltoCertificateManager(CertificateManager):
    @staticmethod
    def get_required_parameters():
        # api_token, username and password are resolved but may be empty: either the user supplies a
        # pre-generated api_token, OR they supply username + password and Certicopter generates the
        # api_token at runtime (see ensure_api_token). Marking them all required just means their
        # {key}_env_var entries are read from config.json; empty values are tolerated.
        return ["domain", "api_token", "username", "password", "passphrase"]

    def __init__(self, domain, api_token, username, password, passphrase):
        self.domain = domain
        self.api_token = api_token
        self.username = username
        self.password = password
        self.passphrase = passphrase

        self.url_api = f"https://{self.domain}/api"
        logger.debug(f"API url: {self.url_api}")

    # Generate a PAN-OS API key from username + password via the keygen endpoint. PAN-OS keygen is
    # idempotent (same credentials + device master key -> same key), so this is safe to call on every
    # run. Only invoked when no api_token was provided (see ensure_api_token).
    def generate_new_api_key(self):
        if not (self.username and self.password):
            logger.error(f"Cannot generate an API key for {self.domain}: username and/or password are missing.")
            raise ValueError("Missing username/password for API key generation")

        params = {
            "type": "keygen",
            "user": self.username,
            "password": self.password
        }

        response_api_key = requests.get(url=self.url_api, params=params, verify=False)
        logger.debug(f"API key response status code: {response_api_key.status_code}")

        # Successful response: <response status="success"><result><key>...</key></result></response>
        root = ET.fromstring(response_api_key.text)
        if root.attrib.get("status") != "success":
            logger.error(f"Couldn't generate an API key for {self.domain}. API response:\n{response_api_key.text}")
            raise ValueError("API key generation failed")

        key_element = root.find(".//key")
        if key_element is None or not key_element.text:
            logger.error(f"API key generation response for {self.domain} contained no key.")
            raise ValueError("No key in API key generation response")

        logger.info(f"Generated a new API key for {self.domain}")
        return key_element.text

    # Ensure self.api_token holds a usable key before any authenticated API call. If the api_token env
    # var already has a value it is used as-is (no generation); only when it is empty do we fall back
    # to generating one from username + password.
    def ensure_api_token(self):
        if self.api_token:
            logger.debug(f"Using the provided API token for {self.domain}")
            return

        logger.info(f"No API token provided for {self.domain}; generating one from username/password")
        self.api_token = self.generate_new_api_key()

    ### Logic how to renew a certificate for PaloAlto instances ###

    def execute_test(self):
        logger.info(f"PaloAlto instance parameters: Domain: {self.domain} and API_Token: {self.api_token} is provided.")

    def execute_certificate_renewal(self):

        try:
            # Make sure we have an API key (provided one, or generated from username/password)
            self.ensure_api_token()

            # PAN-OS requires a non-empty passphrase to import the keypair; fail early and clearly
            # instead of letting the import call return a confusing "passphrase is required" error.
            if not self.passphrase:
                logger.error(f"A non-empty passphrase is required for {self.domain}: PAN-OS needs it to import the keypair. Set the PASSPHRASE env var for this system.")
                raise ValueError("Missing passphrase for PaloAlto keypair import")

            # Get the SSL certificate from Let's Encrypt with Certbot
            create_instance_certificate(domain=self.domain, key_type="rsa")

            try:
                # The following two commands encrypt the private key with AES256 and set a password for it with the given passphrase.
                # Use the Certbot config dir under DEFAULT_CERTIFICATE_FOLDER (where the cert was actually issued), not the system /etc/letsencrypt.
                live_dir = f"{config_manager.DEFAULT_CERTIFICATE_FOLDER}/etc/letsencrypt/live/{self.domain}"
                os.system(f"openssl rsa -aes256 -in {live_dir}/privkey.pem -out {live_dir}/privkeynew.pem -passout pass:{self.passphrase}")
                os.system(f"mv {live_dir}/privkeynew.pem {live_dir}/privkey.pem")
            
            except ValueError:
                logger.error(f"Couldnt encrypt the private key.")
                raise
    
            # Get the required paths
            key_path, fullChain_path, paloalto_path = certificate_paths(domain=self.domain, requested_paths=["key_path", "fullChain_path", "paloalto_path"])
    
            concat_certificates_paloalto(key_path=key_path, fullChain_path=fullChain_path, paloalto_path=paloalto_path)
    
            # Load all files to open their content
            loaded_files = load_certificate_files("binary", paloalto_path=paloalto_path)
            paloalto_file = loaded_files.get("paloalto_path")
    
            new_certificate_name = generate_certificate_name(domain=self.domain)
    
            # Post the newly generated certificate
            self.post_new_certificate(paloalto_file=paloalto_file, new_certificate_name=new_certificate_name)

            # Activate the new certificate: repoint every SSL/TLS service profile that currently serves a
            # certificate for this domain onto the new one. This also frees the old certificates so they
            # can be deleted (PAN-OS refuses to delete a certificate that is still referenced).
            self.repoint_certificate_references(new_certificate_name)

            # Find ALL old Certicopter certificates for this domain (strict name pattern), EXCLUDING the
            # one just installed, and delete them. Manually uploaded certs are never matched/deleted.
            old_certificate_names = self.get_deletable_certificate_names(new_certificate_name)
            if old_certificate_names:
                self.delete_old_certificates(old_certificate_names)
            else:
                logger.info(f"No old certificates to delete for {self.domain}")

            # Commit all the changes
            self.commit_certificate()

        except Exception as e:
            logger.error(f"Unexpected error happened for {self.domain}. Error message: {e}")
            raise        

    ### Different tasks are handled by the below functions that are needed for the execute function ###

    def get_certificate_information(self):
        params = {
            "key": self.api_token,
            "type": "config",
            "action": "get",
            "xpath": "/config/shared/certificate"
        }

        get_certificate_information_response = requests.get(url=self.url_api, params=params)

        if get_certificate_information_response.status_code != 200:
            logger.error(f"Couldn't not retrieve certificate information. API response:\n{get_certificate_information_response.text}")
            raise RuntimeError(f"PaloAlto get-certificate-information failed (HTTP {get_certificate_information_response.status_code})")

        logger.debug(f"Get certificate information was successful")

        return get_certificate_information_response
        
    def post_new_certificate(self, paloalto_file, new_certificate_name):
        files = {
            "file": paloalto_file
        }

        params = {
            "key": self.api_token,
            "type": "import",
            "category": "keypair",
            "certificate-name": new_certificate_name,
            "format": "pem",
            "passphrase": self.passphrase
        }

        post_certificate_response = requests.post(url=self.url_api, params=params, files=files)

        if ET.fromstring(post_certificate_response.text).attrib.get("status") != "success":
            logger.error(f"Couldn't post the new certificate. API response:\n {post_certificate_response.text}")
            raise RuntimeError(f"PaloAlto certificate import failed: {post_certificate_response.text}")

        logger.debug("Successfully posted the new certificate")
    
    def _get_config_subtree(self, xpath):
        # Fetch a config subtree via the API and return its <result> element, or None on a non-success
        # response (e.g. an xpath that does not exist on this box). Callers decide whether that's fatal;
        # for profile discovery a missing location is not fatal - we just skip it.
        params = {
            "key": self.api_token,
            "type": "config",
            "action": "get",
            "xpath": xpath
        }
        response = requests.get(url=self.url_api, params=params, verify=False)
        root = ET.fromstring(response.text)
        if root.attrib.get("status") != "success":
            logger.warning(f"Config get for xpath '{xpath}' returned a non-success response:\n{response.text}")
            return None
        return root.find("result")

    def find_domain_profile_references(self, new_certificate_name):
        # Discover every ssl-tls-service-profile that currently serves a certificate for THIS domain
        # (certificate name starts with the domain) other than the one we just imported - both in the
        # shared location and inside each vsys (the profile's location is not known up front). Keying on
        # the domain prefix (not the strict Certicopter pattern) means activation still works even if the
        # profile was previously bound to a manually named certificate. Returns profile-entry xpaths that
        # can be fed to a 'set' to repoint the certificate.
        reference_xpaths = []

        def matches(certificate_element):
            current = (certificate_element.text or "").strip() if certificate_element is not None else ""
            return bool(current) and current.startswith(self.domain) and current != new_certificate_name

        # 1) Shared profiles
        shared_result = self._get_config_subtree("/config/shared/ssl-tls-service-profile")
        if shared_result is not None:
            for entry in shared_result.findall("./ssl-tls-service-profile/entry"):
                if matches(entry.find("certificate")):
                    profile_name = entry.get("name")
                    reference_xpaths.append(f"/config/shared/ssl-tls-service-profile/entry[@name='{profile_name}']")
                    logger.debug(f"Found a {self.domain} certificate on shared profile '{profile_name}'")

        # 2) Per-vsys profiles (one 'get' on the vsys subtree covers every vsys on the box)
        vsys_result = self._get_config_subtree(f"/config/devices/entry[@name='{DEVICE_NAME}']/vsys")
        if vsys_result is not None:
            for vsys_entry in vsys_result.findall("./vsys/entry"):
                vsys_name = vsys_entry.get("name")
                for entry in vsys_entry.findall("./ssl-tls-service-profile/entry"):
                    if matches(entry.find("certificate")):
                        profile_name = entry.get("name")
                        reference_xpaths.append(f"/config/devices/entry[@name='{DEVICE_NAME}']/vsys/entry[@name='{vsys_name}']/ssl-tls-service-profile/entry[@name='{profile_name}']")
                        logger.debug(f"Found a {self.domain} certificate on vsys '{vsys_name}' profile '{profile_name}'")

        return reference_xpaths

    def repoint_certificate_references(self, new_certificate_name):
        # Point every profile that currently serves a certificate for this domain at the new one. This is
        # what actually activates the new certificate on the firewall (replacing the previous hardcoded
        # 'letsencrypt' profile assumption) and it clears the references that would otherwise block the
        # deletion of the old certificates (PAN-OS error code 10).
        reference_xpaths = self.find_domain_profile_references(new_certificate_name)

        if not reference_xpaths:
            logger.warning(f"No ssl-tls-service-profile currently serves a certificate for {self.domain}. The new certificate '{new_certificate_name}' was imported but is not bound to any profile - bind it to your profile once manually, and future renewals will repoint it automatically.")
            return

        for reference_xpath in reference_xpaths:
            params = {
                "key": self.api_token,
                "type": "config",
                "action": "set",
                "xpath": reference_xpath,
                "element": f"<certificate>{new_certificate_name}</certificate>"
            }
            repoint_response = requests.post(url=self.url_api, params=params, verify=False)

            if ET.fromstring(repoint_response.text).attrib.get("status") != "success":
                logger.error(f"Couldn't repoint profile to the new certificate ({reference_xpath}). API response:\n{repoint_response.text}")
                raise RuntimeError(f"PaloAlto ssl-tls-service-profile update failed: {repoint_response.text}")

            logger.debug(f"Repointed '{reference_xpath}' to certificate '{new_certificate_name}'")

        logger.info(f"Repointed {len(reference_xpaths)} profile reference(s) to '{new_certificate_name}' for {self.domain}")

    def get_deletable_certificate_names(self, new_certificate_name):
        # Return the names of all Certicopter-created certificates for this domain, EXCLUDING the one
        # just installed. Only names matching generate_certificate_name()'s pattern
        # (domain_DD-MM-YYYY_HH-MM-SS) are considered, so manually uploaded certificates are never
        # deleted. Mirrors the strict matching used by the vamax executor.
        name_pattern = re.compile(rf"^{re.escape(self.domain)}_\d{{2}}-\d{{2}}-\d{{4}}_\d{{2}}-\d{{2}}-\d{{2}}$")

        get_certificate_information_response = self.get_certificate_information()
        root = ET.fromstring(get_certificate_information_response.text)

        deletable_certificate_names = []
        for entry in root.findall(".//entry"):
            name = entry.get("name")
            if name and name != new_certificate_name and name_pattern.match(name):
                deletable_certificate_names.append(name)
                logger.debug(f"Marked old certificate for deletion: '{name}'")

        logger.debug(f"Found {len(deletable_certificate_names)} old certificate(s) to delete for {self.domain}")

        return deletable_certificate_names

    def delete_old_certificates(self, certificate_names):
        # Delete each old certificate. A single failure (e.g. a certificate still referenced by something
        # we didn't repoint) is logged and skipped instead of aborting, so one leftover doesn't block the
        # rest of the cleanup or the commit - it can be removed manually afterwards.
        for name in certificate_names:
            try:
                self.delete_certificate(name)
            except Exception as e:
                logger.error(f"Skipping deletion of certificate '{name}' for {self.domain}: {e}")

        logger.info(f"Processed deletion of {len(certificate_names)} old certificate(s) for {self.domain}: {certificate_names}")

    def delete_certificate(self, old_certificate_name):
        params = {
            "key": self.api_token,
            "type": "config",
            "action": "delete",
            "xpath": f"/config/shared/certificate/entry[@name='{old_certificate_name}']"
        }

        delete_certificate_response = requests.post(url=self.url_api, params=params, verify=False)

        if ET.fromstring(delete_certificate_response.text).attrib.get("status") != "success":
            logger.error(f"Couldn't delete the old certificate '{old_certificate_name}'. API response:\n{delete_certificate_response.text}")
            raise RuntimeError(f"PaloAlto certificate deletion failed: {delete_certificate_response.text}")

        logger.debug(f"Successfully deleted the old certificate '{old_certificate_name}'")

    def commit_certificate(self):
        params = {
            "key": self.api_token,
            "type": "commit",
            "cmd": "<commit></commit>"
        }

        commit_response = requests.get(url=self.url_api, params=params, verify=False)

        if ET.fromstring(commit_response.text).attrib.get("status") != "success":
            logger.error(f"Couldn't commit the changes. API response:\n {commit_response.text}")
            raise RuntimeError(f"PaloAlto commit failed: {commit_response.text}")

        logger.debug("All changes were successfully commited")
