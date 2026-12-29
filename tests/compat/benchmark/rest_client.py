"""T02 transport for owned F03 loopback leases. No listener or URL command line."""

import http.client
import re

import ledger
import oracle
import rest_requests as plan

CONTRACT_HEADERS = {"content-type", "link", "location", "x-page", "x-per-page", "x-next-page",
                    "x-prev-page", "x-total", "x-total-pages"}
FILE_HEADERS = {"x-gitlab-" + key for key in ("file-name", "file-path", "size", "encoding", "content-sha256",
                                             "ref", "blob-id", "commit-id", "last-commit-id", "execute-filemode")}
CURSOR_HEADERS = {"x-next-cursor", "x-prev-cursor"}
BOUND = 256 * 1024


def endpoint(origin):
    """The supervisor verifies live ownership independently of the endpoint string."""
    lease = origin.lease
    match = re.fullmatch(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})", lease.base)
    if not match or not 1024 <= int(match[1]) <= 65535 or origin.verify() != lease:
        raise ValueError("unverified local fixture")
    return int(match[1])


def exchange(origin, token, target, payload=None, *, head=False, file_metadata=False):
    """Never use proxies, redirects, cookies or host-provided authorization."""
    if not target.startswith("/api/v4/") or "#" in target or ".." in target:
        raise ValueError("invalid fixture path")
    if file_metadata and not head:
        raise ValueError("file metadata requires HEAD")
    if head and payload is not None:
        raise ValueError("unexpected HEAD payload")
    headers = {"Accept": "application/json"}
    if token:
        headers["PRIVATE-TOKEN"] = token
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = ledger.encode(payload)
    conn = http.client.HTTPConnection("127.0.0.1", endpoint(origin), timeout=12)
    try:
        conn.request("HEAD" if head else "GET" if data is None else "POST", target, data, headers)
        response = conn.getresponse()
        fields = {}
        for name in sorted(CONTRACT_HEADERS | FILE_HEADERS if file_metadata else CONTRACT_HEADERS):
            values = response.headers.get_all(name)
            if values:
                fields[name] = values[0] if len(values) == 1 else values
        raw = response.read(BOUND + 1)
        if len(raw) > BOUND:
            raise OSError("unexpected response size")
        if head:
            body = None if not raw else {"unexpected_bytes": oracle.binary(raw)}
        else:
            try:
                body = ledger.decode(raw)
            except (ValueError, RecursionError):
                body = {"non_json": oracle.binary(raw)}
        return {"body": body, "headers": fields, "status": response.status, "transport": True}
    except http.client.HTTPException:
        raise OSError("incomplete HTTP exchange") from None
    finally:
        conn.close()


def resource_exchange(origin, token, method, path, payload, *, cursors=False):
    headers = {"Accept": "application/json"}
    if token:
        headers["PRIVATE-TOKEN"] = token
    if payload is not None:
        headers["Content-Type"] = "application/json"
    conn = http.client.HTTPConnection("127.0.0.1", endpoint(origin), timeout=15)
    try:
        conn.request(method, path, None if payload is None else ledger.encode(payload), headers)
        response = conn.getresponse()
        raw = response.read(BOUND+1)
        ledger.require(len(raw) <= BOUND and response.length in (0, None), "incomplete resource response")
        names = CONTRACT_HEADERS | CURSOR_HEADERS if cursors else CONTRACT_HEADERS
        observed = {k: response.getheader(k) for k in names if response.getheader(k) is not None}
        return response.status, observed, raw
    finally:
        conn.close()


def resource_projection(req, status, media, headers, body, *, cursors=False):
    names = CONTRACT_HEADERS | CURSOR_HEADERS if cursors else CONTRACT_HEADERS
    ledger.require(type(status) is int and 200 <= status <= 599 and type(media) is type(body) is bool
                   and isinstance(headers, list) and all(isinstance(k, str) for k in headers)
                   and headers == sorted(set(headers)) and set(headers) <= names - {"content-type"},
                   "invalid resource observation")
    checks = {"status": status == req["expected"], "content-type": media, **dict.fromkeys(headers, False), "body": body}
    return dict(id=req["id"], role=req["role"], step=req["step"], status=status, media_ok=media,
                headers=headers, body_ok=body, differences=[k for k, v in checks.items() if not v])


def validate_tokens(tokens):
    if (tokens.keys() != set(plan.ROLES) or tokens["anonymous"] != ""
            or any(not isinstance(value, str) or not value.isprintable() or not value.strip()
                   for key, value in tokens.items() if key != "anonymous")
            or len(set(tokens.values())) != len(plan.ROLES)):
        raise ValueError("invalid fixture role binding")


def pair(origins, credentials, observe):
    """Build the GET and HEAD callback for rest.capture using F04 Origin-compatible objects."""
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

    allowed = {(role, route.split()[0], target) for role in plan.ROLES for route in plan.ROUTES
               for target in plan.targets(role, route).values()}

    def request(side, role, target, method="GET"):
        if (side not in pinned or origins[side].lease != pinned[side]
                or (role, method, target) not in allowed):
            raise ValueError("unexpected T02 request")
        result = exchange(origins[side], tokens[side][role], target, head=method == "HEAD")
        valid, effects = observe(side, role)
        if type(valid) is not bool or not isinstance(effects, list):
            raise ValueError("missing effect observer")
        return dict(result, method=method, request=target, fixture_ok=valid, effects=effects.copy())

    return request
