"""D05. Native attachment aliases and replay on a disposable import."""
import conversion_readers as readers
import ledger
import rest_uploads


def check(app, tokens, names, ids, item, target, *, removed, delete):
    reads = set()
    denials = set()
    readers.check_users(app, tokens, names, ids)
    row = item.metadata
    prefix = f"/api/v4/projects/{row['project_id']}/uploads"
    source = f"/{row['id']}"
    named = f"/{row['secret']}/{row['filename']}"
    actor = dict(id=ids["owner"], username=item.owner, name=item.owner, public_email=None)
    listing = [] if removed else [dict(id=row["id"], size=len(item.data), filename=row["filename"],
                                       created_at=row["created_at"], uploaded_by=actor)]

    def request(role, method, suffix, expected):
        status, media, raw = rest_uploads.exchange(app, tokens.get(role, ""), method, prefix+suffix, None)
        ledger.require(status == expected, "different attachment status")
        if method == "GET":
            reads.add((role, suffix))
        elif status != 204:
            denials.add(role)
        if status == 204:
            ledger.require(not raw, "nonempty removal")
        elif status != 200:
            ledger.require(media == "application/json" and item.data not in raw, "unexpected error response")
        elif suffix:
            ledger.require(media == "application/octet-stream" and raw == item.data, "different attachment bytes")
        else:
            ledger.require(media == "application/json" and ledger.encode(ledger.decode(raw)) == ledger.encode(listing),
                           "different attachment listing")

    for role in (*readers.ROLES, "anonymous"):
        private = role in ("outsider", "anonymous")
        restricted = 404 if private else 403
        request(role, "GET", "", 200 if role == "owner" else restricted)
        for suffix in (source, f"/{target}", named):
            allowed = role == "owner" or (suffix == named and not private)
            request(role, "GET", suffix, (404 if removed else 200) if allowed else restricted)
    if delete:
        for role, status in (("developer", 403), ("reporter", 403), ("outsider", 404), ("anonymous", 401)):
            request(role, "DELETE", source, status)
        request("owner", "DELETE", source, 204)
    ledger.require(len(reads) == 20 and len(denials) == (4 if delete else 0), "incomplete attachment coverage")
    return len(reads), len(denials)


def rehearse(home, env, binary, item, target, mapping):
    start = readers.prepare(home, env, binary, mapping, run=item.run, owner=item.owner,
                            owner_id=item.metadata["uploaded_by"])
    totals = dict(starts=0, roles=len(readers.ROLES)+1, reads=0, denied_deletes=0, deleted_by_source_id=False)

    def observe(*, removed=False, delete=False):
        with start() as (app, tokens, names, ids):
            reads, denied = check(app, tokens, names, ids, item, target, removed=removed, delete=delete)
        totals["starts"] += 1
        totals["reads"] += reads
        totals["denied_deletes"] += denied
        if delete:
            totals["deleted_by_source_id"] = True
        return dict(totals)

    observe()
    observe(delete=True)
    return observe
