//! The CE design viewer looks up a design and a version together, including
//! unchanged files on a version that only touched another design.
use super::*;
use crate::v4::graphql::DENIED;
use async_graphql::Error;

struct DesignAtVersionId {
    design: i64,
    version: i64,
}

#[Scalar(name = "DesignManagementDesignAtVersionID")]
impl ScalarType for DesignAtVersionId {
    fn parse(value: Value) -> InputValueResult<Self> {
        let Value::String(value) = value else {
            return Err(InputValueError::expected_type(value));
        };
        let invalid = || InputValueError::<Self>::custom("Invalid design at version ID");
        let (design, version) = value
            .strip_prefix("gid://gitlab/DesignManagement::DesignAtVersion/")
            .and_then(|pair| pair.split_once('.'))
            .ok_or_else(invalid)?;
        let number = |value: &str| {
            value
                .parse::<i64>()
                .ok()
                .filter(|n| *n > 0)
                .ok_or_else(invalid)
        };
        Ok(Self {
            design: number(design)?,
            version: number(version)?,
        })
    }

    fn to_value(&self) -> Value {
        Value::String(self.gid())
    }
}

impl DesignAtVersionId {
    fn gid(&self) -> String {
        format!(
            "gid://gitlab/DesignManagement::DesignAtVersion/{}.{}",
            self.design, self.version
        )
    }
}

#[derive(SimpleObject)]
struct DesignAtVersion {
    id: ID,
    event: DesignVersionEvent,
    image: String,
    #[graphql(name = "imageV432x230")]
    image_v432x230: Option<String>,
    design: Design,
    version: DesignVersion,
}

impl VersionRow {
    pub(super) fn version(self, request: &ApiRequest) -> DesignVersion {
        DesignVersion {
            id: ID(format!(
                "gid://gitlab/DesignManagement::Version/{}",
                self.id
            )),
            sha: ID(self.sha),
            created_at: Time(self.created_at, chrono::SecondsFormat::Secs),
            author: PipelineUser::account(&request.app, self.api_id, self.username, self.name),
        }
    }
}

pub(in crate::v4::graphql) struct DesignManagement;

#[Object]
impl DesignManagement {
    async fn design_at_version(
        &self,
        ctx: &Context<'_>,
        id: DesignAtVersionId,
    ) -> Result<Option<DesignAtVersion>> {
        let req = ctx.data::<ApiRequest>()?;
        let row:Option<VersionRow>=sqlx::query_as(
            "SELECT v.id,v.sha,v.created_at,a.api_id,a.username,coalesce(a.display_name,a.username) AS name
             FROM issue_designs d JOIN forge_issues i ON i.id=d.issue_id
             JOIN issue_design_versions v ON v.issue_id=i.id JOIN accounts a ON a.username=v.author
             WHERE d.id=$1 AND v.id=$2 AND EXISTS (
               SELECT FROM forge_readable_issues($3,i.project_id) r WHERE r.id=i.id)")
            .bind(id.design).bind(id.version).bind(&req.actor).fetch_optional(&req.app.db)
            .await.map_err(internal).map_err(graphql_error)?;
        let version = row.ok_or_else(|| Error::new(DENIED))?.version(req);
        let design = Design::find(req, id.design, Some(id.version)).await?;
        Ok(Some(DesignAtVersion {
            id: ID(id.gid()),
            event: design.event,
            image: design.image.clone(),
            image_v432x230: design.image_v432x230.clone(),
            design,
            version,
        }))
    }
}

impl Design {
    pub(in crate::v4::graphql::work_items::detail) async fn find(
        req: &ApiRequest,
        id: i64,
        version: Option<i64>,
    ) -> Result<Self> {
        let (project, issue): (uuid::Uuid,i64) = sqlx::query_as(
            "SELECT i.project_id,i.id FROM issue_designs d JOIN forge_issues i ON i.id=d.issue_id WHERE d.id=$1")
            .bind(id).fetch_optional(&req.app.db).await.map_err(internal).map_err(graphql_error)?
            .ok_or_else(||Error::new(DENIED))?;
        WorkItemWidgetDesigns { project, issue }
            .load(req, version, Some(&[id]))
            .await?
            .pop()
            .ok_or_else(|| Error::new(DENIED))
    }
}
