"""Translate the three CE Users API QA examples for an isolated owner fixture."""

import ingest
import ledger

SOURCE = "./qa/specs/features/api/9_tenant_scale/users_spec.rb"
MAPPING = {
    SOURCE + "[1:1:1]": ("list", 11, None),
    SOURCE + "[1:1:2]": ("known", 18, ["owner"]),
    SOURCE + "[1:1:3]": ("absent", 27, []),
}


def case(name):
    action, _, _ = MAPPING[name]
    return dict(
        case_id="qa.users." + action,
        role="owner",
        data_state="owner_and_unused_name",
        config="stock",
        domain="W01",
        driver="qa",
        client="translated.users.v4",
        legs=["A"],
        steps=[dict(id="read", kind="read")],
    )


def policy(name):
    return dict(
        version=1,
        case_id=case(name)["case_id"],
        steps=[
            dict(
                id="read",
                status=200,
                effects=0,
                fields={"/body": {"op": "expect", "value": MAPPING[name][2]}},
            )
        ],
    )


def project(action, body, owner):
    # The unfiltered example asserts only HTTP 200. No user attributes enter evidence.
    if action == "list":
        return None
    if not isinstance(body, list):
        return "invalid_shape"
    return [
        "owner" if isinstance(row, dict) and row.get("username") == owner else "other"
        for row in body
    ]


def produce(run, scope, profile, side, read, owner, absent):
    """Use a caller-supplied authenticated GET confined to a disposable local lab."""
    ledger.validate_run(run, scope, profile)
    ledger.require(
        side in ledger.SIDES
        and isinstance(owner, str)
        and owner.strip()
        and isinstance(absent, str)
        and absent.strip()
        and owner.casefold() != absent.casefold(),
        "invalid user fixture",
    )
    cases = {row["case_id"]: row for row in profile}
    ledger.require(
        len(cases) == len(profile)
        and all(cases.get(case(name)["case_id"]) == case(name) for name in MAPPING),
        "inconsistent users profile",
    )
    try:
        status, user = read("/api/v4/user", {})
        identified = (
            type(status) is int
            and status == 200
            and isinstance(user, dict)
            and user.get("username") == owner
        )
        unavailable = "invalid_oracle" if side == "reference" else "lab_error"
    except OSError:
        identified, unavailable = False, "lab_error"
    records = []
    for name, (action, _, _) in MAPPING.items():
        event = dict(
            run_id=run["run_id"],
            case_id=case(name)["case_id"],
            leg="A",
            attempt=1,
            step="read",
            side=side,
            state="observed",
        )
        if not identified:
            event["state"] = unavailable
            records.append((event, {"reason": "fixture"}))
            continue
        query = {} if action == "list" else {"username": owner if action == "known" else absent}
        try:
            status, body = read("/api/v4/users", query)
            ledger.require(type(status) is int and 100 <= status <= 599, "missing HTTP status")
            data = dict(
                transport=True,
                fixture_ok=identified,
                status=status,
                headers={},
                effects=[],
                body=project(action, body, owner),
            )
        except OSError:
            event["state"] = "lab_error"
            data = {"reason": "transport"}
        records.append((event, data))
    return ingest.shard(run, "qa", records)
