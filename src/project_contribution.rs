use crate::access::{Permission, WebResult, internal};
use sqlx::PgConnection;
use uuid::Uuid;

pub(crate) fn allowed(actor: &str, code_readable: bool) -> bool {
    !actor.is_empty() && code_readable
}

pub(crate) async fn access(
    db: &mut PgConnection,
    actor: &str,
    project: Uuid,
    lock: bool,
) -> WebResult<Option<Permission>> {
    if actor.is_empty() {
        return Ok(None);
    }
    let select = "SELECT a.role
                  FROM forge_projects p LEFT JOIN project_access a ON a.id=p.id AND a.actor=$1
                  WHERE p.id=$2 AND p.ready AND forge_repository_code_readable(p.id,$1)";
    // Keep visibility stable for callers publishing a fork or a cross-project proposal.
    let locked;
    let query = if lock {
        locked = format!("{select} FOR SHARE OF p");
        &locked
    } else {
        select
    };
    let access: Option<Option<String>> = sqlx::query_scalar(query)
        .bind(actor)
        .bind(project)
        .fetch_optional(db)
        .await
        .map_err(internal)?;
    access
        .map(|role| Permission::from_role(role.as_deref().unwrap_or("reader")))
        .transpose()
}

#[cfg(test)]
mod tests {
    use super::allowed;

    #[test]
    fn contribution_requires_authentication_and_readable_code() {
        assert!(!allowed("", true));
        assert!(allowed("reader", true));
        assert!(!allowed("reader", false));
    }
}
