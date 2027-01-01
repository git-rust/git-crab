"""Advance one disposable Guest grant across its original expiry boundary."""
from dataclasses import dataclass
from datetime import date
import re
from urllib.parse import quote

from ce_lab import require, run

# FOSS 1d622aeef067af01274e9569ac3760c8c15c7e1d, config/schedule.yml and
# spec/workers/remove_expired_members_worker_spec.rb. Advance only this Rails
# runner's time. Never issue an explicit membership deletion as a fallback.
CE = b"""
require 'active_support/testing/time_helpers'
project_id, member_id, user_id = %d, %d, %d
expiry = Date.iso8601('%s')
project = Project.find(project_id)
abort unless Project.count == 1 && project.private? && project.full_path == 'migration/nested/archive'
user = User.find(user_id)
abort unless user.username == 'accessguest' && user.active? && !user.admin?
member = Member.find_by!(id: member_id, user_id: user.id, source_type: 'Project',
                         source_id: project.id, access_level: 10, expires_at: expiry)
abort unless Date.current < expiry && Member.expired.none?
original = Member.order(:id).ids
Object.new.extend(ActiveSupport::Testing::TimeHelpers).travel_to(expiry + 1.day) do
  abort unless Member.expired.ids == [member.id]
  RemoveExpiredMembersWorker.new.perform
end
abort unless Date.current < expiry && Member.order(:id).ids == original - [member.id]
puts 'LAB_EXPIRED=1'
"""

# As in tests/server/migration_rehearsal/access.rs, age the grant, leaving
# its receipt and the source export at the original date for a real retry.
LOCAL = b"""
UPDATE members AS m
   SET expires_at = (statement_timestamp() AT TIME ZONE 'UTC')::date - 1
  FROM gitlab_member_imports AS i, forge_projects AS p, accounts AS a
 WHERE m.project_id=p.id AND p.api_id=:'project'::bigint
   AND m.username='guest' AND m.role='guest' AND m.username=a.username
   AND a.api_id=:'actor'::bigint AND forge_membership_active(m.expires_at)
   AND i.project_id=m.project_id AND i.username=m.username AND i.access_level=10
   AND i.source_container=:'project'::bigint AND i.source_user=:'source_user'::bigint
   AND i.source_member=:'member'::bigint AND i.expires_at=:'expiry'::date
   AND m.expires_at=i.expires_at
RETURNING (NOT forge_membership_active(m.expires_at))::integer;
"""


@dataclass(frozen=True)
class Grant:
    project: int
    member: int
    source_user: int
    expires_at: str

    def __post_init__(self):
        require(all(type(value) is int and value > 0 for value in (self.project, self.member, self.source_user)))
        require(isinstance(self.expires_at, str) and date.fromisoformat(self.expires_at).isoformat() == self.expires_at)

    def source(self, cid, actor):
        require(re.fullmatch("[a-f0-9]{64}", cid) and type(actor) is int and actor == self.source_user)
        script = CE % (self.project, self.member, self.source_user, self.expires_at.encode())
        receipt = run("docker", "exec", "-i", cid, "gitlab-rails", "runner", "-", data=script, timeout=240)
        require(re.findall(r"^LAB_EXPIRED=.*$", receipt, re.M) == ["LAB_EXPIRED=1"])

    def local(self, root, env, actor):
        dsn = env["DATABASE_URL"]
        socket = quote(str(root / "socket"), safe="")
        require(type(actor) is int and actor > 0 and root.name in ("converted", "restored")
                and re.fullmatch(r"postgresql://[\w.-]+@localhost/postgres\?host=" + re.escape(socket), dsn))
        receipt = run("psql", dsn, "-XqAt", "-v", "ON_ERROR_STOP=1",
                      "-v", f"project={self.project}", "-v", f"actor={actor}", "-v", f"member={self.member}",
                      "-v", f"source_user={self.source_user}", "-v", f"expiry={self.expires_at}", data=LOCAL, env=env)
        require(receipt.splitlines() == ["1"])
