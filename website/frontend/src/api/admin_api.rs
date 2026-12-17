//! Admin API server function wrappers.

use common::admin_types::*;
use common::feedback_types::{FeedbackListRow, FeedbackPage, FeedbackStatusFilter};
use common::failure_types::{FailureInstanceRow, FailureListFilter, FailureListSort, FailureTree, FailuresPage};
use common::metrics_types::{AdminMetrics, AdminUserLlmMetrics, ManticoreDaemonLoad};
use common::operations_types::{OperationDetail, OperationsPage};
use common::processing_types::*;
use common::processing_updates::ProcessingUpdatesView;
use dioxus::prelude::*;

#[cfg(feature = "server")]
use crate::api::error_util::to_server_fn_error;

macro_rules! admin_server_fn {
    ($name:ident, $backend_path:path, ($($arg:ident : $ty:ty),*)) => {
        #[server]
        pub async fn $name($($arg: $ty),*) -> Result<(), ServerFnError> {
            let user = crate::api::server_auth::extract_user().await?;
            $backend_path(&user, $($arg),*)
                .await
                .map_err(to_server_fn_error)
        }
    };
    ($name:ident, $backend_path:path, ($($arg:ident : $ty:ty),*) -> $ret:ty) => {
        #[server]
        pub async fn $name($($arg: $ty),*) -> Result<$ret, ServerFnError> {
            let user = crate::api::server_auth::extract_user().await?;
            $backend_path(&user, $($arg),*)
                .await
                .map_err(to_server_fn_error)
        }
    };
}

admin_server_fn!(admin_list_users, backend::api::admin::users::admin_list_users, () -> Vec<AdminUserItem>);
admin_server_fn!(admin_get_user, backend::api::admin::users::admin_get_user, (username: String) -> AdminUserDetail);
admin_server_fn!(admin_update_user, backend::api::admin::users::admin_update_user, (username: String, fullname: String, email: String, is_admin: bool));
admin_server_fn!(admin_delete_user, backend::api::admin::users::admin_delete_user, (username: String));

admin_server_fn!(admin_list_groups, backend::api::admin::groups::admin_list_groups, () -> Vec<AdminGroupItem>);
admin_server_fn!(admin_get_group, backend::api::admin::groups::admin_get_group, (groupname: String) -> AdminGroupDetail);
admin_server_fn!(admin_create_group, backend::api::admin::groups::admin_create_group, (groupname: String, fullname: String));
admin_server_fn!(admin_update_group, backend::api::admin::groups::admin_update_group, (groupname: String, fullname: String));
admin_server_fn!(admin_delete_group, backend::api::admin::groups::admin_delete_group, (groupname: String));
admin_server_fn!(admin_add_member, backend::api::admin::groups::admin_add_member, (groupname: String, username: String, is_group_admin: bool));
admin_server_fn!(admin_remove_member, backend::api::admin::groups::admin_remove_member, (groupname: String, username: String));
admin_server_fn!(admin_set_group_admin, backend::api::admin::groups::admin_set_group_admin, (groupname: String, username: String, is_group_admin: bool));
admin_server_fn!(admin_set_uploader, backend::api::admin::groups::admin_set_uploader, (groupname: String, username: String, on: bool));
admin_server_fn!(admin_set_group_ai, backend::api::admin::groups::admin_set_group_ai, (groupname: String, on: bool));

admin_server_fn!(admin_list_collections, backend::api::admin::collections::admin_list_collections, () -> Vec<AdminCollectionItem>);
admin_server_fn!(admin_list_datasets, backend::api::admin::collections::admin_list_datasets, () -> Vec<AdminDatasetListItem>);
admin_server_fn!(admin_get_collection, backend::api::admin::collections::admin_get_collection, (collectionname: String) -> AdminCollectionDetail);
admin_server_fn!(admin_create_collection, backend::api::admin::collections::admin_create_collection, (collectionname: String, fullname: String));
admin_server_fn!(admin_update_collection, backend::api::admin::collections::admin_update_collection, (collectionname: String, fullname: String));
admin_server_fn!(admin_delete_collection, backend::api::admin::collections::admin_delete_collection, (collectionname: String));
admin_server_fn!(admin_set_collection_public, backend::api::admin::collections::admin_set_collection_public, (collectionname: String, is_public: bool));
admin_server_fn!(admin_grant_permission, backend::api::admin::collections::admin_grant_permission, (groupname: String, collectionname: String));
admin_server_fn!(admin_revoke_permission, backend::api::admin::collections::admin_revoke_permission, (groupname: String, collectionname: String));

admin_server_fn!(admin_get_dataset, backend::api::admin::datasets::admin_get_dataset, (collection_dataset: String) -> AdminDatasetDetail);
admin_server_fn!(admin_update_dataset, backend::api::admin::datasets::admin_update_dataset, (collection_dataset: String, dataset_display_name: String));
admin_server_fn!(admin_delete_dataset, backend::api::admin::datasets::admin_delete_dataset, (collection_dataset: String));
admin_server_fn!(admin_trigger_workflow, backend::api::admin::datasets::admin_trigger_workflow, (collection_dataset: String, kind: String) -> String);

admin_server_fn!(admin_get_dataset_ocr, backend::api::admin::dataset_ocr::admin_get_dataset_ocr, (collection_dataset: String) -> DatasetOcrPanel);
admin_server_fn!(admin_get_dataset_operation, backend::api::admin::dataset_ocr::admin_get_dataset_operation, (collection_dataset: String) -> Option<DatasetOperationStatus>);
admin_server_fn!(admin_apply_ocr_languages, backend::api::admin::dataset_ocr::admin_apply_ocr_languages, (collection_dataset: String, tesseract_languages: String, easyocr_languages: String, inherit_tesseract: bool, inherit_easyocr: bool) -> String);
admin_server_fn!(admin_set_collection_ocr_defaults, backend::api::admin::dataset_ocr::admin_set_collection_ocr_defaults, (collectionname: String, tesseract_languages: String, easyocr_languages: String) -> Vec<String>);
admin_server_fn!(admin_list_dataset_mounts, backend::api::admin::dataset_ocr::admin_list_dataset_mounts, () -> Vec<DatasetMountOption>);
admin_server_fn!(admin_list_dataset_folders, backend::api::admin::dataset_ocr::admin_list_dataset_folders, (collectionname: String, mount_name: String) -> Vec<DatasetFolderOption>);
admin_server_fn!(admin_create_dataset, backend::api::admin::dataset_ocr::admin_create_dataset, (collectionname: String, mount_name: String, folder_name: String, new_folder: bool, dataset_name: String, tesseract_languages: String, easyocr_languages: String, accept_uploads: bool) -> String);
admin_server_fn!(admin_create_dataset_automatic, backend::api::admin::dataset_ocr::admin_create_dataset_automatic, (collectionname: String, mount_name: String, folder_name: String, new_folder: bool, dataset_name: String, accept_uploads: bool) -> String);
admin_server_fn!(admin_get_dataset_uploads, backend::api::admin::dataset_ocr::admin_get_dataset_uploads, (collection_dataset: String) -> DatasetUploadsSetting);
admin_server_fn!(admin_set_dataset_uploads, backend::api::admin::dataset_ocr::admin_set_dataset_uploads, (collection_dataset: String, on: bool));

admin_server_fn!(admin_collection_processing, backend::api::admin::processing::admin_collection_processing, (collectionname: String) -> CollectionProcessingStatus);
admin_server_fn!(admin_list_workflows, backend::api::admin::processing::admin_list_workflows, (collectionname: String, filter: WorkflowFilter, page_size: u32) -> Vec<WorkflowSummary>);
admin_server_fn!(admin_list_task_failures, backend::api::admin::processing::admin_list_task_failures, (collectionname: String, limit: u32) -> Vec<TaskFailureGroup>);
admin_server_fn!(admin_list_document_failures, backend::api::admin::processing::admin_list_document_failures, (collectionname: String, collection_dataset: String, limit: u32) -> Vec<DocumentFailure>);
admin_server_fn!(admin_retry_failed_task, backend::api::admin::processing::admin_retry_failed_task, (collectionname: String, collection_dataset: String, task_name: String) -> String);
admin_server_fn!(admin_retry_document, backend::api::admin::processing::admin_retry_document, (collectionname: String, collection_dataset: String, hash: String) -> String);
admin_server_fn!(admin_list_eta_samples, backend::api::admin::processing::admin_list_eta_samples, (collectionname: String) -> Vec<EtaSamplePoint>);
admin_server_fn!(admin_task_time_breakdown, backend::api::admin::processing::admin_task_time_breakdown, (collectionname: String) -> TaskTimeBreakdown);
admin_server_fn!(admin_task_time_live, backend::api::admin::processing::admin_task_time_live, (collectionname: String, window_seconds: u32) -> LiveTaskActivity);

admin_server_fn!(admin_list_operations, backend::api::admin::operations::admin_list_operations, (state: String, collectionname: String, limit: u32, offset: u32) -> OperationsPage);
admin_server_fn!(admin_get_operation_detail, backend::api::admin::operations::admin_get_operation_detail, (op_id: String, plans_page: u32, events_page: u32) -> OperationDetail);
admin_server_fn!(admin_rerun_operation, backend::api::admin::operations::admin_rerun_operation, (op_id: String, confirm_target: String) -> String);
admin_server_fn!(admin_cancel_operation, backend::api::admin::operations::admin_cancel_operation, (op_id: String) -> String);
admin_server_fn!(admin_list_operation_failures, backend::api::admin::failures::admin_list_operation_failures, (filter: FailureListFilter, sort: FailureListSort, limit: u32, offset: u32) -> FailuresPage);
admin_server_fn!(admin_list_failure_instances, backend::api::admin::failures::admin_list_failure_instances, (filter: FailureListFilter, signature: String, limit: u32, offset: u32) -> Vec<FailureInstanceRow>);
admin_server_fn!(admin_get_failure_tree, backend::api::admin::failures::admin_get_failure_tree, (op_id: String) -> FailureTree);

admin_server_fn!(admin_list_deployment_config, backend::api::admin::settings::admin_list_deployment_config, () -> Vec<ServerSettingItem>);

admin_server_fn!(admin_get_metrics, backend::api::admin::metrics::admin_get_metrics, () -> AdminMetrics);
admin_server_fn!(admin_get_user_llm, backend::api::admin::metrics::admin_get_user_llm, (username: String) -> AdminUserLlmMetrics);
admin_server_fn!(admin_get_manticore_load, backend::api::admin::metrics::admin_get_manticore_load, () -> Vec<ManticoreDaemonLoad>);

admin_server_fn!(admin_list_settings, backend::api::admin::settings::admin_list_settings, () -> Vec<ServerSettingItem>);
admin_server_fn!(admin_set_setting, backend::api::admin::settings::admin_set_setting, (key: String, value: String));

admin_server_fn!(admin_get_llm, backend::api::admin::llm::admin_get_llm, () -> common::llm_types::AdminLlmPage);
admin_server_fn!(admin_set_llm_thinking, backend::api::admin::llm::admin_set_llm_thinking, (on: bool));
admin_server_fn!(admin_llm_error_counts, backend::api::admin::llm_reports::admin_llm_error_counts, () -> Vec<common::llm_types::ErrorCountRow>);
admin_server_fn!(admin_llm_error_log, backend::api::admin::llm_reports::admin_llm_error_log, () -> Vec<common::llm_types::ErrorLogRow>);
admin_server_fn!(admin_llm_tool_table, backend::api::admin::llm_reports::admin_llm_tool_table, () -> Vec<common::llm_types::ToolTableRow>);
admin_server_fn!(admin_llm_top_users, backend::api::admin::llm_reports::admin_llm_top_users, (days: u16) -> Vec<common::llm_types::TopUserRow>);
admin_server_fn!(admin_refresh_catalog, backend::api::admin::llm::admin_refresh_catalog, () -> bool);
admin_server_fn!(admin_get_ai_status, backend::api::admin::ai_status::admin_get_ai_status, () -> common::llm_types::AdminAiStatus);

#[server]
pub async fn chat_llm_configured() -> Result<common::chat_gate::ChatGate, ServerFnError> {
    let _user = crate::api::server_auth::extract_user().await?;
    Ok(backend::api::chat::gate::evaluate_live_chat_gate().await)
}
#[server]
pub async fn admin_dashboard_counts() -> Result<(u32, u32, u32, u32), ServerFnError> {
    let user = crate::api::server_auth::extract_user().await?;
    let users = backend::api::admin::users::admin_list_users(&user).await.map_err(to_server_fn_error)?;
    let groups = backend::api::admin::groups::admin_list_groups(&user).await.map_err(to_server_fn_error)?;
    let collections = backend::api::admin::collections::admin_list_collections(&user).await.map_err(to_server_fn_error)?;
    let datasets = backend::api::list_datasets::list_dataset_ids().await.map_err(to_server_fn_error)?;
    Ok((
        users.len() as u32,
        groups.len() as u32,
        collections.len() as u32,
        datasets.len() as u32,
    ))
}

admin_server_fn!(admin_list_feedback, backend::api::feedback::admin_list_feedback, (search: String, status: FeedbackStatusFilter, page: u32) -> FeedbackPage);
admin_server_fn!(admin_get_feedback, backend::api::feedback::admin_get_feedback, (report_id: String) -> FeedbackListRow);
admin_server_fn!(admin_set_feedback_flags, backend::api::feedback::admin_set_feedback_flags, (report_id: String, is_read: bool, is_archived: bool));
admin_server_fn!(admin_list_document_errors, backend::api::admin::document_errors::admin_list_document_errors, (filter: DocumentErrorFilter, page: u32) -> DocumentErrorsPage);



admin_server_fn!(admin_get_processing_updates, backend::api::admin::processing_updates::admin_get_processing_updates, (collection_dataset: String) -> ProcessingUpdatesView);
admin_server_fn!(admin_get_collection_updates, backend::api::admin::processing_updates::admin_get_collection_updates, (collectionname: String) -> (ProcessingUpdatesView, Vec<(String, String)>));
admin_server_fn!(admin_request_update_check, backend::api::admin::processing_updates::admin_request_update_check, (scope_id: String));
admin_server_fn!(admin_start_processing_update, backend::api::admin::processing_updates::admin_start_processing_update, (collection_dataset: String, steps: Vec<String>, fingerprints: Vec<String>) -> String);
admin_server_fn!(admin_start_collection_update, backend::api::admin::processing_updates::admin_start_collection_update, (collectionname: String, steps: Vec<String>, fingerprints: Vec<String>) -> String);
admin_server_fn!(admin_get_collection_vectors, backend::api::admin::dataset_ocr::admin_get_collection_vectors, (collectionname: String) -> (bool, bool, bool));
admin_server_fn!(admin_set_collection_vectors, backend::api::admin::dataset_ocr::admin_set_collection_vectors, (collectionname: String, on: bool));
admin_server_fn!(admin_get_collection_advanced_ocr, backend::api::admin::dataset_ocr::admin_get_collection_advanced_ocr, (collectionname: String) -> (bool, bool));
admin_server_fn!(admin_set_collection_advanced_ocr, backend::api::admin::dataset_ocr::admin_set_collection_advanced_ocr, (collectionname: String, on: bool));
admin_server_fn!(admin_get_automatic_updates, backend::api::admin::automatic_updates::admin_get_automatic_updates, (collectionname: String, collection_dataset: String) -> common::processing_updates::AutomaticUpdatesSwitch);
admin_server_fn!(admin_set_automatic_updates, backend::api::admin::automatic_updates::admin_set_automatic_updates, (collectionname: String, collection_dataset: String, on: bool) -> common::processing_updates::AutomaticUpdatesSwitch);
