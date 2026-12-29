"""W07. Private ownership transfer and inert annual schedules under CE's default worker."""

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import ledger
import pipelines
import pipelines_contract as c

SPEC = "spec/requests/api/ci/pipeline_schedules_spec.rb"
MODEL = "app/models/ci/pipeline_schedule.rb"
RULES = {
    "take": (SPEC, 924, "from(developer).to(maintainer)"),
    "take-status": (SPEC, 926, "have_gitlab_http_status(:created)"),
    "previous-owner": (SPEC, 866, "have_gitlab_http_status(:forbidden)"),
    "calendar": (MODEL, 164, "cron_changed? || cron_timezone_changed?"),
    "worker": (MODEL, 129, "['pipeline_schedule_worker']['cron']"),
    "worker-config": ("config/gitlab.yml.example", 742, "pipeline_schedule_worker:"),
    "worker-cadence": ("config/gitlab.yml.example", 743, 'cron: "3-59/10 * * * *"'),
    "worker-pickup": ("app/models/concerns/cron_schedulable.rb", 23, "cron_worker_next_run_from(ideal_next_run)"),
}
BASE = dict(description="year boundary", ref="refs/heads/main", active=False)
YEAR = dict(cron="57 23 31 12 *", cron_timezone="UTC")
OFFSET = dict(YEAR, cron_timezone="Asia/Kathmandu")
LEAP = dict(cron="57 23 29 2 *", cron_timezone="America/New_York")
SUMMER = dict(cron="57 23 1 7 *", cron_timezone="America/New_York")
UTC = timezone.utc


def worker(after):
    minute = after.replace(second=0, microsecond=0)
    return minute + timedelta(minutes=(3 - minute.minute) % 10 or 10)


def pickup(after, config):
    """The four fixture schedules have fixed local times outside DST gaps and folds."""
    ledger.require(config in (YEAR, OFFSET, LEAP, SUMMER) and after.utcoffset() is not None, "unknown calendar")
    minute, hour, day, month = map(int, config["cron"].split()[:4])
    zone = ZoneInfo(config["cron_timezone"])
    first = after.astimezone(zone).year
    for year in range(first, first + 9):
        try:
            event = datetime(year, month, day, hour, minute, tzinfo=zone).astimezone(UTC)
        except ValueError:
            continue  # February 29 in a common year.
        if event > after:
            return event if worker(after.astimezone(UTC)) == event else worker(event)
    raise ValueError("unresolved calendar")


class Schedule(pipelines.Journey):
    def __init__(self, http, ids, pid, names, clock=lambda: datetime.now(UTC)):
        super().__init__(http, ids, pid, None)
        self.users, self.clock = names, clock
        self.schedule_id = None
        self.created = self.updated = self.due = None
        self.owner, self.config = "owner", YEAR
        self.ready = True

    def storage_matches(self, witness):
        if not isinstance(witness, dict) or not c.matches(witness, dict(plays=0, pipelines=0, jobs=0)):
            return False
        rows = witness.get("schedules")
        if not isinstance(rows, list) or len(rows) != 1 or self.schedule_id is None:
            return False
        fields = dict(BASE, **self.config, id=self.schedule_id, owner=self.users[self.owner])
        return (c.matches(rows[0], fields) and self.due is not None
                and c.stamp(rows[0].get("next_run_at")) == self.due
                and c.stamp(rows[0].get("created_at")) == self.created
                and c.stamp(rows[0].get("updated_at")) == self.updated)

    def send(self, selector, action, actor, **options):
        keys = () if action in ("schedule_create", "schedules") else (self.schedule_id,)
        body = self.request(selector, action, *keys, actor=actor, blocked=not self.ready, **options)
        if self.row["differences"] or self.row["status"] == "blocked":
            self.ready = False
        return body

    def inspect(self, data, *, listing=False):
        if not isinstance(data, dict):
            return False
        self.check(c.matches(data, dict(BASE, **self.config, id=self.schedule_id)), "schedule")
        user = dict(id=self.ids[self.owner], username=self.users[self.owner], state="active")
        self.check(c.matches(data.get("owner"), user), "owner")
        self.check(c.stamp(data.get("next_run_at")) == self.due, "worker_time")
        self.check(c.stamp(data.get("created_at")) == self.created, "creation_time")
        self.check(c.stamp(data.get("updated_at")) == self.updated, "update_time")
        if not listing:
            self.check(c.matches(data, dict(last_pipeline=None)), "last_pipeline")
        self.ready = self.ready and not self.row["differences"]
        return self.ready

    def change(self, selector, action, actor, payload, *, calendar=None):
        begin = self.clock()
        body = self.send(selector, action, actor, data=payload, status=200 if action == "schedule_edit" else 201)
        end = self.clock()
        if not self.ready:
            return
        ledger.require(begin <= end, "clock moved backwards")
        if action == "schedule_create":
            self.schedule_id = body.get("id")
            if not self.check(c.positive(self.schedule_id), "identity"):
                self.ready = False
                return
            self.created = c.stamp(body.get("created_at"))
            self.check(self.created is not None and begin-timedelta(seconds=5) <= self.created <= end+timedelta(seconds=5),
                       "creation_window")
        stamp = c.stamp(body.get("updated_at"))
        self.check(stamp is not None and self.created is not None and (self.updated or self.created) <= stamp
                   and begin-timedelta(seconds=5) <= stamp <= end+timedelta(seconds=5), "update_window")
        self.updated = stamp
        self.owner = actor
        if calendar is not None:
            self.config = calendar
            self.due = pickup(begin, calendar)
            ledger.require(self.due == pickup(end, calendar), "ambiguous calendar boundary")
        self.inspect(body)

    def seed(self):
        self.change("create.utc", "schedule_create", "owner", dict(BASE, **YEAR), calendar=YEAR)
        self.send("take.denied", "schedule_take", "reporter", data={}, status=403)
        self.inspect(self.send("take.unchanged", "schedule", "owner"))
        self.change("take.maintainer", "schedule_take", "maintainer", {})
        self.send("edit.former-owner", "schedule_edit", "owner", data=dict(description="denied"), status=403)
        self.inspect(self.send("edit.unchanged", "schedule", "maintainer"))
        self.change("edit.offset", "schedule_edit", "maintainer",
                    dict(cron_timezone=OFFSET["cron_timezone"]), calendar=OFFSET)

    def verify(self, stage):
        for role in ("maintainer", "reporter"):
            self.inspect(self.send(stage+"."+role+".detail", "schedule", role))
            rows = self.send(stage+"."+role+".history", "schedule_history", role)
            if rows is not None and not self.check(rows == [], "history"):
                self.ready = False
        for scope in ("active", "inactive"):
            rows = self.send(stage+"."+scope, "schedules", "owner", query=dict(scope=scope))
            if rows is None:
                continue
            if not self.check(len(rows) == int(scope == "inactive"), "visibility"):
                self.ready = False
            elif rows:
                self.inspect(rows[0], listing=True)

    def resume(self):
        self.change("restart.leap", "schedule_edit", "maintainer", LEAP, calendar=LEAP)
        self.inspect(self.send("restart.leap.detail", "schedule", "owner"))
        self.change("restart.summer", "schedule_edit", "maintainer", dict(cron=SUMMER["cron"]), calendar=SUMMER)
        self.change("restart.take-back", "schedule_take", "owner", {})
        self.send("restart.previous-owner", "schedule_edit", "maintainer", data=dict(description="denied"), status=403)
        self.verify("final.verify")
