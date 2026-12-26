//! Import receipts of a project, read without knowledge of the source.

use crate::import_outcomes::Object;
use anyhow::Result;
use sqlx::PgConnection;
use uuid::Uuid;

/// Receipts whose record still exists on the target, with the identities that the ledger uses.
/// A receipt from another source project keeps that project in its identity.
const LIVE: &str = "
    WITH receipts AS (
        SELECT 'labels' AS object,source_project,source_label::text AS id
        FROM gitlab_label_imports WHERE target_project=$1 AND label_id IS NOT NULL
        UNION ALL
        SELECT 'milestones',source_project,source_milestone::text
        FROM gitlab_milestone_imports WHERE target_project=$1 AND milestone_id IS NOT NULL
        UNION ALL
        SELECT 'issues',source_project,source_issue::text
        FROM gitlab_issue_imports WHERE target_project=$1 AND issue_id IS NOT NULL
        UNION ALL
        SELECT 'issue_notes',source_project,source_note::text
        FROM gitlab_issue_note_imports WHERE target_project=$1 AND note_id IS NOT NULL
        UNION ALL
        SELECT 'issue_state_events',i.source_project,e.gitlab_source_id::text
        FROM gitlab_issue_imports i JOIN issue_state_events e USING (issue_id)
        WHERE i.target_project=$1 AND e.gitlab_source_id IS NOT NULL
        UNION ALL
        SELECT 'merge_requests',source_project,source_review::text
        FROM gitlab_review_imports WHERE target_project=$1 AND review_id IS NOT NULL
        UNION ALL
        SELECT 'merge_request_notes',source_project,source_note::text
        FROM gitlab_review_note_imports WHERE target_project=$1 AND comment_id IS NOT NULL
        UNION ALL
        SELECT 'merge_request_approvals',i.source_project,i.source_review||':user:'||a.source_user
        FROM gitlab_review_imports i JOIN gitlab_review_approvals a USING (review_id)
        WHERE i.target_project=$1
        UNION ALL
        SELECT 'merge_request_state_events',source_project,source_event::text
        FROM gitlab_review_closures WHERE target_project=$1 AND event_id IS NOT NULL
        UNION ALL
        SELECT 'releases',source_project,source_tag
        FROM gitlab_release_imports WHERE target_project=$1 AND release_id IS NOT NULL
        UNION ALL
        SELECT 'project_members',x.source_container,x.source_member::text
        FROM gitlab_member_imports x JOIN members m USING (project_id,username)
        WHERE x.project_id=$1
    )
    SELECT object,CASE WHEN source_project=$2 THEN id ELSE source_project||'/'||id END
    FROM receipts";

pub(super) async fn live(
    db: &mut PgConnection,
    target: Uuid,
    project: i64,
) -> Result<Vec<(Object, String)>> {
    Ok(sqlx::query_as(LIVE)
        .bind(target)
        .bind(project)
        .fetch_all(db)
        .await?)
}
