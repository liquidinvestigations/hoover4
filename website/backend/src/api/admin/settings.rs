//! Admin server settings API.

use common::admin_types::ServerSettingItem;
use common::current_user::CurrentUser;

use crate::auth::guard;
use crate::db_auth::settings;

/// Settings this build understands, with the value that applies when no row exists.
///
/// The page used to list `server_settings` and nothing else, so a setting nobody had ever
/// written was **invisible and therefore unreachable**. A setting that has validation here
/// and a reader in the worker, and no way for an admin to set it, is worse than one that does
/// not exist, because everything about it reads as working.
///
/// The default shown must be the one the reader actually falls back to. Where these
/// disagree the page misrepresents the current behaviour, so keep them together:
/// * `session_expiration_seconds`, `auth::session` (one week)
/// * `chat_enabled`: default `true`. Read at request time by `api::chat::gate`
const KNOWN_SETTINGS: &[(&str, &str)] = &[
    ("session_expiration_seconds", "604800"),
    (common::chat_gate::CHAT_ENABLED_SETTING, "true"),
    // Read by `tasks/P_board/activities.py::_cap`: the board model work of all boards
    // together, explores and reasons. Default 1.
    ("board_max_parallel_explores", "1"),
];

/// Settings that this build no longer reads, with the reason that the setter gives. A stored
/// row of one of them stays in the table. The page does not list it, and the setter refuses
/// it, so no control on the page does nothing. An empty reason names `hoover4.ini`, which sets
/// the models. Chat content has no age limit, so no setting can remove it by age.
const RETIRED_SETTINGS: [(&str, &str); 5] = [
    ("llm_default_chat_model", ""),
    ("llm_summarization_model", ""),
    ("llm_model_internal_search", ""),
    ("llm_model_full_research", ""),
    ("chat_artifact_ttl_days", "Chat content is kept permanently. This setting no longer exists."),
];

fn manual_ocr_setting(key: &str) -> bool {
    matches!(key, "ocr.tesseract.languages" | "ocr.easyocr.languages" |
        "ocr.default.tesseract.languages" | "ocr.default.easyocr.languages")
}

fn retired(key: &str) -> Option<&'static str> {
    RETIRED_SETTINGS.iter().find(|(k, _)| *k == key).map(|(_, why)| *why)
}

/// Settings that a deployment step writes. The page does not list them and the setter
/// refuses them. `board_node_identity_version` selects the id format of new board nodes, and
/// `main.py activate-board-node-ids` sets it once the compatible services run. A lower value
/// would give new nodes ids that the stored nodes can already have.
const INTERNAL_SETTINGS: [&str; 1] = ["board_node_identity_version"];
/// Key prefixes of settings that the worker writes. `ocr_capabilities:` rows are the OCR
/// engine observations that fix the model lists of automatic OCR plans.
const INTERNAL_SETTING_PREFIXES: [&str; 1] = ["ocr_capabilities:"];

fn internal(key: &str) -> bool {
    INTERNAL_SETTINGS.contains(&key) || INTERNAL_SETTING_PREFIXES.iter().any(|prefix| key.starts_with(prefix))
}

/// Deployment configuration the page shows but cannot change: the container path of each
/// `[dataset_mount.<name>]` section of `hoover4.ini`, read from `HOOVER4_DATASET_MOUNTS`.
/// A form field for them would be a control that does nothing, because only a redeploy
/// changes them. The page lists them because they decide which folders the dataset form
/// can reach.
pub async fn admin_list_deployment_config(
    user: &CurrentUser,
) -> anyhow::Result<Vec<ServerSettingItem>> {
    guard::require_admin(user)?;
    Ok(crate::dataset_mounts::dataset_mounts()?
        .into_iter()
        .map(|mount| ServerSettingItem {
            key: format!("[dataset_mount.{}] container_path", mount.name),
            value: mount.path,
        })
        .collect())
}

pub async fn admin_list_settings(user: &CurrentUser) -> anyhow::Result<Vec<ServerSettingItem>> {
    guard::require_admin(user)?;
    let rows = settings::list_settings().await?;
    let mut items: Vec<ServerSettingItem> = rows
        .into_iter()
        .filter(|r| retired(&r.key).is_none() && !manual_ocr_setting(&r.key) && !internal(&r.key))
        .map(|r| ServerSettingItem {
            key: r.key,
            value: r.value,
        })
        .collect();
    // Known-but-unset settings are appended at their default, so they can be edited into
    // existence. A stored row always wins. This only fills gaps.
    for (key, default) in KNOWN_SETTINGS {
        if !items.iter().any(|i| i.key == *key) {
            items.push(ServerSettingItem {
                key: (*key).to_string(),
                value: (*default).to_string(),
            });
        }
    }
    items.sort_by(|a, b| a.key.cmp(&b.key));
    Ok(items)
}

pub async fn admin_set_setting(
    user: &CurrentUser,
    key: String,
    value: String,
) -> anyhow::Result<()> {
    guard::require_admin(user)?;
    if manual_ocr_setting(&key) { return Err(guard::RetiredOcrSetting.into()); }
    match key.as_str() {
        "session_expiration_seconds" => {
            let v: u64 = value.parse().map_err(|_| anyhow::anyhow!("must be a positive integer"))?;
            if v == 0 {
                anyhow::bail!("session_expiration_seconds must be > 0");
            }
        }
        k if internal(k) => {
            anyhow::bail!("{key} is set by the deployment, not on this page")
        }
        k if retired(k).is_some() => {
            match retired(k).unwrap_or_default() {
                "" => anyhow::bail!("{key} is set in hoover4.ini, not on this page"),
                why => anyhow::bail!("{why}"),
            }
        }
        "embeddings_serving_model" => {
            if value.trim().is_empty() {
                anyhow::bail!("embeddings_serving_model must not be empty");
            }
        }
        "embeddings_serving_dim" => {
            let v: u32 = value
                .parse()
                .map_err(|_| anyhow::anyhow!("embeddings_serving_dim must be a positive integer"))?;
            if v == 0 || v > 8192 {
                anyhow::bail!("embeddings_serving_dim must be between 1 and 8192");
            }
        }
        s if s == common::chat_gate::CHAT_ENABLED_SETTING => {
            match value.trim().to_ascii_lowercase().as_str() {
                "true" | "false" => {}
                _ => anyhow::bail!("chat_enabled must be true or false"),
            }
        }
        _ => {}
    }
    settings::set_setting(&key, &value).await
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn manual_ocr_defaults_are_retired_before_storage_access() {
        let user = CurrentUser { username: "admin".into(), fullname: String::new(),
            email: String::new(), is_admin: true, groups: vec![] };
        for key in ["ocr.tesseract.languages", "ocr.easyocr.languages",
            "ocr.default.tesseract.languages", "ocr.default.easyocr.languages"] {
            let error = admin_set_setting(&user, key.into(), "eng".into()).await.unwrap_err();
            assert!(error.is::<guard::RetiredOcrSetting>(), "{key}: {error}");
        }
        assert!(!manual_ocr_setting("chat_enabled"));
    }

    #[tokio::test]
    async fn ocr_capability_observations_are_internal() {
        assert!(internal("ocr_capabilities:easyocr:4e090809762a59a1"));
        assert!(internal("board_node_identity_version"));
        assert!(!internal("chat_enabled"));
        let user = CurrentUser { username: "admin".into(), fullname: String::new(),
            email: String::new(), is_admin: true, groups: vec![] };
        let error = admin_set_setting(&user, "ocr_capabilities:tesseract:x".into(), "{}".into()).await.unwrap_err();
        assert!(error.to_string().contains("set by the deployment"), "{error}");
    }
}
