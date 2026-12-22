# Standard library imports
import logging
import logging.config

# Third party imports
from pypsrp.client import Client

# Local imports
from certbot_utils import *
from certificatemanager_abc import CertificateManager

# Load logging configuration
logging.config.fileConfig("logging.ini")
logger = logging.getLogger("rds")

### Creating the RDSCertificateManager object for managing the renewal of the SSL certificate ###

# This executor targets a Windows Remote Desktop Services *deployment* (managed through the
# RD Connection Broker). The certificate is applied with Set-RDCertificate, remotely over WinRM,
# which covers all four deployment roles in one go:
#   RDWebAccess, RDGateway, RDRedirector (SSO), RDPublishing.
#
# Requirements:
#   - The WinRM account must be a DOMAIN user with RDS deployment management rights
#     (Set-RDCertificate does not work for a local administrator).
#   - The certificate is issued by Let's Encrypt (public FQDN) and packaged as a PFX.

class RDSCertificateManager(CertificateManager):

    # Where the PFX gets copied to on the target server before it is imported.
    REMOTE_PFX_FOLDER = "C:\\Windows\\Temp"
    # RDS deployment roles that receive the certificate.
    RD_ROLES = ["RDWebAccess", "RDGateway", "RDRedirector", "RDPublishing"]

    @staticmethod
    def get_required_parameters():
        return ["domain", "connection_broker", "username", "password", "pfx_passphrase"]

    def __init__(self, domain, connection_broker, username, password, pfx_passphrase):
        self.domain = domain
        # FQDN of the RD Connection Broker: used both as the WinRM target and as the
        # -ConnectionBroker value for Set-RDCertificate (must match the deployment's broker name).
        self.connection_broker = connection_broker
        self.username = username
        self.password = password
        self.pfx_passphrase = pfx_passphrase

        self.remote_pfx_path = f"{self.REMOTE_PFX_FOLDER}\\certicopter_{self.domain}.pfx"
        logger.debug(f"Connection broker: {self.connection_broker}")
        logger.debug(f"Remote PFX path: {self.remote_pfx_path}")

    ### Logic how to renew a certificate for a Windows RDS deployment ###

    def execute_certificate_renewal(self):

        try:
            # Get the SSL certificate from Let's Encrypt with Certbot
            create_instance_certificate(domain=self.domain, key_type="rsa", additional_domains=self.additional_domains)

            # Get the required paths
            key_path, cert_path, caChain_path, rds_path = certificate_paths(
                domain=self.domain,
                requested_paths=["key_path", "cert_path", "caChain_path", "rds_path"]
            )

            # Package key + certificate + chain into a single password protected PFX file
            create_pfx_bundle(
                key_path=key_path,
                cert_path=cert_path,
                caChain_path=caChain_path,
                rds_path=rds_path,
                passphrase=self.pfx_passphrase
            )

            # Push the PFX to the deployment and apply it to all RD roles
            self.post_new_certificate(local_pfx_path=rds_path)

        except Exception as e:
            logger.error(f"Unexpected error happened for {self.domain}. Error message: {e}")
            raise

    ### Different tasks are handled by the below functions that are needed for the execute function ###

    def build_client(self, auth):
        # Open a WinRM/PSRP session to the connection broker over HTTP/5985.
        # - "negotiate" (NTLM) is used to toggle CredSSP on/off (a local config change on the
        #   target, so no delegation / no double-hop is involved).
        # - "credssp" is used for Set-RDCertificate, which makes a second authenticated hop to the
        #   RD Connection Broker and therefore needs delegated credentials.
        # CredSSP brings its own TLS channel, so HTTP/5985 stays safe.
        return Client(
            self.connection_broker,
            username=self.username,
            password=self.password,
            ssl=False,
            port=5985,
            auth=auth,
            encryption="always",
            cert_validation=False
        )

    def set_credssp(self, enabled, raise_on_error=True):
        # Toggle the CredSSP server role just-in-time (equivalent to Enable-/Disable-WSManCredSSP
        # -Role Server). Done over a plain NTLM session because flipping it is a local config
        # change on the target - it does not itself require CredSSP.
        value = "$true" if enabled else "$false"
        client = self.build_client("negotiate")
        try:
            output, streams, had_errors = client.execute_ps(
                f"Set-Item -Path WSMan:\\localhost\\Service\\Auth\\CredSSP -Value {value}"
            )
            if had_errors:
                error_messages = "\n".join(str(error) for error in streams.error)
                message = f"Failed to set CredSSP={enabled} on {self.connection_broker}:\n{error_messages}"
                if raise_on_error:
                    logger.error(message)
                    raise RuntimeError(message)
                logger.warning(f"{message}\nCredSSP may still be enabled on {self.connection_broker} - please verify manually.")
            else:
                logger.debug(f"CredSSP on {self.connection_broker} set to {enabled}")
        finally:
            client.close()

    def post_new_certificate(self, local_pfx_path):
        # Enable CredSSP only for the duration of the apply, then always disable it again.
        logger.debug(f"Temporarily enabling CredSSP on {self.connection_broker}")
        self.set_credssp(True)

        try:
            client = self.build_client("credssp")
            try:
                # Copy the PFX to a local path ON the broker. Keeping it local (instead of a network
                # share) avoids the WinRM double-hop problem for the import file.
                client.copy(local_pfx_path, self.remote_pfx_path)
                logger.debug(f"PFX was copied to {self.connection_broker}:{self.remote_pfx_path}")

                output, streams, had_errors = client.execute_ps(self.build_remote_script())

                if had_errors:
                    error_messages = "\n".join(str(error) for error in streams.error)
                    logger.error(f"Couldn't apply the certificate for {self.domain}. Remote errors:\n{error_messages}")
                    raise RuntimeError(f"Set-RDCertificate failed for {self.domain}")

                logger.info(f"Certificate applied to the RDS deployment for {self.domain}.")
                logger.debug(f"Set-RDCertificate verification output:\n{output}")
            finally:
                client.close()
        finally:
            # Always turn CredSSP back off, even if the apply failed. A disable failure must not
            # mask the apply result, so it only warns.
            logger.debug(f"Disabling CredSSP again on {self.connection_broker}")
            self.set_credssp(False, raise_on_error=False)

    def build_remote_script(self):
        # Escape single quotes for safe embedding into the PowerShell single quoted strings.
        pfx_pass = self.pfx_passphrase.replace("'", "''")
        remote_pfx = self.remote_pfx_path.replace("'", "''")
        broker = self.connection_broker.replace("'", "''")
        roles = ",".join(f"'{role}'" for role in self.RD_ROLES)

        # Remote PowerShell:
        #   1. Apply the PFX to every RD deployment role via Set-RDCertificate
        #   2. Clean up the temporary PFX
        #   3. Return the current certificate state for verification
        return f"""
$ErrorActionPreference = 'Stop'

$pfxPassword = ConvertTo-SecureString '{pfx_pass}' -AsPlainText -Force
$broker = '{broker}'

foreach ($role in {roles}) {{
    Set-RDCertificate -Role $role -ImportPath '{remote_pfx}' -Password $pfxPassword -ConnectionBroker $broker -Force
}}

Remove-Item -Path '{remote_pfx}' -Force
Get-RDCertificate -ConnectionBroker $broker | Format-Table Role, Level, ExpiresOn
"""
