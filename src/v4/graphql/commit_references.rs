//! Branch and tag reachability for the CE commit header.
use super::graphql_error;
use crate::repository::{LIST_LIMIT, Repo};
use crate::v4::web_repository;
use async_graphql::{Context, Error, Object, Result, SimpleObject};

pub(super) struct CommitReferences {
    refs: Vec<(bool, bool, String)>,
}

#[derive(SimpleObject)]
struct CommitReferenceNames {
    names: Vec<String>,
}

impl CommitReferences {
    pub(super) async fn load(repo: &Repo, reference: &str) -> Result<Self> {
        let sha = web_repository::resolve_sha(repo, reference)
            .await
            .map_err(graphql_error)?;
        let bytes = repo
            .read(
                &[
                    "for-each-ref",
                    "--contains",
                    &sha,
                    "--format=%(refname)%00%(objectname)%00%(*objectname)",
                    "refs/heads/",
                    "refs/tags/",
                ],
                LIST_LIMIT,
            )
            .await
            .map_err(graphql_error)?;
        let refs = std::str::from_utf8(&bytes)?
            .lines()
            .filter_map(|row| {
                let mut fields = row.split('\0');
                let name = fields.next()?;
                let oid = fields.next()?;
                let peeled = fields.next()?;
                let (tag, name) = if let Some(tag) = name.strip_prefix("refs/tags/") {
                    (true, tag)
                } else {
                    (false, name.strip_prefix("refs/heads/")?)
                };
                Some((tag, oid == sha || peeled == sha, name.to_string()))
            })
            .collect();
        Ok(Self { refs })
    }

    fn names(
        &self,
        ctx: &Context<'_>,
        tag: bool,
        tipped: Option<bool>,
        limit: i32,
    ) -> Option<CommitReferenceNames> {
        if !(1..=1000).contains(&limit) {
            ctx.add_error(ctx.set_error_path(
                Error::new("limit must be within 1..1000").into_server_error(ctx.item.pos),
            ));
            return None;
        }
        let names = self
            .refs
            .iter()
            .filter(|(is_tag, is_tip, _)| {
                *is_tag == tag && tipped.is_none_or(|value| value == *is_tip)
            })
            .take(limit as usize)
            .map(|(_, _, name)| name.clone())
            .collect();
        Some(CommitReferenceNames { names })
    }
}
#[Object]
impl CommitReferences {
    async fn containing_branches(
        &self,
        ctx: &Context<'_>,
        exclude_tipped: Option<bool>,
        #[graphql(default = 100)] limit: i32,
    ) -> Option<CommitReferenceNames> {
        self.names(
            ctx,
            false,
            exclude_tipped.unwrap_or_default().then_some(false),
            limit,
        )
    }
    async fn containing_tags(
        &self,
        ctx: &Context<'_>,
        exclude_tipped: Option<bool>,
        #[graphql(default = 100)] limit: i32,
    ) -> Option<CommitReferenceNames> {
        self.names(
            ctx,
            true,
            exclude_tipped.unwrap_or_default().then_some(false),
            limit,
        )
    }
    async fn tipping_branches(
        &self,
        ctx: &Context<'_>,
        #[graphql(default = 100)] limit: i32,
    ) -> Option<CommitReferenceNames> {
        self.names(ctx, false, Some(true), limit)
    }
    async fn tipping_tags(
        &self,
        ctx: &Context<'_>,
        #[graphql(default = 100)] limit: i32,
    ) -> Option<CommitReferenceNames> {
        self.names(ctx, true, Some(true), limit)
    }
}
