use super::user_lists::valid_xids;
use crate::{
    access::{WebError, WebResult, internal},
    v4::{bad_request, issues},
};
use serde::Deserialize;
use serde_json::{Value, json};
use sqlx::PgConnection;
use uuid::Uuid;

#[derive(Deserialize)]
pub(super) struct Strategy {
    id: Option<i64>,
    name: Option<String>,
    parameters: Option<Value>,
    user_list_id: Option<i64>,
    scopes: Option<Vec<Scope>>,
    #[serde(default, rename = "_destroy", deserialize_with = "crate::v4::boolean")]
    destroy: bool,
}

#[derive(Deserialize)]
struct Scope {
    id: Option<i64>,
    environment_scope: Option<String>,
    #[serde(default, rename = "_destroy", deserialize_with = "crate::v4::boolean")]
    destroy: bool,
}

fn valid_parameters(name: &str, params: &Value) -> bool {
    let Some(fields) = params.as_object() else {
        return false;
    };
    let text = |key| fields.get(key).and_then(Value::as_str);
    let group = || {
        text("groupId").is_some_and(|id| {
            (1..=32).contains(&id.len()) && id.bytes().all(|b| b.is_ascii_lowercase())
        })
    };
    let percent = |key| {
        text(key).is_some_and(|n| {
            n.bytes().all(|b| b.is_ascii_digit()) && n.parse::<u8>().is_ok_and(|n| n <= 100)
        })
    };
    match name {
        "default" | "gitlabUserList" => fields.is_empty(),
        "userWithId" => fields.len() == 1 && text("userIds").is_some_and(valid_xids),
        "gradualRolloutUserId" => fields.len() == 2 && group() && percent("percentage"),
        "flexibleRollout" => {
            fields.len() == 3
                && group()
                && percent("rollout")
                && matches!(
                    text("stickiness"),
                    Some("default" | "sessionId" | "userId" | "random")
                )
        }
        _ => false,
    }
}

fn save_error(error: sqlx::Error) -> WebError {
    match error {
        // A composite FK also rejects a valid user list ID from another project.
        sqlx::Error::Database(err) if err.is_foreign_key_violation() => issues::item_missing(),
        sqlx::Error::Database(err) if err.is_unique_violation() => {
            bad_request("Environment scope has already been taken")
        }
        error => internal(error),
    }
}

impl Strategy {
    pub(super) async fn save(
        self,
        db: &mut PgConnection,
        project: Uuid,
        flag: i64,
    ) -> WebResult<()> {
        if self.destroy {
            let id = self
                .id
                .ok_or_else(|| bad_request("Strategy ID is missing"))?;
            sqlx::query(
                "DELETE FROM feature_flag_strategies WHERE flag_id=$1 AND id=$2 RETURNING id",
            )
            .bind(flag)
            .bind(id)
            .fetch_optional(db)
            .await
            .map_err(internal)?
            .ok_or_else(issues::item_missing)?;
            return Ok(());
        }
        let (old_name, old_params, old_list) = if let Some(id) = self.id {
            sqlx::query_as::<_, (String, Value, Option<i64>)>(
                "SELECT name,parameters,user_list_id FROM feature_flag_strategies
                 WHERE flag_id=$1 AND id=$2",
            )
            .bind(flag)
            .bind(id)
            .fetch_optional(&mut *db)
            .await
            .map_err(internal)?
            .ok_or_else(issues::item_missing)?
        } else {
            (String::new(), json!({}), None)
        };
        let name = self.name.unwrap_or(old_name);
        let list = if name == "gitlabUserList" {
            Some(
                self.user_list_id
                    .or(old_list)
                    .ok_or_else(|| bad_request("User list is missing"))?,
            )
        } else {
            if self.user_list_id.is_some() {
                return Err(bad_request("User list is not allowed for this strategy"));
            }
            None
        };
        let params = match self.parameters.unwrap_or(old_params) {
            Value::String(raw) => serde_json::from_str(&raw)
                .map_err(|_| bad_request("Invalid strategy parameters"))?,
            value => value,
        };
        if !valid_parameters(&name, &params) {
            return Err(bad_request("Invalid strategy or parameters"));
        }
        let id = if let Some(id) = self.id {
            sqlx::query(
                "UPDATE feature_flag_strategies SET name=$3,parameters=$4,user_list_id=$5
                WHERE flag_id=$1 AND id=$2",
            )
            .bind(flag)
            .bind(id)
            .bind(name)
            .bind(params)
            .bind(list)
            .execute(&mut *db)
            .await
            .map_err(save_error)?;
            id
        } else {
            sqlx::query_scalar(
                "INSERT INTO feature_flag_strategies(project_id,flag_id,name,parameters,user_list_id)
                 VALUES($1,$2,$3,$4,$5) RETURNING id",
            )
            .bind(project)
            .bind(flag)
            .bind(name)
            .bind(params)
            .bind(list)
            .fetch_one(&mut *db)
            .await
            .map_err(save_error)?
        };
        for scope in self.scopes.unwrap_or_default() {
            scope.save(db, id).await?;
        }
        Ok(())
    }
}

impl Scope {
    async fn save(self, db: &mut PgConnection, strategy: i64) -> WebResult<()> {
        if self.destroy {
            let id = self.id.ok_or_else(|| bad_request("Scope ID is missing"))?;
            sqlx::query(
                "DELETE FROM feature_flag_scopes WHERE strategy_id=$1 AND id=$2 RETURNING id",
            )
            .bind(strategy)
            .bind(id)
            .fetch_optional(db)
            .await
            .map_err(internal)?
            .ok_or_else(issues::item_missing)?;
            return Ok(());
        }
        let name = self.environment_scope.as_deref().map(str::trim);
        if name.is_some_and(|s| {
            s.is_empty()
                || s.len() > 255
                || !s
                    .bytes()
                    .all(|b| b.is_ascii_alphanumeric() || b"-_/ ${}.*".contains(&b))
        }) {
            return Err(bad_request("Invalid environment_scope"));
        }
        if let Some(id) = self.id {
            sqlx::query(
                "UPDATE feature_flag_scopes SET environment_scope=coalesce($3,environment_scope)
                WHERE strategy_id=$1 AND id=$2 RETURNING id",
            )
            .bind(strategy)
            .bind(id)
            .bind(name)
            .fetch_optional(db)
            .await
            .map_err(save_error)?
            .ok_or_else(issues::item_missing)?;
        } else {
            let name = name.ok_or_else(|| bad_request("environment_scope is missing"))?;
            sqlx::query(
                "INSERT INTO feature_flag_scopes(strategy_id,environment_scope) VALUES($1,$2)",
            )
            .bind(strategy)
            .bind(name)
            .execute(db)
            .await
            .map_err(save_error)?;
        }
        Ok(())
    }
}
