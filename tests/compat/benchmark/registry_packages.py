"""W08 generic registry contracts for a disposable private project."""

import subprocess

import ce_sources
import ledger

ROOT = "/projects/:id/packages"
PACKAGE = ROOT + "/:package_id"
FILES = PACKAGE + "/package_files"
FILE = FILES + "/:package_file_id"
GENERIC = ROOT + "/generic/:package_name/*package_version/(*path/):file_name"
NAME = "w08-inert"
FILENAME = "fixture.bin"
V1, V2 = "1.0.0", "2.0.0"
PAYLOADS = {"first": b"\x00W08\xff1\n", "second": b"\x00W08\xfe2\r\n", "replacement": b"\x00W08\x80duplicate\n"}
ROUTES = {
    # method, route, HTTP status, RSpec family and example
    "publish": ("PUT", GENERIC, 201, "generic_packages", 441),
    "duplicate": ("PUT", GENERIC, 201, "generic_packages", 684),
    "select": ("PUT", GENERIC, 200, "generic_packages", 472),
    "denied": ("PUT", GENERIC, 403, "generic_packages", 393),
    "anonymous": ("GET", GENERIC, 401, "generic_packages", 1182),
    "download": ("GET", GENERIC, 200, "generic_packages", 1425),
    "absent": ("GET", GENERIC, 404, "generic_packages", 1366),
    "missing": ("GET", GENERIC, 404, "generic_packages", 1374),
    "list": ("GET", ROOT, 200, "project_packages", 200),
    "filter": ("GET", ROOT, 200, "project_packages", 212),
    "detail": ("GET", PACKAGE, 200, "project_packages", 419),
    "removed": ("GET", PACKAGE, 404, "project_packages", 426),
    "files": ("GET", FILES, 200, "package_files", 154),
    "file": ("GET", FILE + "/download", 200, "package_files", 585),
    "gone": ("GET", FILE + "/download", 404, "package_files", 603),
    "deny_file": ("DELETE", FILE, 403, "package_files", 371),
    "delete_file": ("DELETE", FILE, 204, "package_files", 379),
    "retry_file": ("DELETE", FILE, 404, "package_files", 416),
    "deny_package": ("DELETE", PACKAGE, 403, "project_packages", 1025),
    "delete_package": ("DELETE", PACKAGE, 204, "project_packages", 1033),
    "retry_package": ("DELETE", PACKAGE, 404, "project_packages", 1009),
}


def catalog(checkout):
    specs, result = {}, {}
    for case, (method, route, status, family, line) in ROUTES.items():
        path = f"spec/requests/api/{family}_spec.rb"
        if path not in specs:
            specs[path] = subprocess.check_output([*ce_sources.git(checkout), "show", ledger.CE + ":" + path])
        content = specs[path]
        anchor = content.splitlines()[line - 1].strip()
        if not anchor.startswith((b"it '", b'it "', b"it_behaves_like 'returning response status', :not_found")):
            raise ValueError("unavailable CE selector")
        result[case] = dict(route=method + " " + route, selector=f"{path}#L{line}", expected_status=status,
                            source_sha256=ledger.digest(content))
    return result


def plan():
    rows = []

    def step(case, version=V1, variant="first"):
        role = ("anonymous" if case == "anonymous" else "owner" if case.startswith(("delete_", "retry_"))
                else "developer" if case in ("publish", "duplicate", "select", "deny_file", "deny_package")
                else "reporter")
        rows.append(dict(case_id=f"w08.{stage}.{len(rows)}.{case}", stage=stage, role=role,
                         operation=case, version=version, variant=variant))

    def verify(version, variants):
        step("detail", version)
        step("files", version, variants)
        for variant in variants:
            step("file", version, variant)
        step("download", version, variants[-1])

    stage = "initial"
    step("list", ())
    step("denied")
    step("absent")
    step("publish")
    step("anonymous")
    step("missing")
    step("list", (V1,))
    verify(V1, ("first",))
    step("duplicate", V1, "replacement")
    verify(V1, ("first", "replacement"))
    stage = "restarted"
    step("list", (V1,))
    verify(V1, ("first", "replacement"))
    step("select", V2, "second")
    step("list", (V1, V2))
    step("filter", V2)
    verify(V2, ("second",))
    step("deny_package")
    step("deny_file", V1, "replacement")
    verify(V1, ("first", "replacement"))
    step("delete_file", V1, "replacement")
    step("retry_file", V1, "replacement")
    step("gone", V1, "replacement")
    verify(V1, ("first",))
    step("delete_package")
    step("removed")
    step("gone")
    step("absent")
    step("list", (V2,))
    stage = "deleted"
    step("retry_package")
    step("removed")
    step("gone")
    step("absent")
    step("list", (V2,))
    verify(V2, ("second",))
    return rows


def profile():
    for row in plan():
        method = ROUTES[row["operation"]][0]
        kind = "write" if method != "GET" else "read" if row["stage"] == "initial" else "readback"
        yield dict(case_id=row["case_id"], role=row["role"], data_state="private-packages",
                   config="duplicates-enabled", domain="W08", client="curl", driver="contract",
                   legs=list(ledger.LEGS), steps=[dict(id=row["stage"], kind=kind)])


def mappings(catalogue):
    for route in sorted({v["route"] for v in catalogue.values()}):
        rows = [r for r in plan() if catalogue[r["operation"]]["route"] == route]
        yield dict(kind="rest", id=route, domain="W08", fixture="private-packages", clients=["curl"],
                   roles=sorted({r["role"] for r in rows}), data_states=["private-packages"],
                   scenario_ids=[r["case_id"] for r in rows])


def number(value):
    return type(value) is int and value > 0


def expected_fields(data, **required):
    if not isinstance(data, dict):
        return ["object"]
    return ["field." + key for key, value in required.items()
            if key not in data or type(data[key]) is not type(value) or data[key] != value]


def payload_errors(headers, raw, expected, named):
    errors = []
    if raw != expected:
        errors.append("bytes")
    if headers.get("content-type", "").split(";")[0] != "application/octet-stream":
        errors.append("media_type")
    if headers.get("content-length") != str(len(expected)):
        errors.append("length")
    if named and headers.get("x-checksum-sha256") != ledger.digest(expected):
        errors.append("checksum")
    return errors


class Registry:
    def __init__(self):
        self.packages = {}
        self.files = {}

    def path(self, row):
        op, version, variant = row["operation"], row["version"], row["variant"]
        route = ROUTES[op][1]
        if route == GENERIC:
            filename = "absent.bin" if op == "missing" else FILENAME
            query = "?select=package_file" if op == "select" else ""
            return f"/generic/{NAME}/{version}/{filename}" + query
        if route == ROOT:
            query = f"?package_type=generic&package_name={NAME}&order_by=version&sort=asc"
            return query + ("&package_version=" + version if op == "filter" else "")
        if version not in self.packages:
            return None
        prefix = "/" + str(self.packages[version])
        if route == PACKAGE:
            return prefix
        if route == FILES:
            return prefix + "/package_files?order_by=id&sort=asc"
        if variant not in self.files:
            return None
        return prefix + "/package_files/" + str(self.files[variant]) + ("/download" if op in ("file", "gone") else "")

    @staticmethod
    def track(store, key, value, errors):
        if not number(value) or (key not in store and value in store.values()):
            errors.append("identity")
        elif store.setdefault(key, value) != value:
            errors.append("changed_identity")

    def package(self, data, version, errors):
        problems = expected_fields(data, name=NAME, package_type="generic", status="default", version=version)
        errors.extend(problems)
        if not problems:
            self.track(self.packages, version, data.get("id"), errors)

    def metadata(self, data, version, variant, errors):
        payload = PAYLOADS[variant]
        problems = expected_fields(data, file_name=FILENAME, size=len(payload), file_sha256=ledger.digest(payload))
        errors.extend(problems)
        if not problems:
            self.track(self.packages, version, data.get("package_id"), errors)
            self.track(self.files, variant, data.get("id"), errors)

    def examine(self, row, status, headers, raw):
        op, version, variant = row["operation"], row["version"], row["variant"]
        if status != ROUTES[op][2]:
            return ["status"]
        if status == 204:
            return [] if raw == b"" else ["body"]
        if op in ("download", "file"):
            return payload_errors(headers, raw, PAYLOADS[variant], op == "download")
        if status >= 400:
            return []
        if headers.get("content-type", "").split(";")[0] != "application/json":
            return ["media_type"]
        try:
            body = ledger.decode(raw)
        except ValueError:
            return ["invalid_json"]
        errors = []
        if op in ("list", "filter", "files"):
            expected = variant if op == "files" else (version,) if op == "filter" else version
            if not isinstance(body, list) or len(body) != len(expected):
                return ["count"]
            if headers.get("x-total") != str(len(body)) or headers.get("x-page") != "1":
                errors.append("pagination")
            for data, key in zip(body, expected, strict=True):
                if op == "files":
                    self.metadata(data, version, key, errors)
                else:
                    self.package(data, key, errors)
        elif op == "detail":
            self.package(body, version, errors)
        elif op == "select":
            if not isinstance(body, dict):
                return ["object"]
            self.track(self.files, variant, body.get("id"), errors)
        elif op in ("publish", "duplicate"):
            errors.extend(expected_fields(body, message="201 Created"))
        return errors


def execute(stage, registry, request, records):
    for row in plan():
        if row["stage"] != stage:
            continue
        op = row["operation"]
        path = registry.path(row)
        result = dict(case_id=row["case_id"], stage=stage, status=None, differences=[], outcome="blocked")
        records.append(result)
        if path is None:
            result["reason"] = "missing_identity"
            continue
        method = ROUTES[op][0]
        payload = PAYLOADS[row["variant"]] if method == "PUT" else None
        code, headers, raw = request(row["role"], method, path, payload)
        result["status"] = code
        errors = registry.examine(row, code, headers, raw)
        result.update(differences=errors, outcome="difference" if errors else "local_match")
        if op in ("file", "download") and code == 200:
            result.update(length=len(raw), content_equal=raw == PAYLOADS[row["variant"]])
            if op == "download":
                result["checksum_equal"] = "checksum" not in errors


def complete(records):
    if [(r["case_id"], r["stage"]) for r in records] != [(r["case_id"], r["stage"]) for r in plan()]:
        raise ValueError("incomplete W08 timeline")
    if any(r["differences"] for r in records):
        return "difference"
    if any((row["operation"] in ("file", "download") and record.get("content_equal") is not True)
           or (row["operation"] == "download" and record.get("checksum_equal") is not True)
           for record, row in zip(records, plan(), strict=True)):
        return "blocked"
    if any(r["outcome"] != "local_match" or r["status"] != ROUTES[case["operation"]][2]
           for r, case in zip(records, plan(), strict=True)):
        return "blocked"
    return "local_match"
