"""GitCrab-only T02 tag list checks, separate from the no-tags branch fixture."""

from urllib.parse import urlencode

import ledger
import rest
import rest_branches as adapter
import rest_client as client
import rest_requests as plan

ROUTE = "GET /projects/:id/repository/tags"
TAGS = ("alpha", "rel-1", "rel-2", "rel-3", "zulu")
SIZE = 2


def check_ce(checkout):
    for path, number, prefix in (
        ("lib/api/api.rb", 454, "mount ::API::Tags"),
        ("lib/api/tags.rb", 56, "get ':id/repository/tags',"),
        ("spec/requests/api/tags_spec.rb", 134, "context 'when keyset pagination is requested without a cursor'"),
    ):
        lines = rest.git_blob(checkout, ledger.CE, path).decode().splitlines()
        if not lines[number - 1].strip().startswith(prefix):
            raise ValueError("unexpected CE tag source")


def check_refs(raw, commit):
    if sorted(raw.splitlines()) != [commit + "\trefs/tags/" + name for name in TAGS]:
        raise ValueError("unexpected tag refs")


def requests(pid):
    """Build every target from fixture facts. Never follow a server-supplied link."""
    for project, addressing in ((str(pid), "id"), ("swap-lab/sample", "path")):
        path = (plan.ROOT if addressing == "path" else f"/api/v4/projects/{pid}/repository/") + "tags"
        prefix = "" if addressing == "id" else "path-"

        def case(step, names, query, headers, role="reporter"):
            return dict(step=prefix + step, target=path + "?" + urlencode(query), names=list(names),
                        route=addressing, headers=headers, role=role)

        filters = dict(order_by="name", sort="asc")
        for step, page, search, items in (
            ("first", 1, None, TAGS), ("second", 2, None, TAGS), ("last", 3, None, TAGS),
            ("exhausted", 4, None, TAGS), ("filtered", 1, "^rel-", TAGS[1:4]),
            ("filtered-last", 2, "^rel-", TAGS[1:4]), ("empty", 1, "^absent", ()),
        ):
            params = filters if search is None else dict(filters, search=search)
            fields = adapter.page_fields(page, len(items), per_page=SIZE, id=project, **params)
            headers = {k.removeprefix("/headers/"): v for k, v in fields.items() if k.startswith("/headers/")}
            # CE tags_spec.rb:223-241 deliberately omits prev beyond the last bounded page.
            if step == "exhausted":
                headers["x-prev-page"] = ""
                del headers["link"]["prev"]
            yield case(step, items[(page - 1) * SIZE:page * SIZE], dict(params, page=page, per_page=SIZE), headers)

        params = dict(filters, pagination="keyset", per_page=SIZE)
        for step, start in (("cursor", 0), ("cursor-next", 2), ("cursor-last", 4)):
            query = dict(params, page_token=TAGS[start - 1]) if start else params
            names = TAGS[start:start + SIZE]
            headers = {}
            if len(names) == SIZE:
                headers["link"] = {"next": dict(params, page="1", id=project, page_token=names[-1], per_page=str(SIZE))}
            yield case(step, names, query, headers)

        for role in ("outsider", "anonymous"):
            yield case(role, (), params, {}, role)


def digest():
    return ledger.digest(ledger.encode(list(requests(1))))


def inspect(response, case, base, commit):
    fields = response["headers"].copy()
    body = response["body"]
    denied = case["role"] != "reporter"
    differences = []
    if response["status"] != (404 if denied else 200):
        differences.append("status")
    media = fields.pop("content-type", None)
    if not isinstance(media, str) or media.split(";")[0].strip().lower() != "application/json":
        differences.append("content-type")
    if "link" in fields:
        fields["link"] = adapter.links(fields["link"], base, case["target"].partition("?")[0])
    expected = case["headers"]
    differences.extend(key for key in sorted(fields.keys() | expected.keys())
                       if key not in fields or key not in expected or fields[key] != expected[key])
    if denied:
        if body != plan.DENIED:
            differences.append("denied")
    elif not isinstance(body, list) or not all(isinstance(item, dict) for item in body):
        differences.append("body")
    else:
        if [item.get("name") for item in body] != case["names"]:
            differences.append("names")
        if any(item.get("target") != commit or not isinstance(item.get("commit"), dict)
               or item["commit"].get("id") != commit for item in body):
            differences.append("identity")
    return dict(id=ROUTE, step=case["step"], role=case["role"], route=case["route"],
                status=response["status"], differences=differences)


def read(origin, credentials, commit, pid):
    rows, responses = [], []
    for case in requests(pid):
        response = client.exchange(origin, credentials[case["role"]], case["target"])
        rows.append(inspect(response, case, origin.base, commit))
        responses.append(response)
    return rows, responses
