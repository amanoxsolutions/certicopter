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
        # username may be empty; it only scopes the commit. See docs/paloalto_provider.md.
        return ["domain", "api_token", "username", "passphrase"]

    def __init__(self, domain, api_token, username, passphrase):
        self.domain = domain
        # Verify the target's TLS certificate unless this provider is listed in
        # CERTICOPTER_INSECURE_BOOTSTRAP (see certbot_utils.tls_verify).
        self.tls_verify = tls_verify("paloalto")
        # Blank means absent - username in particular decides scoped vs full commit.
        self.api_token = (api_token or "").strip() or None
        self.username = (username or "").strip() or None
        self.passphrase = passphrase

        self.url_api = f"https://{self.domain}/api"
        logger.debug(f"API url: {self.url_api}")

    # API key only - minting one needs the account password, which stays out of the secret store.
    # docs/paloalto_provider.md shows how to generate it.
    def ensure_api_token(self):
        if not self.api_token:
            logger.error(f"No API token for {self.domain}. Generate one with a type=keygen call and set the API_TOKEN env var - see docs/paloalto_provider.md.")
            raise ValueError("Missing PaloAlto API token")

        self.verify_api_token()

    def verify_api_token(self):
        # Otherwise the token is first exercised by the import, after a certificate was issued -
        # a rejected one would waste it against the Let's Encrypt rate limit.
        params = {
            "key": self.api_token,
            "type": "config",
            "action": "get",
            "xpath": "/config/shared/certificate"
        }

        response = requests.get(url=self.url_api, params=params, verify=self.tls_verify)

        # PAN-OS reports auth and permission failures inside the XML, not only via HTTP status.
        try:
            status = ET.fromstring(response.text).attrib.get("status")
        except ET.ParseError:
            status = None

        if response.status_code != 200 or status != "success":
            logger.error(
                f"The configured API token for {self.domain} was rejected before any certificate was issued. "
                f"HTTP {response.status_code}: {response.text}"
            )
            raise RuntimeError("PaloAlto API token validation failed")

        logger.debug(f"API token for {self.domain} accepted")

    ### Logic how to renew a certificate for PaloAlto instances ###

    def execute_test(self):
        # Never log the key itself.
        logger.info(f"PaloAlto instance parameters: Domain: {self.domain}, authenticating with an API key.")

    def execute_certificate_renewal(self):

        try:
            # Reject a bad token before a certificate is issued for it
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

        get_certificate_information_response = requests.get(url=self.url_api, params=params, verify=self.tls_verify)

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

        post_certificate_response = requests.post(url=self.url_api, params=params, files=files, verify=self.tls_verify)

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
        response = requests.get(url=self.url_api, params=params, verify=self.tls_verify)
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
            repoint_response = requests.post(url=self.url_api, params=params, verify=self.tls_verify)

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

        delete_certificate_response = requests.post(url=self.url_api, params=params, verify=self.tls_verify)

        if ET.fromstring(delete_certificate_response.text).attrib.get("status") != "success":
            logger.error(f"Couldn't delete the old certificate '{old_certificate_name}'. API response:\n{delete_certificate_response.text}")
            raise RuntimeError(f"PaloAlto certificate deletion failed: {delete_certificate_response.text}")

        logger.debug(f"Successfully deleted the old certificate '{old_certificate_name}'")

    def commit_certificate(self):
        # A plain <commit/> would promote the entire candidate config, including another admin's
        # unfinished changes.
        if self.username:
            cmd = f"<commit><partial><admin><member>{self.username}</member></admin></partial></commit>"
        else:
            cmd = "<commit></commit>"
            logger.warning(
                f"No username configured for {self.domain} - committing the full candidate configuration. "
                f"Any uncommitted change by another administrator goes live with it. Set the USERNAME env "
                f"var for this system to limit the commit to Certicopter's own changes."
            )

        params = {
            "key": self.api_token,
            "type": "commit",
            "cmd": cmd
        }

        commit_response = requests.get(url=self.url_api, params=params, verify=self.tls_verify)

        if ET.fromstring(commit_response.text).attrib.get("status") != "success":
            logger.error(f"Couldn't commit the changes. API response:\n {commit_response.text}")
            raise RuntimeError(f"PaloAlto commit failed: {commit_response.text}")

        logger.debug("All changes were successfully commited")
