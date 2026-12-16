//! The automatic updates switch of a collection and of a dataset on the admin pages.
//!
//! The switch is the setting `updates.automatic` (`KEY_AUTOMATIC_UPDATES` in
//! `tasks/dataset_config.py`). The processing update coordinator starts no automatic
//! update operation for a scope whose switch is off. A change runs as a
//! `set_automatic_updates` operation, as the CLI command `automatic-updates` does, so the
//! operations log records the scope, both values and the user. A request for the value
//! that is already stored starts no operation.

use common::current_user::CurrentUser;
use common::processing_updates::{automatic_updates_off_by, AutomaticUpdatesSwitch};

use crate::api::admin::dataset_ocr::read_setting;
use crate::api::admin::operations;
use crate::auth::guard;
use crate::db_utils::clickhouse_utils::{collection_db_name, collectionname_of_dataset, get_global_client};

/// The setting key, mirroring `KEY_AUTOMATIC_UPDATES` in `tasks/dataset_config.py`.
pub const KEY_AUTOMATIC_UPDATES: &str = "updates.automatic";

/// How long a toggle waits for its operation to end.
const OPERATION_WAIT_SECONDS: u64 = 60;

/// `[processing_updates] automatic` of the installation.
pub fn installation_automatic() -> bool {
    std::env::var("HOOVER4_PROCESSING_UPDATES_AUTOMATIC").map_or(true, |v| v.trim() != "false")
}

/// The stored switch of a collection or a dataset. A scope without a value is on.
pub async fn switch_value(scope: &str) -> anyhow::Result<bool> {
    Ok(read_setting(scope, KEY_AUTOMATIC_UPDATES).await?.as_deref() != Some("false"))
}

/// The switch that holds a scope, or "" when its automatic updates are on.
pub async fn off_by(collectionname: &str, collection_dataset: Option<&str>) -> anyhow::Result<&'static str> {
    let collection = switch_value(collectionname).await?;
    let dataset = match collection_dataset {
        Some(cd) => Some(switch_value(cd).await?),
        None => None,
    };
    Ok(automatic_updates_off_by(installation_automatic(), collection, dataset))
}

/// The collection of the scope after a check that the scope exists.
async fn resolve(collectionname: &str, collection_dataset: &str) -> anyhow::Result<String> {
    if !collection_dataset.is_empty() {
        let owner = collectionname_of_dataset(collection_dataset).await?;
        if !collectionname.is_empty() && owner != collectionname {
            return Err(guard::InvalidInput(format!(
                "The dataset {collection_dataset} is not in the collection {collectionname}."
            ))
            .into());
        }
        return Ok(owner);
    }
    collection_db_name(collectionname)?;
    let found: Vec<String> = get_global_client()
        .query("SELECT collectionname FROM collections FINAL WHERE collectionname = ? AND is_deleted = 0")
        .bind(collectionname)
        .fetch_all()
        .await?;
    if found.is_empty() {
        anyhow::bail!("collection {collectionname} not found");
    }
    Ok(collectionname.to_string())
}

async fn state_of(collectionname: &str, collection_dataset: &str) -> anyhow::Result<AutomaticUpdatesSwitch> {
    let scope = if collection_dataset.is_empty() { collectionname } else { collection_dataset };
    let dataset = (!collection_dataset.is_empty()).then_some(collection_dataset);
    Ok(AutomaticUpdatesSwitch {
        on: switch_value(scope).await?,
        off_by: off_by(collectionname, dataset).await?.to_string(),
    })
}

/// The switch of a collection, or of a dataset when `collection_dataset` is not empty.
pub async fn admin_get_automatic_updates(
    user: &CurrentUser,
    collectionname: String,
    collection_dataset: String,
) -> anyhow::Result<AutomaticUpdatesSwitch> {
    guard::require_admin(user)?;
    let collectionname = resolve(&collectionname, &collection_dataset).await?;
    state_of(&collectionname, &collection_dataset).await
}

/// Set the switch of a collection or a dataset through a `set_automatic_updates` operation.
///
/// Waits up to `OPERATION_WAIT_SECONDS` for the operation to end, and returns its error
/// when it does not finish. A request for the stored value starts no operation.
pub async fn admin_set_automatic_updates(
    user: &CurrentUser,
    collectionname: String,
    collection_dataset: String,
    on: bool,
) -> anyhow::Result<AutomaticUpdatesSwitch> {
    guard::require_admin(user)?;
    let collectionname = resolve(&collectionname, &collection_dataset).await?;
    let scope = if collection_dataset.is_empty() { collectionname.as_str() } else { collection_dataset.as_str() };
    let previous = switch_value(scope).await?;
    if previous != on {
        let detail = serde_json::json!({
            "scope": if collection_dataset.is_empty() { "collection" } else { "dataset" },
            "previous": if previous { "on" } else { "off" },
            "value": if on { "on" } else { "off" },
        });
        let op_id = operations::dispatch_operation(
            "set_automatic_updates",
            &collectionname,
            &collection_dataset,
            &user.username,
            "",
            &detail.to_string(),
        )
        .await?;
        wait_for_end(&op_id).await?;
    }
    state_of(&collectionname, &collection_dataset).await
}

/// Wait for an operation to end. An end other than `finished` is an error with its text.
async fn wait_for_end(op_id: &str) -> anyhow::Result<()> {
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(OPERATION_WAIT_SECONDS);
    loop {
        let rows: Vec<(String, String)> = get_global_client()
            .query("SELECT state, error FROM operations FINAL WHERE op_id = ? LIMIT 1")
            .bind(op_id)
            .fetch_all()
            .await?;
        if let Some((state, error)) = rows.into_iter().next() {
            match state.as_str() {
                "finished" => return Ok(()),
                "errored" | "cancelled" => anyhow::bail!("The operation {op_id} ended {state}: {error}"),
                _ => {}
            }
        }
        if std::time::Instant::now() >= deadline {
            anyhow::bail!(
                "The operation {op_id} did not end in {OPERATION_WAIT_SECONDS} seconds. Open it in the operations list."
            );
        }
        tokio::time::sleep(std::time::Duration::from_millis(500)).await;
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn a_user_who_is_not_an_administrator_is_refused_before_storage_access() {
        let user = CurrentUser {
            username: "reader".into(),
            fullname: String::new(),
            email: String::new(),
            is_admin: false,
            groups: vec![],
        };
        let error = admin_set_automatic_updates(&user, "c".into(), String::new(), false).await.unwrap_err();
        assert_eq!(error.to_string(), "forbidden");
        let error = admin_get_automatic_updates(&user, "c".into(), "c_x".into()).await.unwrap_err();
        assert_eq!(error.to_string(), "forbidden");
    }
}
