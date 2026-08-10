# Standalone, READ-ONLY connection check for the Windows RDS provider.
#
# It mirrors rds_executor.py: it enables CredSSP just-in-time (over NTLM), runs a READ-ONLY
# Get-RDCertificate over CredSSP, and always disables CredSSP again afterwards. It never imports
# a certificate and never changes the deployment. Use it to confirm that the DOMAIN account can
# reach and manage the RDS deployment before running a real renewal.
#
# Usage (from the machine/network where Certicopter runs):
#   pip install pypsrp[credssp]
#   export RDS_SYSTEM_1_CONNECTION_BROKER=... RDS_SYSTEM_1_USERNAME=... RDS_SYSTEM_1_PASSWORD=...
#   python rds_connection_check.py 1      # "1" = which RDS_SYSTEM_<n>_* instance to test

import os
import sys

from pypsrp.client import Client


def read_env(name):
    value = os.getenv(name)
    if not value:
        print(f"[MISSING] environment variable {name} is not set")
    return value


def build_client(broker, username, password, auth):
    return Client(
        broker,
        username=username,
        password=password,
        ssl=False,
        port=5985,
        auth=auth,
        encryption="always",
        cert_validation=False,
    )


def set_credssp(broker, username, password, enabled):
    # Toggle the CredSSP server role over a plain NTLM session (local config change, no CredSSP needed).
    value = "$true" if enabled else "$false"
    client = build_client(broker, username, password, "negotiate")
    try:
        client.execute_ps(f"Set-Item -Path WSMan:\\localhost\\Service\\Auth\\CredSSP -Value {value}")
    finally:
        client.close()


def main(instance_number):
    broker = read_env(f"RDS_SYSTEM_{instance_number}_CONNECTION_BROKER") or read_env(f"RDS_SYSTEM_{instance_number}_DOMAIN")
    username = read_env(f"RDS_SYSTEM_{instance_number}_USERNAME")
    password = read_env(f"RDS_SYSTEM_{instance_number}_PASSWORD")

    if not all([broker, username, password]):
        print("\nAborting: set the missing environment variables above and try again.")
        sys.exit(1)

    # Read-only: identity + the deployment's certificate state for all four roles.
    check_script = (
        '"WhoAmI : " + (whoami)\n'
        f"Get-RDCertificate -ConnectionBroker '{broker}' | Format-List Role, Level, IssuedTo, ExpiresOn\n"
    )

    print(f"\nConnecting to {broker} as '{username}' over WinRM (port 5985, CredSSP just-in-time)...\n")

    try:
        print("Enabling CredSSP (just-in-time)...")
        set_credssp(broker, username, password, True)
    except Exception as e:
        print(f"Failed to enable CredSSP over NTLM: {e}")
        print("\nCheck: broker reachable? username format (DOMAIN\\user or user@domain)? password correct? WinRM 5985 open? account local admin?")
        sys.exit(2)

    try:
        client = build_client(broker, username, password, "credssp")
        output, streams, had_errors = client.execute_ps(check_script)
        client.close()
    except Exception as e:
        print(f"CONNECTION / AUTHENTICATION FAILED (CredSSP): {e}")
        sys.exit(2)
    finally:
        print("Disabling CredSSP again...")
        try:
            set_credssp(broker, username, password, False)
        except Exception as e:
            print(f"WARNING: could not disable CredSSP again - please verify manually: {e}")

    print(output)
    if had_errors:
        print("Remote reported errors (is the account a DOMAIN user with RDS deployment rights?):")
        for error in streams.error:
            print(" -", error)
        sys.exit(3)

    print("\nConnection check SUCCESS - the domain account can manage the RDS deployment over WinRM (CredSSP).")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "1")
