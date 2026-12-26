use super::user_lists::valid_xids;
use crate::{
    access::{WebError, WebResult, internal},
    v4::{bad_request, input::json_object, issues},
};
use serde::{Deserialize, Serialize, de::DeserializeOwned};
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

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Empty {}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields, rename_all = "camelCase")]
struct Users {
    user_ids: String,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields, rename_all = "camelCase")]
struct Gradual {
    group_id: String,
    percentage: String,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields, rename_all = "camelCase")]
struct Flexible {
    group_id: String,
    rollout: String,
    stickiness: String,
}

// Clients send an object or a JSON-encoded object. Select the flat schema
// before decoding the string, including when a partial edit uses the stored name.
fn parameters(name: &str, input: Value) -> Option<Value> {
    fn decode<T: DeserializeOwned + Serialize>(
        input: Value,
        valid: impl FnOnce(&T) -> bool,
    ) -> Option<Value> {
        let fields: T = match input {
            Value::String(raw) => json_object(raw.as_bytes())?,
            Value::Object(_) => T::deserialize(input).ok()?,
            _ => return None,
        };
        valid(&fields).then(|| json!(fields))
    }
    let group =
        |id: &str| (1..=32).contains(&id.len()) && id.bytes().all(|b| b.is_ascii_lowercase());
    let percent =
        |n: &str| n.bytes().all(|b| b.is_ascii_digit()) && n.parse::<u8>().is_ok_and(|n| n <= 100);
    match name {
        "default" | "gitlabUserList" => decode(input, |_: &Empty| true),
        "userWithId" => decode(input, |p: &Users| valid_xids(&p.user_ids)),
        "gradualRolloutUserId" => decode(input, |p: &Gradual| {
            group(&p.group_id) && percent(&p.percentage)
        }),
        "flexibleRollout" => decode(input, |p: &Flexible| {
            group(&p.group_id)
                && percent(&p.rollout)
                && matches!(
                    p.stickiness.as_str(),
                    "default" | "sessionId" | "userId" | "random"
                )
        }),
        _ => None,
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
        let params = parameters(&name, self.parameters.unwrap_or(old_params))
            .ok_or_else(|| bad_request("Invalid strategy or parameters"))?;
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

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn strategy_parameters_preserve_object_and_encoded_values() {
        for (name, value) in [
            ("default", json!({})),
            ("gitlabUserList", json!({})),
            ("userWithId", json!({"userIds":"red,blue"})),
            (
                "gradualRolloutUserId",
                json!({"groupId":"beta","percentage":"0"}),
            ),
            (
                "flexibleRollout",
                json!({"groupId":"beta","rollout":"100","stickiness":"sessionId"}),
            ),
        ] {
            for input in [value.clone(), json!(value.to_string())] {
                assert_eq!(parameters(name, input).as_ref(), Some(&value));
            }
        }
    }

    #[test]
    fn strategy_parameters_reject_unexpected_shapes_and_invalid_values() {
        for (name, value) in [
            ("other", json!({})),
            ("default", json!([])),
            ("gitlabUserList", json!({"userIds":null})),
            ("userWithId", json!(["red"])),
            ("userWithId", json!({"userIds":{"red":true}})),
            ("userWithId", json!({"userIds":"red","extra":false})),
            (
                "gradualRolloutUserId",
                json!({"groupId":"beta","percentage":50}),
            ),
            (
                "gradualRolloutUserId",
                json!({"groupId":"Beta","percentage":"50"}),
            ),
            (
                "flexibleRollout",
                json!({"groupId":"beta","rollout":"10","stickiness":"other"}),
            ),
        ] {
            for input in [value.clone(), json!(value.to_string())] {
                assert!(parameters(name, input).is_none());
            }
        }
        let oversized = format!(r#"{{"userIds":"red"}}{}"#, " ".repeat(2 * 1024 * 1024));
        for raw in [
            r#"{"userIds":"red","userIds":"blue"}"#,
            r#"{"userIds":"red"} {}"#,
            &oversized,
        ] {
            assert!(parameters("userWithId", json!(raw)).is_none());
        }
    }
}
