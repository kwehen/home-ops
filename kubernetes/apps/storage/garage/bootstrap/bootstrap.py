"""Declarative Garage setup through the admin API v2 (Garage v2.6.0). Safe to re-run.

1. single-node layout (zone, capacity), applied only if it differs;
2. bucket BUCKET (global alias), created if missing;
3. the relay (read) and release (read+write) keys, imported with their Vault IDs/secrets;
4. bucket grants set to exactly those permissions (extra ones are revoked).

Fails (non-zero) instead of guessing: an existing key with a different secret, a key ID that
was deleted (Garage never lets it be re-imported), or more than one node.
Never prints secrets.
"""

import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

ADMIN = os.environ["GARAGE_ADMIN_URL"].rstrip("/")
TOKEN = os.environ["GARAGE_ADMIN_TOKEN"]
BUCKET = os.environ["BUCKET"]
ZONE = os.environ["LAYOUT_ZONE"]
CAPACITY = int(os.environ["LAYOUT_CAPACITY_BYTES"])
KEYS = [
    # (name, id env, secret env, permissions)
    ("train-tracker-relay", "FIRMWARE_RELAY_KEY_ID", "FIRMWARE_RELAY_SECRET",
     {"read": True, "write": False, "owner": False}),
    ("train-tracker-release", "FIRMWARE_RELEASE_KEY_ID", "FIRMWARE_RELEASE_SECRET",
     {"read": True, "write": True, "owner": False}),
]


def log(msg):
    print(msg, flush=True)


def call(method, endpoint, query=None, body=None, ok_missing=False):
    """-> parsed JSON, or None on 404 when ok_missing."""
    url = "%s/v2/%s" % (ADMIN, endpoint)
    if query:
        url += "?" + urllib.parse.urlencode(query)
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": "Bearer " + TOKEN, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as e:
        if e.code == 404 and ok_missing:
            return None
        detail = e.read().decode(errors="replace")[:500]
        raise SystemExit("%s %s -> HTTP %d: %s" % (method, endpoint, e.code, detail))


def wait_for_admin(deadline_s=300):
    end = time.monotonic() + deadline_s
    while True:
        try:
            return call("GET", "GetClusterStatus")
        except (urllib.error.URLError, OSError) as e:
            if time.monotonic() > end:
                raise SystemExit("admin API not reachable: %s" % e)
            log("waiting for the admin API (%s)" % e)
            time.sleep(5)


def ensure_layout(status):
    nodes = status["nodes"]
    if len(nodes) != 1:
        raise SystemExit("expected exactly one node, found %d" % len(nodes))
    node = nodes[0]["id"]
    layout = call("GET", "GetClusterLayout")
    want = {"zone": ZONE, "capacity": CAPACITY}
    have = next((r for r in layout["roles"] if r["id"] == node), None)
    if have and {"zone": have["zone"], "capacity": have["capacity"]} == want \
            and not layout["stagedRoleChanges"]:
        log("layout: v%d, node %s already %s / %d bytes" % (layout["version"], node[:16], ZONE, CAPACITY))
        return
    staged = call("POST", "UpdateClusterLayout", body={
        "roles": [{"id": node, "zone": ZONE, "capacity": CAPACITY, "tags": [ZONE]}]})
    applied = call("POST", "ApplyClusterLayout", body={"version": staged["version"] + 1})
    log("layout: applied v%d (node %s, %s, %d bytes)" % (
        applied["layout"]["version"], node[:16], ZONE, CAPACITY))
    for line in applied.get("message", []):
        log("  " + line)


def ensure_bucket():
    info = call("GET", "GetBucketInfo", query={"globalAlias": BUCKET}, ok_missing=True)
    if info is None:
        info = call("POST", "CreateBucket", body={"globalAlias": BUCKET})
        log("bucket %s: created (%s)" % (BUCKET, info["id"]))
    else:
        log("bucket %s: exists (%s)" % (BUCKET, info["id"]))
    return info["id"]


def ensure_key(name, key_id, secret):
    info = call("GET", "GetKeyInfo", query={"id": key_id, "showSecretKey": "true"}, ok_missing=True)
    if info is None:
        call("POST", "ImportKey", body={"accessKeyId": key_id, "secretAccessKey": secret, "name": name})
        log("key %s (%s): imported" % (name, key_id))
    elif info.get("secretAccessKey") != secret:
        raise SystemExit("key %s (%s) exists with a different secret; Garage cannot re-import it. "
                         "Delete it in Garage (its ID is then burnt) or fix Vault." % (name, key_id))
    else:
        log("key %s (%s): exists" % (name, key_id))


def ensure_grants(bucket_id, key_id, name, want):
    info = call("GET", "GetBucketInfo", query={"id": bucket_id})
    have = next((k["permissions"] for k in info["keys"] if k["accessKeyId"] == key_id),
                {"read": False, "write": False, "owner": False})
    allow = {p: True for p, v in want.items() if v and not have.get(p)}
    deny = {p: True for p, v in want.items() if not v and have.get(p)}
    for endpoint, perms in (("AllowBucketKey", allow), ("DenyBucketKey", deny)):
        if perms:
            call("POST", endpoint, body={"bucketId": bucket_id, "accessKeyId": key_id,
                                         "permissions": perms})
    log("grant %s on %s: %s%s" % (name, BUCKET, ",".join(p for p, v in want.items() if v),
                                 "" if allow or deny else " (unchanged)"))


def verify(bucket_id):
    info = call("GET", "GetBucketInfo", query={"id": bucket_id})
    perms = {k["accessKeyId"]: k["permissions"] for k in info["keys"]}
    for name, id_env, _, want in KEYS:
        got = {p: bool(perms.get(os.environ[id_env], {}).get(p)) for p in want}
        if got != want:
            raise SystemExit("verify: %s has %s, want %s" % (name, got, want))
    for _ in range(12):                    # a just-applied layout may take a moment
        health = call("GET", "GetClusterHealth")
        if health["status"] == "healthy":
            break
        time.sleep(5)
    else:
        raise SystemExit("verify: cluster health is %s" % health["status"])
    log("verified: grants as declared, cluster healthy")


def main():
    status = wait_for_admin()
    ensure_layout(status)
    bucket_id = ensure_bucket()
    for name, id_env, secret_env, want in KEYS:
        ensure_key(name, os.environ[id_env], os.environ[secret_env])
        ensure_grants(bucket_id, os.environ[id_env], name, want)
    verify(bucket_id)


if __name__ == "__main__":
    sys.exit(main())
