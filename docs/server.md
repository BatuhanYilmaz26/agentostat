# Private replay service

The optional server group supplies [PyJWT](https://pyjwt.readthedocs.io/en/stable/api.html), cryptography and asyncpg. The offline CLI requires no identity service. Use the existing locked server environment behind an authenticated private TLS ingress. Strip forwarded identity and duplicate authorization headers, reject cleartext traffic, disable request logging, enforce fleet-wide quotas and protect against slow clients. No bearer credentials in URLs.

## Identity contract

An administrator mounts a read-only JSON policy file and replaces it atomically during rotation. Protect its integrity like a deployment manifest. The issuer alone holds the private key. Replace example values including the expired timestamp. Use escaped newlines in the PEM string.

```json
{
  "issuer": "https://issuer.example",
  "audience": "agentostat",
  "expires": 1,
  "public_keys": {"key01": "REPLACE_WITH_RSA_PUBLIC_KEY_PEM"},
  "revoked": [],
  "grants": [
    {"subject":"operator","client":"cli","tenant":"demo","project":"local",
     "environment":"test","region":"local","capabilities":["replay"]}
  ]
}
```

[Access verification](../src/quality_engine/identity.py) uses a restricted [JWT access token](https://www.rfc-editor.org/rfc/rfc9068.html) profile. Require exactly typ at+jwt, alg RS256, kid from this map, RSA ≥2048 bits and one exact audience. Require iss, aud, sub, client_id, jti, integer iat ≤ nbf < exp, lifetime ≤900 seconds and space-separated scope. Issue `agentostat.replay` to an explicitly mapped subject and client pair. Each pair resolves to one partition. Reject ambiguous grants. The service intersects token scopes with local permissions. Never grant a shared subject to independent reviewers.

Overlap old and new public keys through the maximum token lifetime unless compromised. Remove compromised keys immediately. Add revoked jti strings to revoked through expiry. Roll out the new file to every replica, verify denials on each and refresh the policy before its own Unix expiry. Unreadable or invalid policy denies access. Keep clocks synchronized.

## Start and verify

```powershell
$env:AGENTOSTAT_REGION = "local"
$env:AGENTOSTAT_POLICY_FILE = (Resolve-Path secrets/policy.json).Path
uv run --offline --no-sync python -m uvicorn quality_engine.identity:app --factory --host 127.0.0.1 --port 8010 --no-access-log --no-proxy-headers
```

POST one application/json [envelope](../examples/plain_python_replay.py) to `/v1/replay` using an Authorization bearer header. A valid transport response may still report a failed check. The default process admits four concurrent requests and 60 requests per subject/client per fixed minute. Restart resets these counters. Use the [test suite](../tests/unit/test_identity.py) to exercise temporary keys over loopback, denial, rotation and mid-request revocation without a real issuer. No automatic discovery or remote key fetching.
