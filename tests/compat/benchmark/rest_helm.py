"""Private Helm chart upload, channel indexes and archive identity."""

import base64
import gzip
import http.client
import io
import re
import tarfile
from datetime import datetime
from functools import lru_cache
from urllib.parse import quote

import ledger
import rest
import rest_client as client
import rest_npm as npm
import rest_snippet_notes as common

GROUP = "t02-helm"
PATH = GROUP + "/sample"
MODE = "single_engine_helm"
FIXTURE = "private-helm-channels"
STATE = "replaced-charts-and-prereleases"
ROLES, MEMBERS = npm.ROLES, npm.MEMBERS
USERS = {"owner": "swap-lab", "maintainer": "labmaint", "developer": npm.DEVELOPER,
         "reporter": "reporter", "outsider": "outsider"}
PROJECT = "/projects/:id/packages/helm"
OPERATIONS = dict(publish="POST " + PROJECT + "/api/:channel/charts",
                  index="GET " + PROJECT + "/:channel/index.yaml",
                  file="GET " + PROJECT + "/:channel/charts/:file_name.tgz")
ROUTES = {route: "helm." + name for name, route in OPERATIONS.items()}
NAME = "quartz"
STABLE, BETA = "stable", "beta-2"
# Package IDs follow the first publication of each name/version pair across channels.
CHARTS = {
    "low": (STABLE, NAME, "1.2.0"),
    "high": (STABLE, NAME, "1.10.0"),
    "preview": (BETA, NAME, "2.0.0-rc.1"),
    "cross": (BETA, NAME, "1.10.0"),
    "other": (STABLE, "basalt", "1.3.0"),
    "replace": (STABLE, NAME, "1.10.0"),
    "repeat": (STABLE, NAME, "1.10.0"),
    "single": ("candidate", NAME, "1.2.0"),
    "invalid": (STABLE, NAME, "3.0.0"),
    "denied": (BETA, NAME, "4.0.0"),
}
PUBLISHED = ("low", "high", "preview", "cross", "other", "replace", "repeat", "single")
BOUNDARY = "T02-Helm-Chart"
PINS = ledger.unique((path, sha) for sha, path in (
    ("c1132c9b4aa3d533d43f641316c4075418aad5f1cf21e79803482f350a79f020", "app/finders/packages/helm/package_files_finder.rb"),
    ("edd0bbe643b2f536c1c9aa3a7993dfed30b0e10761e0e5475f90ddd0d7aee05c", "app/finders/packages/helm/packages_finder.rb"),
    ("b2fdee9cfa785c61992ff71c780441d04a417ea93bfa6671b09ec62aa6ae9f4b", "app/models/packages/helm/file_metadatum.rb"),
    ("4708d3cafda67f5158dc2e86af6ff5a466d5ce14e3330d94e5903360718f191a", "app/models/packages/helm/metadata_cache.rb"),
    ("421d65997db43b3e4a4d7ca6cce19a861a9fb83fbd8d3190fbff0b1d2710ca2e", "app/models/packages/helm/package.rb"),
    ("891d5fea98fd750b190df98b5580a2ece5c6bc9943ae9cb12e81c128008249fc", "app/models/packages/package.rb"),
    ("3607137748f5f428b1a3d0e8b45927b4e9a7d411b8ec44719f96066fa14c7b84", "app/models/packages/package_file.rb"),
    ("b2fa6089208a0d3a2a005a6d700d71a681299b2e83f5677e2a42739c356496b5", "app/policies/project_policy.rb"),
    ("a28f67929ef69214f2e72ce99c4d6ec77404dde76b176173c5cb4bd44b56745d", "app/services/packages/create_package_file_service.rb"),
    ("6046db67bb3960b0414cb80c69e5d015ef01023f4ccd1c6283f741bfdb6e2a0c", "app/services/packages/create_temporary_package_service.rb"),
    ("3f9f3bee69b5ffdcb7f8e5f8ac584674c0ff96796b16d6e6c97f0a3e388555a0", "app/services/packages/helm/create_metadata_cache_service.rb"),
    ("a38e771c473c429639cc11d8e1358c86c164b2561e7028c620a57c558ac362f9", "app/services/packages/helm/create_package_file_service.rb"),
    ("7fbe5678d0322697cf07aba1c5d04f2dfd9f6b39c4335f51f7b633a149c3185e", "app/services/packages/helm/extract_file_metadata_service.rb"),
    ("78eb2281810689cf010911158e77bf0a7bc6b2e42b2b75262fe8517fab95584a", "app/services/packages/helm/generate_metadata_service.rb"),
    ("af1b3375bef57d089b33e59ebd89be0ba1241e0c0b3c6862dc7e351e4fad9567", "app/services/packages/helm/process_file_service.rb"),
    ("8269b2ccea2e6bc0e8f49c84d392fb8722bfb8c9fdb0966f251b454b0acf9187", "app/validators/json_schemas/helm_metadata.json"),
    ("aa495064cbb63c402f9d5f3d24030061ad94865c9be0461e3fab03955f47e749", "app/workers/packages/helm/extraction_worker.rb"),
    ("762e1d184b432a8473b2e9c83d68f10d8d594c740dd09305b8139315824c5228", "config/authz/roles/developer.yml"),
    ("2b26a0126e7d934f0dffa6aa7238b19fbb210546ab4cb7a1d942e29530c1b623", "config/authz/roles/maintainer.yml"),
    ("0a1888d90cd594d93216228b667b0161b24a8f8783e763999965e2dd261c1f7d", "config/authz/roles/owner.yml"),
    ("87d6cb3f8ac877a1c2023f60c5b2d8228b664fe7e9639da45b973da11495e211", "config/authz/roles/reporter.yml"),
    ("1b13fea584069b68fda5768900243ae24387f7678fdc96883d971316fcb703b3", "lib/api/api.rb"),
    ("24d1e5d0e2ee055ba03f05e5afdf52022de4352dfcf189a6bd1a31ee1854a53c", "lib/api/entities/helm/index.rb"),
    ("7858fc09360a2957923ebf6890151087a560433da183d3da3c613e35fb15686c", "lib/api/helm_packages.rb"),
    ("90ae0bccdbe1117b0d2c15965786c6406f21e5b1b892c3a40931e47575f1a69e", "lib/api/helpers.rb"),
    ("054b8f3329bfe8849c4a766ffb29f0c3db19466eb60cf3180035e37b10e2a4bb", "lib/api/helpers/packages/basic_auth_helpers.rb"),
    ("d86adacb61563aff56421e7caa0e27ccc870af1328195ee2841776aeef01d6c6", "lib/api/helpers/packages_helpers.rb"),
    ("0b09dce853963826d4cfa2a012f088faa323c094a2ac709e3ba7206ddea36059", "lib/api/helpers/related_resources_helpers.rb"),
    ("f5c36260ef81b711e2ef2cffc34fcde9d6a58e179b78d4ae0e102ea698b3ab93", "lib/gitlab/regex/packages.rb"),
    ("ebbcd4039e918baa9c6b59d7bfc1f51f4a2e28eb613e41144d48dbdccc941a93", "spec/requests/api/helm_packages_spec.rb"),
    ("75cc0567bae531d28ddd1b9d70ab619e1233ac5d9d70d1a5510bca516f99ef5f", "spec/services/packages/helm/create_package_file_service_spec.rb"),
    ("f858ce0efd831beaf9aa3436e1b834c72f1dede24449cd768d7c7329d510e258", "spec/services/packages/helm/extract_file_metadata_service_spec.rb"),
    ("df6efea02f6236f525a0bbb1d132a457c85031b1e0481624ea40587423d1d4d6", "spec/services/packages/helm/generate_metadata_service_spec.rb"),
    ("d4ec45305ceca69963f4fbc5425bfe61f248bdaf7b0fb51ca9774ddc6a63caad", "spec/services/packages/helm/process_file_service_spec.rb"),
    ("94f2e46e8bfb7f63ef8ab8ef2d555fcbbc7859ab66bfa90d7ddc22a0c8112e8b", "spec/support/shared_contexts/requests/api/helm_packages_shared_context.rb"),
    ("b514db5c7b302f261b8de227d43287d48651ab37dab420d074b69bcd1a4c915c", "spec/support/shared_examples/requests/api/helm_packages_shared_examples.rb"),
    ("eeca1644adab2fd9417d83e1275e5367683a04f67b18816902e72a6990d74984", "workhorse/internal/sendfile/sendfile.go"),
))


def check_ce(repo):
    for path, digest in PINS.items():
        raw = rest.git_blob(repo, ledger.CE, path)
        ledger.require(ledger.digest(raw) == digest, "changed Helm source")
        if path == "lib/api/api.rb":
            ledger.require(raw.decode().splitlines()[312].strip() == "mount ::API::HelmPackages",
                           "missing CE Helm mount")
        if path.endswith("/helm_metadata.json"):
            schema = ledger.decode(raw)
            ledger.require(all(set(schema["required"]) <= metadata(k).keys() <= schema["properties"].keys()
                               for k in PUBLISHED), "unexpected Helm metadata fields")


def metadata(key):
    channel, name, version = CHARTS[key]
    variant = "replace" if key == "repeat" else key
    return dict(apiVersion="v2", name=name, version=version, appVersion="1.02", type="application",
                description="Chart " + variant, keywords=[channel, variant], deprecated=False,
                maintainers=[dict(name="Fixture")], annotations={"example.invalid/track": channel})


def filename(key):
    _, name, version = CHARTS[key]
    return f"{name}-{version}.tgz"


def contents(key):
    doc = metadata(key)
    base = doc["name"] + "/"
    resources = {base + "values.yaml": ledger.encode({"track": CHARTS[key][0]}),
                 base + "templates/configmap.yaml": b"""apiVersion: v1
kind: ConfigMap
metadata:
  name: {{ .Release.Name }}-info
data:
  track: {{ .Values.track | quote }}
"""}
    if key != "invalid":
        resources[base + "Chart.yaml"] = ledger.encode(doc)
    return resources


@lru_cache(maxsize=12)
def archive(key):
    data = io.BytesIO()
    with gzip.GzipFile(fileobj=data, mode="wb", mtime=0, compresslevel=9) as stream:
        with tarfile.open(fileobj=stream, mode="w", format=tarfile.USTAR_FORMAT) as tar:
            for path, content in contents(key).items():
                entry = tarfile.TarInfo(path)
                entry.size = len(content)
                tar.addfile(entry, io.BytesIO(content))
    return data.getvalue()


def multipart(key):
    prefix = (f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="chart"; '
              f'filename="{filename(key)}"\r\nContent-Type: application/gzip\r\n\r\n')
    return prefix.encode() + archive(key) + f"\r\n--{BOUNDARY}--\r\n".encode()


def item(name, role, step, expected=200, *, key="repeat", channel=None, count=len(PUBLISHED), **opts):
    if expected >= 400 and "error" not in opts:
        opts["error"] = {"message": {401: "401 Unauthorized", 403: "403 Forbidden", 404: "404 Not Found"}[expected]}
    return dict(id=OPERATIONS[name], name=name, role=role, step=step, expected=expected, key=key,
                channel=channel or CHARTS[key][0], count=count, **opts)


def writes():
    roles = ("owner", "developer", "maintainer", "developer", "owner", "maintainer", "maintainer", "developer")
    for count, (key, role) in enumerate(zip(PUBLISHED, roles, strict=True), 1):
        yield item("publish", role, key, 201, key=key, count=count)
    yield item("publish", "owner", "no-chart", 400, key="invalid",
               error={"message": "400 Bad request - Chart.yaml not found within a directory"})
    for role, status in (("reporter", 403), ("outsider", 404), ("anonymous", 401)):
        yield item("publish", role, "denied", status, key="denied")


def missing(key, step, channel=None):
    return item("file", "reporter", step, 404, key=key, channel=channel, error={"message": "404 Not found"})


def reads():
    for role in ROLES:
        for key in ("repeat", "cross", "single"):
            channel = CHARTS[key][0]
            if role in MEMBERS:
                yield item("index", role, channel, key=key)
                yield item("file", role, channel, key=key)
            else:
                for name in ("index", "file"):
                    yield item(name, role, channel, 404 if role == "outsider" else 401, key=key)
    yield item("index", "reporter", "empty", channel="empty")
    for key in ("low", "preview", "other"):
        yield item("file", "reporter", key, key=key)
        yield missing(key, "wrong-" + key, channel=BETA if CHARTS[key][0] == STABLE else STABLE)
    for key in ("invalid", "denied"):
        yield missing(key, "missing-" + key)
    yield item("file", "reporter", "range", 206, key="cross", range="bytes=-19")


def requests(restart):
    if not restart:
        yield from writes()
    yield from reads()


def readbacks(req):
    key, count = req["key"], req["count"]
    checks = [item("index", "reporter", "check", key=key, count=count)]
    if req["expected"] != 201:
        checks.append(missing(key, "check"))
    else:
        checks.append(item("file", "reporter", "check", key=key))
    if key in ("cross", "replace", "repeat"):
        checks.append(item("file", "reporter", "isolation", key="high" if key == "cross" else "cross"))
    return checks


def context(req, ids):
    project = quote(PATH, safe="") if req["role"] == "reporter" else str(ids["project"])
    return "/api/v4" + PROJECT.replace(":id", project)


def target(req, ids):
    method, path = req["id"].split()
    path = path.replace(PROJECT, context(req, ids)).replace(":channel", req["channel"])
    return method, path.replace(":file_name.tgz", filename(req["key"]))


def digest():
    plan = list(requests(False))
    wire = [[*target(r, {"project": 47}), ledger.digest(multipart(r["key"])) if r["name"] == "publish" else None]
            for r in plan]
    return ledger.digest(ledger.encode([PINS, ROUTES, PATH, USERS, CHARTS, plan, list(reads()), wire,
                                        [readbacks(r) for r in writes()]]))


def exchange(origin, token, req, ids):
    method, path = target(req, ids)
    headers, data = {"Accept": "*/*"}, None
    if token:
        local = (USERS[req["role"]] + ":" + token).encode()
        headers["Authorization"] = "Basic " + base64.b64encode(local).decode()
    if method == "POST":
        headers["Content-Type"] = "multipart/form-data; boundary=" + BOUNDARY
        data = multipart(req["key"])
    if "range" in req:
        headers["Range"] = req["range"]
    conn = http.client.HTTPConnection("127.0.0.1", client.endpoint(origin), timeout=12)
    try:
        try:
            conn.request(method, path, data, headers)
            response = conn.getresponse()
        except BrokenPipeError:
            response = conn.getresponse()
            ledger.require(response.status >= 400, "incomplete Helm upload")
        raw = response.read(client.BOUND+1)
        ledger.require(len(raw) <= client.BOUND and response.length in (0, None), "incomplete Helm response")
        names = client.CONTRACT_HEADERS | {"content-length", "content-range", "last-modified", "accept-ranges",
                                           "www-authenticate", "x-checksum-sha256"}
        fields = {k: response.getheader(k) for k in names if response.getheader(k) is not None}
        return response.status, fields, raw
    finally:
        conn.close()


def decode_index(raw):
    """Only the manual execution needs PyYAML. Preserve nanoseconds and string appVersions."""
    import yaml

    def build(node):
        kind = node.tag.removeprefix("tag:yaml.org,2002:")
        if isinstance(node, yaml.MappingNode) and kind == "map":
            pairs = [(build(k), build(v)) for k, v in node.value]
            ledger.require(all(isinstance(k, str) for k, _ in pairs), "non-string Helm key")
            return ledger.unique(pairs)
        if isinstance(node, yaml.SequenceNode) and kind == "seq":
            return [build(item) for item in node.value]
        if isinstance(node, yaml.ScalarNode):
            if kind in ("str", "timestamp"):
                return node.value
            if kind == "bool" and node.value in ("true", "false"):
                return node.value == "true"
        raise ValueError("unsupported Helm value")

    try:
        text = raw.decode("utf-8")
        blocked = (yaml.tokens.AliasToken, yaml.tokens.AnchorToken, yaml.tokens.TagToken)
        if any(isinstance(t, blocked) for t in yaml.scan(text, Loader=yaml.SafeLoader)):
            return None
        node = yaml.compose(text, Loader=yaml.SafeLoader)
        return build(node) if node else None
    except (yaml.YAMLError, ValueError, TypeError, RecursionError):
        return None


def stamp(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{9}Z", value):
        return False
    try:
        datetime.strptime(value[:19], "%Y-%m-%dT%H:%M:%S")
        return True
    except ValueError:
        return False


def expected_keys(req):
    # CE orders the first batch by package ID descending after selecting the latest file in each channel.
    order, current = {}, {}
    for key in PUBLISHED[:req["count"]]:
        channel, name, version = CHARTS[key]
        order.setdefault((name, version), len(order))
        if channel == req["channel"]:
            current[name, version] = key
    result = {}
    for name, version in sorted(current, key=order.get, reverse=True):
        result.setdefault(name, []).append(current[name, version])
    return result


def entry(key, created):
    return dict(metadata(key), created=created, urls=["charts/" + filename(key)], digest=ledger.digest(archive(key)))


def shape(row, example):
    if type(row) is not type(example):
        return False
    if isinstance(row, dict):
        return row.keys() == example.keys() and all(shape(row[k], example[k]) for k in example)
    if isinstance(row, list):
        return all(shape(item, example[0]) for item in row)
    return True


def index_body(req, row, ids, stamps):
    if (not isinstance(row, dict) or row.keys() != {"apiVersion", "entries", "generated", "serverInfo"}
            or not stamp(row.get("generated")) or not isinstance(row.get("entries"), dict)
            or not isinstance(row.get("serverInfo"), dict) or not isinstance(row.get("apiVersion"), str)):
        return False, False, False
    entries = row["entries"]
    example = entry("low", row["generated"])
    if not all(isinstance(values, list) and all(shape(e, example) and stamp(e["created"]) for e in values)
               for values in entries.values()):
        return False, False, False
    wanted = expected_keys(req)
    body = (row["apiVersion"] == "v1" and row["serverInfo"] == {"contextPath": context(req, ids)}
            and entries.keys() == wanted.keys())
    order = entries.keys() == wanted.keys()
    observations = {}
    for name, keys in wanted.items():
        values = entries.get(name, [])
        expected = {CHARTS[key][2]: key for key in keys}
        versions = [item["version"] for item in values]
        order &= versions == list(expected)
        body &= len(versions) == len(expected) and set(versions) == expected.keys()
        for item in values:
            key = expected.get(item["version"])
            body &= (key is not None and item["created"] <= row["generated"]
                     and stamps.get(key, item["created"]) == item["created"]
                     and ledger.encode(item) == ledger.encode(entry(key, item["created"])))
            observations[key] = item["created"]
    if body:
        stamps.update(observations)
    return body, True, order


def valid(req, fields, raw, ids, stamps):
    expected, name = req["expected"], req["name"]
    if expected == 200 and name == "index":
        doc = decode_index(raw)
        body, schema, order = index_body(req, doc, ids, stamps)
        if schema:
            # Generation time can change per request. File creation times must survive restart.
            doc.pop("generated")
            raw = ledger.encode(doc)
        return body, schema, order, ledger.digest(raw)
    digest = ledger.digest(raw)
    if expected < 400 and name == "file":
        data = archive(req["key"])
        span, body = None, data
        if expected == 206:
            span, body = f"bytes {len(data)-19}-{len(data)-1}/{len(data)}", data[-19:]
        schema = (fields.get("content-length") == str(len(body)) and fields.get("content-range") == span
                  and npm.http_date(fields.get("last-modified")) and fields.get("accept-ranges") == "bytes")
        return (raw == body and schema and fields.get("x-checksum-sha256", ledger.digest(data)) == ledger.digest(data),
                schema if expected == 200 else None, None, digest)
    try:
        row = ledger.decode(raw)
    except (ValueError, RecursionError):
        row = None
    if "error" in req:
        return row == req["error"], None, None, digest
    return row == {"message": "201 Created"}, isinstance(row, dict) and isinstance(row.get("message"), str), None, digest


def media_ok(req, fields):
    media = "application/json"
    if req["expected"] in (200, 206):
        media = "text/yaml" if req["name"] == "index" else "application/octet-stream"
    return fields.get("content-type", "").split(";")[0] == media


def project(req, status, media, headers, body, schema_ok, protocol_ok, alternate_ok, order_ok):
    row = common.project(req, status, media, headers, body, schema_ok)
    listing = req["name"] == "index" and req["expected"] == 200
    write = req["name"] == "publish"
    ledger.require(type(protocol_ok) is bool, "missing Helm protocol comparison")
    ledger.require(type(alternate_ok) is bool if req["name"] == "publish" else alternate_ok is None,
                   "invalid Helm readback")
    ledger.require(type(order_ok) is bool if listing or write else order_ok is None, "invalid Helm index order")
    ledger.require(schema_ok is not False or not (body or (listing and order_ok)), "inconsistent Helm entity comparison")
    ledger.require(not write or not alternate_ok or order_ok, "missing Helm readback order")
    for key, value in (("protocol", protocol_ok), ("alternate", alternate_ok), ("order", order_ok)):
        if value is False:
            row["differences"].append(key)
    return dict(row, protocol_ok=protocol_ok, alternate_ok=alternate_ok, order_ok=order_ok)


def observe(req, origin, credentials, ids, stamps):
    status, fields, raw = exchange(origin, credentials[req["role"]], req, ids)
    body, shape, order, digest = valid(req, fields, raw, ids, stamps)
    other = None
    if req["name"] == "publish":
        results = [observe(read, origin, credentials, ids, stamps)[0] for read in readbacks(req)]
        other = all(not row["differences"] for row in results)
        order = results[0]["order_ok"]
    challenge = 'Basic realm="GitLab Packages Registry"' if req["expected"] == 401 else None
    row = project(req, status, media_ok(req, fields), npm.unexpected(fields), body,
                  shape if status == req["expected"] else None, fields.get("www-authenticate") == challenge,
                  other, order)
    return row, [row, fields, digest]


def read(origin, credentials, _commit, _pid, *, ids, handles):
    rows, snapshots = [], []
    stamps = handles.setdefault("created", {})
    for req in requests(handles.get("published", False)):
        row, snapshot = observe(req, origin, credentials, ids, stamps)
        rows.append(row)
        if req["name"] != "publish":
            snapshots.append(snapshot)
    handles["published"] = True
    return rows, snapshots
