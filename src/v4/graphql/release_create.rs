use super::{
    ApiRequest, DENIED, Time, graphql_error,
    releases::{Release, ReleaseAssetLink},
};
use crate::v4::releases::{AssetFields, Changes, NewAssets, NewRelease, create_for_graphql};
use async_graphql::{Context, Enum, Error, ID, InputObject, MaybeUndefined, Result, SimpleObject};

#[derive(InputObject)]
pub(super) struct ReleaseCreateInput {
    project_path: ID,
    tag_name: String,
    name: Option<String>,
    description: Option<String>,
    released_at: Option<Time>,
    milestones: Option<Vec<String>>,
    #[graphql(name = "ref")]
    source: Option<String>,
    tag_message: Option<String>,
    assets: Option<ReleaseAssetsInput>,
    client_mutation_id: Option<String>,
}

#[derive(InputObject)]
struct ReleaseAssetsInput {
    links: Option<Vec<ReleaseAssetLinkInput>>,
}

#[derive(InputObject)]
struct ReleaseAssetLinkInput {
    name: String,
    url: String,
    link_type: Option<ReleaseAssetLinkType>,
    direct_asset_path: Option<String>,
}

#[derive(Clone, Copy, Eq, Enum, PartialEq)]
enum ReleaseAssetLinkType {
    Other,
    Runbook,
    Image,
    Package,
}

impl ReleaseAssetLinkType {
    fn value(self) -> String {
        match self {
            Self::Other => "other",
            Self::Runbook => "runbook",
            Self::Image => "image",
            Self::Package => "package",
        }
        .to_owned()
    }
}

impl From<ReleaseAssetLinkInput> for AssetFields {
    fn from(link: ReleaseAssetLinkInput) -> Self {
        let kind = link.link_type.map(ReleaseAssetLinkType::value);
        Self::new_link(link.name, link.url, kind, link.direct_asset_path)
    }
}

#[derive(SimpleObject)]
pub(super) struct ReleaseCreatePayload {
    release: Option<Release>,
    warnings: Vec<String>,
    errors: Vec<String>,
    client_mutation_id: Option<String>,
}

pub(super) async fn create(
    ctx: &Context<'_>,
    input: ReleaseCreateInput,
) -> Result<ReleaseCreatePayload> {
    if !input.project_path.as_str().contains('/') {
        return Err(Error::new(DENIED));
    }
    let request = ctx.data::<ApiRequest>()?;
    let release = NewRelease {
        tag_name: input.tag_name,
        tag_message: input.tag_message,
        source: input.source,
        changes: Changes {
            name: input.name,
            description: input.description,
            released_at: input.released_at.map(|time| time.0),
            milestones: input.milestones,
            ..Changes::default()
        },
        assets: NewAssets {
            links: input
                .assets
                .and_then(|assets| assets.links)
                .unwrap_or_default()
                .into_iter()
                .map(AssetFields::from)
                .collect(),
        },
    };
    let (release, errors) = match create_for_graphql(
        &request.app,
        &request.headers,
        input.project_path.as_str(),
        release,
    )
    .await
    {
        Ok((project, row)) => (
            Some(Release::from_row(&request.app, &project, row)?),
            Vec::new(),
        ),
        Err(error) => {
            let message = error
                .graphql_message("You are not allowed to create this tag as it is protected.")
                .map_err(graphql_error)?;
            (None, vec![message.to_owned()])
        }
    };
    Ok(ReleaseCreatePayload {
        release,
        warnings: Vec::new(),
        errors,
        client_mutation_id: input.client_mutation_id,
    })
}

#[derive(InputObject)]
pub(super) struct ReleaseAssetLinkCreateInput {
    project_path: ID,
    tag_name: String,
    #[graphql(flatten)]
    link: ReleaseAssetLinkInput,
    client_mutation_id: Option<String>,
}

#[derive(InputObject)]
pub(super) struct ReleaseAssetLinkDeleteInput {
    id: ID,
    client_mutation_id: Option<String>,
}

#[derive(SimpleObject)]
pub(super) struct ReleaseAssetLinkCreatePayload {
    link: Option<ReleaseAssetLink>,
    errors: Vec<String>,
    client_mutation_id: Option<String>,
}

#[derive(SimpleObject)]
pub(super) struct ReleaseAssetLinkDeletePayload {
    link: Option<ReleaseAssetLink>,
    errors: Vec<String>,
    client_mutation_id: Option<String>,
}

pub(super) async fn create_link(
    ctx: &Context<'_>,
    input: ReleaseAssetLinkCreateInput,
) -> Result<ReleaseAssetLinkCreatePayload> {
    let req = ctx.data::<ApiRequest>()?;
    let (data, path) = crate::v4::releases::create_link(
        &req.app,
        &req.headers,
        &input.project_path,
        &input.tag_name,
        input.link.into(),
    )
    .await
    .map_err(graphql_error)?;
    Ok(ReleaseAssetLinkCreatePayload {
        link: Some(ReleaseAssetLink::from_data(&data, path)?),
        errors: vec![],
        client_mutation_id: input.client_mutation_id,
    })
}

pub(super) async fn delete_link(
    ctx: &Context<'_>,
    input: ReleaseAssetLinkDeleteInput,
) -> Result<ReleaseAssetLinkDeletePayload> {
    let req = ctx.data::<ApiRequest>()?;
    let id = link_id(&input.id)?;
    let (data, path) = crate::v4::releases::delete_link_by_id(&req.app, &req.headers, id)
        .await
        .map_err(graphql_error)?;
    Ok(ReleaseAssetLinkDeletePayload {
        link: Some(ReleaseAssetLink::from_data(&data, path)?),
        errors: vec![],
        client_mutation_id: input.client_mutation_id,
    })
}

fn link_id(id: &str) -> Result<i64> {
    id.strip_prefix("gid://gitlab/Releases::Link/")
        .and_then(|id| id.parse().ok())
        .filter(|n| *n > 0)
        .ok_or_else(|| Error::new(DENIED))
}

#[derive(InputObject)]
pub(super) struct ReleaseAssetLinkUpdateInput {
    id: ID,
    name: MaybeUndefined<String>,
    url: MaybeUndefined<String>,
    link_type: MaybeUndefined<ReleaseAssetLinkType>,
    direct_asset_path: MaybeUndefined<String>,
    client_mutation_id: Option<String>,
}

#[derive(SimpleObject)]
pub(super) struct ReleaseAssetLinkUpdatePayload {
    link: Option<ReleaseAssetLink>,
    errors: Vec<String>,
    client_mutation_id: Option<String>,
}

pub(super) async fn update_link(
    ctx: &Context<'_>,
    input: ReleaseAssetLinkUpdateInput,
) -> Result<ReleaseAssetLinkUpdatePayload> {
    let req = ctx.data::<ApiRequest>()?;
    if input.link_type.is_null() {
        return Err(Error::new(
            "if the linkType argument is provided, it cannot be null",
        ));
    }
    let id = link_id(&input.id)?;
    // CE reports name and URL presence failures on the payload. Submit
    // no changes for the entire input but still require permission to edit.
    let mut errors = Vec::new();
    if input.url.is_null() {
        errors.push("Url can't be blank".to_owned());
        errors.push("Url must be a valid URL".to_owned());
    }
    if input.name.is_null() {
        errors.push("Name can't be blank".to_owned());
    }
    let fields = errors.is_empty().then(|| {
        AssetFields::changes(
            input.name.take(),
            input.url.take(),
            input.link_type.take().map(ReleaseAssetLinkType::value),
            match input.direct_asset_path {
                MaybeUndefined::Undefined => None,
                MaybeUndefined::Null => Some(None),
                MaybeUndefined::Value(path) => Some(Some(path)),
            },
        )
    });
    let (data, path) = crate::v4::releases::update_link_by_id(&req.app, &req.headers, id, fields)
        .await
        .map_err(graphql_error)?;
    let link = errors
        .is_empty()
        .then(|| ReleaseAssetLink::from_data(&data, path))
        .transpose()?;
    Ok(ReleaseAssetLinkUpdatePayload {
        link,
        errors,
        client_mutation_id: input.client_mutation_id,
    })
}
