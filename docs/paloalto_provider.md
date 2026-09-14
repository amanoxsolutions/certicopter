# Palo Alto Networks Provider

Renews the certificate of a PAN-OS firewall and activates it, using the **XML API** and an **API
key**. Flow per instance: import the keypair, repoint the SSL/TLS service profiles that serve this
domain onto the new certificate, delete the superseded ones, commit.

API reference: <https://docs.paloaltonetworks.com/pan-os/11-1/pan-os-panorama-api>

## Authentication: API key only

The only credential this provider takes is an **API key**. Certicopter deliberately does **not**
generate one from a username and password, even though PAN-OS supports that: generating a key needs
the account password, and the whole point is to keep that out of the secret store. You mint the key
once, by hand, and only the key is deployed.

`username` is still configured, but **not** as a credential — it names the admin the key belongs to
so the commit can be scoped to it (see *Committing* below).

### Generating the key

`type=keygen` is the only way to obtain a key — PAN-OS has no button for it in the web interface.
Run it once, with the credentials of the dedicated account:

```
curl -k -X POST "https://<firewall>/api/" \
     --data-urlencode "type=keygen" \
     --data-urlencode "user=<admin>" \
     --data-urlencode "password=<password>"
```

The answer carries the key:

```xml
<response status="success"><result><key>LUFRPT1hQlZ...</key></result></response>
```

Use `--data-urlencode`, not `-d`: a password containing `#` or `&` is otherwise cut at that
character and the call fails with *Invalid credentials* or *Missing value for parameter password*.

The key is **idempotent and does not expire** by itself — the same credentials on the same device
always yield the same key. It is invalidated when the account's password changes, the account is
deleted, an **API Key Lifetime** is configured and elapses, or the **API Key Certificate** is
introduced or expires. None of those happen between two scheduled runs, so one key lasts.

### Dedicated account and role

Create a local admin for Certicopter with its own Admin Role profile (Device → Admin Roles), scope
**Device** — the provider writes to `/config/shared/certificate`, so a vsys-scoped role cannot work.

| Tab | Setting |
|-----|---------|
| XML API | **Configuration**, **Import**, **Commit** only |
| Web UI, REST API | disabled |
| Command Line | None |

The XML API tab only offers Enable/Disable per category — there is no read-only mode and no
per-XPath ACL, so *Configuration* covers the whole config tree the role can reach. A role limited to
certificate management alone is not expressible.

Set **Password Profile: None**. A profile that expires the password would invalidate the key and
stop the renewal silently.

The account only exists after a commit — until then `type=keygen` fails with an auth error that
looks like a wrong password.

## Configuration

| Field | Required | Notes |
|-------|----------|-------|
| `domain` | yes | Firewall FQDN. |
| `api_token` | yes | From `type=keygen` above. |
| `username` | no | The admin the key belongs to. Scopes the commit. |
| `passphrase` | yes | Any value. PAN-OS needs it to import the keypair. |

The token is checked with one read call **before** a certificate is issued: a rejected key would
otherwise only surface at the import, after the certificate was already minted and charged against
the Let's Encrypt rate limit.

## Activation: the profile must already point at this domain

Activating means repointing every `ssl-tls-service-profile` whose bound certificate **name starts
with the domain** onto the new certificate. The match is deliberately loose so a manually named
certificate is picked up too.

If no profile matches, the new certificate is imported but **bound to nothing** — logged as a
warning, and the run still looks successful while the firewall keeps serving the old certificate.
Bind the profile to a certificate named after the domain once, by hand, to bootstrap it.

Deletion is the opposite, strict: only names matching `^<domain>_DD-MM-YYYY_HH-MM-SS$` are removed,
so manually uploaded certificates are never touched.

## Committing

With `username` set, the commit is scoped to that administrator:

```xml
<commit><partial><admin><member>certicopter</member></admin></partial></commit>
```

Without it, a plain `<commit/>` promotes the **entire** candidate configuration — including
unfinished changes another administrator happened to leave behind. That case is logged as a warning
rather than done silently.

## API Key Certificate

PAN-OS 11.1 warns that keys are minted "with the deprecated algorithm" and points at the **API Key
Certificate**, which encrypts them. Legacy keys still work in 11.1, are deprecated in 12.0/12.1 and
stop working in 13.0.

The `type=keygen` call is unchanged by it — only the returned key is encrypted, and the firewall
decrypts it itself. Certicopter needs no change.

Setting it up invalidates **every** existing API key on the device, so mint a new one straight
afterwards and update the secret. The certificate has to be a self-signed CA certificate with RSA
**3072 bits or more**, stored in a shared location, and configured on every device (with Panorama,
there too). Its expiry invalidates all keys again — give it a long lifetime and monitor it.

## Known limitations

`DEVICE_NAME` is hardcoded to `localhost.localdomain`, the PAN-OS standalone default. On a firewall
whose device entry was renamed, the per-vsys profile discovery finds nothing and only shared
profiles are considered.

The API key travels as a URL query parameter, so a connection error puts it in the log through the
exception message.
