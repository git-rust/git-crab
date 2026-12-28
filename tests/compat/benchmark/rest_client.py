"""T02 transport for owned F03 loopback leases. No listener or URL command line."""

import http.client
import re

import ledger
import oracle
import rest_branches as adapter

CONTRACT_HEADERS = {"content-type", "link", "location", "x-page", "x-per-page", "x-next-page",
                    "x-prev-page", "x-total", "x-total-pages"}
BOUND = 256 * 1024


def endpoint(origin):
    """The supervisor verifies live ownership independently of the endpoint string."""
    lease = origin.lease
    match = re.fullmatch(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})", lease.base)
    if not match or not 1024 <= int(match[1]) <= 65535 or origin.verify() != lease:
        raise ValueError("unverified local fixture")
    return int(match[1])


def exchange(origin, token, target, payload=None):
    """Never use proxies, redirects, cookies or host-provided authorization."""
    if not target.startswith("/api/v4/") or "#" in target or ".." in target:
        raise ValueError("invalid fixture path")
    headers = {"Accept": "application/json"}
    if token:
        headers["PRIVATE-TOKEN"] = token
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = ledger.encode(payload)
    conn = http.client.HTTPConnection("127.0.0.1", endpoint(origin), timeout=12)
    try:
        conn.request("GET" if data is None else "POST", target, data, headers)
        response = conn.getresponse()
        fields = {}
        for name in sorted(CONTRACT_HEADERS):
            values = response.headers.get_all(name)
            if values:
                fields[name] = values[0] if len(values) == 1 else values
        raw = response.read(BOUND + 1)
        if len(raw) > BOUND:
            raise OSError("unexpected response size")
        try:
            body = ledger.decode(raw)
        except (ValueError, RecursionError):
            body = {"non_json": oracle.binary(raw)}
        return {"body": body, "headers": fields, "status": response.status, "transport": True}
    except http.client.HTTPException:
        raise OSError("incomplete HTTP exchange") from None
    finally:
        conn.close()


def validate_tokens(tokens):
    if (tokens.keys() != set(adapter.ROLES) or tokens["anonymous"] != ""
            or any(not isinstance(value, str) or not value.isprintable() or not value.strip()
                   for key, value in tokens.items() if key != "anonymous")
            or len(set(tokens.values())) != len(adapter.ROLES)):
        raise ValueError("invalid fixture role binding")


def pair(origins, credentials, observe):
    """Build the GET callback for rest.capture using F04 Origin-compatible objects."""
    if origins.keys() != set(ledger.SIDES) or credentials.keys() != set(ledger.SIDES):
        raise ValueError("missing private lab")
    pinned = {s: origins[s].lease for s in ledger.SIDES}
    seen = set()
    tokens = {}
    for side in ledger.SIDES:
        endpoint(origins[side])
        lease = pinned[side]
        validate_tokens(credentials[side])
        tokens[side] = dict(credentials[side])
        for value in (lease.base, lease.owner, lease.database, lease.repositories,
                      tokens[side]["reporter"], tokens[side]["outsider"]):
            if not isinstance(value, str) or not value.strip() or value in seen:
                raise ValueError("shared T02 fixture")
            seen.add(value)

    def get(side, role, target):
        if (side not in pinned or origins[side].lease != pinned[side]
                or target not in adapter.targets(role).values()):
            raise ValueError("unexpected T02 request")
        result = exchange(origins[side], tokens[side][role], target)
        valid, effects = observe(side, role)
        if type(valid) is not bool or not isinstance(effects, list):
            raise ValueError("missing effect observer")
        return dict(result, fixture_ok=valid, effects=effects.copy())

    return get
