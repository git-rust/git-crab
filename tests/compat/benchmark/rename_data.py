"""Private R00 namespace transfer fixture and independent graph constraints."""

import base64
import re

import ledger
import pipelines_contract as contract

SOURCE = "qa-source"
TARGET = "qa-target"
OLD = SOURCE + "/origin"
MOVED = TARGET + "/origin"
FINAL = TARGET + "/renamed"
FORK = "swap-lab/private-copy"
TITLE = "Pending R00needle"
REMOVED = "Pending removed"
PROOF = b"R00-needle\n"
BLOB = b"R00\x00byte integrity\n"
REPLACEMENT_BLOB = b"R00\x00byte Integrity\n"


def pointer(blob):
    return (
        f"version https://git-lfs.github.com/spec/v1\noid sha256:{ledger.digest(blob)}\nsize {len(blob)}\n"
    ).encode()


POINTER = pointer(BLOB)
IMAGE = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/p9sAAAAASUVORK5CYII="
)
SOURCE_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+ip1sAAAAASUVORK5CYII="
)
FORK_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)
REPLACEMENT_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNs+A8AAgUBgQvw1B0AAAAASUVORK5CYII="
)
FILES = {
    "proof.txt": PROOF,
    "proof.bin": POINTER,
    ".gitattributes": b"*.bin filter=lfs diff=lfs merge=lfs -text\n",
    ".gitlab-ci.yml": b"pending:\n  script: ':'\n",
}
PROJECTS = "spec/requests/api/projects_spec.rb"
GIT_HTTP = "spec/requests/git_http_spec.rb"
RULES = {
    "wiki_attachment": ("spec/requests/api/wikis_spec.rb", 752, "url: file_path"),
    "wiki_access": ("app/controllers/concerns/wiki_actions.rb", 30, "before_action :authorize_read_wiki!"),
    "wiki_blob": ("app/controllers/concerns/wiki_actions.rb", 459, "wiki.repository.blob_at(wiki.default_branch"),
    "wiki_alias": ("app/controllers/concerns/routable_actions.rb", 55, "status: :moved_permanently"),
    "pipeline_api": ("lib/api/ci/pipelines.rb", 129, ".execute(:api, ignore_skip_ci: true"),
    "pipeline_list": ("lib/api/ci/pipelines.rb", 96, "PipelinesFinder.new(user_project, current_user, params)"),
    "job_list": ("lib/api/ci/jobs.rb", 69, "user_project.builds.order(id: :desc)"),
    "pipeline_lookup": ("lib/api/ci/pipelines.rb", 507, "user_project.all_pipelines.find(params[:pipeline_id])"),
    "pipeline_jobs": ("lib/api/ci/pipelines.rb", 221, "user_project.all_pipelines.find(params[:pipeline_id])"),
    "job_project": ("lib/api/helpers.rb", 422, "user_project.builds.find(id.to_i)"),
    "job_detail": ("lib/api/ci/jobs.rb", 95, "find_build!(params[:job_id])"),
    "issue_create": ("lib/api/issues.rb", 371, "authorize! :create_issue, user_project"),
    "issue_search": ("lib/api/search.rb", 12, "issues: Entities::IssueBasic"),
    "issue_author": ("lib/api/entities/issue_basic.rb", 23, "expose :author, using: Entities::UserBasic"),
    "issue_iid": ("lib/api/helpers.rb", 399, "find_by!(iid: iid)"),
    "issue_project": ("lib/api/helpers.rb", 397, "project_id: project.id"),
    "search_project": ("lib/api/search.rb", 382, "project_id: user_project.id"),
    "wiki_search": ("lib/api/search.rb", 20, "wiki_blobs: Entities::Blob"),
    "wiki_excerpt": ("lib/api/entities/blob.rb", 7, "expose :data"),
    "wiki_start": ("lib/api/entities/blob.rb", 16, "expose :startline"),
    "file_ref": ("lib/api/files.rb", 55, "@commit = user_project.commit(params[:ref])"),
    "file_blob": ("lib/api/files.rb", 61, "@repo.blob_at(@commit.sha, params[:file_path]"),
    "file_commit": ("lib/api/files.rb", 192, "commit_id: @commit.id"),
    "file_last": ("lib/api/files.rb", 193, "last_commit_id: @repo.last_commit_id_for_path"),
    "file_bytes": ("lib/api/files.rb", 402, "Base64.strict_encode64(@blob.data)"),
    "file_hidden_project": ("lib/api/helpers.rb", 195, "return handle_job_token_failure!(project)"),
    "file_hidden": ("spec/requests/api/files_spec.rb", 658, "404 Project Not Found"),
    "file_inherited": ("spec/requests/api/files_spec.rb", 724, "let(:api_user) { inherited_reporter }"),
    "event_path": ("lib/api/project_events.rb", 16, "ID or URL-encoded path"),
    "event_sort": ("lib/api/project_events.rb", 21, "asc or desc order by created_at"),
    "event_pages": ("lib/api/project_events.rb", 34, "use :pagination"),
    "event_project": ("lib/api/project_events.rb", 41, "find_events(user_project)"),
    "event_denied": ("spec/requests/api/project_events_spec.rb", 106, "have_gitlab_http_status(:not_found)"),
    "event_missing": ("lib/api/helpers.rb", 1351, "not_found!('Project')"),
    "git_moved": (GIT_HTTP, 1227, "have_gitlab_http_status(:ok)"),
    "git_nonmember": (GIT_HTTP, 1241, "have_gitlab_http_status(:not_found)"),
    "claim_create": ("app/models/route.rb", 27, "after_create :delete_conflicting_redirects"),
    "claim_delete": ("app/models/route.rb", 73, "conflicting_redirects.delete_all"),
    "lfs_project": ("app/controllers/repositories/lfs_api_controller.rb", 63, "existing_oids = project.lfs_objects"),
    "lfs_object": ("app/controllers/repositories/lfs_api_controller.rb", 70, "existing_oids[object[:oid]]"),
    "alias_hidden": (PROJECTS, 3529, "have_gitlab_http_status(:not_found)"),
    "transfer": (PROJECTS, 7318, "PUT /projects/:id/transfer"),
    "alias": (PROJECTS, 3511, "have_gitlab_http_status(:moved_permanently)"),
    "absolute": (PROJECTS, 3514, "::Settings.gitlab.url"),
    "query": (PROJECTS, 3515, "'license' => ['true']"),
    "fork": (PROJECTS, 6817, "POST /projects/:id/fork"),
    "members": ("spec/requests/api/members_spec.rb", 202, "/members/all"),
}
matches = contract.matches
positive = contract.positive


def content(row):
    if not matches(row, dict(content_sha256=ledger.digest(PROOF), encoding="base64")):
        return False
    try:
        return base64.b64decode(row.get("content", ""), validate=True) == PROOF
    except (ValueError, TypeError):
        return False


def upload_path(value):
    return (
        isinstance(value, str)
        and re.fullmatch(r"uploads/[a-zA-Z0-9_-]+/image\.png", value) is not None
    )


def resolves(base, location, project):
    path = f"/api/v4/projects/{project}?license=true"
    return location in (base + path, path)


def ordered(rows, pid):
    return (
        isinstance(rows, list)
        and bool(rows)
        and all(matches(r, dict(project_id=pid)) and positive(r.get("id")) for r in rows)
        and all(a["id"] > b["id"] for a, b in zip(rows, rows[1:]))
    )


def edges(g, *, fork_wiki=False):
    """Check joins independently after each component has been observed."""
    required = {
        "project",
        "fork",
        "issue",
        "search",
        "job",
        "pipeline",
        "file",
        "clone",
        "image",
        "wiki",
    }
    if not all(isinstance(g.get(k), dict) for k in required):
        return ["R00.incomplete"]
    try:
        project = g["project"]["id"]
        head = g["clone"]["head"]
        checks = {
            "W03.fork": matches(
                g["fork"].get("forked_from_project"),
                dict(id=project, path_with_namespace=g["project"]["path_with_namespace"]),
            ),
            "W04.issue": matches(g["issue"], dict(project_id=project)),
            "W06.search": matches(
                g["search"], dict(project_id=project, id=g["issue"]["id"], iid=g["issue"]["iid"])
            ),
            "W07.pipeline": matches(g["pipeline"], dict(project_id=project, sha=head)),
            "W07.job": matches(g["job"].get("pipeline"), dict(id=g["pipeline"]["id"], sha=head)),
            "W03.clone": matches(
                g["file"], dict(commit_id=head, content_sha256=g["clone"]["content_sha256"])
            ),
            "W06.wiki": matches(g["image"], dict(sha256=ledger.digest(SOURCE_PNG if fork_wiki else IMAGE)))
            and upload_path(g["image"]["path"])
            and f"![image]({g['image']['path']})" in g["wiki"]["content"],
        }
    except (KeyError, TypeError):
        return ["R00.incomplete"]
    return sorted(label for label, valid in checks.items() if not valid)


PATHS = (OLD, MOVED, FINAL)
PREFIX = "This resource has been moved permanently to "
RULES.update(
    body=(PROJECTS, 3519, "MovedPermanentlyError::MSG_PREFIX"),
    media=(PROJECTS, 3520, "media_type).to be_nil"),
    prefix=("lib/api/api.rb", 24, "MSG_PREFIX = '" + PREFIX.strip() + "'"),
)
ROUTES = {
    "group": "POST /groups",
    "member": "POST /groups/:id/members",
    "project": "POST /projects",
    "read": "GET /projects/:id",
    "rename": "PUT /projects/:id",
    "transfer": "PUT /projects/:id/transfer",
    "inherited": "GET /projects/:id/members/all/:user_id",
    "file": "GET /projects/:id/repository/files/:file_path",
    "issue": "POST /projects/:id/issues",
    "remove": "DELETE /projects/:id/issues/:issue_iid",
    "get": "GET /projects/:id/issues/:issue_iid",
    "wiki": "POST /projects/:id/wikis",
    "attach": "POST /projects/:id/wikis/attachments",
    "edit": "PUT /projects/:id/wikis/:slug",
    "home": "GET /projects/:id/wikis/:slug",
    "fork": "POST /projects/:id/fork",
    "forks": "GET /projects/:id/forks",
    "pipeline_create": contract.ROUTES["api"],
    "pipeline": contract.ROUTES["detail"],
    "pipeline_jobs": contract.ROUTES["jobs"],
    "job": "GET /projects/:id/jobs/:job_id",
    "jobs": "GET /projects/:id/jobs",
    "pipelines": "GET /projects/:id/pipelines",
    "events": "GET /projects/:id/events",
}


def redirect(base, pid, reply):
    location = reply["location"]
    return {
        "target": resolves(base, location, pid),
        "absolute-location": location == base + f"/api/v4/projects/{pid}?license=true",
        "bare-message": isinstance(location, str) and reply["raw"] == (PREFIX + location).encode(),
        "no-content-type": reply["type"] is None,
    }


def history(events, pid, start, head):
    return (
        ordered(events, pid)
        and len(events) == 2
        and start != head
        and matches(events[0].get("push_data"), dict(ref="main", commit_from=start, commit_to=head))
        and matches(events[1].get("push_data"), dict(ref="main", commit_from=None, commit_to=start))
    )
