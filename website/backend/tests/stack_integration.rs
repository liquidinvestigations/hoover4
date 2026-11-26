//! Local prerequisite tests and integration tests against the live stack.
//!
//! Run the live tests with the canonical corpus ingested by
//! `main_services/verify-stack.sh`: `cargo test -p backend -- --ignored`.
//! Live tests need ClickHouse on `CLICKHOUSE_URL` (default http://localhost:8123) and
//! Manticore on `MANTICORE_URL` (default http://127.0.0.1:9308).

use backend::db_utils::clickhouse_utils::{
    get_client_for_dataset, get_global_client, list_shards, resolve_collection, shard_generation,
};
use common::current_user::CurrentUser;
use common::search_query::SearchQuery;

/// Wall-time budget for a test without a `slow_` prefix. Override with
/// `HOOVER4_STACK_TEST_BUDGET_MS` on a machine where the stack is slower than this.
fn fast_budget() -> std::time::Duration {
    let ms = std::env::var("HOOVER4_STACK_TEST_BUDGET_MS")
        .ok()
        .and_then(|v| v.parse::<u64>().ok())
        .unwrap_or(5_000);
    std::time::Duration::from_millis(ms)
}

/// Start a fast test's clock. The returned guard prints the elapsed time and fails the
/// test if it went over budget. A drop guard rather than a call at the end, so an early
/// `?` or a panic still reports the number.
struct Budget {
    name: &'static str,
    start: std::time::Instant,
}

impl Budget {
    /// Call this AFTER taking [`GLOBAL_SEARCH_LOCK`], never before: a test queued behind
    /// the one slow test would otherwise blow its budget on lock-wait and report the
    /// wrong thing entirely.
    fn start(name: &'static str) -> Self {
        Budget { name, start: std::time::Instant::now() }
    }
}

impl Drop for Budget {
    fn drop(&mut self) {
        let elapsed = self.start.elapsed();
        eprintln!("[stack] {:<52} {:>7.2}s", self.name, elapsed.as_secs_f64());
        // Never turn a real failure into a budget failure: if the test is already
        // unwinding, its own message is the one worth reading.
        if !std::thread::panicking() && elapsed > fast_budget() {
            panic!(
                "{} took {:.2}s, over the {:.2}s budget — rename it slow_* or find out what got slower",
                self.name,
                elapsed.as_secs_f64(),
                fast_budget().as_secs_f64()
            );
        }
    }
}

fn admin_user() -> CurrentUser {
    CurrentUser {
        username: "integration-admin".to_string(),
        fullname: String::new(),
        email: String::new(),
        is_admin: true,
        groups: vec![],
    }
}

/// The four datasets `main_services/verify-stack.sh` ingests. Corpus checks skip after a
/// registry read or explicit test override confirms absence. Query failures fail the test.
const TESTFILES: &str = "testdata_testfiles";
const ZIPS: &str = "testdata_zips";
const SHAPES: &str = "testdata_shapes";
const EMAILS: &str = "other_emails";
const CORPUS_DATASETS: [&str; 4] = [TESTFILES, ZIPS, SHAPES, EMAILS];

/// Select the canonical datasets without including unrelated restored collections.
fn canonical_query() -> SearchQuery {
    let mut query = SearchQuery::default();
    query.facet_filters.insert(
        "collection_dataset".to_string(),
        CORPUS_DATASETS.iter().map(|dataset| {
            common::search_result::FacetOriginalValue::String((*dataset).to_string())
        }).collect(),
    );
    query
}

/// Classify a registry read without treating a failed read as an absent dataset.
fn registry_dataset_present(
    dataset: &str,
    rows: anyhow::Result<Vec<String>>,
) -> anyhow::Result<bool> {
    let rows = rows.map_err(|error| {
        error.context(format!("dataset registry query failed for {dataset}"))
    })?;
    Ok(!rows.is_empty())
}

/// Read the explicit corpus override or the live registry.
async fn dataset_present(dataset: &str) -> anyhow::Result<bool> {
    if let Ok(list) = std::env::var("HOOVER4_STACK_TEST_PRESENT_DATASETS") {
        return Ok(list.split(',').map(str::trim).any(|d| d == dataset));
    }
    let rows = get_global_client()
        .query(
            "SELECT collectionname FROM dataset FINAL \
             WHERE collection_dataset = ? AND is_deleted = 0 LIMIT 1",
        )
        .bind(dataset)
        .fetch_all::<String>()
        .await
        .map_err(anyhow::Error::from);
    registry_dataset_present(dataset, rows)
}

/// Whether any of the four corpus datasets is in this run's corpus. For a test that needs
/// the corpus in general rather than one dataset it names.
async fn corpus_present() -> anyhow::Result<bool> {
    for dataset in CORPUS_DATASETS {
        if dataset_present(dataset).await? {
            return Ok(true);
        }
    }
    Ok(false)
}

/// Return the first absent dataset when a test needs all four corpus datasets.
async fn first_absent_corpus_dataset() -> anyhow::Result<Option<&'static str>> {
    for dataset in CORPUS_DATASETS {
        if !dataset_present(dataset).await? {
            return Ok(Some(dataset));
        }
    }
    Ok(None)
}

/// Skips the calling test, with a named reason, when `dataset` is not in the corpus this
/// run can see. A corpus-dependent case checks this first, so a run away from
/// `main_services/verify-stack.sh`'s corpus reads as a skip instead of a failure that
/// reads as a broken site.
macro_rules! skip_unless_dataset {
    ($dataset:expr) => {
        if !dataset_present($dataset)
            .await
            .unwrap_or_else(|error| panic!("{error}"))
        {
            eprintln!("[stack] skip: {} is not in this run's corpus", $dataset);
            return;
        }
    };
}

/// Same, gated on [`corpus_present`]: any one of the four corpus datasets is enough.
macro_rules! skip_unless_corpus {
    () => {
        if !corpus_present()
            .await
            .unwrap_or_else(|error| panic!("{error}"))
        {
            eprintln!("[stack] skip: none of {} is in this run's corpus", CORPUS_DATASETS.join(", "));
            return;
        }
    };
}

/// Skip when the registry confirms that a required corpus dataset is absent.
macro_rules! skip_unless_full_corpus {
    () => {
        if let Some(dataset) = first_absent_corpus_dataset()
            .await
            .unwrap_or_else(|error| panic!("{error}"))
        {
            eprintln!("[stack] skip: {dataset} is not in this run's corpus");
            return;
        }
    };
}

#[test]
fn registry_presence_distinguishes_absence_from_failure() {
    assert!(!registry_dataset_present(TESTFILES, Ok(vec![])).unwrap());
    assert!(registry_dataset_present(TESTFILES, Ok(vec!["testdata".to_string()])).unwrap());
    let failure = registry_dataset_present(TESTFILES, Err(anyhow::anyhow!("registry read failed")));
    assert_eq!(
        failure.as_ref().unwrap_err().to_string(),
        "dataset registry query failed for testdata_testfiles"
    );
    assert_eq!(failure.unwrap_err().root_cause().to_string(), "registry read failed");
}

/// Serialises the tests that need every shard to answer: the missing-shard test
/// deliberately makes every search fail for its duration, which would flunk the
/// healthy-stack assertions of tests running concurrently.
static GLOBAL_SEARCH_LOCK: tokio::sync::Mutex<()> = tokio::sync::Mutex::const_new(());

fn operation_detail_collection_present(collection: &str, read: anyhow::Result<bool>) -> bool {
    match read {
        Ok(true) => true,
        Ok(false) => {
            eprintln!("[stack] skip: {collection} collection database is absent");
            false
        }
        Err(error) => panic!("{collection} collection database read failed: {error}"),
    }
}

#[test]
fn operation_detail_prerequisite_distinguishes_absence_from_failure() {
    assert!(operation_detail_collection_present("reruns", Ok(true)));
    assert!(!operation_detail_collection_present("reruns", Ok(false)));
    assert!(std::panic::catch_unwind(|| {
        operation_detail_collection_present("reruns", Err(anyhow::anyhow!("read failed")))
    })
    .is_err());
}

#[tokio::test]
#[ignore = "needs live stack"]
async fn operation_detail_lists_rerun_plans_and_error_events() {
    if !operation_detail_collection_present(
        "reruns",
        backend::db_auth::collections::collection_db_ready("reruns").await,
    ) {
        return;
    }

    // `main_services/run.sh operations rerun` creates a reruns operation before this test.
    let op_ids = get_global_client()
        .query(
            "SELECT op_id FROM operations FINAL \
             WHERE collection_dataset = 'reruns_probe' AND state = 'finished' \
             ORDER BY started_at DESC",
        )
        .fetch_all::<String>()
        .await
        .expect("reruns_probe must have a finished operation");
    let mut detail = None;
    for op_id in op_ids {
        let candidate = backend::api::admin::operations::admin_get_operation_detail(
            &admin_user(),
            op_id,
            0,
            0,
        )
        .await
        .unwrap();
        if candidate.plans_total >= 1 && !candidate.events.is_empty() {
            detail = Some(candidate);
            break;
        }
    }
    let detail = detail.expect("reruns_probe must have a finished operation with plans and events");

    assert!(detail.plans_total >= 1, "{detail:?}");
    assert!(
        detail.plans.iter().all(|plan| plan.source == "listed"),
        "{:#?}",
        detail.plans
    );
    assert!(!detail.events.is_empty(), "{detail:?}");
    assert_eq!(detail.page_size, 100);
    assert!(detail.row.errors_before_run.is_some(), "{:#?}", detail.row);
}

/// Wait until the in-process shard-state cache (TTL ~30 s, see
/// `clickhouse_utils::SHARD_STATE_TTL`) reflects the presence/absence of a shard.
/// Searches read the ledger through that cache, so a test that mutates the ledger
/// must hold the lock until the cache has converged in BOTH directions.
async fn wait_for_shard_cache(collection: &str, shard: &str, present: bool) {
    for _ in 0..25 {
        let shards = backend::db_utils::clickhouse_utils::list_shards(collection)
            .await
            .unwrap();
        if shards.iter().any(|s| s == shard) == present {
            return;
        }
        tokio::time::sleep(std::time::Duration::from_secs(3)).await;
    }
    panic!("shard-state cache did not converge: {shard} present={present}");
}

#[tokio::test]
#[ignore = "needs live stack"]
async fn resolve_collection_for_known_dataset() {
    skip_unless_dataset!(TESTFILES);
    skip_unless_dataset!(EMAILS);
    let _budget = Budget::start("resolve_collection_for_known_dataset");
    assert_eq!(
        resolve_collection("testdata_testfiles").await.unwrap(),
        "testdata"
    );
    assert_eq!(resolve_collection("other_emails").await.unwrap(), "other");
}

#[tokio::test]
#[ignore = "needs live stack"]
async fn client_for_dataset_reads_collection_tables() {
    skip_unless_dataset!(TESTFILES);
    let _budget = Budget::start("client_for_dataset_reads_collection_tables");
    let client = get_client_for_dataset("testdata_testfiles").await.unwrap();
    let count: u64 = client
        .query("SELECT count() FROM vfs_files")
        .fetch_one()
        .await
        .unwrap();
    assert!(count > 0, "testdata_testfiles must have VFS rows");
}

#[tokio::test]
#[ignore = "needs live stack"]
async fn shard_ledger_lists_shards_with_generation() {
    skip_unless_dataset!(TESTFILES);
    let _budget = Budget::start("shard_ledger_lists_shards_with_generation");
    let shards = list_shards("testdata").await.unwrap();
    assert!(!shards.is_empty(), "testdata must have at least one shard");
    assert!(shards.iter().all(|s| s.starts_with("testdata_")));
    let generation = shard_generation("testdata").await.unwrap();
    assert!(!generation.is_empty());
}

#[tokio::test]
#[ignore = "needs live stack"]
async fn search_round_trip_returns_hits_from_fixture_collections() {
    let _guard = GLOBAL_SEARCH_LOCK.lock().await;
    skip_unless_corpus!();
    let _budget = Budget::start("search_round_trip_returns_hits_from_fixture_collections");
    let query = SearchQuery {
        query_string: "the".to_string(),
        ..canonical_query()
    };
    let results = backend::api::search::search_for_results(&admin_user(), query, 0)
        .await
        .unwrap();
    assert!(!results.results.is_empty(), "expected search hits");
    for hit in &results.results {
        // The query selects only the canonical fixture datasets.
        assert!(
            hit.collection_dataset.starts_with("testdata_")
                || hit.collection_dataset.starts_with("other_"),
            "unexpected hit from {}",
            hit.collection_dataset
        );
    }

    let hit_count = backend::api::search::search_for_results_hit_count(
        &admin_user(),
        SearchQuery {
            query_string: "the".to_string(),
            ..canonical_query()
        },
    )
    .await
    .unwrap();
    assert!(hit_count.total >= results.results.len() as u64);
}

#[tokio::test]
#[ignore = "needs live stack"]
async fn dataset_facet_selection_prunes_collections() {
    skip_unless_dataset!(EMAILS);
    skip_unless_dataset!(TESTFILES);
    let _budget = Budget::start("dataset_facet_selection_prunes_collections");
    use common::search_result::FacetOriginalValue;
    let mut query = SearchQuery {
        collection_datasets: vec![],
        query_string: "the".to_string(),
        facet_filters: Default::default(),
            ..Default::default()
    };
    query.facet_filters.insert(
        "collection_dataset".to_string(),
        [FacetOriginalValue::String("other_emails".to_string())]
            .into_iter()
            .collect(),
    );
    let results = backend::api::search::search_for_results(&admin_user(), query, 0)
        .await
        .unwrap();
    assert!(
        !results.results.is_empty(),
        "selecting other_emails must still return hits (an empty page would pass the filter check vacuously)"
    );
    assert!(
        results
            .results
            .iter()
            .all(|hit| hit.collection_dataset == "other_emails"),
        "facet selection must restrict hits to the selected dataset"
    );

    // Complementary case: selecting testdata_testfiles must return only testdata
    // hits, none from `other`.
    let mut query = SearchQuery {
        collection_datasets: vec![],
        query_string: "the".to_string(),
        facet_filters: Default::default(),
            ..Default::default()
    };
    query.facet_filters.insert(
        "collection_dataset".to_string(),
        [FacetOriginalValue::String("testdata_testfiles".to_string())]
            .into_iter()
            .collect(),
    );
    let results = backend::api::search::search_for_results(&admin_user(), query, 0)
        .await
        .unwrap();
    assert!(!results.results.is_empty(), "selecting testdata_testfiles must still return hits");
    assert!(
        results
            .results
            .iter()
            .all(|hit| hit.collection_dataset == "testdata_testfiles"),
        "facet selection must restrict hits to the selected dataset"
    );
}


/// Pagination completeness. Walk every page of a multi-page result set and
/// assert the pages are disjoint and their union is exactly the hit count. With
/// the fixture corpus both pages still fit one per-shard fetch window, so this
/// pins the merge/window machinery and the stable ORDER BY; it becomes a full
/// regression test for the stable-prefix tiebreak once a shard holds more hits than one
/// fetch window.
#[tokio::test]
#[ignore = "needs live stack"]
async fn pagination_pages_are_disjoint_and_complete() {
    use std::collections::BTreeSet;

    let _guard = GLOBAL_SEARCH_LOCK.lock().await;
    skip_unless_corpus!();
    let _budget = Budget::start("pagination_pages_are_disjoint_and_complete");
    // The EMPTY query, not "the". Only 16 documents in the minimal verify-stack roots
    // contain "the", which is under PAGE_SIZE, so a term query here silently stops
    // exercising pagination whenever the fixture roots shrink. An empty query returns
    // every document: the largest result set available, and the one pagination is most
    // used on.
    let mk_query = canonical_query;
    let hit_count = backend::api::search::search_for_results_hit_count(&admin_user(), mk_query())
        .await
        .unwrap();
    assert!(
        hit_count.total > common::search_const::PAGE_SIZE,
        "fixture corpus must span more than one page, got {}",
        hit_count.total
    );

    let mut seen: BTreeSet<(String, String)> = BTreeSet::new();
    for page in 0..10_u64 {
        let results = backend::api::search::search_for_results(&admin_user(), mk_query(), page)
            .await
            .unwrap();
        if results.results.is_empty() {
            break;
        }
        for hit in &results.results {
            let id = (hit.collection_dataset.clone(), hit.file_hash.clone());
            assert!(
                seen.insert(id.clone()),
                "document {id:?} appeared on two pages (page {page})"
            );
        }
        if results.next_hash.is_none() {
            break;
        }
    }
    assert_eq!(
        seen.len() as u64,
        hit_count.total,
        "union of all pages must equal the hit count"
    );
}

/// Failure round trip. Insert a bogus shard into one collection's ledger (its
/// Manticore tables do not exist), assert that results, hit count and facets fail
/// instead of returning the surviving shards' hits, then remove the row again.
///
/// `slow_`: it waits out the 30 s shard-state cache in both directions and then a
/// ClickHouse mutation, so it costs one to two minutes and no amount of tuning will make
/// it cheap. Run it with `./run-stack-tests.sh --slow`.
#[tokio::test]
#[ignore = "needs live stack"]
async fn slow_missing_shard_fails_the_search() {
    skip_unless_dataset!(EMAILS);
    let _guard = GLOBAL_SEARCH_LOCK.lock().await;
    let client = backend::db_utils::clickhouse_utils::get_collection_client("other");
    // Start from a converged clean cache (a previous run may have poisoned it).
    wait_for_shard_cache("other", "other_9999", false).await;
    client
        .query("INSERT INTO manticore_shards (shard_name, shard_index, text_bytes, doc_count, is_open) VALUES (?, ?, ?, ?, ?)")
        .bind("other_9999")
        .bind(9999_u32)
        .bind(0_u64)
        .bind(0_u64)
        .bind(1_u8)
        .execute()
        .await
        .unwrap();
    // The searches below read the ledger through the 30 s shard-state cache:
    // wait until it shows the bogus shard, otherwise they would spuriously pass
    // on the stale clean state.
    wait_for_shard_cache("other", "other_9999", true).await;

    let mk_query = || SearchQuery {
        collection_datasets: vec![],
        query_string: "the".to_string(),
        facet_filters: Default::default(),
            ..Default::default()
    };
    // Run the assertions on captured outcomes so cleanup happens even on failure.
    let results = backend::api::search::search_for_results(&admin_user(), mk_query(), 0).await;
    let hit_count = backend::api::search::search_for_results_hit_count(&admin_user(), mk_query()).await;
    let facets = backend::api::search::search_string_facet(
        &admin_user(),
        mk_query(),
        "collection_dataset".to_string(),
        None,
        // The whole facet. What is under test is a fan-out with a shard missing, and a
        // restricted facet would narrow the answer for a reason that has nothing to do
        // with the missing shard.
        None,
    )
    .await;
    // Restricted to the degraded collection, which still targets the bogus shard. The
    // dataset selection travels as a collection_dataset facet filter (that is what
    // prunes fan-out targets).
    let mut restricted_query = mk_query();
    restricted_query.facet_filters.insert(
        "collection_dataset".to_string(),
        [common::search_result::FacetOriginalValue::String("other_emails".to_string())]
            .into_iter()
            .collect(),
    );
    let restricted = backend::api::search::search_for_results(&admin_user(), restricted_query, 0).await;

    // Cleanup: delete the bogus shard row and wait until the mutation has been
    // APPLIED (mutations_sync). An asynchronously-pending delete would leak the
    // bogus shard into the next test's fan-out.
    client
        .query("ALTER TABLE manticore_shards DELETE WHERE shard_name = 'other_9999' SETTINGS mutations_sync = 1")
        .execute()
        .await
        .unwrap();
    for _ in 0..30 {
        let remaining: u64 = client
            .query("SELECT count() FROM manticore_shards FINAL WHERE shard_name = 'other_9999'")
            .fetch_one()
            .await
            .unwrap();
        if remaining == 0 {
            break;
        }
        tokio::time::sleep(std::time::Duration::from_secs(1)).await;
    }
    let leftover: u64 = client
        .query("SELECT count() FROM manticore_shards FINAL WHERE shard_name = 'other_9999'")
        .fetch_one()
        .await
        .unwrap();
    assert_eq!(leftover, 0, "cleanup failed: bogus shard row other_9999 still present");
    // Hold the lock until the shard-state cache has converged back, so no other
    // test's fan-out ever sees the bogus shard.
    wait_for_shard_cache("other", "other_9999", false).await;

    assert!(results.is_err(), "a missing shard table must fail the results");
    assert!(hit_count.is_err(), "a missing shard table must fail the hit count");
    assert!(facets.is_err(), "a missing shard table must fail the facets");
    assert!(restricted.is_err(), "a missing shard table must fail the restricted search");
}

/// Permission isolation. A non-admin user whose group has access to exactly one
/// collection must get zero hits from the other, and the fan-out must not even target
/// the other collection's shards.
#[tokio::test]
#[ignore = "needs live stack"]
async fn permissions_restrict_search_to_granted_collections() {
    use backend::db_auth::{collections as db_collections, groups};

    let _guard = GLOBAL_SEARCH_LOCK.lock().await;
    skip_unless_dataset!(EMAILS);
    let _budget = Budget::start("permissions_restrict_search_to_granted_collections");
    let suffix = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap()
        .as_nanos();
    let username = format!("i10-user-{suffix}");
    let groupname = format!("i10-group-{suffix}");

    groups::create_group(&groupname, "isolation test group").await.unwrap();
    groups::add_membership(&username, &groupname, "test", false)
    .await
    .unwrap();
    db_collections::grant_permission(&groupname, "other").await.unwrap();

    let user = CurrentUser {
        username: username.clone(),
        fullname: String::new(),
        email: String::new(),
        is_admin: false,
        groups: vec![groupname.clone()],
    };
    let query = SearchQuery {
        query_string: "the".to_string(),
        ..canonical_query()
    };

    // Capture outcomes first so cleanup always runs.
    let permitted = backend::api::search::fanout::permitted_search_collections(&user, &query).await;
    let results = backend::api::search::search_for_results(&user, query.clone(), 0).await;

    // Cleanup: revoke the permission, membership and group (soft deletes).
    db_collections::revoke_permission(&groupname, "other").await.unwrap();
    groups::soft_delete_membership(&username, &groupname).await.unwrap();
    groups::soft_delete_group(&groupname).await.unwrap();

    assert_eq!(
        permitted.unwrap(),
        vec!["other".to_string()],
        "the fan-out must only target the granted collection"
    );
    let results = results.unwrap();
    assert!(
        !results.results.is_empty(),
        "the user must still see hits from the granted collection"
    );
    assert!(
        results
            .results
            .iter()
            .all(|hit| hit.collection_dataset == "other_emails"),
        "no hit may come from a collection the user's group cannot read"
    );
}

// ---------------------------------------------------------------------------------
// Fixture-bound stack tests.
//
// Every one of these is bound to a named fixture directory ingested by
// `main_services/verify-stack.sh`, and every one asserts a property of that fixture
// rather than a row count of the whole corpus. A count changes whenever a root is
// added and says nothing when it does.
// ---------------------------------------------------------------------------------

use common::search_query::{RangeFilter, SortKey, SortSpec};

#[derive(Debug, serde::Deserialize)]
struct RawRelevanceHit {
    collection_dataset: String,
    file_hash: String,
}

fn dated_query(min: Option<i64>, max: Option<i64>, include_unknown: bool) -> SearchQuery {
    let mut query = SearchQuery::default();
    query
        .range_filters
        .insert("dates".to_string(), RangeFilter { min, max, include_unknown });
    query
}

async fn hits(query: SearchQuery) -> u64 {
    let count = backend::api::search::search_for_results_hit_count(&admin_user(), query)
        .await
        .unwrap();
    count.total
}

/// A date range narrows the corpus, and the three range shapes COVER it. A low-pass, a
/// high-pass at the same instant and the undated leave nothing out.
///
/// Not a partition, and that is the point. A date filter is an interval-overlap test
/// against the document's whole date SPAN (`date_min <= hi AND date_max >= lo`, see
/// `search_sql::range_predicate`) rather than `ANY(dates) BETWEEN`, because Manticore
/// cannot evaluate `ANY(mva)` across the pages/meta JOIN.
/// So a document whose span crosses the split satisfies both halves and is counted twice,
/// which answers both questions correctly: it does have dates below AND above.
/// `other_emails/cap33.pdf` (2003-03 … 2016-06) is that document here.
#[tokio::test]
#[ignore = "needs live stack"]
async fn range_filter_covers_the_corpus_and_straddlers_are_in_both_halves() {
    let _guard = GLOBAL_SEARCH_LOCK.lock().await;
    skip_unless_full_corpus!();
    let _budget = Budget::start("range_filter_covers_the_corpus_and_straddlers_are_in_both_halves");

    let all = hits(SearchQuery::default()).await;
    assert!(all > 0, "the fixture corpus must be searchable with no query");

    // 2010-01-01. The corpus straddles it: `stanley.ec02.pdf` (2002/2003), `sample (1).doc`
    // (2007) and the oldest emails (2001/2003) sit below, `easychair.odt` (2014/2016), the
    // zip and shapes fixtures (2019/2020) and the rest of the emails above. Do not move
    // it to 1990-01-01: nothing in the corpus predates 1990, so that split puts every
    // document on one side and the test asserts nothing.
    let split = 1_262_304_000_i64;
    // Both halves CLOSE on `split`, deliberately: the overlap between them is then exactly
    // "spans that contain that instant", which is a query, the single-instant band below.
    let before = hits(dated_query(None, Some(split), false)).await;
    let after = hits(dated_query(Some(split), None, false)).await;
    let unknown = hits(dated_query(None, None, true)).await;
    let straddling = hits(dated_query(Some(split), Some(split), false)).await;

    assert!(before > 0, "the 2000s documents must land below the split");
    assert!(after > 0, "the 2010s documents must land above the split");
    assert!(before < all && after < all, "a range must narrow, not pass everything through");
    assert!(
        straddling > 0,
        "the corpus must contain a document whose date SPAN crosses {split} — \
         `other_emails/cap33.pdf` runs 2003-03 to 2016-06 — or this test proves nothing \
         about overlap semantics"
    );
    assert_eq!(
        before + after + unknown,
        all + straddling,
        "the two halves and the undated must COVER the corpus, overlapping only on the \
         documents whose date span contains the split ({before} + {after} + {unknown} != \
         {all} + {straddling}). A date range is an interval-overlap test over the whole \
         span, not `ANY(dates) BETWEEN`, so a document like `cap33.pdf` (2003…2016) is \
         genuinely in BOTH halves; a sum that is too SMALL means a document fell out of \
         every bucket, which is the real bug this guards"
    );

    // Every double-counted document is one of the straddlers, and each is counted twice,
    // so nothing can hide behind the excess.
    assert!(
        before >= straddling && after >= straddling,
        "each straddler is in both halves: {before} / {after} cannot be below {straddling}"
    );

    // The band-pass between them is a subset of both.
    let band = hits(dated_query(Some(split - 86_400), Some(split + 86_400), false)).await;
    assert!(band <= before + after);
}

/// `Unknown only` returns exactly the documents with no confirmed date, no range, and
/// nothing that a range would also return.
#[tokio::test]
#[ignore = "needs live stack"]
async fn unknown_dates_only() {
    let _guard = GLOBAL_SEARCH_LOCK.lock().await;
    skip_unless_corpus!();
    let _budget = Budget::start("unknown_dates_only");

    let all = hits(SearchQuery::default()).await;
    let unknown = hits(dated_query(None, None, true)).await;
    // An all-time range excludes the undated: `date_min = DATE_UNKNOWN` is i64::MIN and
    // the open low end is deliberately MIN + 1.
    let dated = hits(dated_query(None, None, false)).await;
    assert_eq!(
        dated, all,
        "an inactive filter must not narrow anything"
    );
    let all_time = hits(dated_query(Some(i64::MIN + 1), Some(i64::MAX), false)).await;
    assert_eq!(
        all_time + unknown,
        all,
        "the dated and the undated must be an exact partition ({all_time} + {unknown} != {all})"
    );
    assert!(unknown > 0, "the fixture corpus must contain undated documents");
}

/// Sorting by size is monotonic across the whole result page, which is the property the
/// cross-shard merge exists to preserve. The sizes are read back from ClickHouse rather
/// than from the hit, because the hit does not carry one, so this checks the ORDER BY
/// and the merge against an independent source of truth.
#[tokio::test]
#[ignore = "needs live stack"]
async fn sort_by_size_is_monotonic_across_shards() {
    let _guard = GLOBAL_SEARCH_LOCK.lock().await;
    skip_unless_corpus!();
    let _budget = Budget::start("sort_by_size_is_monotonic_across_shards");

    for desc in [true, false] {
        let query = SearchQuery {
            sort: SortSpec { key: SortKey::FileSize, desc },
            ..SearchQuery::default()
        };
        let results = backend::api::search::search_for_results(&admin_user(), query, 0)
            .await
            .unwrap();
        assert!(results.results.len() > 3, "need several hits to see an order at all");

        let mut sizes = Vec::new();
        for hit in &results.results {
            let client = get_client_for_dataset(&hit.collection_dataset).await.unwrap();
            let size: Vec<i64> = client
                .query(
                    "SELECT toInt64(max(file_size_bytes)) FROM vfs_files FINAL
                     WHERE collection_dataset = ? AND hash = ?",
                )
                .bind(&hit.collection_dataset)
                .bind(&hit.file_hash)
                .fetch_all()
                .await
                .unwrap();
            sizes.push(size.into_iter().next().unwrap_or(-1));
        }
        let ordered = sizes.windows(2).all(|p| if desc { p[0] >= p[1] } else { p[0] <= p[1] });
        assert!(ordered, "sort by size desc={desc} produced {sizes:?}");
    }
}

/// Raw Manticore scores are the independent source for this assertion. The application
/// result is compared to those scores after two separately ordered shard responses merge.
#[tokio::test]
#[ignore = "needs live stack"]
async fn qa_sort_relevance_matches_raw_scores_across_shards_and_pages() {
    let _guard = GLOBAL_SEARCH_LOCK.lock().await;
    skip_unless_full_corpus!();
    let _budget = Budget::start("qa_sort_relevance_matches_raw_scores_across_shards_and_pages");
    let mut query = SearchQuery {
        query_string: "the | and | to | from | in | of | file | pdf".to_string(),
        ..SearchQuery::default()
    };
    query.facet_filters.insert(
        "collection_dataset".to_string(),
        CORPUS_DATASETS
            .iter()
            .map(|dataset| common::search_result::FacetOriginalValue::String((*dataset).to_string()))
            .collect(),
    );
    let mut raw = Vec::new();
    for collection in ["testdata", "other"] {
        for shard in list_shards(collection).await.unwrap() {
            let target = backend::api::search::fanout::FanoutTarget::shard(collection, shard);
            let parts = backend::api::search::fanout::shard_query_parts(&target, &query)
                .await
                .unwrap();
            let sql = format!(
                "SELECT collection_dataset, file_hash FROM {} {} GROUP BY file_hash \
                 ORDER BY weight() DESC, collection_dataset ASC, file_hash ASC LIMIT 40",
                parts.pages_table, parts.where_clause,
            );
            let response = backend::db_utils::manticore_utils::manticore_search_sql::<RawRelevanceHit>(
                sql,
                &parts.salt,
            )
            .await
            .unwrap();
            raw.extend(response.hits.hits.into_iter().map(|hit| {
                (hit._score, hit._source.collection_dataset, hit._source.file_hash)
            }));
        }
    }
    assert!(
        raw.iter().any(|(_, dataset, _)| dataset.starts_with("testdata_"))
            && raw.iter().any(|(_, dataset, _)| dataset.starts_with("other_")),
        "relevance fixture must return raw hits from both collections"
    );
    raw.sort_by(|left, right| {
        right.0.cmp(&left.0).then_with(|| left.1.cmp(&right.1)).then_with(|| left.2.cmp(&right.2))
    });
    let page_size = common::search_const::PAGE_SIZE as usize;
    assert!(raw.len() > page_size, "relevance fixture must have a second result page");
    let expected: Vec<_> = raw
        .iter()
        .take(page_size * 2)
        .map(|(_, dataset, hash)| (dataset.clone(), hash.clone()))
        .collect();
    let mut actual = Vec::new();
    for page in 0..2 {
        let results = backend::api::search::search_for_results(
            &admin_user(),
            SearchQuery {
                sort: SortSpec { key: SortKey::Relevance, desc: false },
                ..query.clone()
            },
            page,
        )
        .await
        .unwrap();
        actual.extend(
            results
                .results
                .into_iter()
                .map(|hit| (hit.collection_dataset, hit.file_hash)),
        );
    }
    assert_eq!(actual, expected, "descending raw-score order must cross both pages unchanged");
}

/// A word that appears only in a FILENAME finds the document. `pdf-doc-txt` is the only
/// fixture whose filenames contain `easychair`, which is why it is the default root.
#[tokio::test]
#[ignore = "needs live stack"]
async fn filename_only_match() {
    let _guard = GLOBAL_SEARCH_LOCK.lock().await;
    skip_unless_dataset!(TESTFILES);
    let _budget = Budget::start("filename_only_match");

    let query = SearchQuery { query_string: "easychair".to_string(), ..SearchQuery::default() };
    let results = backend::api::search::search_for_results(&admin_user(), query, 0)
        .await
        .unwrap();
    let titles: Vec<&str> = results.results.iter().map(|h| h.title.as_str()).collect();
    assert!(
        titles.iter().any(|t| t.contains("easychair.docx")),
        "the .docx is matched by its NAME, not its text — the filename_index row is what \
         makes that work, and its absence is invisible in every other check: {titles:?}"
    );
    // `easychair` is in the .docx's BODY too (the office_xml extractor reads it), so this
    // query is the wrong one to ask about the flag: it must be false here.
    let docx = results
        .results
        .iter()
        .find(|h| h.title.contains("easychair.docx"))
        .expect("the .docx is in the results");
    assert!(
        !docx.matched_by_filename,
        "easychair.docx has the word in its text as well as its name"
    );

    // `readme` appears in no document's text anywhere in the corpus, so /README is a
    // filename-only hit and the card must say so instead of echoing the title as a
    // snippet. This is the assertion that pins the filename-only hit card.
    let query = SearchQuery { query_string: "readme".to_string(), ..SearchQuery::default() };
    let results = backend::api::search::search_for_results(&admin_user(), query, 0)
        .await
        .unwrap();
    // Case-insensitively, because `primary_filename` now keeps the filesystem's own case
    // (`README`) and a corpus indexed before that change still holds the folded spelling
    // (`readme`). Which one it is says nothing about whether the filename row works.
    let readme = results
        .results
        .iter()
        .find(|h| h.title.eq_ignore_ascii_case("readme"))
        .unwrap_or_else(|| {
            panic!(
                "README is matched by its name only: {:?}",
                results.results.iter().map(|h| &h.title).collect::<Vec<_>>()
            )
        });
    assert!(
        readme.matched_by_filename,
        "the only matching pages row for README is the synthetic filename row, so its \
         body snippet would be the filename spelled out again"
    );
}

/// In-folder search is scoped to the subtree it was asked about, and reaches through it.
#[tokio::test]
#[ignore = "needs live stack"]
async fn in_folder_search_is_scoped() {
    skip_unless_dataset!(SHAPES);
    let _budget = Budget::start("in_folder_search_is_scoped");
    use common::vfs::make_node_key;

    // The whole folder name, because that is what a person types. Hyphens are fine; what
    // is NOT is a leading token shorter than the table's `min_infix_len` of 3:
    // `*a-child-dir-767*` matches nothing while `*many-a-child-dir-767*` and
    // `*child-dir-767*` both match. The fixture's folders are numbered 666..999, so a
    // pattern naming a number outside that range correctly finds nothing.
    let wide = make_node_key(SHAPES, "", "/the-directory");
    let matches = backend::api::vfs::vfs_search_in_folder(
        &admin_user(),
        SHAPES.to_string(),
        wide.clone(),
        "many-a-child-dir-767".to_string(),
        500,
        0,
    )
    .await
    .unwrap();
    assert!(!matches.nodes.is_empty(), "the wide folder must contain matching children");
    assert!(
        matches.nodes.iter().all(|n| n.path.starts_with("/the-directory/")),
        "a search rooted at /the-directory may not return anything outside it"
    );

    // The same pattern rooted at the sibling subtree finds nothing: that is the scoping.
    let deep = make_node_key(SHAPES, "", "/deep-stuff");
    let elsewhere = backend::api::vfs::vfs_search_in_folder(
        &admin_user(),
        SHAPES.to_string(),
        deep,
        "many-a-child-dir-767".to_string(),
        500,
        0,
    )
    .await
    .unwrap();
    assert!(
        elsewhere.nodes.is_empty(),
        "the pattern lives under /the-directory only, /deep-stuff is 1..42: {:?}",
        elsewhere.nodes.iter().map(|n| &n.path).collect::<Vec<_>>()
    );
}

/// The file-browser search over several datasets pages through one global order.
///
/// `pdf` matches one file in `testdata` and five rows in `other`, so pages of two rows
/// mix the two collections. Every page together must equal one large read, with no row
/// twice and none missing. Two containers in `other_emails` hold `/zip-with-pdf.zip`,
/// and both rows must stay.
#[tokio::test]
#[ignore = "needs live stack"]
async fn dataset_search_pages_one_global_order() {
    skip_unless_dataset!(TESTFILES);
    skip_unless_dataset!(EMAILS);
    let _budget = Budget::start("dataset_search_pages_one_global_order");
    let identities = backend::db_utils::manticore_utils::manticore_search_sql_uncached::<serde_json::Value>(
        "SELECT id AS search_id FROM testdata_vfs LIMIT 1".to_string(),
    ).await.unwrap();
    assert!(identities.hits.hits[0]._source["search_id"].as_u64().is_some_and(|id| id > 0));
    let pattern = std::env::var("HOOVER4_DATASET_SEARCH_PATTERN").unwrap_or_else(|_| "pdf".to_string());
    let whole = backend::api::vfs::vfs_search_datasets(&admin_user(), None, pattern.clone(), 200, 0)
        .await
        .unwrap();
    assert!(whole.total as usize >= whole.nodes.len());
    assert!(whole.nodes.len() >= 3, "{pattern} needs matches in this corpus: {whole:?}");
    let collections: std::collections::BTreeSet<String> = whole
        .nodes
        .iter()
        .map(|n| n.collection_dataset.split('_').next().unwrap_or_default().to_string())
        .collect();
    assert!(collections.len() >= 2, "matches in two collections: {collections:?}");

    // Pages of two rows for the first ten rows, where the collections mix, then pages of
    // 25 rows, so the test stays inside its time budget on a larger local corpus.
    let mut paged = Vec::new();
    let mut offset = 0;
    while offset < whole.nodes.len() as u64 {
        let size = (if offset < 10 { 2 } else { 25 }).min(whole.nodes.len() as u64 - offset);
        let page = backend::api::vfs::vfs_search_datasets(&admin_user(), None, pattern.clone(), size, offset)
            .await
            .unwrap();
        assert_eq!(page.total, whole.total, "every page reports the same total");
        if page.nodes.is_empty() {
            break;
        }
        offset += page.nodes.len() as u64;
        paged.extend(page.nodes);
    }
    let keys = |nodes: &[common::vfs::VfsTreeNode]| nodes.iter().map(|n| n.node_key.clone()).collect::<Vec<_>>();
    assert_eq!(keys(&paged), keys(&whole.nodes), "the pages give the large read in order");
    let unique: std::collections::BTreeSet<_> = keys(&paged).into_iter().collect();
    assert_eq!(unique.len(), paged.len(), "no row appears twice");

    if pattern == "pdf" {
        let zips: Vec<_> = whole
            .nodes
            .iter()
            .filter(|n| n.collection_dataset == EMAILS && n.path == "/zip-with-pdf.zip")
            .collect();
        assert_eq!(zips.len(), 2, "one path in two containers is two rows: {zips:?}");
        assert_ne!(zips[0].node_key, zips[1].node_key);
    }

    // A page after the reachable range is empty and still counts the matches.
    let after = backend::api::vfs::vfs_search_datasets(&admin_user(), None, pattern.clone(), 2, whole.reachable + 10)
        .await
        .unwrap();
    assert!(after.nodes.is_empty());
    assert_eq!(after.total, whole.total);

    // One collection limits the search to its datasets.
    let other = backend::api::vfs::vfs_search_datasets(&admin_user(), Some("other".to_string()), pattern.clone(), 200, 0)
        .await
        .unwrap();
    assert!(other.nodes.iter().all(|n| n.collection_dataset.starts_with("other_")));
    if pattern == "pdf" {
        assert!(!other.nodes.is_empty());
    }

    // A pattern without a searchable term is a bad request, and a blank pattern searches
    // for nothing.
    let refused = backend::api::vfs::vfs_search_datasets(&admin_user(), None, "***".to_string(), 50, 0)
        .await
        .unwrap_err();
    assert!(backend::auth::guard::is_bad_request(&refused), "{refused:#}");
    let nothing = backend::api::vfs::vfs_search_datasets(&admin_user(), None, "   ".to_string(), 50, 0)
        .await
        .unwrap();
    assert_eq!((nothing.total, nothing.nodes.len()), (0, 0));
}

/// The file-browser search over several datasets reads only the caller's datasets.
#[tokio::test]
#[ignore = "needs live stack"]
async fn dataset_search_respects_permissions() {
    skip_unless_dataset!(EMAILS);
    skip_unless_dataset!(TESTFILES);
    let _budget = Budget::start("dataset_search_respects_permissions");
    use backend::db_auth::{collections as db_collections, groups};

    let suffix = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap()
        .as_nanos();
    let username = format!("vfs-search-user-{suffix}");
    let groupname = format!("vfs-search-group-{suffix}");
    groups::create_group(&groupname, "Dataset search permission test group").await.unwrap();
    groups::add_membership(&username, &groupname, "test", false).await.unwrap();
    db_collections::grant_permission(&groupname, "other").await.unwrap();
    backend::auth::permissions::invalidate_permission_cache();
    let user = CurrentUser {
        username: username.clone(),
        fullname: String::new(),
        email: String::new(),
        is_admin: false,
        groups: vec![groupname.clone()],
    };

    let everywhere = backend::api::vfs::vfs_search_datasets(&user, None, "pdf".to_string(), 200, 0).await;
    let denied = backend::api::vfs::vfs_search_datasets(&user, Some("testdata".to_string()), "pdf".to_string(), 50, 0).await;

    db_collections::revoke_permission(&groupname, "other").await.unwrap();
    groups::soft_delete_membership(&username, &groupname).await.unwrap();
    groups::soft_delete_group(&groupname).await.unwrap();
    backend::auth::permissions::invalidate_permission_cache();

    let everywhere = everywhere.unwrap();
    assert!(!everywhere.nodes.is_empty(), "the granted collection has matches");
    let public: std::collections::BTreeSet<String> = backend::db_auth::collections::public_collections()
        .await
        .unwrap()
        .into_iter()
        .collect();
    for node in &everywhere.nodes {
        let collection = resolve_collection(&node.collection_dataset).await.unwrap();
        assert!(
            collection == "other" || public.contains(&collection),
            "{} is outside the grant",
            node.collection_dataset
        );
    }
    assert!(
        public.contains("testdata") || denied.is_err(),
        "a collection without a readable dataset is refused: {denied:?}"
    );
}

/// The VFS endpoints refuse a dataset the caller's group has no grant for. Without this
/// the structure index is a way around `permissions::sanitize_query`. It answers
/// "what files exist" for anyone who can name a dataset.
#[tokio::test]
#[ignore = "needs live stack"]
async fn vfs_endpoints_respect_permissions() {
    skip_unless_dataset!(EMAILS);
    skip_unless_dataset!(TESTFILES);
    let _budget = Budget::start("vfs_endpoints_respect_permissions");
    use backend::db_auth::{collections as db_collections, groups};
    use common::vfs::dataset_root_key;

    let suffix = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap()
        .as_nanos();
    let username = format!("vfs-user-{suffix}");
    let groupname = format!("vfs-group-{suffix}");

    groups::create_group(&groupname, "VFS permission test group").await.unwrap();
    groups::add_membership(&username, &groupname, "test", false)
    .await
    .unwrap();
    db_collections::grant_permission(&groupname, "other").await.unwrap();

    let user = CurrentUser {
        username: username.clone(),
        fullname: String::new(),
        email: String::new(),
        is_admin: false,
        groups: vec![groupname.clone()],
    };

    // Capture outcomes before cleanup so a failure cannot leak a group.
    let granted = backend::api::vfs::vfs_tree_children(
        &user,
        "other_emails".to_string(),
        dataset_root_key("other_emails"),
        50,
        0,
        false,
    )
    .await;
    let denied_children = backend::api::vfs::vfs_tree_children(
        &user,
        TESTFILES.to_string(),
        dataset_root_key(TESTFILES),
        50,
        0,
        false,
    )
    .await;
    let denied_path = backend::api::vfs::vfs_tree_path_to(
        &user,
        TESTFILES.to_string(),
        dataset_root_key(TESTFILES),
    )
    .await;
    let denied_search = backend::api::vfs::vfs_search_in_folder(
        &user,
        TESTFILES.to_string(),
        dataset_root_key(TESTFILES),
        "easychair".to_string(),
        50,
        0,
    )
    .await;

    db_collections::revoke_permission(&groupname, "other").await.unwrap();
    groups::soft_delete_membership(&username, &groupname).await.unwrap();
    groups::soft_delete_group(&groupname).await.unwrap();

    assert!(granted.is_ok(), "the granted collection must still be browsable: {granted:?}");
    assert!(denied_children.is_err(), "vfs_tree_children must refuse an ungranted dataset");
    assert!(denied_path.is_err(), "vfs_tree_path_to must refuse an ungranted dataset");
    assert!(denied_search.is_err(), "vfs_search_in_folder must refuse an ungranted dataset");
}

/// Structure queries never enter the search result cache. The tree changes while
/// ingestion runs and a stale tree is worse than a slow one, so `api/vfs/tree.rs` uses
/// the uncached primitive on purpose, a change that routed it through the cached one
/// would be invisible except as folders that stop appearing.
#[tokio::test]
#[ignore = "needs live stack"]
async fn structure_queries_are_not_cached() {
    skip_unless_dataset!(SHAPES);
    let _budget = Budget::start("structure_queries_are_not_cached");
    use common::vfs::dataset_root_key;

    let client = backend::db_utils::clickhouse_utils::get_global_client();
    let count_vfs_rows = || async {
        let rows: Vec<u64> = client
            .query("SELECT count() FROM search_manticore_cache WHERE position(query_string, '_vfs') > 0")
            .fetch_all()
            .await
            .unwrap();
        rows.into_iter().next().unwrap_or(0)
    };

    let before = count_vfs_rows().await;
    for _ in 0..2 {
        backend::api::vfs::vfs_tree_children(
            &admin_user(),
            SHAPES.to_string(),
            dataset_root_key(SHAPES),
            50,
            0,
            false,
        )
        .await
        .unwrap();
    }
    assert_eq!(
        count_vfs_rows().await,
        before,
        "a query against a <collection>_vfs table was written to the search cache"
    );
}

/// The breadcrumb's chain: `vfs_tree_path_to` walks from the dataset root down to a node,
/// in order, crossing container boundaries. This is what replaced `PathDescriptor`'s
/// single `container_hash`, which showed one hop of a nested archive and lost the rest.
#[tokio::test]
#[ignore = "needs live stack"]
async fn vfs_tree_path_to_walks_the_whole_chain() {
    skip_unless_dataset!(SHAPES);
    let _budget = Budget::start("vfs_tree_path_to_walks_the_whole_chain");
    use common::vfs::make_node_key;

    // 42 levels of `deep-stuff/1/2/…`, well past the tree's MAX_VISIBLE_ANCESTORS (8)
    // and the breadcrumb's MAX_CRUMBS_SHOWN (3).
    let deep_path = format!("/deep-stuff{}", (1..=20).map(|n| format!("/{n}")).collect::<String>());
    let chain = backend::api::vfs::vfs_tree_path_to(
        &admin_user(),
        SHAPES.to_string(),
        make_node_key(SHAPES, "", &deep_path),
    )
    .await
    .unwrap();

    assert!(chain.len() > 8, "the deep fixture must exceed the elision threshold: {}", chain.len());
    assert_eq!(chain.first().unwrap().node_key, make_node_key(SHAPES, "", "/"), "root first");
    assert_eq!(chain.last().unwrap().path, deep_path, "target last");
    // Every hop is the parent of the next. A set would have lost this, which is why the
    // endpoint walks `parent_key` instead of reading `ancestor_keys`.
    for pair in chain.windows(2) {
        assert_eq!(pair[1].parent_key, pair[0].node_key, "chain is not contiguous: {pair:?}");
    }
    // Depth is strictly increasing, so the breadcrumb renders top-to-bottom as given.
    assert!(chain.windows(2).all(|p| p[1].depth > p[0].depth));

    let measured = backend::api::vfs::vfs_tree_path_with_stats(
        &admin_user(),
        SHAPES.to_string(),
        make_node_key(SHAPES, "", &deep_path),
    )
    .await
    .unwrap();
    assert_eq!(measured.nodes.len(), chain.len());
    assert_eq!(
        measured.datastore_queries,
        measured.nodes.len() as u64,
        "one structure query per ancestor hop, not one per browser request"
    );
}

/// The chain CROSSES a container boundary. This is the case `PathDescriptor` cannot
/// represent. It carries one `container_hash`, so the archive the container sits in is
/// absent from it, and the whole reason the breadcrumb was rewritten.
#[tokio::test]
#[ignore = "needs live stack"]
async fn vfs_tree_path_to_crosses_a_container() {
    skip_unless_dataset!(ZIPS);
    let _budget = Budget::start("vfs_tree_path_to_crosses_a_container");
    use common::vfs::{VfsNodeKind, make_node_key};

    // The hash of `parent.zip`, read from the fixture rather than hardcoded.
    let outer = backend::api::vfs::vfs_tree_children(
        &admin_user(),
        "testdata_zips".to_string(),
        make_node_key("testdata_zips", "", "/location-1"),
        50,
        0,
        false,
    )
    .await
    .unwrap();
    let zip = outer
        .nodes
        .iter()
        .find(|n| n.kind == VfsNodeKind::Container)
        .expect("/location-1 must hold a container");

    // What is inside the archive hangs off the archive FILE. There is no `/` node in
    // between. Expanding an archive shows its contents, not a virtual root the user has
    // to open again, so the archive's own node key is what its members' parent is.
    let members = backend::api::vfs::vfs_tree_children(
        &admin_user(),
        "testdata_zips".to_string(),
        zip.node_key.clone(),
        50,
        0,
        false,
    )
    .await
    .unwrap();
    assert!(!members.nodes.is_empty(), "parent.zip has members");
    for member in &members.nodes {
        assert_eq!(member.container_hash, zip.file_hash);
        assert_ne!(member.path, "/", "the synthetic container root is not a node");
        assert_eq!(member.parent_key, zip.node_key);
    }

    let inside = members.nodes[0].node_key.clone();
    let chain = backend::api::vfs::vfs_tree_path_to(
        &admin_user(),
        "testdata_zips".to_string(),
        inside.clone(),
    )
    .await
    .unwrap();

    let paths: Vec<&str> = chain.iter().map(|n| n.path.as_str()).collect();
    assert_eq!(
        paths,
        ["/", "/location-1", "/location-1/parent.zip", members.nodes[0].path.as_str()],
        "root, the folder, the archive, and what is in it — no `/` crumb"
    );
    assert_eq!(chain.last().unwrap().node_key, inside);
    for pair in chain.windows(2) {
        assert_eq!(pair[1].parent_key, pair[0].node_key);
    }
}

/// A container-root route selects the archive row that owns its children.
#[tokio::test]
#[ignore = "qa-storage live stack"]
async fn qa_storage_archive_root_resolves_a_materialized_node() {
    skip_unless_dataset!(ZIPS);
    let _budget = Budget::start("qa_storage_archive_root_resolves_a_materialized_node");
    use common::vfs::{VfsNodeKind, make_node_key};

    let outer = backend::api::vfs::vfs_tree_children(
        &admin_user(),
        ZIPS.to_string(),
        make_node_key(ZIPS, "", "/location-1"),
        50,
        0,
        false,
    )
    .await
    .unwrap();
    let archive = outer
        .nodes
        .iter()
        .find(|node| node.kind == VfsNodeKind::Container)
        .expect("the ZIP fixture must contain an archive row");
    let resolved = backend::api::vfs::vfs_tree_container_node(
        &admin_user(),
        ZIPS.to_string(),
        archive.file_hash.clone(),
    )
    .await
    .unwrap()
    .expect("a container hash must resolve to a materialized container row");
    assert_eq!(resolved.kind, VfsNodeKind::Container);
    assert_eq!(resolved.file_hash, archive.file_hash);
    assert_ne!(resolved.node_key, make_node_key(ZIPS, &archive.file_hash, "/"));
}

/// `folders_only` drops plain files from the page AND from `total`, so the tree's
/// "N more…" row can only ever promise rows the tree will actually draw.
///
/// The second half is the one that bites in the field: `ORDER BY kind ASC` sorts
/// `dir`(0), `file`(1), `container`(2), so a folder with more files than the page size
/// never shows its archives at all. The files fill the page and the containers behind
/// them are starved. The fixture level is FOUND rather than named: an email with an
/// attachment and a couple of inline parts is exactly that shape in miniature, and which
/// of `other_emails`' messages has it is not something this test should hardcode.
#[tokio::test]
#[ignore = "needs live stack"]
async fn folders_only_counts_and_returns_only_what_the_tree_draws() {
    skip_unless_dataset!(EMAILS);
    let _budget = Budget::start("folders_only_counts_and_returns_only_what_the_tree_draws");
    use common::vfs::{VfsNodeKind, VfsTreeChildren, dataset_root_key};

    async fn children(node_key: &str, folders_only: bool, limit: u64) -> VfsTreeChildren {
        backend::api::vfs::vfs_tree_children(
            &admin_user(), "other_emails".to_string(), node_key.to_string(),
            limit, 0, folders_only,
        )
        .await
        .unwrap()
    }

    // A level holding plain files AND something folder-like.
    let mut mixed = None;
    let root = children(&dataset_root_key("other_emails"), false, 500).await;
    for candidate in root.nodes.iter().filter(|n| n.kind.is_folder_like()) {
        let level = children(&candidate.node_key, false, 500).await;
        let folders = level.nodes.iter().filter(|n| n.kind.is_folder_like()).count() as u64;
        if folders > 0 && folders < level.total {
            mixed = Some((candidate.node_key.clone(), level, folders));
            break;
        }
    }
    let (node_key, everything, folder_like) =
        mixed.expect("other_emails must hold one message with both an attachment and files");
    let files = everything.total - folder_like;

    let folders = children(&node_key, true, 500).await;
    assert_eq!(folders.total, folder_like, "total counts what the tree draws, not files");
    assert!(folders.nodes.iter().all(|n| n.kind.is_folder_like()));

    // A page exactly as big as the file count. Without the flag the containers are
    // starved off the end of it; with the flag they are the only thing on it.
    let starved = children(&node_key, false, files).await;
    assert_eq!(
        starved.nodes.iter().filter(|n| n.kind == VfsNodeKind::Container).count(),
        0,
        "the unfiltered page is the starvation this flag exists to fix"
    );
    let first_page = children(&node_key, true, files).await;
    assert_eq!(
        first_page.nodes.iter().filter(|n| n.kind.is_folder_like()).count() as u64,
        folder_like,
        "every container is on the FIRST page once the files are gone"
    );
}

/// The "N more…" row's arithmetic: pages tile the level, and no row arrives twice.
///
/// The row raises an OFFSET and appends. It used to raise the limit, which the server
/// clamped straight back to the page it had already sent, so the row could not resolve
/// for any folder in any dataset. `shapes/the-directory` has 334 subfolders, which is
/// three pages of 150 with a short last one.
#[tokio::test]
#[ignore = "needs live stack"]
async fn paging_a_wide_level_tiles_it_exactly_once() {
    skip_unless_dataset!(SHAPES);
    let _budget = Budget::start("paging_a_wide_level_tiles_it_exactly_once");
    use common::vfs::make_node_key;
    use std::collections::BTreeSet;

    let node = make_node_key(SHAPES, "", "/the-directory");
    let page_size = 150u64;
    let whole = backend::api::vfs::vfs_tree_children(
        &admin_user(), SHAPES.to_string(), node.clone(), 2000, 0, true,
    )
    .await
    .unwrap();
    assert!(whole.total > 2 * page_size, "the fixture must need three pages: {}", whole.total);
    assert_eq!(whole.nodes.len() as u64, whole.total, "one page holds the level");

    let mut seen: Vec<String> = Vec::new();
    let mut offset = 0u64;
    while offset < whole.total {
        let page = backend::api::vfs::vfs_tree_children(
            &admin_user(), SHAPES.to_string(), node.clone(), page_size, offset, true,
        )
        .await
        .unwrap();
        assert_eq!(page.total, whole.total, "total does not move as the caller pages");
        assert!(!page.nodes.is_empty(), "a page inside the total is never empty");
        offset += page.nodes.len() as u64;
        seen.extend(page.nodes.into_iter().map(|n| n.node_key));
    }

    let unique: BTreeSet<&String> = seen.iter().collect();
    assert_eq!(unique.len(), seen.len(), "a row came back on two pages");
    assert_eq!(
        unique,
        whole.nodes.iter().map(|n| &n.node_key).collect::<BTreeSet<&String>>(),
        "the union of the pages is the whole level"
    );
}

/// One hash, two paths, each with its own resolved chain.
///
/// This is the whole reason the FileLocations panel exists: `get_file_path` answers with
/// the first path and the title bar shows only that, so a document that is in two places
/// looks like a document that is in one. `parent.zip` is the fixture that is deliberately
/// at `/location-1` and `/location-2`.
#[tokio::test]
#[ignore = "needs live stack"]
async fn file_locations_lists_every_path_of_a_hash() {
    skip_unless_dataset!(ZIPS);
    let _budget = Budget::start("file_locations_lists_every_path_of_a_hash");
    use common::search_result::DocumentIdentifier;
    use common::vfs::{VfsNodeKind, make_node_key};

    let outer = backend::api::vfs::vfs_tree_children(
        &admin_user(),
        "testdata_zips".to_string(),
        make_node_key("testdata_zips", "", "/location-1"),
        50,
        0,
        false,
    )
    .await
    .unwrap();
    let zip = outer
        .nodes
        .iter()
        .find(|n| n.kind == VfsNodeKind::Container)
        .expect("/location-1 must hold a container");

    let locations = backend::api::documents::get_file_path::get_file_locations(
        &admin_user(),
        DocumentIdentifier {
            collection_dataset: "testdata_zips".to_string(),
            file_hash: zip.file_hash.clone(),
        },
    )
    .await
    .unwrap();

    assert_eq!(locations.total, 2, "parent.zip is ingested at two paths");
    let paths: Vec<&str> = locations.locations.iter().map(|l| l.path.as_str()).collect();
    assert_eq!(paths, ["/location-1/parent.zip", "/location-2/parent.zip"]);
    for location in &locations.locations {
        // Root, the folder, the file: without the chain the panel would have nothing to
        // link the intermediate folders to.
        let chain: Vec<&str> = location.chain.iter().map(|n| n.path.as_str()).collect();
        assert_eq!(chain.len(), 3, "{location:?}");
        assert_eq!(chain[0], "/");
        assert_eq!(chain[2], location.path);
        assert_eq!(location.file_name(), "parent.zip");
        assert_eq!(location.parent_descriptor().path, chain[1]);
    }
}

/// The fixture the tree's two caps are measured against actually has the shape they need.
/// If this fails, `elide_ancestors` and `window_siblings` are still unit-tested but
/// nothing on screen ever exercises them.
#[tokio::test]
#[ignore = "needs live stack"]
async fn the_shapes_fixture_is_deep_and_wide() {
    skip_unless_dataset!(SHAPES);
    let _budget = Budget::start("the_shapes_fixture_is_deep_and_wide");
    use common::vfs::make_node_key;

    let wide = backend::api::vfs::vfs_tree_children(
        &admin_user(),
        SHAPES.to_string(),
        make_node_key(SHAPES, "", "/the-directory"),
        500,
        0,
        false,
    )
    .await
    .unwrap();
    assert!(
        wide.total > 20,
        "the wide fixture must exceed 2 * MAX_SIBLINGS_EACH_SIDE, got {}",
        wide.total
    );
    let folders = wide.nodes.iter().filter(|n| n.kind.is_folder_like()).count();
    assert!(folders > 20, "and they must be FOLDERS — the tree renders nothing else: {folders}");
}

/// The histogram bins the corpus, puts the active cutoffs on bin edges, and counts the
/// query WITHOUT its own date filter.
#[tokio::test]
#[ignore = "needs live stack"]
async fn date_histogram_bins_the_corpus_and_honours_the_cutoffs() {
    let _guard = GLOBAL_SEARCH_LOCK.lock().await;
    skip_unless_corpus!();
    let _budget = Budget::start("date_histogram_bins_the_corpus_and_honours_the_cutoffs");

    let unfiltered = backend::api::search::search_date_histogram(&admin_user(), canonical_query())
        .await
        .unwrap();
    assert!(!unfiltered.buckets.is_empty(), "the fixture corpus has dated documents");
    assert!(
        unfiltered.buckets.len() <= backend::api::search::HISTOGRAM_MAX_BUCKETS,
        "{} bins is over the cap",
        unfiltered.buckets.len()
    );
    // Bins tile the domain: contiguous, strictly increasing, ending where they say.
    assert_eq!(unfiltered.buckets.first().unwrap().start, unfiltered.domain_start);
    assert_eq!(unfiltered.buckets.last().unwrap().end, unfiltered.domain_end);
    for pair in unfiltered.buckets.windows(2) {
        assert_eq!(pair[0].end, pair[1].start, "a gap between bins loses documents");
    }

    // Every dated document is in exactly one bin, and the undated are in none of them.
    let all = hits(canonical_query()).await;
    assert_eq!(
        unfiltered.total_count() + unfiltered.unknown_count,
        all,
        "the bins plus the undated must be the whole corpus"
    );

    // A cutoff inside the domain becomes a bin edge, and the counts do NOT change:
    // the histogram must not filter itself.
    let split = unfiltered.buckets[unfiltered.buckets.len() / 2].start;
    let mut filtered_query = dated_query(Some(split), None, false);
    filtered_query.facet_filters = canonical_query().facet_filters;
    let filtered =
        backend::api::search::search_date_histogram(&admin_user(), filtered_query)
            .await
            .unwrap();
    assert!(
        filtered.buckets.iter().any(|b| b.start == split),
        "the cutoff {split} must land on a bin edge"
    );
    assert_eq!(
        filtered.total_count(),
        unfiltered.total_count(),
        "the histogram counted its own date filter — the bars would collapse to the selection"
    );
}

/// The Email source names a page that actually holds the parsed body.
///
/// `text_content.page_id` is 1-based and the email preview renders the body by asking
/// `get_document_text_by_id_and_source` for a single page. A page number of 0 matches no
/// row, so the whole body of every email comes back as "document not found!", which is
/// what a hardcoded 0 in the preview did. Asserting the range alone is not enough: the
/// page the source names has to resolve to text, which is the half a unit test cannot see.
#[tokio::test]
#[ignore = "needs live stack"]
async fn email_source_names_a_page_that_holds_the_body() {
    skip_unless_dataset!(EMAILS);
    let _budget = Budget::start("email_source_names_a_page_that_holds_the_body");
    use common::document_sources::{DocumentSourceItem, EMAIL_TEXT_EXTRACTOR};
    use common::search_result::DocumentIdentifier;

    let client = get_client_for_dataset(EMAILS).await.unwrap();
    let file_hash: String = client
        .query(
            "SELECT file_hash FROM text_content \
             WHERE collection_dataset = ? AND extracted_by = ? LIMIT 1",
        )
        .bind(EMAILS)
        .bind(EMAIL_TEXT_EXTRACTOR)
        .fetch_one()
        .await
        .expect("other_emails must hold at least one parsed email body");

    let document = DocumentIdentifier {
        collection_dataset: EMAILS.to_string(),
        file_hash,
    };
    let sources = backend::api::documents::get_document_sources::get_document_sources(
        &admin_user(),
        document.clone(),
    )
    .await
    .unwrap();
    let email = sources
        .iter()
        .find_map(|source| match source {
            DocumentSourceItem::Email(email) => Some(email.clone()),
            _ => None,
        })
        .expect("a document with an email_parser body offers an Email source");

    assert!(email.has_body, "this document has an email_parser row: {email:?}");
    assert!(
        email.min_page >= 1,
        "page_id is 1-based, so {} names no row at all",
        email.min_page
    );
    assert!(email.max_page >= email.min_page, "{email:?}");

    let body = backend::api::documents::search_document_text::get_document_text_by_id_and_source(
        &admin_user(),
        document,
        EMAIL_TEXT_EXTRACTOR.to_string(),
        email.min_page,
    )
    .await
    .expect("the page the Email source names must resolve to text");
    assert!(!body.is_empty(), "the email body came back empty");
}

/// An email with headers but no parsed body says so, rather than naming a page.
///
/// The two halves of a mail file are stored independently: `email_headers` gets a row
/// whenever the file parses at all, `text_content` gets an `email_parser` row only if the
/// message yielded body text worth storing. Mail whose whole `text/plain` part is a
/// single character (a bare `,` on a line of its own, which the Enron export produces by
/// the dozen) clears the first bar and not the second, exactly like mail whose only body
/// part is HTML. The viewer still offers the Email source for those, so the source has to
/// carry the fact that there is nothing to fetch; when it did not, the body pane rendered
/// the text endpoint's 404 as `document not found!`.
///
/// The fixture is built rather than found, because the corpus is not guaranteed to hold
/// one: a body-less email is written straight into `emails`/`email_headers` with no
/// `text_content` at all, which is precisely the shape of the deployed failures.
#[tokio::test]
#[ignore = "needs live stack"]
async fn an_email_with_no_parsed_body_is_not_offered_as_one() {
    skip_unless_dataset!(EMAILS);
    let _budget = Budget::start("an_email_with_no_parsed_body_is_not_offered_as_one");
    use common::document_sources::{DocumentSourceItem, EMAIL_TEXT_EXTRACTOR};
    use common::search_result::DocumentIdentifier;

    let client = get_client_for_dataset(EMAILS).await.unwrap();
    // A hash of its own so the fixture cannot collide with a real document, and so it is
    // removable by exactly the rows this test wrote.
    let file_hash = "0000000000000000000000000000000000000000000000000000bodyless".to_string();
    client
        .query("DELETE FROM emails WHERE collection_dataset = ? AND email_hash = ?")
        .bind(EMAILS)
        .bind(&file_hash)
        .execute()
        .await
        .unwrap();
    client
        .query("DELETE FROM email_headers WHERE collection_dataset = ? AND email_hash = ?")
        .bind(EMAILS)
        .bind(&file_hash)
        .execute()
        .await
        .unwrap();
    client
        .query(
            "INSERT INTO emails (collection_dataset, email_hash, email_type) \
             VALUES (?, ?, 'eml')",
        )
        .bind(EMAILS)
        .bind(&file_hash)
        .execute()
        .await
        .unwrap();
    client
        .query(
            "INSERT INTO email_headers \
             (collection_dataset, email_hash, raw_headers_json, subject, addresses, date_sent, date_sent_known) \
             VALUES (?, ?, '{}', 'one comma and nothing else', 'from: a@b.com', now(), 1)",
        )
        .bind(EMAILS)
        .bind(&file_hash)
        .execute()
        .await
        .unwrap();

    let document = DocumentIdentifier {
        collection_dataset: EMAILS.to_string(),
        file_hash: file_hash.clone(),
    };
    let sources = backend::api::documents::get_document_sources::get_document_sources(
        &admin_user(),
        document.clone(),
    )
    .await
    .unwrap();
    let email = sources
        .iter()
        .find_map(|source| match source {
            DocumentSourceItem::Email(email) => Some(email.clone()),
            _ => None,
        })
        .expect("an email with headers still offers an Email source");

    assert!(
        !email.has_body,
        "no email_parser row exists for this document, so the source must not claim a body: {email:?}"
    );
    assert!(
        !sources.iter().any(|source| matches!(
            source,
            DocumentSourceItem::Text(text) if text.extracted_by == EMAIL_TEXT_EXTRACTOR
        )),
        "the fixture is only meaningful while it has no email_parser text source"
    );
    // The fetch the viewer used to make unconditionally. It fails, and that is correct,
    // which is why the source must not send the viewer to it.
    let body = backend::api::documents::search_document_text::get_document_text_by_id_and_source(
        &admin_user(),
        document,
        EMAIL_TEXT_EXTRACTOR.to_string(),
        email.min_page.max(1),
    )
    .await;
    assert!(
        body.is_err(),
        "asking for a body page that has no row must fail, not return text"
    );

    client
        .query("DELETE FROM emails WHERE collection_dataset = ? AND email_hash = ?")
        .bind(EMAILS)
        .bind(&file_hash)
        .execute()
        .await
        .unwrap();
    client
        .query("DELETE FROM email_headers WHERE collection_dataset = ? AND email_hash = ?")
        .bind(EMAILS)
        .bind(&file_hash)
        .execute()
        .await
        .unwrap();
}

/// In-PDF search returns real hits from the `hoover4-pdf-search` service.
///
/// A unit test cannot show that the service runs and that `PDF_SEARCH_ENDPOINT` gives its
/// address. A wrong address makes every in-PDF search fail, and the other routes still work.
#[tokio::test]
#[ignore = "needs live stack"]
async fn in_pdf_search_returns_hits_through_the_search_service() {
    skip_unless_dataset!(TESTFILES);
    let _budget = Budget::start("in_pdf_search_returns_hits_through_the_search_service");
    use common::search_result::DocumentIdentifier;

    // A PDF picked by the property the test needs (it has a text layer) rather than by
    // name, and a word taken out of that layer rather than guessed: the assertion is
    // about the search path, not about the corpus.
    let client = get_client_for_dataset(TESTFILES).await.unwrap();
    let (file_hash, text): (String, String) = client
        .query(
            "SELECT file_hash, text FROM text_content \
             WHERE collection_dataset = ? AND extracted_by = 'pdftotext' AND length(text) > 200 \
             ORDER BY file_hash, page_id LIMIT 1",
        )
        .bind(TESTFILES)
        .fetch_one()
        .await
        .expect("testdata_testfiles must hold a PDF with a text layer");
    let keyword = text
        .split_whitespace()
        .find(|word| word.chars().all(|c| c.is_ascii_alphabetic()) && word.len() > 4)
        .expect("the PDF's text layer must hold one plain word")
        .to_string();

    let results = backend::api::documents::search_document_pdf::search_document_pdf(
        &admin_user(),
        DocumentIdentifier {
            collection_dataset: TESTFILES.to_string(),
            file_hash,
        },
        keyword.clone(),
        None,
    )
    .await
    .expect("in-PDF search must reach the search service");
    assert!(
        results.total > 0,
        "{keyword:?} is in the PDF's text layer but the search service found it nowhere in the PDF"
    );
}

/// Compare selected-source search with each source's independently loaded PDF bytes.
#[tokio::test]
#[ignore = "needs the manual QA fixtures and live stack"]
async fn slow_qa_pdf_sources_match_bytes_in_both_orders_and_keep_individual_counts() {
    use common::document_sources::{DocumentPdfSourceItem, DocumentSourceItem};
    use common::pdf_search_results::PdfSearchResults;
    use common::search_result::DocumentIdentifier;
    use backend::api::documents::{get_document_sources::get_document_sources,
        search_document_itemcount::search_document_item_count,
        search_document_pdf::{pdf_search_endpoint, search_document_pdf}};

    let _guard = GLOBAL_SEARCH_LOCK.lock().await;
    let dataset = "testdata_manualqa";
    assert!(
        dataset_present(dataset).await.unwrap(),
        "prepare the manual QA fixture profile first"
    );
    let doc = DocumentIdentifier {
        collection_dataset: dataset.into(),
        file_hash: "d21ccff5b16f15e99148bc3faaa2a2975b071a18fbd1562c9a429c634ad3aee3".into(),
    };
    let user = admin_user();
    let sources = get_document_sources(&user, doc.clone()).await.unwrap();
    let original = sources.iter().find_map(|source| match source {
        DocumentSourceItem::Pdf(item) if !item.is_ocr() => Some(item.clone()),
        _ => None,
    }).expect("the fixture must have an original PDF");
    let ocr = sources.iter().find_map(|source| match source {
        DocumentSourceItem::Pdf(item) if item.is_ocr() => Some(item.clone()),
        _ => None,
    }).expect("the fixture must have an OCR PDF");
    let client = get_client_for_dataset(dataset).await.unwrap();
    let (key, size): (String, u64) = client.query(
        "SELECT blob_key, size_bytes FROM pdf_ocr_results FINAL \
         WHERE collection_dataset = ? AND pdf_hash = ? AND engine = ? AND languages = ? AND is_deleted = 0",
    ).bind(dataset).bind(&doc.file_hash).bind(&ocr.engine).bind(&ocr.languages)
        .fetch_one().await.unwrap();
    assert!(key.starts_with("derived/"));
    assert!(size > 0 && size <= 128 * 1024 * 1024);
    let collection = backend::db_utils::collectionname_of_dataset(dataset).await.unwrap();
    let ocr_bytes = backend::db_utils::s3_client().await.unwrap().get_object()
        .bucket(backend::db_utils::collection_bucket(&collection)).key(key)
        .send().await.unwrap().body.collect().await.unwrap().into_bytes().to_vec();
    assert_eq!(ocr_bytes.len() as u64, size);
    let original_bytes = backend::api::documents::download_document::read_blob_bytes(
        &user, &doc, 128 * 1024 * 1024,
    ).await.unwrap();
    assert_ne!(sha256::digest(&original_bytes), sha256::digest(&ocr_bytes));
    let selected_bytes = backend::server_extra::download_ocr_pdf::read_ocr_pdf_bytes(
        &user, &doc, &ocr, 128 * 1024 * 1024,
    ).await.unwrap();
    assert_eq!(selected_bytes, ocr_bytes);
    assert!(backend::server_extra::download_ocr_pdf::read_ocr_pdf_bytes(
        &user, &doc, &ocr, size - 1,
    ).await.unwrap_err().to_string().contains("byte limit"));

    let http = reqwest::Client::builder().timeout(std::time::Duration::from_secs(120)).build().unwrap();
    let mut expected = Vec::new();
    for bytes in [original_bytes, ocr_bytes] {
        let response: serde_json::Value = http.post(pdf_search_endpoint())
            .query(&[("keywords", "[\"mit\"]")]).header("Content-Type", "application/pdf")
            .body(bytes).send().await.unwrap().error_for_status().unwrap().json().await.unwrap();
        let result: PdfSearchResults = serde_json::from_value(response[0]["result_set"].clone()).unwrap();
        assert!(result.total > 0);
        expected.push(serde_json::to_value(result).unwrap());
    }
    assert_eq!(expected[0]["total"], 7, "the original source has seven MIT matches");
    assert_ne!(expected[0]["results"], expected[1]["results"], "the source pair must have distinct match geometry");
    let variants = [original.clone(), ocr.clone()];
    for order in [[0, 1], [1, 0]] {
        for index in order {
            let actual = search_document_pdf(&user, doc.clone(), "MIT".into(), Some(variants[index].clone()))
                .await.unwrap();
            assert_eq!(serde_json::to_value(actual).unwrap(), expected[index], "source {index}, order {order:?}");
        }
    }
    let fallback = search_document_pdf(&user, doc.clone(), "MIT".into(), None).await.unwrap();
    assert_eq!(serde_json::to_value(fallback).unwrap(), expected[0]);
    let missing = DocumentPdfSourceItem { languages: "qa-missing-language".into(), ..ocr.clone() };
    let error = search_document_pdf(&user, doc.clone(), "MIT".into(), Some(missing.clone()))
        .await.unwrap_err();
    assert!(error.to_string().contains("not found"));
    let counts = search_document_item_count(&user, doc.clone(), "MIT".into(), vec![
        DocumentSourceItem::Pdf(ocr.clone()), DocumentSourceItem::Pdf(missing.clone()),
        DocumentSourceItem::Pdf(original.clone()),
    ]).await.unwrap();
    use common::document_text_pages::HitCountState;
    // A count that failed keeps its state and does not read as zero matches.
    for (source, expected_count) in [
        (ocr.clone(), HitCountState::Exact(expected[1]["total"].as_u64().unwrap())),
        (missing.clone(), HitCountState::Failed),
        (original, HitCountState::Exact(7)),
    ] {
        assert_eq!(counts.0.iter().find(|(item, _)| item == &DocumentSourceItem::Pdf(source.clone()))
            .map(|(_, count)| *count), Some(expected_count));
    }

    let denied = CurrentUser { username: "qa-pdf-source-denied-user".into(), is_admin: false, groups: vec![],
        fullname: String::new(), email: String::new() };
    for source in [None, Some(ocr), Some(missing)] {
        let error = search_document_pdf(&denied, doc.clone(), "MIT".into(), source).await.unwrap_err();
        assert!(backend::auth::guard::is_forbidden(&error), "permission must precede source lookup: {error}");
    }
    let original_only = DocumentIdentifier {
        collection_dataset: "testdata_manualpdf".into(),
        file_hash: "6ae2f4181bc5af14b42ff9001db4ea0c6c834f02c23bdcdb051005e88244f1aa".into(),
    };
    let variants = get_document_sources(&user, original_only.clone()).await.unwrap().into_iter()
        .filter_map(|source| match source { DocumentSourceItem::Pdf(item) => Some(item), _ => None })
        .collect::<Vec<_>>();
    assert_eq!(variants.len(), 1);
    assert!(!variants[0].is_ocr());
    assert_eq!(variants[0].page_count, 1);
    assert_eq!(search_document_pdf(&user, original_only, "absent-qa-term".into(), None).await.unwrap().total, 0);
    eprintln!("[qa-pdf] source totals: original={}, OCR={}; both orders and permission checks pass",
        expected[0]["total"], expected[1]["total"]);
}

/// The search service address comes from `PDF_SEARCH_ENDPOINT`, and the default names the
/// `hoover4-pdf-search` container.
///
/// The service receives the PDF bytes, so it has no second address to fetch them from.
#[test]
fn pdf_search_endpoint_reads_the_environment() {
    use backend::api::documents::search_document_pdf::{DEFAULT_PDF_SEARCH_ENDPOINT, pdf_search_endpoint};
    let expected = std::env::var("PDF_SEARCH_ENDPOINT")
        .ok()
        .filter(|value| !value.trim().is_empty())
        .unwrap_or_else(|| DEFAULT_PDF_SEARCH_ENDPOINT.to_string());
    assert_eq!(pdf_search_endpoint(), expected);
    assert_eq!(DEFAULT_PDF_SEARCH_ENDPOINT, "http://hoover4-pdf-search:13500");
}

/// A hash nothing was ever ingested under is a 404, and a real one still downloads.
///
/// The route answered 500 for the missing hash. That is not a cosmetic difference: a
/// crawler or a stale bookmark then reads as the server throwing, and `is_error` on the
/// admin metrics page is derived from the status, so every such request was counted as
/// breakage. The pair is asserted together, a handler that 404s everything would satisfy
/// the first assertion on its own.
#[tokio::test]
#[ignore = "needs live stack"]
async fn downloading_an_unknown_hash_is_not_found() {
    skip_unless_dataset!(EMAILS);
    let _budget = Budget::start("downloading_an_unknown_hash_is_not_found");
    use axum::extract::{Extension, Path};

    let missing = backend::server_extra::download_document::download_document(
        Extension(admin_user()),
        Path((EMAILS.to_string(), "deadbeef".to_string())),
        axum::extract::Query(Default::default()),
    )
    .await;
    assert_eq!(missing.status(), axum::http::StatusCode::NOT_FOUND);

    let client = get_client_for_dataset(EMAILS).await.unwrap();
    let file_hash: String = client
        .query("SELECT hash FROM vfs_files WHERE collection_dataset = ? ORDER BY hash LIMIT 1")
        .bind(EMAILS)
        .fetch_one()
        .await
        .expect("other_emails must hold a file");
    let found = backend::server_extra::download_document::download_document(
        Extension(admin_user()),
        Path((EMAILS.to_string(), file_hash)),
        axum::extract::Query(Default::default()),
    )
    .await;
    assert_eq!(found.status(), axum::http::StatusCode::OK);
}

/// `/admin/ai_status` reports the hardware that answered, not the name of the slot.
///
/// This host has no GPU tier, so whichever NER endpoint serves is a CPU twin and the row
/// must say so. The check is made against the serving endpoint's own `/health` rather
/// than against a hardcoded expectation, so it stays true on a host that does have a GPU.
#[tokio::test]
#[ignore = "needs live stack"]
async fn ai_status_reports_the_hardware_that_actually_serves_ner() {
    let _budget = Budget::start("ai_status_reports_the_hardware_that_actually_serves_ner");

    let status = backend::api::admin::ai_status::admin_get_ai_status(&admin_user())
        .await
        .unwrap();
    let ner = status
        .capabilities
        .iter()
        .find(|c| c.name == "ner")
        .expect("the capabilities table always carries a ner row");
    if !ner.reachable && ner.configured_provider == "none" {
        eprintln!("[stack] skip: NER stage is off");
        return;
    }
    assert!(
        ner.reachable,
        "NER must be serving for this assertion to mean anything: {ner:?}"
    );
    // The detail names the endpoint that answered, so the claim can be checked.
    let endpoint = ner
        .detail
        .split_whitespace()
        .find_map(|word| word.strip_prefix("http"))
        .map(|rest| format!("http{rest}"))
        .expect("the ner row must name the endpoint that served it");
    let endpoint = endpoint.trim_end_matches(';').trim_end_matches("/v1");

    let health: serde_json::Value = reqwest::get(format!("{endpoint}/health"))
        .await
        .expect("the endpoint the page named must answer")
        .json()
        .await
        .unwrap();
    let claims_gpu = health
        .get("cuda_available")
        .and_then(|v| v.as_bool())
        .unwrap_or(false);
    assert_eq!(
        ner.serving_provider,
        if claims_gpu { "gpu" } else { "cpu" },
        "the row says {:?} while {endpoint} reports cuda_available={claims_gpu}",
        ner.serving_provider
    );
}

/// A document that is not an image answers "not an image", not an error.
///
/// Most documents are not images, so an error here is emitted on a large fraction of
/// document opens. Under `err(Debug)` on the tracing attribute that is ERROR level, and it
/// buried every real error in the website log. The log stopped being usable as a signal
/// while nothing at all was failing. The positive half is asserted with it: a probe that
/// answered `None` for everything would satisfy the first assertion by doing nothing.
#[tokio::test]
#[ignore = "needs live stack"]
async fn a_document_that_is_not_an_image_is_not_an_error() {
    skip_unless_dataset!(EMAILS);
    let _budget = Budget::start("a_document_that_is_not_an_image_is_not_an_error");
    use common::document_sources::EMAIL_TEXT_EXTRACTOR;
    use common::search_result::DocumentIdentifier;

    let client = get_client_for_dataset(EMAILS).await.unwrap();
    let not_an_image: String = client
        .query(
            "SELECT file_hash FROM text_content \
             WHERE collection_dataset = ? AND extracted_by = ? LIMIT 1",
        )
        .bind(EMAILS)
        .bind(EMAIL_TEXT_EXTRACTOR)
        .fetch_one()
        .await
        .expect("other_emails must hold a parsed email");
    let probed = backend::api::documents::get_document_sources::get_image_sources(
        &admin_user(),
        DocumentIdentifier {
            collection_dataset: EMAILS.to_string(),
            file_hash: not_an_image,
        },
    )
    .await;
    assert!(
        matches!(probed, Ok(None)),
        "an email is not an image, which is an answer: {probed:?}"
    );

    let an_image: String = client
        .query("SELECT image_hash FROM image WHERE collection_dataset = ? LIMIT 1")
        .bind(EMAILS)
        .fetch_one()
        .await
        .expect("other_emails must hold an image");
    let probed = backend::api::documents::get_document_sources::get_image_sources(
        &admin_user(),
        DocumentIdentifier {
            collection_dataset: EMAILS.to_string(),
            file_hash: an_image,
        },
    )
    .await
    .expect("an image with a metadata row must probe cleanly");
    let dimensions = probed.expect("and it must report its dimensions");
    assert!(dimensions.width > 0 && dimensions.height > 0, "{dimensions:?}");
}

/// The Entities facet must not offer MIME header names, encoding fragments or
/// letter-spaced PDF headings.
///
/// The NLP stage stops these before `entity_hit` is written, but a rule applied at write
/// time governs only rows written after it, and every collection ingested earlier keeps
/// its junk until the stage is re-run. `testdata` is such a collection in the fixture
/// stack. It carries single-letter and empty entity values from a PDF, so this asserts
/// the read side filters what the write side would now have rejected.
#[tokio::test]
#[ignore = "needs live stack"]
async fn the_entities_facet_offers_no_extraction_debris() {
    skip_unless_dataset!(TESTFILES);
    let status = backend::api::admin::ai_status::admin_get_ai_status(&admin_user())
        .await
        .unwrap();
    if status.capabilities.iter().any(|capability| {
        capability.name == "ner" && !capability.reachable && capability.configured_provider == "none"
    }) {
        eprintln!("[stack] skip: NER stage is off");
        return;
    }
    let client = get_client_for_dataset(TESTFILES).await.unwrap();
    let entity_count: u64 = client
        .query("SELECT count() FROM entity_hit WHERE collection_dataset = ?")
        .bind(TESTFILES)
        .fetch_one()
        .await
        .unwrap();
    assert!(entity_count > 0, "NER is enabled and the fixture must have entity rows");
    let _budget = Budget::start("the_entities_facet_offers_no_extraction_debris");
    use common::entity_stoplist::{ENTITY_TERM_FIELD, is_stopped_entity};

    let mut offered = 0;
    for column in ["ner_per", "ner_org", "ner_loc", "ner_misc"] {
        let facets = backend::api::search::search_string_facet(
            &admin_user(),
            SearchQuery {
                query_string: "the".to_string(),
                ..Default::default()
            },
            column.to_string(),
            Some(ENTITY_TERM_FIELD.to_string()),
            // The whole facet: every bucket the pane would show with an empty search
            // box. Narrowing the terms would shrink the sweep this test exists to make,
            // and `offered > 0` below is the guard against it passing vacuously.
            None,
        )
        .await
        .unwrap_or_else(|e| panic!("{column} facet failed: {e}"));
        offered += facets.facet_values.len();
        for item in &facets.facet_values {
            assert!(
                !is_stopped_entity(&item.display_string),
                "{column} offers {:?} ({} documents), which is extraction debris",
                item.display_string,
                item.count
            );
        }
    }
    assert!(
        offered > 0,
        "the fixture corpus has entities; an empty facet would pass this vacuously"
    );
}

/// The Collections facet must never offer a value that is not a registered dataset.
///
/// Manticore keeps whatever was written under a dataset name until something deletes it,
/// so an abandoned ingest (or a re-ingest under a new name) goes on producing buckets
/// with real counts long after its registry row is gone, and ticking one applies a
/// filter that matches nothing. `dataset` is the authority; this asserts the facet
/// agrees with it in both directions, against the live index rather than against a
/// hand-built list of values.
#[tokio::test]
#[ignore = "needs live stack"]
async fn the_collections_facet_offers_exactly_the_registered_datasets() {
    skip_unless_corpus!();
    let _budget = Budget::start("the_collections_facet_offers_exactly_the_registered_datasets");
    let registered: std::collections::BTreeSet<String> =
        backend::api::list_datasets::list_dataset_ids()
            .await
            .unwrap()
            .into_iter()
            .collect();
    assert!(
        !registered.is_empty(),
        "the fixture corpus has datasets; an empty registry would pass this vacuously"
    );

    let facets = backend::api::search::search_string_facet(
        &admin_user(),
        SearchQuery {
            query_string: "the".to_string(),
            ..Default::default()
        },
        "collection_dataset".to_string(),
        None,
        // The whole facet. The assertion below is set equality against the registry, so
        // any narrowing of the terms makes it false by construction.
        None,
    )
    .await
    .unwrap();

    let offered: std::collections::BTreeSet<String> = facets
        .facet_values
        .iter()
        .map(|item| item.display_string.clone())
        .collect();
    let ghosts: Vec<&String> = offered.difference(&registered).collect();
    assert!(
        ghosts.is_empty(),
        "the Collections facet offers {ghosts:?}, which name no dataset — \
         ticking one returns 0 documents"
    );
    // The other direction: a dataset with no hits for this query is still offered, at
    // zero, so the pane lists the same datasets as the file-location tree beside it.
    assert_eq!(offered, registered);
}

// ---------------------------------------------------------------------------
// Endpoint authentication, over real HTTP
// ---------------------------------------------------------------------------
//
// Everything above this line calls backend functions directly, which is the right shape
// for a query and the wrong shape entirely for an auth rule: the refusal these assert
// lives in the axum middleware, so only a request that actually crosses it can see it.
//
// The rule under test: every path requires an already-resolved identity except
// `/favicon.ico`. An identity comes from a cookie already in `web_sessions`, or from an
// `X-Forwarded-User` header, which in a real deployment the reverse proxy in front of the
// website asserts on every request it forwards.
//
// These run inside the website container (`run-stack-tests.sh`), on the loopback address
// the proxy sits in front of, so they set that header themselves to stand in for it.

/// The site, as seen from inside its own container.
fn site_url_is_local(url: &str) -> bool {
    let rest = url.split_once("://").map(|(_, rest)| rest).unwrap_or(url);
    let host_port = rest.split('/').next().unwrap_or("");
    let host = if let Some(inner) = host_port.strip_prefix('[') {
        inner.split(']').next().unwrap_or("")
    } else {
        host_port.split(':').next().unwrap_or("")
    };
    matches!(host, "localhost" | "127.0.0.1" | "0.0.0.0" | "::1")
        || (host.starts_with("hoover4-") && !host.contains('.'))
}

fn site_url() -> String {
    let url = std::env::var("HOOVER4_SITE_URL").unwrap_or_else(|_| "http://127.0.0.1:8080".to_string());
    assert!(
        site_url_is_local(&url),
        "this suite runs inside the website container against the local stack; a non-local HOOVER4_SITE_URL is refused because these tests call the process that serves the site"
    );
    url
}

#[test]
#[ignore]
fn site_url_refuses_a_non_local_target() {
    assert!(site_url_is_local("http://127.0.0.1:8080"));
    assert!(site_url_is_local("http://localhost:12345"));
    assert!(site_url_is_local("http://hoover4-website:8080"));
    assert!(!site_url_is_local("http://hoover4-example.invalid"));
    assert!(!site_url_is_local("http://example.invalid"));
    let url = std::env::var("HOOVER4_SITE_URL").unwrap_or_else(|_| "http://127.0.0.1:8080".to_string());
    if site_url_is_local(&url) {
        assert!(site_url_is_local(&site_url()));
        return;
    }
    let panicked = std::panic::catch_unwind(std::panic::AssertUnwindSafe(site_url));
    assert!(panicked.is_err(), "site_url must refuse a non-local target");
}

/// The two server-function URLs these tests need.
///
/// Discovered from the served WASM bundle, never written down: Dioxus mounts a server
/// function at `/api/<name><decimal hash>` and the hash changes whenever the function's
/// signature does, so a literal path here would rot into a 404 that reads as a missing
/// refusal. Fetched once for the whole suite. The bundle is megabytes.
/// Asset discovery uses a proxy identity. Tests select their request identity independently.
struct ServerFnPaths {
    whoami: String,
    search_hit_count: String,
}

static SERVER_FN_PATHS: tokio::sync::OnceCell<ServerFnPaths> = tokio::sync::OnceCell::const_new();

async fn server_fn_paths() -> &'static ServerFnPaths {
    SERVER_FN_PATHS
        .get_or_init(|| async {
            let mut headers = reqwest::header::HeaderMap::new();
            headers.insert("X-Forwarded-User", "stack-test-user".parse().unwrap());
            headers.insert("X-Forwarded-Groups", "admin".parse().unwrap());
            let client = reqwest::Client::builder().default_headers(headers).build().unwrap();
            let index = client.get(site_url()).send().await.unwrap().error_for_status().unwrap().text().await.unwrap();
            let js = first_match(&index, "/wasm/frontend").unwrap_or("/wasm/frontend.js".to_string());
            let glue = client
                .get(format!("{}{}", site_url(), js.trim_start_matches('.')))
                .send()
                .await
                .unwrap()
                .error_for_status()
                .unwrap()
                .text()
                .await
                .unwrap();
            let wasm_href = first_match(&glue, "frontend_bg").unwrap_or("frontend_bg.wasm".to_string());
            let wasm_url = if wasm_href.starts_with('/') {
                format!("{}{}", site_url(), wasm_href)
            } else {
                format!("{}/wasm/{}", site_url(), wasm_href)
            };
            let bytes = client.get(&wasm_url).send().await.unwrap().error_for_status().unwrap().bytes().await.unwrap();
            assert_eq!(
                &bytes[..4],
                b"\0asm",
                "{wasm_url} did not serve a WASM module — the site answers its SPA shell for \
                 any unknown path, so a 200 proves nothing about what came back"
            );
            let text = String::from_utf8_lossy(&bytes);
            ServerFnPaths {
                whoami: hashed_path(&text, "/api/whoami").expect("whoami is in the bundle"),
                search_hit_count: hashed_path(&text, "/api/search_for_results_hit_count")
                    .expect("search_for_results_hit_count is in the bundle"),
            }
        })
        .await
}

/// The first `<prefix>…` token in `haystack`, up to the first quote or whitespace.
fn first_match(haystack: &str, needle: &str) -> Option<String> {
    let start = haystack.find(needle)?;
    let head = &haystack[start..];
    let end = head
        .find(['"', '\'', ' ', '\n', ')', '?'])
        .unwrap_or(head.len());
    Some(head[..end].to_string())
}

/// `<prefix><digits>`, the hash suffix is decimal, so the match stops at the first
/// non-digit and cannot run into whatever the bundle stores next to it.
fn hashed_path(haystack: &str, prefix: &str) -> Option<String> {
    let start = haystack.find(prefix)?;
    let rest = &haystack[start + prefix.len()..];
    let digits: String = rest.chars().take_while(char::is_ascii_digit).collect();
    if digits.is_empty() {
        return None;
    }
    Some(format!("{prefix}{digits}"))
}

/// Every `set-cookie` on a response, so "did this route mint" is a count and not a guess.
fn set_cookies(response: &reqwest::Response) -> Vec<String> {
    response
        .headers()
        .get_all(reqwest::header::SET_COOKIE)
        .iter()
        .filter_map(|v| v.to_str().ok().map(str::to_string))
        .collect()
}

fn session_cookie(response: &reqwest::Response) -> Option<String> {
    set_cookies(response)
        .into_iter()
        .find(|c| c.starts_with("hoover4_session="))
        .and_then(|c| c.split(';').next().map(str::to_string))
}

/// Every path a request can reach that is not a page or a static asset, with the method it
/// takes. Written out rather than derived so that a route added to `main.rs` and forgotten
/// here is a gap somebody can see, not a silently untested endpoint.
fn protected_endpoints(paths: &ServerFnPaths) -> Vec<(&'static str, String)> {
    vec![
        ("POST", paths.search_hit_count.clone()),
        ("GET", "/_download_document/testdata_testfiles/deadbeef".to_string()),
        (
            "GET",
            "/_download_ocr_pdf/testdata_testfiles/deadbeef/tesseract/eng".to_string(),
        ),
        ("GET", "/_chat_artifact/deadbeef/thumb.webp".to_string()),
    ]
}

async fn request_without_session(method: &str, path: &str) -> reqwest::Response {
    let client = reqwest::Client::new();
    let url = format!("{}{}", site_url(), path);
    match method {
        "POST" => client
            .post(url)
            .header("Content-Type", "application/json")
            .body("[]")
            .send()
            .await
            .unwrap(),
        _ => client.get(url).send().await.unwrap(),
    }
}

/// No caller who proves no identity is ever given a session.
///
/// A route that answers a fresh `set-cookie` lets any client that does not store cookies,
/// a crawler or a `curl` loop, create one user row and one `user_login` event per request.
/// A hundred of each in a day makes both the user list and the metrics page unreadable, so
/// this holds for every path, the open one included.
#[tokio::test]
#[ignore = "needs live stack"]
async fn no_route_mints_a_session_for_a_caller_with_no_identity() {
    let paths = server_fn_paths().await;
    let _budget = Budget::start("no_route_mints_a_session_for_a_caller_with_no_identity");

    for path in ["/", "/search/x/0/9g==/9g==", "/admin", "/favicon.ico"] {
        let response = request_without_session("GET", path).await;
        assert!(
            set_cookies(&response).is_empty(),
            "{path} handed out {:?} to a caller with no identity",
            set_cookies(&response)
        );
    }

    for (method, path) in protected_endpoints(paths) {
        let response = request_without_session(method, &path).await;
        assert!(
            set_cookies(&response).is_empty(),
            "{path} handed out {:?} to a caller with no identity",
            set_cookies(&response)
        );
    }

    let response = request_without_session("POST", &paths.whoami).await;
    assert!(
        session_cookie(&response).is_none(),
        "nothing may be minted for a caller who proved no identity"
    );
}

/// Every endpoint refuses a request that carries no identity, and says so as a 401,
/// the app shell included.
#[tokio::test]
#[ignore = "needs live stack"]
async fn every_endpoint_refuses_a_request_with_no_session() {
    let paths = server_fn_paths().await;
    let _budget = Budget::start("every_endpoint_refuses_a_request_with_no_session");

    for path in ["/", "/search/x/0/9g==/9g==", "/admin"] {
        let response = request_without_session("GET", path).await;
        assert_eq!(
            response.status(),
            401,
            "{path} answered {} without a session",
            response.status()
        );
    }

    for (method, path) in protected_endpoints(paths) {
        let response = request_without_session(method, &path).await;
        assert_eq!(
            response.status(),
            401,
            "{path} answered {} without a session",
            response.status()
        );
        let body = response.text().await.unwrap_or_default();
        assert!(
            body.contains("no session"),
            "{path} refused without saying why: {body:?}"
        );
    }
}

/// The other half: with an identity, the same endpoints work. A refusal that refuses
/// everybody is an outage rather than an access control.
///
/// No cookie anywhere in this test: the header is what the proxy asserts on every
/// request, not only the first, so every call below carries it directly instead of
/// relying on a session a route no longer mints.
#[tokio::test]
#[ignore = "needs live stack"]
async fn a_proxy_identity_opens_the_endpoints() {
    let paths = server_fn_paths().await;
    let _budget = Budget::start("a_proxy_identity_opens_the_endpoints");
    let client = reqwest::Client::new();

    let identified = client
        .post(format!("{}{}", site_url(), paths.whoami))
        .header("X-Forwarded-User", "stack-test-user")
        .header("X-Forwarded-Groups", "admin")
        .header("Content-Type", "application/json")
        .body("[]")
        .send()
        .await
        .unwrap();
    assert_eq!(identified.status(), 200, "a proxied identity must open the identity route");
    assert!(
        set_cookies(&identified).is_empty(),
        "the identity route must not mint a session: {:?}",
        set_cookies(&identified)
    );

    let search = client
        .post(format!("{}{}", site_url(), paths.search_hit_count))
        .header("X-Forwarded-User", "stack-test-user")
        .header("X-Forwarded-Groups", "admin")
        .header("Content-Type", "application/json")
        .body(r#"[{"collection_datasets":[],"query_string":"the","facet_filters":{}}]"#)
        .send()
        .await
        .unwrap();
    assert_eq!(search.status(), 200, "a proxied search must work");

    // A dataset that is in no registry row is a complete answer about something that is
    // not there, exactly like an unknown hash, not a 500.
    let unknown = client
        .get(format!(
            "{}/_download_document/no_such_dataset/deadbeef",
            site_url()
        ))
        .header("X-Forwarded-User", "stack-test-user")
        .header("X-Forwarded-Groups", "admin")
        .send()
        .await
        .unwrap();
    assert_eq!(
        unknown.status(),
        404,
        "an unknown dataset must be a 404, not a server error"
    );

    // The same answer on every custom byte route, not only the one the first report
    // named: the OCR route kept 500ing on an unknown dataset because it matched one
    // error message instead of asking whether the thing was there.
    for path in [
        "/_download_ocr_pdf/no_such_dataset/deadbeef/tesseract/eng",
        "/_download_ocr_pdf/testdata_testfiles/deadbeef/tesseract/eng",
    ] {
        let response = client
            .get(format!("{}{}", site_url(), path))
            .header("X-Forwarded-User", "stack-test-user")
            .header("X-Forwarded-Groups", "admin")
            .send()
            .await
            .unwrap();
        assert_eq!(response.status(), 404, "{path} must be a 404, not a server error");
    }
}

// ---------------------------------------------------------------------------------
// The email connection graph.
//
// These exercise the READER against a live ClickHouse. The rows are written here in
// exactly the shape P6's `build_email_graph` writes them, because the builder is Python
// and its rules -- the identity join, the attachment containment, the inferred edge's
// three guards -- are unit-tested there. What only a live stack can answer is whether the
// reader walks an edge table that spans two datasets, terminates on a cycle, and reports
// a component's true size rather than the number of nodes it drew.
// ---------------------------------------------------------------------------------

use common::search_result::DocumentIdentifier as GraphDocumentIdentifier;

/// Fixture hashes, long enough that they cannot collide with a real document hash and
/// distinctive enough to be found and deleted by exactly the rows these tests wrote.
const GRAPH_A: &str = "00000000000000000000000000000000000000000000000000graphaa";
const GRAPH_B: &str = "00000000000000000000000000000000000000000000000000graphbb";
const GRAPH_LOOP: &str = "00000000000000000000000000000000000000000000000000graphlp";

async fn clear_graph_fixture() {
    for dataset in [TESTFILES, SHAPES] {
        let client = get_client_for_dataset(dataset).await.unwrap();
        for hash in [GRAPH_A, GRAPH_B, GRAPH_LOOP] {
            for (table, column) in
                [("email_headers", "email_hash"), ("email_identity", "email_hash"),
                 ("email_clusters", "email_hash"), ("email_addresses", "email_hash")]
            {
                client
                    .query(&format!(
                        "DELETE FROM {table} WHERE collection_dataset = ? AND {column} = ?"
                    ))
                    .bind(dataset)
                    .bind(hash)
                    .execute()
                    .await
                    .unwrap();
            }
            client
                .query("DELETE FROM email_edges WHERE src_hash = ? OR dst_hash = ?")
                .bind(hash)
                .bind(hash)
                .execute()
                .await
                .unwrap();
        }
    }
}

async fn insert_graph_message(dataset: &str, hash: &str, subject: &str, epoch: i64) {
    let client = get_client_for_dataset(dataset).await.unwrap();
    client
        .query(
            "INSERT INTO email_headers \
             (collection_dataset, email_hash, raw_headers_json, subject, addresses, date_sent, date_sent_known) \
             VALUES (?, ?, '[]', ?, 'from: a@b.com', toDateTime(?), 1)",
        )
        .bind(dataset)
        .bind(hash)
        .bind(subject)
        .bind(epoch)
        .execute()
        .await
        .unwrap();
    client
        .query(
            "INSERT INTO email_addresses \
             (collection_dataset, email_hash, role, address, display_name) \
             VALUES (?, ?, 'from', 'a@b.com', 'A Sender')",
        )
        .bind(dataset)
        .bind(hash)
        .execute()
        .await
        .unwrap();
    client
        .query(
            "INSERT INTO email_identity \
             (collection_dataset, email_hash, message_id, subject_norm, subject_prefix, \
              date_sent, date_sent_known, from_address, participants) \
             VALUES (?, ?, 'graph-fixture@example.com', ?, '', toDateTime(?), 1, 'a@b.com', ['a@b.com'])",
        )
        .bind(dataset)
        .bind(hash)
        .bind(subject)
        .bind(epoch)
        .execute()
        .await
        .unwrap();
}

async fn insert_graph_edge(
    collection: &str,
    src_dataset: &str,
    src_hash: &str,
    dst_dataset: &str,
    dst_hash: &str,
    kind: &str,
    confidence: f32,
) {
    let client = get_client_for_dataset(src_dataset).await.unwrap();
    client
        .query(
            "INSERT INTO email_edges \
             (collectionname, src_dataset, src_hash, dst_dataset, dst_hash, kind, confidence, evidence) \
             VALUES (?, ?, ?, ?, ?, ?, ?, 'integration fixture')",
        )
        .bind(collection)
        .bind(src_dataset)
        .bind(src_hash)
        .bind(dst_dataset)
        .bind(dst_hash)
        .bind(kind)
        .bind(confidence)
        .execute()
        .await
        .unwrap();
}

async fn insert_graph_cluster(dataset: &str, hash: &str, size: u32) {
    let collection = resolve_collection(dataset).await.unwrap();
    let client = get_client_for_dataset(dataset).await.unwrap();
    client
        .query(
            "INSERT INTO email_clusters \
             (collectionname, collection_dataset, email_hash, cluster_id, cluster_size) \
             VALUES (?, ?, ?, 1, ?)",
        )
        .bind(&collection)
        .bind(dataset)
        .bind(hash)
        .bind(size)
        .execute()
        .await
        .unwrap();
}

#[tokio::test]
#[ignore]
async fn the_same_message_in_two_datasets_is_one_cluster_from_either_centre() {
    let _guard = GLOBAL_SEARCH_LOCK.lock().await;
    skip_unless_dataset!(TESTFILES);
    skip_unless_dataset!(SHAPES);
    let _budget = Budget::start("email_graph_identity_across_datasets");
    clear_graph_fixture().await;
    // The same `.eml` in two datasets: one custodian's copy and another's, which is the
    // relation the identity edge exists for.
    insert_graph_message(TESTFILES, GRAPH_A, "shared fixture message", 1_600_000_000).await;
    insert_graph_message(SHAPES, GRAPH_B, "shared fixture message", 1_600_000_000).await;
    let collection = resolve_collection(TESTFILES).await.unwrap();
    insert_graph_edge(&collection, TESTFILES, GRAPH_A, SHAPES, GRAPH_B, "identity", 1.0).await;
    insert_graph_cluster(TESTFILES, GRAPH_A, 2).await;
    insert_graph_cluster(SHAPES, GRAPH_B, 2).await;

    for (dataset, hash) in [(TESTFILES, GRAPH_A), (SHAPES, GRAPH_B)] {
        let graph = backend::api::documents::get_email_graph::get_email_graph(
            &admin_user(),
            GraphDocumentIdentifier {
                collection_dataset: dataset.to_string(),
                file_hash: hash.to_string(),
            },
            50,
            3,
        )
        .await
        .unwrap();
        assert_eq!(
            graph.nodes.len(),
            2,
            "both renditions must be reachable from {dataset}, got {graph:?}"
        );
        assert_eq!(graph.cluster_size, 2);
        let identity_edges: Vec<_> =
            graph.edges.iter().filter(|e| e.kind == "identity").collect();
        assert_eq!(identity_edges.len(), 1, "exactly one identity edge: {identity_edges:?}");
        assert!(
            graph.nodes.iter().any(|n| n.is_centre && n.document_identifier.file_hash == hash),
            "the centre must be marked as such"
        );
    }

    // The envelope reads the same cluster with one point lookup, which is what decides
    // whether the button appears at all.
    let envelope = backend::api::documents::get_email_graph::get_email_envelope(
        &admin_user(),
        GraphDocumentIdentifier {
            collection_dataset: TESTFILES.to_string(),
            file_hash: GRAPH_A.to_string(),
        },
    )
    .await
    .unwrap()
    .expect("a document with email_headers rows is an email");
    assert_eq!(envelope.cluster_size, 2);
    assert!(envelope.has_connections());

    clear_graph_fixture().await;
}

#[tokio::test]
#[ignore]
async fn a_cycle_in_the_edge_table_terminates_the_walk() {
    let _guard = GLOBAL_SEARCH_LOCK.lock().await;
    skip_unless_dataset!(TESTFILES);
    let _budget = Budget::start("email_graph_cycle_terminates");
    clear_graph_fixture().await;
    // `eml-7-recursive` is an email that contains itself, so a self edge and a two-cycle
    // are both real input. The reader's visited set is what makes this return instead of
    // looping, exactly as `vfs_tree_path_to` documents for the same fixture.
    insert_graph_message(TESTFILES, GRAPH_A, "cycle fixture", 1_600_000_000).await;
    insert_graph_message(TESTFILES, GRAPH_LOOP, "cycle fixture", 1_600_000_100).await;
    let collection = resolve_collection(TESTFILES).await.unwrap();
    insert_graph_edge(&collection, TESTFILES, GRAPH_A, TESTFILES, GRAPH_LOOP, "attachment", 1.0)
        .await;
    insert_graph_edge(&collection, TESTFILES, GRAPH_LOOP, TESTFILES, GRAPH_A, "attachment", 1.0)
        .await;
    insert_graph_edge(&collection, TESTFILES, GRAPH_LOOP, TESTFILES, GRAPH_LOOP, "attachment", 1.0)
        .await;

    let graph = backend::api::documents::get_email_graph::get_email_graph(
        &admin_user(),
        GraphDocumentIdentifier {
            collection_dataset: TESTFILES.to_string(),
            file_hash: GRAPH_A.to_string(),
        },
        50,
        3,
    )
    .await
    .unwrap();
    assert_eq!(graph.nodes.len(), 2, "a cycle must not multiply the nodes: {graph:?}");
    assert!(
        graph.edges.iter().all(|e| e.kind == "attachment"),
        "only the attachment edges were written"
    );

    clear_graph_fixture().await;
}

#[tokio::test]
#[ignore]
async fn the_node_budget_is_clamped_server_side() {
    let _guard = GLOBAL_SEARCH_LOCK.lock().await;
    skip_unless_dataset!(TESTFILES);
    let _budget = Budget::start("email_graph_budget_clamped");
    clear_graph_fixture().await;
    insert_graph_message(TESTFILES, GRAPH_A, "budget fixture", 1_600_000_000).await;
    insert_graph_message(TESTFILES, GRAPH_B, "budget fixture", 1_600_000_100).await;
    let collection = resolve_collection(TESTFILES).await.unwrap();
    insert_graph_edge(&collection, TESTFILES, GRAPH_A, TESTFILES, GRAPH_B, "reply", 0.5).await;
    // The component is claimed to be far larger than what can be drawn, so the reader has
    // to say it was truncated rather than implying the cluster ends at two.
    insert_graph_cluster(TESTFILES, GRAPH_A, 900).await;

    // A client asking for 10 000 nodes gets the budget, not 10 000.
    let graph = backend::api::documents::get_email_graph::get_email_graph(
        &admin_user(),
        GraphDocumentIdentifier {
            collection_dataset: TESTFILES.to_string(),
            file_hash: GRAPH_A.to_string(),
        },
        10_000,
        99,
    )
    .await
    .unwrap();
    assert!(graph.nodes.len() <= 50, "the node budget is clamped server-side");
    assert_eq!(graph.cluster_size, 900);
    assert!(graph.truncated, "a component bigger than the drawn set must say so");
    assert!(
        graph.edges.iter().any(|e| e.is_inferred()),
        "a 0.5-confidence edge must arrive as inferred so the page can dash it"
    );

    clear_graph_fixture().await;
}

const MAILFORMATS: &str = "testdata_mailformats";

/// A tree node whose path holds an apostrophe. The node key contains the path, and the
/// tree once quoted keys by doubling the apostrophe, which Manticore reads as a syntax
/// error. The breadcrumb and the page after the node both failed.
#[tokio::test]
#[ignore = "needs live stack"]
async fn a_tree_node_with_an_apostrophe_resolves_and_pages() {
    skip_unless_dataset!(MAILFORMATS);
    let _budget = Budget::start("a_tree_node_with_an_apostrophe_resolves_and_pages");
    use common::vfs::make_node_key;

    let file = make_node_key(
        MAILFORMATS,
        "4c19e4767b307c459aa67a7c595eb4751cbebfbe68b58d27e9af31caea5d2fde",
        "/folder-00000122-unnamed/folder-000020a2-Root - Mailbox/folder-00002142-IPM_SUBTREE/\
         folder-00008182-Calendar/folder-000081c2-United States holidays/item-00200264-Father's Day.json",
    );
    let chain = backend::api::vfs::vfs_tree_path_to(&admin_user(), MAILFORMATS.to_string(), file.clone())
        .await
        .unwrap();
    let node = chain.last().expect("the breadcrumb ends at the node");
    assert_eq!(node.node_key, file);

    let page = backend::api::vfs::vfs_tree_children_after(
        &admin_user(), MAILFORMATS.to_string(), node.parent_key.clone(), file.clone(), 50,
    )
    .await
    .unwrap();
    assert!(page.nodes.iter().all(|n| n.node_key != file), "the page starts after the node");
}

/// Email headers with an apostrophe highlight. The header values are SQL string literals
/// in the highlight statement, and a doubled apostrophe failed the whole email card.
#[tokio::test]
#[ignore = "needs live stack"]
async fn email_headers_with_an_apostrophe_highlight() {
    skip_unless_dataset!(MAILFORMATS);
    let _budget = Budget::start("email_headers_with_an_apostrophe_highlight");
    let identifier = common::search_result::DocumentIdentifier {
        collection_dataset: MAILFORMATS.to_string(),
        file_hash: "083e0ccf2902ec147dcf1e7a274b96f1602c0210a570b604fd1a687584676035".to_string(),
    };
    let envelope = backend::api::documents::get_email_graph::get_email_envelope(&admin_user(), identifier.clone())
        .await
        .unwrap()
        .expect("the fixture email has headers");
    assert_eq!(envelope.subject, "New OBA's");

    let highlights = backend::api::documents::search_document_text::highlight_email_headers(
        &admin_user(), &identifier, "OBA's", &envelope,
    )
    .await
    .unwrap();
    let subject = highlights.get(&envelope.subject).expect("the subject has a highlight row");
    assert!(
        subject.iter().any(|span| span.is_highlighted && span.text.contains("OBA")),
        "the subject highlights the find query: {subject:?}"
    );
}

// ---------------------------------------------------------------------------------
// Text pages and source-scoped match steps.
//
// The `p63pages` collection holds three synthetic documents. `sparse-pages.pdf` stores
// native PDF text on pages 3, 7 and 12 only. `long-matches.pdf` stores 1,200 PDF pages
// and every page except 1000 to 1009 holds the word `quokka`. `segments.txt` stores four
// raw-text segments. Its index also holds two duplicate rows for page 1,100 of the long
// document, a duplicate row for page 7 of the sparse document, and an obsolete row for
// sparse page 9, which has no stored text. These tests skip when the collection is absent.
// ---------------------------------------------------------------------------------

use common::document_text_pages::{HitCountState, MatchDirection, TextMatchStep, TextPageBody, TextSourceUnit};

const P63_DATASET: &str = "p63pages_boundaries";
const P63_SPARSE: &str = "0d9bdddd2ea5c29dc546002a54dfcf23d8da52c4e88b9e1330a480cc931499e2";
const P63_LONG: &str = "ff8711f947e495ca21bf4c5a312051c8cea7c46ada91fd4747b91f9df0e7a877";
const P63_SEGMENTS: &str = "540b4d4e38c0c0637782493c95543907fa7b11e0be9e7a6357bb2711b9c9ae3a";

fn p63_document(file_hash: &str) -> common::search_result::DocumentIdentifier {
    common::search_result::DocumentIdentifier { collection_dataset: P63_DATASET.into(), file_hash: file_hash.into() }
}

async fn p63_view(
    file_hash: &str,
    extracted_by: &str,
    page: Option<u32>,
    query: &str,
) -> common::document_text_pages::TextPageView {
    backend::api::documents::document_text::get_text_page_view(
        &admin_user(), p63_document(file_hash), extracted_by.into(), page, query.into(), None,
    )
    .await
    .unwrap()
}

async fn p63_step(file_hash: &str, extracted_by: &str, query: &str, from: Option<u32>, direction: MatchDirection) -> TextMatchStep {
    backend::api::documents::document_text::find_text_match_page(
        &admin_user(), p63_document(file_hash), extracted_by.into(), query.into(), from, direction,
    )
    .await
    .unwrap()
}

#[tokio::test]
#[ignore = "needs live stack"]
async fn text_pages_follow_sparse_stored_identifiers() {
    skip_unless_dataset!(P63_DATASET);
    let _budget = Budget::start("text_pages_follow_sparse_stored_identifiers");
    let first = p63_view(P63_SPARSE, "pdftotext", None, "").await;
    let nav = &first.navigation;
    assert_eq!(nav.unit, TextSourceUnit::DocumentPage);
    assert_eq!((nav.requested_page, nav.page, nav.position, nav.stored_count), (None, Some(3), Some(1), 3));
    assert_eq!((nav.previous_page, nav.next_page, nav.last_page), (None, Some(7), Some(12)));
    assert!(matches!(first.body, TextPageBody::Text { page_id: 3, .. }));

    let last = p63_view(P63_SPARSE, "pdftotext", Some(12), "").await;
    assert_eq!((last.navigation.position, last.navigation.stored_count), (Some(3), 3), "page 12 is the third of three");
    assert_eq!((last.navigation.previous_page, last.navigation.next_page), (Some(7), None));

    let absent = p63_view(P63_SPARSE, "pdftotext", Some(9), "").await;
    assert_eq!(absent.body, TextPageBody::Absent, "page 9 has no stored text and is not replaced");
    assert_eq!((absent.navigation.requested_page, absent.navigation.page), (Some(9), None));
    assert_eq!((absent.navigation.previous_page, absent.navigation.next_page), (Some(7), Some(12)));
    let below = p63_view(P63_SPARSE, "pdftotext", Some(1), "").await;
    assert_eq!((below.body, below.navigation.previous_page, below.navigation.next_page), (TextPageBody::Absent, None, Some(3)));

    let segments = p63_view(P63_SEGMENTS, "raw_text", Some(2), "").await;
    assert_eq!(segments.navigation.unit, TextSourceUnit::TextSegment);
    assert_eq!((segments.navigation.position, segments.navigation.stored_count), (Some(2), 4));
    assert_eq!((segments.navigation.previous_page, segments.navigation.next_page), (Some(1), Some(3)));
}

#[tokio::test]
#[ignore = "needs live stack"]
async fn a_text_page_reads_the_latest_version_and_reports_a_changed_source() {
    skip_unless_dataset!(P63_DATASET);
    let _budget = Budget::start("a_text_page_reads_the_latest_version_and_reports_a_changed_source");
    let client = get_client_for_dataset(P63_DATASET).await.unwrap();
    let (latest, text): (u64, String) = client
        .query("SELECT version, text FROM text_content WHERE collection_dataset = ? AND file_hash = ? AND extracted_by = 'pdftotext' AND page_id = 7 ORDER BY version DESC LIMIT 1")
        .bind(P63_DATASET)
        .bind(P63_SPARSE)
        .fetch_one()
        .await
        .unwrap();
    let view = p63_view(P63_SPARSE, "pdftotext", Some(7), "").await;
    let TextPageBody::Text { page_id, version, spans, highlight_error } = &view.body else { panic!("page 7 is stored: {view:?}") };
    assert_eq!((*page_id, *version), (7, latest));
    assert_eq!(spans.iter().map(|span| span.text.as_str()).collect::<String>(), text);
    assert!(highlight_error.is_none());

    let same = backend::api::documents::document_text::get_text_page_view(
        &admin_user(), p63_document(P63_SPARSE), "pdftotext".into(), Some(7), String::new(), Some(view.navigation.revision.clone()),
    ).await.unwrap();
    assert!(!same.source_changed);
    let changed = backend::api::documents::document_text::get_text_page_view(
        &admin_user(), p63_document(P63_SPARSE), "pdftotext".into(), Some(7), String::new(), Some("2:3-7:1".into()),
    ).await.unwrap();
    assert!(changed.source_changed, "a different revision is reported, and the page still loads");
    assert!(matches!(changed.body, TextPageBody::Text { page_id: 7, .. }));

    let highlighted = p63_view(P63_SPARSE, "pdftotext", Some(7), "quokka").await;
    assert_eq!(highlighted.body.match_count(), 1);
}

#[tokio::test]
#[ignore = "needs live stack"]
async fn text_pages_and_match_steps_refuse_a_user_without_access() {
    skip_unless_dataset!(P63_DATASET);
    let _budget = Budget::start("text_pages_and_match_steps_refuse_a_user_without_access");
    let denied = CurrentUser {
        username: "p63-denied-user".into(), fullname: String::new(), email: String::new(), is_admin: false, groups: vec![],
    };
    let page = backend::api::documents::document_text::get_text_page_view(
        &denied, p63_document(P63_SPARSE), "pdftotext".into(), Some(3), "quokka".into(), None,
    ).await.unwrap_err();
    assert!(backend::auth::guard::is_forbidden(&page), "{page}");
    let step = backend::api::documents::document_text::find_text_match_page(
        &denied, p63_document(P63_SPARSE), "pdftotext".into(), "quokka".into(), None, MatchDirection::Forward,
    ).await.unwrap_err();
    assert!(backend::auth::guard::is_forbidden(&step), "{step}");
}

#[tokio::test]
#[ignore = "needs live stack"]
async fn match_batches_continue_past_a_thousand_rows_to_the_final_page() {
    skip_unless_dataset!(P63_DATASET);
    let _budget = Budget::start("match_batches_continue_past_a_thousand_rows_to_the_final_page");
    use backend::api::documents::document_text::{MATCH_BATCH_ROWS, matching_page_batch};
    let document = p63_document(P63_LONG);
    for direction in [MatchDirection::Forward, MatchDirection::Backward] {
        let mut after = None;
        let mut seen = Vec::new();
        let mut batches = 0;
        loop {
            let batch = matching_page_batch(&document, "pdftotext", "quokka", after, direction, MATCH_BATCH_ROWS).await.unwrap();
            batches += 1;
            seen.extend(batch.pages);
            match batch.continue_after {
                Some(boundary) => after = Some(boundary),
                None => break,
            }
        }
        if direction == MatchDirection::Backward {
            seen.reverse();
        }
        let expected: Vec<u32> = (1..=1_200).filter(|page| !(1_000..=1_009).contains(page)).collect();
        assert_eq!(seen, expected, "{direction:?}: every matching page once, duplicates folded, in page order");
        assert!(batches >= 6, "{direction:?}: {batches} bounded batches");
    }
    // The old document-wide read stops at its row limit before the final pages.
    let (_, returned) = backend::api::documents::search_document_text::search_document_text_hit_count_rows(
        &admin_user(), document.clone(), "quokka".into(),
    ).await.unwrap();
    assert_eq!(returned, backend::api::documents::search_document_text::DOCUMENT_HIT_ROW_LIMIT);
}

#[tokio::test]
#[ignore = "needs live stack"]
async fn match_steps_cross_gaps_fold_duplicates_skip_obsolete_rows_and_stop_at_the_ends() {
    skip_unless_dataset!(P63_DATASET);
    let _budget = Budget::start("match_steps_cross_gaps_fold_duplicates_skip_obsolete_rows_and_stop_at_the_ends");
    use MatchDirection::{Backward, Forward};
    assert_eq!(p63_step(P63_LONG, "pdftotext", "quokka", Some(999), Forward).await, TextMatchStep::Found { page_id: 1_010 });
    assert_eq!(p63_step(P63_LONG, "pdftotext", "quokka", Some(1_005), Backward).await, TextMatchStep::Found { page_id: 999 });
    assert_eq!(p63_step(P63_LONG, "pdftotext", "quokka", Some(1_100), Forward).await, TextMatchStep::Found { page_id: 1_101 });
    assert_eq!(p63_step(P63_LONG, "pdftotext", "quokka", None, Backward).await, TextMatchStep::Found { page_id: 1_200 });
    assert_eq!(p63_step(P63_LONG, "pdftotext", "quokka", Some(1_200), Forward).await, TextMatchStep::NoMore);
    assert_eq!(p63_step(P63_LONG, "pdftotext", "quokka", Some(1), Backward).await, TextMatchStep::NoMore);
    // Another source of the same document has its own matches. The 1,190 PDF pages do
    // not take its allowance.
    assert_eq!(p63_step(P63_LONG, "extractous", "quokka", None, Forward).await, TextMatchStep::Found { page_id: 1 });
    // Page 9 of the sparse document has an index row and no stored text.
    assert_eq!(p63_step(P63_SPARSE, "pdftotext", "quokka", Some(7), Forward).await, TextMatchStep::Found { page_id: 12 });
    assert_eq!(p63_step(P63_SPARSE, "pdftotext", "quokka", Some(12), Backward).await, TextMatchStep::Found { page_id: 7 });
    // Segment 4 has no match. A step from it goes back to segment 3.
    assert_eq!(p63_step(P63_SEGMENTS, "raw_text", "quokka", Some(4), Backward).await, TextMatchStep::Found { page_id: 3 });
    assert_eq!(p63_step(P63_SEGMENTS, "raw_text", "quokka", Some(3), Forward).await, TextMatchStep::NoMore);
    assert_eq!(p63_step(P63_SEGMENTS, "raw_text", "", None, Forward).await, TextMatchStep::NoMore);
}

#[tokio::test]
#[ignore = "needs live stack"]
async fn an_initial_query_opens_the_first_matching_page_even_after_the_old_row_limit() {
    skip_unless_dataset!(P63_DATASET);
    let _budget = Budget::start("an_initial_query_opens_the_first_matching_page_even_after_the_old_row_limit");
    let last = p63_view(P63_LONG, "pdftotext", None, "finalzebra").await;
    assert_eq!((last.navigation.requested_page, last.navigation.page), (None, Some(1_200)));
    assert_eq!(last.navigation.position, Some(1_200));
    assert_eq!(last.body.match_count(), 1);
    assert!(last.match_error.is_none());
    assert_eq!(last.initial_match, Some(TextMatchStep::Found { page_id: 1_200 }));
    let none = p63_view(P63_SEGMENTS, "raw_text", None, "nosuchwordanywhere").await;
    assert_eq!(none.navigation.page, Some(1), "no match opens the first stored segment");
    assert_eq!(none.initial_match, Some(TextMatchStep::NoMore), "a finished search without a match");
    let explicit = p63_view(P63_SEGMENTS, "raw_text", Some(4), "quokka").await;
    assert_eq!((explicit.navigation.page, explicit.body.match_count()), (Some(4), 0), "an explicit page stays exact");
}

#[tokio::test]
#[ignore = "needs live stack"]
async fn a_capped_text_count_reaches_the_selector_as_a_lower_bound() {
    skip_unless_dataset!(P63_DATASET);
    let _budget = Budget::start("a_capped_text_count_reaches_the_selector_as_a_lower_bound");
    let sources = backend::api::documents::get_document_sources::get_document_sources(&admin_user(), p63_document(P63_LONG))
        .await
        .unwrap()
        .into_iter()
        .filter(|source| matches!(source, common::document_sources::DocumentSourceItem::Text(_)))
        .collect::<Vec<_>>();
    assert!(!sources.is_empty());
    let counts = backend::api::documents::search_document_itemcount::search_document_item_count(
        &admin_user(), p63_document(P63_LONG), "quokka".into(), sources,
    ).await.unwrap();
    assert!(
        counts.0.iter().all(|(_, count)| matches!(count, HitCountState::AtLeast(_))),
        "every text count stopped at the document-wide row limit: {counts:?}"
    );
}

// ---------------------------------------------------------------------------------
// Agent table tools on a delimited file with a header row.
//
// The `p64evals` collection holds `monitored_bills_38.csv`: a header row and 38 data
// rows, stored as `row_id` 1 to 39. The last data row is `SYN-038` in state SC. A sheet's
// `row_count` leaves out the header row, so a bound of `row_id <= row_count` drops that
// row. The `p65tables` collection holds `office_values_250.csv`, whose office column needs
// two value pages. An older table reader stored both, so each sheet reads as `legacy`
// with two readings of row 1. The tests name the `first_row_header` reading for the
// header counts. `website/tools/prepare_table_fixtures.py --ingest` writes and ingests
// both. These tests fail when a dataset is absent, because a skip proves no count.
// ---------------------------------------------------------------------------------

const P64_DATASET: &str = "p64evals_fixtures";
const P64_COLLECTION: &str = "p64evals";
const P64_BILLS: &str = "d1ed78d2b98c3a31db5f4671c1c91a792d39ad389f40727ab21319f9fcc667c9";
const P65_DATASET: &str = "p65tables_fixtures";
const P65_COLLECTION: &str = "p65tables";
const P65_OFFICES: &str = "dcefc40ee45969cc0c3a3242d60d56fb5bd616f4b16911201f3c3e6406139de8";

/// Fails the calling test when a table fixture dataset is absent.
async fn require_table_fixture(dataset: &str) {
    let present = dataset_present(dataset).await.unwrap_or_else(|error| panic!("{error}"));
    assert!(
        present,
        "the fixture dataset {dataset} is absent: run website/tools/prepare_table_fixtures.py --ingest"
    );
}

/// Serve the agent routes on a local port, with the admin caller set as the session layer
/// sets it, and post one JSON body to `path`. Returns the status and the JSON body.
async fn agent_call(path: &str, body: serde_json::Value) -> (reqwest::StatusCode, serde_json::Value) {
    let app = backend::api::agent::router().layer(axum::Extension(admin_user()));
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let address = listener.local_addr().unwrap();
    let server = tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
    let response = reqwest::Client::new()
        .post(format!("http://{address}{path}"))
        .json(&body)
        .send()
        .await
        .unwrap();
    let status = response.status();
    let value: serde_json::Value = response.json().await.unwrap();
    server.abort();
    (status, value)
}

/// [`agent_call`] for a request that must succeed.
async fn agent_post(path: &str, body: serde_json::Value) -> serde_json::Value {
    let (status, value) = agent_call(path, body).await;
    assert!(status.is_success(), "{path} answered {status}: {value}");
    value
}

#[tokio::test]
#[ignore = "needs live stack"]
async fn table_column_values_count_the_last_data_row() {
    require_table_fixture(P64_DATASET).await;
    let _budget = Budget::start("table_column_values_count_the_last_data_row");
    let reply = agent_post(
        "/api/agent/v1/tables/column_values",
        serde_json::json!({"collectionname": P64_COLLECTION, "file_hash": P64_BILLS, "sheet": 0, "column": 2,
                           "interpretation": "first_row_header"}),
    )
    .await;
    let values = reply["values"].as_array().expect("a values list");
    let count_of = |values: &[serde_json::Value], state: &str| {
        values.iter().find(|v| v["value"] == state).and_then(|v| v["count"].as_u64()).unwrap_or(0)
    };
    let total: u64 = values.iter().filter_map(|v| v["count"].as_u64()).sum();
    assert_eq!(total, 38, "every data row is counted once and the header row is not: {values:?}");
    assert_eq!(count_of(values, "SC"), 5, "the last data row, SYN-038, is in SC");
    assert_eq!(count_of(values, "state"), 0, "the header cell is not a value");
    assert_eq!(reply["interpretation"]["selected"], "first_row_header", "{reply}");
    assert_eq!(reply["interpretation"]["selected_by"], "request", "{reply}");
    // The older reader stored no reading, so the default reading counts row 1 as data and
    // names both readings.
    let auto = agent_post(
        "/api/agent/v1/tables/column_values",
        serde_json::json!({"collectionname": P64_COLLECTION, "file_hash": P64_BILLS, "sheet": 0, "column": 2}),
    )
    .await;
    let reading = &auto["interpretation"];
    assert_eq!((reading["state"].as_str(), reading["selected"].as_str()), (Some("legacy"), Some("all_rows")), "{auto}");
    assert_eq!(
        reading["candidates"],
        serde_json::json!([{"view": "all_rows", "header_row": 0, "rows": 39}, {"view": "first_row_header", "header_row": 1, "rows": 38}])
    );
    assert!(reading.get("established_rows").is_none(), "a legacy reading has no established count: {auto}");
    let values = auto["values"].as_array().expect("a values list");
    assert_eq!(count_of(values, "state"), 1, "row 1 is data in the reading of every row");
    assert_eq!(values.iter().filter_map(|v| v["count"].as_u64()).sum::<u64>(), 39);
}

#[tokio::test]
#[ignore = "needs live stack"]
async fn table_search_cells_finds_the_last_data_row() {
    require_table_fixture(P64_DATASET).await;
    let _budget = Budget::start("table_search_cells_finds_the_last_data_row");
    let reply = agent_post(
        "/api/agent/v1/tables/search_cells",
        serde_json::json!({"collectionname": P64_COLLECTION, "file_hash": P64_BILLS, "sheet": 0, "query": "SYN-038"}),
    )
    .await;
    assert_eq!(reply["hit_count"], 1, "the last data row is searched: {reply}");
    assert_eq!(reply["hits"][0]["row_id"], 39, "{reply}");
    let header = agent_post(
        "/api/agent/v1/tables/search_cells",
        serde_json::json!({"collectionname": P64_COLLECTION, "file_hash": P64_BILLS, "sheet": 0, "query": "bill_id",
                           "interpretation": "first_row_header"}),
    )
    .await;
    assert_eq!(header["hit_count"], 0, "the header row stays out of the hits: {header}");
    let every_row = agent_post(
        "/api/agent/v1/tables/search_cells",
        serde_json::json!({"collectionname": P64_COLLECTION, "file_hash": P64_BILLS, "sheet": 0, "query": "bill_id"}),
    )
    .await;
    assert_eq!((every_row["hit_count"].as_u64(), every_row["hits"][0]["row_id"].as_u64()), (Some(1), Some(1)), "{every_row}");
}

#[tokio::test]
#[ignore = "needs live stack"]
async fn table_column_values_continue_until_every_value_is_counted_once() {
    require_table_fixture(P65_DATASET).await;
    let _budget = Budget::start("table_column_values_continue_until_every_value_is_counted_once");
    let mut position = serde_json::Value::Null;
    let mut counts: std::collections::BTreeMap<String, u64> = Default::default();
    let mut pages = 0;
    loop {
        let reply = agent_post(
            "/api/agent/v1/tables/column_values",
            serde_json::json!({"collectionname": P65_COLLECTION, "file_hash": P65_OFFICES, "sheet": 0,
                               "column": 2, "position": position, "interpretation": "first_row_header"}),
        )
        .await;
        pages += 1;
        assert!(reply["source"].as_str().is_some_and(|source| source.ends_with(":h1")), "{reply}");
        for value in reply["values"].as_array().expect("a values list") {
            let name = value["value"].as_str().expect("a value").to_string();
            let count = value["count"].as_u64().expect("a count");
            assert!(counts.insert(name.clone(), count).is_none(), "{name} is on two pages");
        }
        position = reply["next_position"].clone();
        if position.is_null() {
            break;
        }
        assert!(pages < 5, "the value pages do not end: {reply}");
    }
    assert_eq!(pages, 2, "214 values need two pages of 200");
    assert_eq!(counts.len(), 214, "each distinct office is listed once");
    // 250 data rows less 9 blank cells. A blank cell is not stored, so it has no value.
    assert_eq!(counts.values().sum::<u64>(), 241);
    assert_eq!(counts.get("Harbour Annex"), Some(&1), "the last data row is counted");
    assert_eq!(counts.get("office"), None, "the header cell is not a value");
    let filtered = agent_post(
        "/api/agent/v1/tables/column_values",
        serde_json::json!({"collectionname": P65_COLLECTION, "file_hash": P65_OFFICES, "sheet": 0,
                           "column": 2, "search": "annex", "interpretation": "first_row_header"}),
    )
    .await;
    assert_eq!(filtered["values"], serde_json::json!([{"value": "Harbour Annex", "count": 1}]), "{filtered}");
    assert!(filtered["next_position"].is_null(), "{filtered}");
}

// ---------------------------------------------------------------------------------
// Readings of row 1 of a delimited file.
//
// The `p66tables` collection holds the files of `prepare_table_fixtures.py`, parsed by table
// reader version 3, which records every plausible reading of row 1. A label above typed data
// establishes the header. A row 1 that can be a header or data keeps both readings, which
// share one set of stored cells and row ids.
// ---------------------------------------------------------------------------------

const P66_DATASET: &str = "p66tables_fixtures";
const P66_COLLECTION: &str = "p66tables";
const P66_LABELLED: &str = "9a7220d3c97c0395fc82c81fbe89521b824b1817b9bc000a5596392e096e0510";
const P66_PEOPLE: &str = "ef5e3684b832d90b6a4f17177dcf6cb6bee48ba3b87caacab68b9c4b5d8e01fe";
const P66_YEARS: &str = "65af4a62c19cdd7fb61631f826c4f09eff401b9623e7bf5a5d262376d19c6322";
const P66_DIGITS: &str = "1c4ea644ad9b3f36ce97fcf71fd7b60c75a26c8d9ed1255dea75c6dadee2073b";
const P66_PAIRS: &str = "99091f25b2aad798cf2e1e3c9f41de48d1141fcaffb2dc60a4b53aaa3c912b25";
const P66_DATED: &str = "be7033574b9cd7e12a3a7778e95b8123d7b5dfd130e096f1ec995e6007dc4fa4";

/// One agent table call on a `p66tables` file. `extra` adds request fields.
async fn p66_call(route: &str, file_hash: &str, extra: serde_json::Value) -> (reqwest::StatusCode, serde_json::Value) {
    let mut body = serde_json::json!({"collectionname": P66_COLLECTION, "file_hash": file_hash});
    for (key, value) in extra.as_object().cloned().unwrap_or_default() {
        body[key] = value;
    }
    agent_call(&format!("/api/agent/v1/tables/{route}"), body).await
}

async fn p66(route: &str, file_hash: &str, extra: serde_json::Value) -> serde_json::Value {
    let (status, value) = p66_call(route, file_hash, extra).await;
    assert!(status.is_success(), "{route} answered {status}: {value}");
    value
}

fn names(columns: &serde_json::Value) -> Vec<String> {
    columns.as_array().expect("columns").iter().map(|c| c["name"].as_str().unwrap_or_default().to_string()).collect()
}

fn value_count(reply: &serde_json::Value, value: &str) -> u64 {
    reply["values"].as_array().expect("values").iter().find(|v| v["value"] == value).and_then(|v| v["count"].as_u64()).unwrap_or(0)
}

#[tokio::test]
#[ignore = "needs live stack"]
async fn every_fixture_reading_reaches_the_table_overview() {
    require_table_fixture(P66_DATASET).await;
    let _budget = Budget::start("every_fixture_reading_reaches_the_table_overview");
    // (file, state, rows of each candidate, selected reading, established rows)
    let cases: [(&str, &str, &[(u64, u64)], &str, Option<u64>); 6] = [
        (P66_LABELLED, "established", &[(1, 30)], "first_row_header", Some(30)),
        (P66_PEOPLE, "ambiguous", &[(0, 12), (1, 11)], "all_rows", None),
        (P66_YEARS, "ambiguous", &[(0, 7), (1, 6)], "all_rows", None),
        (P66_DIGITS, "ambiguous", &[(0, 15), (1, 14)], "all_rows", None),
        (P66_PAIRS, "ambiguous", &[(0, 10), (1, 9)], "all_rows", None),
        (P66_DATED, "established", &[(1, 8)], "first_row_header", Some(8)),
    ];
    for (file_hash, state, candidates, selected, established) in cases {
        let reply = p66("overview", file_hash, serde_json::json!({})).await;
        let sheet = &reply["sheets"][0];
        let reading = &sheet["interpretation"];
        assert_eq!(reading["state"], state, "{file_hash}: {reply}");
        assert_eq!(reading["basis"], "heuristic", "{reply}");
        assert_eq!((reading["reader"].as_str(), reading["reader_version"].as_u64()), (Some("csv"), Some(3)), "{reply}");
        assert_eq!(reading["selected"], selected, "{reply}");
        assert_eq!(reading["selected_by"], "auto", "{reply}");
        let rows: Vec<(u64, u64)> = reading["candidates"]
            .as_array()
            .unwrap()
            .iter()
            .map(|c| (c["header_row"].as_u64().unwrap(), c["rows"].as_u64().unwrap()))
            .collect();
        assert_eq!(rows, candidates.to_vec(), "{reply}");
        assert_eq!(reading.get("established_rows").and_then(|v| v.as_u64()), established, "{reply}");
        let selected_rows = candidates.iter().find(|(row, _)| (*row == 0) == (selected == "all_rows")).unwrap().1;
        assert_eq!(sheet["row_count"].as_u64(), Some(selected_rows), "the row count is the selected reading's: {reply}");
    }
    let labelled = p66("overview", P66_LABELLED, serde_json::json!({})).await;
    assert_eq!(names(&labelled["sheets"][0]["columns"]), vec!["case_id", "office", "amount"]);
    assert_eq!(labelled["sheets"][0]["columns"][2]["type"], "int");
    let people = p66("overview", P66_PEOPLE, serde_json::json!({})).await;
    assert_eq!(names(&people["sheets"][0]["columns"]), vec!["Column A", "Column B"], "every row is data: {people}");
    // The year header names the columns, and its cells leave the data rows.
    let years = p66("overview", P66_YEARS, serde_json::json!({"interpretation": "first_row_header"})).await;
    let sheet = &years["sheets"][0];
    assert_eq!(names(&sheet["columns"]), vec!["region", "2018", "2020"], "{years}");
    assert_eq!((sheet["row_count"].as_u64(), sheet["columns"][1]["type"].as_str()), (Some(6), Some("int")), "{years}");
    assert_eq!(sheet["interpretation"]["selected_by"], "request");
    // A label above dates, a quoted comma, blank cells, and integers beside decimals.
    let dated = p66("overview", P66_DATED, serde_json::json!({})).await;
    let columns = &dated["sheets"][0]["columns"];
    assert_eq!(names(columns), vec!["opened", "title", "amount"]);
    assert_eq!(columns[0]["type"], "date", "{dated}");
    assert_eq!((columns[2]["type"].as_str(), &columns[2]["kinds"]), (Some("int"), &serde_json::json!({"float": 2, "int": 5})), "{dated}");
}

#[tokio::test]
#[ignore = "needs live stack"]
async fn an_established_header_reaches_its_final_row_and_refuses_the_other_reading() {
    require_table_fixture(P66_DATASET).await;
    let _budget = Budget::start("an_established_header_reaches_its_final_row_and_refuses_the_other_reading");
    let last = p66("page", P66_LABELLED, serde_json::json!({"sheet": 0, "row_start": 29})).await;
    assert_eq!((last["total_rows"].as_u64(), last["rows"][0]["row_id"].as_u64()), (Some(30), Some(31)), "{last}");
    assert_eq!(last["rows"][0]["cells"]["case_id"], "C-030", "{last}");
    assert!(last["next_position"].is_null(), "{last}");
    assert_eq!(last["interpretation"]["established_rows"], 30);
    let offices = p66("column_values", P66_LABELLED, serde_json::json!({"sheet": 0, "column": 2})).await;
    assert_eq!(value_count(&offices, "Harbour Annex"), 1, "the final row is counted: {offices}");
    assert_eq!(value_count(&offices, "office"), 0, "the header is not a value");
    assert_eq!(offices["values"].as_array().unwrap().iter().filter_map(|v| v["count"].as_u64()).sum::<u64>(), 30);
    for route in ["page", "column_values", "search_cells", "overview"] {
        let extra = serde_json::json!({"sheet": 0, "column": 2, "query": "Office", "interpretation": "all_rows"});
        let (status, refused) = p66_call(route, P66_LABELLED, extra).await;
        assert_eq!(status, reqwest::StatusCode::BAD_REQUEST, "{route}: {refused}");
        assert_eq!(refused["error"], "invalid_argument");
        assert!(refused["message"].as_str().is_some_and(|m| m.contains("has no all_rows reading")), "{refused}");
    }
}

#[tokio::test]
#[ignore = "needs live stack"]
async fn both_readings_of_an_ambiguous_sheet_count_from_the_same_cells() {
    require_table_fixture(P66_DATASET).await;
    let _budget = Budget::start("both_readings_of_an_ambiguous_sheet_count_from_the_same_cells");
    let header = serde_json::json!({"sheet": 0, "interpretation": "first_row_header"});
    let every = p66("page", P66_PEOPLE, serde_json::json!({"sheet": 0})).await;
    let named = p66("page", P66_PEOPLE, header.clone()).await;
    assert_eq!((every["total_rows"].as_u64(), named["total_rows"].as_u64()), (Some(12), Some(11)));
    assert_eq!(every["rows"][0]["row_id"], 1);
    assert_eq!(every["rows"][0]["cells"]["Column A"], "Alice Moreau", "{every}");
    assert_eq!(named["rows"][0]["row_id"], 2, "the header row is not a data row");
    assert_eq!(named["rows"][0]["cells"]["Alice Moreau"], "Bruno Keller", "{named}");
    // The final stored row keeps its row id in both readings.
    for page in [&every, &named] {
        let last = page["rows"].as_array().unwrap().last().unwrap();
        assert_eq!((last["row_id"].as_u64(), last["row_number"].as_u64()), (Some(12), Some(12)), "{page}");
    }
    assert!(every["source"].as_str().unwrap().ends_with(":h0") && named["source"].as_str().unwrap().ends_with(":h1"));
    assert_eq!((every["interpretation"]["selected_by"].as_str(), named["interpretation"]["selected_by"].as_str()), (Some("auto"), Some("request")));
    // The first row's name occurs again in row 7. Each reading counts its own rows: neither
    // count is the other less one.
    let names_every = p66("column_values", P66_PEOPLE, serde_json::json!({"sheet": 0, "column": 1})).await;
    let names_named = p66("column_values", P66_PEOPLE, serde_json::json!({"sheet": 0, "column": 1, "interpretation": "first_row_header"})).await;
    assert_eq!((value_count(&names_every, "Alice Moreau"), value_count(&names_named, "Alice Moreau")), (2, 1));
    assert_eq!(names_every["values"].as_array().unwrap().len(), 11, "11 distinct names in 12 rows");
    assert_eq!(names_named["values"].as_array().unwrap().len(), 11, "11 distinct names in 11 rows");
    let cities_every = p66("column_values", P66_PEOPLE, serde_json::json!({"sheet": 0, "column": 2})).await;
    let cities_named = p66("column_values", P66_PEOPLE, serde_json::json!({"sheet": 0, "column": 2, "interpretation": "first_row_header"})).await;
    assert_eq!((value_count(&cities_every, "Paris"), value_count(&cities_named, "Paris")), (3, 2));
    let hits_every = p66("search_cells", P66_PEOPLE, serde_json::json!({"sheet": 0, "query": "Alice"})).await;
    let hits_named = p66("search_cells", P66_PEOPLE, serde_json::json!({"sheet": 0, "query": "Alice", "interpretation": "first_row_header"})).await;
    let rows = |reply: &serde_json::Value| reply["hits"].as_array().unwrap().iter().map(|h| h["row_id"].as_u64().unwrap()).collect::<Vec<_>>();
    assert_eq!((rows(&hits_every), rows(&hits_named)), (vec![1, 7], vec![7]));
    assert_eq!(hits_named["hits"][0]["column"], "Alice Moreau", "the header text names the column");
    assert_eq!(hits_every["interpretation"]["candidates"][1]["rows"], 11);
    // A physical cell reads the same in every reading.
    let cell = p66("cell", P66_PEOPLE, serde_json::json!({"sheet": 0, "row": 1, "column": 1})).await;
    assert_eq!(cell["text"], "Alice Moreau", "{cell}");
}

#[tokio::test]
#[ignore = "needs live stack"]
async fn a_table_continuation_keeps_its_reading() {
    require_table_fixture(P66_DATASET).await;
    let _budget = Budget::start("a_table_continuation_keeps_its_reading");
    let first = p66("page", P66_DIGITS, serde_json::json!({"sheet": 0, "search": "item"})).await;
    assert_eq!(first["total_rows"], 15, "{first}");
    let source = first["source"].as_str().unwrap().to_string();
    // Another reading, or the source of a continuation from before the reading was bound,
    // is the source-changed answer.
    let other = serde_json::json!({"sheet": 0, "search": "item", "interpretation": "first_row_header", "expected_source": source});
    let (status, refused) = p66_call("page", P66_DIGITS, other).await;
    assert_eq!((status, refused["error"].as_str()), (reqwest::StatusCode::CONFLICT, Some("source_changed")), "{refused}");
    let older = source.trim_end_matches(":h0").to_string();
    let (status, refused) = p66_call("page", P66_DIGITS, serde_json::json!({"sheet": 0, "search": "item", "expected_source": older})).await;
    assert_eq!((status, refused["error"].as_str()), (reqwest::StatusCode::CONFLICT, Some("source_changed")), "{refused}");
    let again = p66("page", P66_DIGITS, serde_json::json!({"sheet": 0, "search": "item", "expected_source": source})).await;
    assert_eq!(again["total_rows"], 15);
    let named = p66("page", P66_DIGITS, serde_json::json!({"sheet": 0, "search": "item", "interpretation": "first_row_header"})).await;
    assert_eq!(named["total_rows"], 14, "{named}");
    // A sort of the reading with a header leaves row 1 out of the order.
    let sort = serde_json::json!({"column": 1, "direction": "asc"});
    let every = p66("page", P66_DIGITS, serde_json::json!({"sheet": 0, "sort": sort})).await;
    let named = p66("page", P66_DIGITS, serde_json::json!({"sheet": 0, "sort": sort, "interpretation": "first_row_header"})).await;
    assert_eq!((every["rows"][0]["row_id"].as_u64(), named["rows"][0]["row_id"].as_u64()), (Some(1), Some(2)), "{every} {named}");
    // The next window of the reading of every row starts after its 15 rows only.
    let windows = p66("page", P66_PAIRS, serde_json::json!({"sheet": 0})).await;
    assert_eq!((windows["total_rows"].as_u64(), windows["next_position"].is_null()), (Some(10), true), "{windows}");
}

// ---------------------------------------------------------------------------------
// Text viewer bodies against an older index row.
//
// The `p65tables_text` dataset holds two one-segment text files. Each test writes a newer
// stored version of the `raw_text` segment, so the index row holds the older text, as during
// reprocessing or index lag. `duplicate_page.txt` also gets a second index row with the
// newer text. The writes are idempotent, so the tests can run again on the same stack.
// ---------------------------------------------------------------------------------

const P65_TEXT_DATASET: &str = "p65tables_text";
const P65_STALE: &str = "0d2362dcd7a90dae54ba7402b8827679861e74fac6ba4d7fee3d51b2df51786b";
const P65_DUPLICATE: &str = "ede987805ad672852e372b697b5e9cbd3437ca01ae3cc8a2e361854ef34272c3";
/// A writer version above every version that an ingestion writes.
const P65_NEWER_VERSION: u64 = 9_000_000_000_000_000_000;

fn p65_document(file_hash: &str) -> common::search_result::DocumentIdentifier {
    common::search_result::DocumentIdentifier { collection_dataset: P65_TEXT_DATASET.into(), file_hash: file_hash.into() }
}

/// Store `text` as the newer version of segment 1 of the `raw_text` source of `file_hash`.
async fn write_newer_body(file_hash: &str, text: &str) {
    get_client_for_dataset(P65_TEXT_DATASET)
        .await
        .unwrap()
        .with_option("async_insert", "1")
        .with_option("wait_for_async_insert", "1")
        .query(
            "INSERT INTO text_content (collection_dataset, file_hash, extracted_by, page_id, text, text_bytes, version) \
             VALUES (?, ?, 'raw_text', 1, ?, ?, ?)",
        )
        .bind(P65_TEXT_DATASET)
        .bind(file_hash)
        .bind(text)
        .bind(text.len() as u64)
        .bind(P65_NEWER_VERSION)
        .execute()
        .await
        .unwrap();
}

async fn p65_view(file_hash: &str, query: &str) -> common::document_text_pages::TextPageView {
    backend::api::documents::document_text::get_text_page_view(
        &admin_user(), p65_document(file_hash), "raw_text".into(), Some(1), query.into(), None,
    )
    .await
    .unwrap()
}

async fn p65_raw_text_count(file_hash: &str) -> HitCountState {
    let source = common::document_sources::DocumentSourceItem::Text(common::document_sources::DocumentTextSourceItem {
        extracted_by: "raw_text".into(), min_page: 1, max_page: 1,
    });
    let counts = backend::api::documents::search_document_itemcount::search_document_item_count(
        &admin_user(), p65_document(file_hash), "quokka".into(), vec![source],
    )
    .await
    .unwrap();
    counts.0[0].1
}

/// The index table of the shard that holds one fixture document.
async fn fixture_index_table(dataset: &str, file_hash: &str) -> String {
    let collection = resolve_collection(dataset).await.unwrap();
    let shard = backend::db_utils::clickhouse_utils::find_shard_for_document(&collection, dataset, file_hash)
        .await
        .unwrap()
        .expect("the fixture is indexed");
    backend::api::search::search_sql::shard_table_name(&shard).unwrap()
}

/// The columns of one indexed row of a fixture page, as SQL values, without `id`, `page_id`
/// and `page_text`. A copied row keeps the date, type and size attributes of the indexed
/// row, so the filters of the corpus tests count the file as before. `skip_id` excludes
/// the rows that an earlier run of the caller wrote.
async fn copied_index_columns(table: &str, file_hash: &str, extracted_by: &str, page_id: u32, skip_id: u64) -> Vec<(String, String)> {
    let base = std::env::var("MANTICORE_URL").unwrap();
    let raw = backend::db_utils::manticore_utils::manticore_raw_sql;
    let types = raw(&base, &format!("DESCRIBE {table}")).await.unwrap();
    let source = raw(&base, &format!(
        "SELECT * FROM {table} WHERE file_hash = '{file_hash}' AND extracted_by = '{extracted_by}' \
         AND page_id = {page_id} AND id != {skip_id} LIMIT 1"
    ))
    .await
    .unwrap();
    let source = source.first().expect("the fixture page has an index row");
    let mut columns = Vec::new();
    for column in &types {
        let (Some(name), Some(kind)) = (column["Field"].as_str(), column["Type"].as_str()) else { continue };
        if matches!(name, "id" | "page_id" | "page_text") {
            continue;
        }
        let stored = &source[name];
        let text = stored.as_str().map(str::to_string).unwrap_or_else(|| stored.to_string());
        let value = match kind {
            "mva" | "mva64" => format!("({text})"),
            "string" | "text" | "json" => format!("'{}'", text.replace('\\', "\\\\").replace('\'', "\\'")),
            _ => text,
        };
        columns.push((name.to_string(), value));
    }
    columns
}

#[tokio::test]
#[ignore = "needs live stack"]
async fn a_newer_stored_body_is_shown_without_the_highlights_of_an_older_index_row() {
    require_table_fixture(P65_TEXT_DATASET).await;
    let newer = "Știință — the quokka report names  the new harbour.";
    write_newer_body(P65_STALE, newer).await;
    let _budget = Budget::start("a_newer_stored_body_is_shown_without_the_highlights_of_an_older_index_row");
    let view = p65_view(P65_STALE, "quokka").await;
    let common::document_text_pages::TextPageBody::Text { version, spans, highlight_error, .. } = view.body else {
        panic!("the stored segment has text: {view:?}");
    };
    assert_eq!(version, P65_NEWER_VERSION, "the version names the stored body");
    assert_eq!(spans.iter().map(|s| s.text.as_str()).collect::<String>(), newer, "the stored text, unchanged");
    assert!(spans.iter().all(|s| !s.is_highlighted), "no span comes from the older index text");
    assert!(!spans.iter().any(|s| s.text.contains("old harbour")));
    assert_eq!(highlight_error.as_deref(), Some(backend::api::documents::document_text::INDEX_DIFFERS));
    assert_eq!(p65_raw_text_count(P65_STALE).await, HitCountState::Unavailable, "an older index row gives no count");
}

/// The newer stored body of `duplicate_page.txt`.
const P65_DUPLICATE_NEWER: &str = "Știință — the quokka memo names the new pier, and the quokka signed it.";

/// Stores [`P65_DUPLICATE_NEWER`] as the newer body of `duplicate_page.txt`, and adds a
/// second index row of the same segment that holds it. Returns the newer text.
async fn write_duplicate_fixture() -> &'static str {
    let newer = P65_DUPLICATE_NEWER;
    write_newer_body(P65_DUPLICATE, newer).await;
    let table = fixture_index_table(P65_TEXT_DATASET, P65_DUPLICATE).await;
    // A second index row of the same segment with the newer text. The fixed id keeps it one row.
    let base = std::env::var("MANTICORE_URL").unwrap();
    let copied = copied_index_columns(&table, P65_DUPLICATE, "raw_text", 1, 6565656565656565).await;
    let names: Vec<&str> = copied.iter().map(|(name, _)| name.as_str()).collect();
    let values: Vec<&str> = copied.iter().map(|(_, value)| value.as_str()).collect();
    // A write returns no result rows, which the reader of the raw endpoint reports as an
    // error. The read below verifies the row.
    let _ = backend::db_utils::manticore_utils::manticore_raw_sql(&base, &format!(
        "REPLACE INTO {table} (id, page_id, page_text, {}) VALUES (6565656565656565, 1, '{newer}', {})",
        names.join(", "), values.join(", "),
    ))
    .await;
    let rows = backend::db_utils::manticore_utils::manticore_raw_sql(
        &base, &format!("SELECT page_text FROM {table} WHERE id = 6565656565656565"),
    )
    .await
    .unwrap();
    assert_eq!(rows.first().and_then(|row| row["page_text"].as_str()), Some(newer), "the second index row is stored");
    newer
}

#[tokio::test]
#[ignore = "needs live stack"]
async fn an_index_row_with_the_stored_body_gives_the_highlights_and_the_count() {
    require_table_fixture(P65_TEXT_DATASET).await;
    let newer = write_duplicate_fixture().await;
    let _budget = Budget::start("an_index_row_with_the_stored_body_gives_the_highlights_and_the_count");
    let view = p65_view(P65_DUPLICATE, "quokka").await;
    let common::document_text_pages::TextPageBody::Text { version, spans, highlight_error, .. } = view.body else {
        panic!("the stored segment has text: {view:?}");
    };
    assert_eq!((version, highlight_error), (P65_NEWER_VERSION, None));
    assert_eq!(spans.iter().map(|s| s.text.as_str()).collect::<String>(), newer);
    let marked: Vec<&str> = spans.iter().filter(|s| s.is_highlighted).map(|s| s.text.as_str()).collect();
    assert_eq!(marked, vec!["quokka", "quokka"], "the highlights of one row, not merged with the older row");
    assert_eq!(p65_raw_text_count(P65_DUPLICATE).await, HitCountState::Exact(2));
}

// The agent text routes count the same checked hits as the source selector. A stale index
// row gives a lower bound with no total, and the source names the stored writer version.

const P65_TEXT_COLLECTION: &str = "p65tables";

async fn p65_agent_text(route: &str, file_hash: &str, extra: serde_json::Value) -> (reqwest::StatusCode, serde_json::Value) {
    let file_hash = if route == "read" { serde_json::json!([file_hash]) } else { serde_json::json!(file_hash) };
    let mut body = serde_json::json!({"collectionname": P65_TEXT_COLLECTION, "file_hash": file_hash, "source": "raw_text", "query": "quokka"});
    for (key, value) in extra.as_object().cloned().unwrap_or_default() {
        body[key] = value;
    }
    agent_call(&format!("/api/agent/v1/documents/{route}"), body).await
}

#[tokio::test]
#[ignore = "needs live stack"]
async fn an_agent_text_count_over_an_older_index_row_is_a_lower_bound() {
    require_table_fixture(P65_TEXT_DATASET).await;
    write_newer_body(P65_STALE, "Știință — the quokka report names  the new harbour.").await;
    let _budget = Budget::start("an_agent_text_count_over_an_older_index_row_is_a_lower_bound");
    let (status, search) = p65_agent_text("search_text", P65_STALE, serde_json::json!({})).await;
    assert!(status.is_success(), "{search}");
    assert_eq!((search["hit_count"].as_u64(), search["count_state"].as_str()), (Some(0), Some("lower_bound")), "{search}");
    assert!(search["total"].is_null() && search["partial"] == true, "a lower bound has no total: {search}");
    assert!(search["hits"].as_array().unwrap().is_empty(), "no hit comes from the older index text: {search}");
    let source = search["source"].as_str().unwrap();
    assert!(source.ends_with(&format!(":{P65_NEWER_VERSION}")), "the source names the stored writer version: {source}");
    let (status, read) = p65_agent_text("read", P65_STALE, serde_json::json!({})).await;
    assert!(status.is_success(), "{read}");
    let document = &read["documents"][0];
    assert_eq!((document["hit_count"].as_u64(), document["count_state"].as_str()), (Some(0), Some("lower_bound")), "{read}");
    assert!(document["text"].as_str().unwrap().contains("new harbour"), "the read shows the stored text: {read}");
    // The source of the earlier form names the page count and the highest page id only.
    let older = serde_json::json!({"expected_source": format!("{P65_STALE}:raw_text:1:1")});
    let (status, refused) = p65_agent_text("search_text", P65_STALE, older).await;
    assert_eq!((status, refused["error"].as_str()), (reqwest::StatusCode::CONFLICT, Some("source_changed")), "{refused}");
}

#[tokio::test]
#[ignore = "needs live stack"]
async fn an_agent_text_count_from_the_row_that_holds_the_stored_body_is_exact() {
    require_table_fixture(P65_TEXT_DATASET).await;
    let newer = write_duplicate_fixture().await;
    let _budget = Budget::start("an_agent_text_count_from_the_row_that_holds_the_stored_body_is_exact");
    let (status, search) = p65_agent_text("search_text", P65_DUPLICATE, serde_json::json!({})).await;
    assert!(status.is_success(), "{search}");
    assert_eq!((search["hit_count"].as_u64(), search["count_state"].as_str(), search["total"].as_u64()), (Some(2), Some("exact"), Some(2)), "{search}");
    assert_eq!(search["partial"], false);
    let hits = search["hits"].as_array().unwrap();
    assert_eq!(hits.len(), 2, "one index row gives the hits, the duplicate adds none: {search}");
    assert!(hits.iter().all(|hit| newer.contains(hit["snippet"].as_str().unwrap())), "every snippet is the stored text: {search}");
    let (status, read) = p65_agent_text("read", P65_DUPLICATE, serde_json::json!({})).await;
    assert!(status.is_success(), "{read}");
    let document = &read["documents"][0];
    assert_eq!((document["hit_count"].as_u64(), document["count_state"].as_str()), (Some(2), Some("exact")), "{read}");
    // A source that the route issued continues.
    let same = serde_json::json!({"expected_source": search["source"]});
    let (status, again) = p65_agent_text("search_text", P65_DUPLICATE, same).await;
    assert!(status.is_success(), "{again}");
}

// `continuation_pages.pdf` stores PDF text on its first and last page only. The test adds
// an obsolete index row with `quokka` for every page between them, so one match step
// reads its whole allowance without a stored match.
const P65_CONTINUATION_DATASET: &str = "p65tables_continuation_long";
const P65_CONTINUATION: &str = "5909a559f67a2bc5c3364e7a5b4b497924c1ec4c0951e0514b3b21c44b17727d";
const P65_CONTINUATION_LAST: u32 = 6602;
/// The id of the obsolete row of page `n` is this value plus `n`.
const P65_OBSOLETE_ID_BASE: u64 = 6565000000000000;

/// Writes the obsolete index rows of pages 2 to 6,601. The fixed ids make a rerun write
/// the same rows.
async fn write_obsolete_continuation_rows() {
    let table = fixture_index_table(P65_CONTINUATION_DATASET, P65_CONTINUATION).await;
    let base = std::env::var("MANTICORE_URL").unwrap();
    let copied = copied_index_columns(&table, P65_CONTINUATION, "pdftotext", 1, 0).await;
    let names: Vec<&str> = copied.iter().map(|(name, _)| name.as_str()).collect();
    let values: Vec<&str> = copied.iter().map(|(_, value)| value.as_str()).collect();
    let pages: Vec<u32> = (2..P65_CONTINUATION_LAST).collect();
    for chunk in pages.chunks(400) {
        let rows: Vec<String> = chunk
            .iter()
            .map(|page| format!(
                "({}, {page}, 'Obsolete index row of page {page} names the quokka.', {})",
                P65_OBSOLETE_ID_BASE + u64::from(*page), values.join(", "),
            ))
            .collect();
        // A write returns no result rows, which the reader of the raw endpoint reports as
        // an error. The count below verifies the rows.
        let _ = backend::db_utils::manticore_utils::manticore_raw_sql(&base, &format!(
            "REPLACE INTO {table} (id, page_id, page_text, {}) VALUES {}", names.join(", "), rows.join(", "),
        ))
        .await;
    }
    let counted = backend::db_utils::manticore_utils::manticore_raw_sql(&base, &format!(
        "SELECT COUNT(*) AS n FROM {table} WHERE id > {P65_OBSOLETE_ID_BASE} AND id < {}",
        P65_OBSOLETE_ID_BASE + u64::from(P65_CONTINUATION_LAST),
    ))
    .await
    .unwrap();
    assert_eq!(counted.first().and_then(|row| row["n"].as_u64()), Some(u64::from(P65_CONTINUATION_LAST) - 2), "every obsolete row is stored");
}

async fn p65_continuation_step(from: u32, direction: MatchDirection) -> TextMatchStep {
    backend::api::documents::document_text::find_text_match_page(
        &admin_user(),
        common::search_result::DocumentIdentifier {
            collection_dataset: P65_CONTINUATION_DATASET.into(),
            file_hash: P65_CONTINUATION.into(),
        },
        "pdftotext".into(),
        "quokka".into(),
        Some(from),
        direction,
    )
    .await
    .unwrap()
}

/// Steps from `start` over the obsolete rows to `target`, and checks that each incomplete
/// step advances its boundary. One server step reads 1,000 index rows, so 6,600 obsolete
/// rows give six incomplete steps.
async fn step_over_obsolete_rows(start: u32, direction: MatchDirection, target: u32) {
    use backend::api::documents::document_text::{MATCH_BATCH_ROWS, MATCH_STEP_BATCHES};
    let per_step = (MATCH_BATCH_ROWS * MATCH_STEP_BATCHES) as u32;
    let mut from = start;
    let mut boundaries = Vec::new();
    let found = loop {
        match p65_continuation_step(from, direction).await {
            TextMatchStep::Incomplete { resume_after } => {
                let advanced = match direction {
                    MatchDirection::Forward => resume_after > from,
                    MatchDirection::Backward => resume_after < from,
                };
                assert!(advanced, "{direction:?}: the boundary {resume_after} advances from {from}");
                boundaries.push(resume_after);
                from = resume_after;
            }
            TextMatchStep::Found { page_id } => break page_id,
            TextMatchStep::NoMore => panic!("{direction:?}: the stored match {target} is beyond {from}"),
        }
        assert!(boundaries.len() < 10, "{direction:?}: the steps reach the stored match");
    };
    assert_eq!(found, target, "{direction:?}: the obsolete rows are skipped");
    assert_eq!(boundaries.len() as u32, (P65_CONTINUATION_LAST - 2) / per_step, "{direction:?}: {boundaries:?}");
}

// Each direction is its own test, so a run with a cold search cache stays in the fast budget.
#[tokio::test]
#[ignore = "needs live stack"]
async fn forward_steps_over_obsolete_index_rows_keep_their_boundary_until_the_stored_match() {
    require_table_fixture(P65_CONTINUATION_DATASET).await;
    write_obsolete_continuation_rows().await;
    let _budget = Budget::start("forward_steps_over_obsolete_index_rows_keep_their_boundary_until_the_stored_match");
    step_over_obsolete_rows(1, MatchDirection::Forward, P65_CONTINUATION_LAST).await;
    let view = backend::api::documents::document_text::get_text_page_view(
        &admin_user(),
        common::search_result::DocumentIdentifier { collection_dataset: P65_CONTINUATION_DATASET.into(), file_hash: P65_CONTINUATION.into() },
        "pdftotext".into(),
        None,
        "quokka".into(),
        None,
    )
    .await
    .unwrap();
    assert_eq!(view.navigation.page, Some(1), "the first match is on the first page");
}

#[tokio::test]
#[ignore = "needs live stack"]
async fn backward_steps_over_obsolete_index_rows_keep_their_boundary_until_the_stored_match() {
    require_table_fixture(P65_CONTINUATION_DATASET).await;
    write_obsolete_continuation_rows().await;
    let _budget = Budget::start("backward_steps_over_obsolete_index_rows_keep_their_boundary_until_the_stored_match");
    step_over_obsolete_rows(P65_CONTINUATION_LAST, MatchDirection::Backward, 1).await;
}

// ---------------------------------------------------------------------------
// Upload permission and membership flags, against the live global database.
//
// Each test writes rows with unique names. These are users, a group, collection rows
// without a collection database, dataset rows in a temporary writable mount, and
// `uploads_enabled` settings. The test soft-deletes them at the end. Settings rows of the unique
// dataset ids stay, as every soft delete leaves its tombstone.
// ---------------------------------------------------------------------------

mod upload_permission {
    use backend::api::admin::{dataset_ocr, groups as admin_groups};
    use backend::dataset_mounts::DatasetMount;
    use backend::db_auth::{collections as db_collections, groups, uploads, users};
    use backend::db_utils::clickhouse_utils::get_global_client;
    use common::current_user::CurrentUser;

    fn suffix() -> String {
        let nanos = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        format!("{}", nanos % 1_000_000_000_000)
    }

    fn caller(username: &str, is_admin: bool) -> CurrentUser {
        CurrentUser {
            username: username.to_string(),
            fullname: String::new(),
            email: String::new(),
            is_admin,
            groups: vec![],
        }
    }

    async fn add_user(username: &str, is_admin: bool) {
        let now = time::OffsetDateTime::now_utc();
        users::upsert_user(users::UserRow {
            username: username.to_string(),
            fullname: "upload permission test".to_string(),
            email: String::new(),
            is_admin,
            created_at: now,
            updated_at: now,
            is_deleted: 0,
        })
        .await
        .unwrap();
    }

    async fn add_group(groupname: &str) {
        groups::create_group(&groupname, "upload permission test").await.unwrap();
    }

    async fn set_collection(collectionname: &str, is_public: bool, is_deleted: u8) {
        let now = time::OffsetDateTime::now_utc();
        let row = db_collections::CollectionRow {
            collectionname: collectionname.to_string(),
            fullname: "upload permission test".to_string(),
            created_at: now,
            updated_at: now,
            is_deleted: 0,
            is_public: u8::from(is_public),
        };
        if is_deleted == 1 {
            db_collections::soft_delete_collection(collectionname).await.unwrap();
        } else {
            db_collections::upsert_collection(row).await.unwrap();
        }
    }

    #[derive(clickhouse::Row, serde::Serialize)]
    struct DatasetRow {
        collection_dataset: String,
        collectionname: String,
        dataset_name: String,
        dataset_display_name: String,
        dataset_type: String,
        dataset_path: String,
        dataset_access_json: Option<String>,
        user_id: String,
        #[serde(with = "clickhouse::serde::time::datetime")]
        date_created: time::OffsetDateTime,
        #[serde(with = "clickhouse::serde::time::datetime")]
        date_modified: time::OffsetDateTime,
        is_deleted: u8,
    }

    /// Write a disk dataset row. `is_deleted = 1` writes its tombstone one second later.
    async fn set_dataset(collectionname: &str, name: &str, path: &str, is_deleted: u8) -> String {
        let collection_dataset = format!("{collectionname}_{name}");
        let now = time::OffsetDateTime::now_utc() + time::Duration::seconds(i64::from(is_deleted));
        let client = get_global_client();
        let mut insert = client.insert::<DatasetRow>("dataset").await.unwrap();
        insert
            .write(&DatasetRow {
                collection_dataset: collection_dataset.clone(),
                collectionname: collectionname.to_string(),
                dataset_name: name.to_string(),
                dataset_display_name: name.to_string(),
                dataset_type: "disk".to_string(),
                dataset_path: path.to_string(),
                dataset_access_json: None,
                user_id: "upload-permission-test".to_string(),
                date_created: now,
                date_modified: now,
                is_deleted,
            })
            .await
            .unwrap();
        insert.end().await.unwrap();
        collection_dataset
    }

    fn scratch_mount(label: &str) -> (std::path::PathBuf, Vec<DatasetMount>, Vec<DatasetMount>) {
        let root = std::env::temp_dir().join(format!("hoover4-w6-{label}-{}", suffix()));
        std::fs::create_dir_all(root.join("a")).unwrap();
        std::fs::create_dir_all(root.join("b")).unwrap();
        std::fs::create_dir_all(root.join("p")).unwrap();
        let mount = DatasetMount {
            name: "w6test".to_string(),
            path: root.to_str().unwrap().to_string(),
            writable: true,
        };
        let read_only = DatasetMount { writable: false, ..mount.clone() };
        (root, vec![mount], vec![read_only])
    }

    async fn targets(username: &str, mounts: &[DatasetMount]) -> uploads::UploadTargets {
        uploads::upload_targets_with_mounts(username, mounts.to_vec()).await.unwrap()
    }

    fn target_datasets(t: &uploads::UploadTargets) -> Vec<String> {
        t.targets.iter().map(|t| t.collection_dataset.clone()).collect()
    }

    async fn stored_flags(username: &str, groupname: &str) -> Option<(bool, u8)> {
        groups::get_membership(username, groupname)
            .await
            .unwrap()
            .map(|m| (m.is_group_admin, m.is_uploader))
    }

    #[tokio::test]
    #[ignore = "needs live stack"]
    async fn upload_permission_matrix() {
        let s = suffix();
        let admin = caller(&format!("w6-admin-{s}"), true);
        let (alice, bob, dave) = (format!("w6-alice-{s}"), format!("w6-bob-{s}"), format!("w6-dave-{s}"));
        let group = format!("w6-group-{s}");
        let (coll, public_coll) = (format!("w6t_{s}"), format!("w6p_{s}"));
        let (root, mounts, read_only) = scratch_mount("matrix");
        let root_path = root.to_str().unwrap().to_string();

        for (u, is_admin) in [(&alice, false), (&bob, false), (&dave, false), (&admin.username, true)] {
            add_user(u, is_admin).await;
        }
        add_group(&group).await;
        set_collection(&coll, false, 0).await;
        set_collection(&public_coll, true, 0).await;
        db_collections::grant_permission(&group, &coll).await.unwrap();
        let a = set_dataset(&coll, "a", &format!("{root_path}/a"), 0).await;
        let b = set_dataset(&coll, "b", &format!("{root_path}/b"), 0).await;
        let p = set_dataset(&public_coll, "p", &format!("{root_path}/p"), 0).await;

        // A member without the flag is no uploader, and has no history access.
        admin_groups::admin_add_member(&admin, group.clone(), alice.clone(), false).await.unwrap();
        admin_groups::admin_add_member(&admin, group.clone(), bob.clone(), false).await.unwrap();
        assert!(!uploads::can_read_upload_history(&caller(&alice, false), &coll).await.unwrap());
        admin_groups::admin_set_uploader(&admin, group.clone(), alice.clone(), true).await.unwrap();
        assert_eq!(stored_flags(&alice, &group).await, Some((false, 1)));
        // No dataset accepts uploads yet.
        assert!(targets(&alice, &mounts).await.targets.is_empty());
        assert!(uploads::can_read_upload_history(&caller(&alice, false), &coll).await.unwrap());

        // A read-only mount refuses the setting. The writable mount accepts it.
        assert!(dataset_ocr::set_uploads_enabled(&a, true, &read_only).await.is_err());
        dataset_ocr::set_uploads_enabled(&a, true, &mounts).await.unwrap();
        dataset_ocr::set_uploads_enabled(&p, true, &mounts).await.unwrap();
        assert_eq!(target_datasets(&targets(&alice, &mounts).await), vec![a.clone()]);
        // The same rows with the mount read-only give no target.
        assert!(targets(&alice, &read_only).await.targets.is_empty());
        // A second dataset of the collection accepts uploads too, and each is a target.
        dataset_ocr::set_uploads_enabled(&b, true, &mounts).await.unwrap();
        let mut both = vec![a.clone(), b.clone()];
        both.sort();
        assert_eq!(target_datasets(&targets(&alice, &mounts).await), both);
        dataset_ocr::set_uploads_enabled(&b, false, &mounts).await.unwrap();
        assert_eq!(target_datasets(&targets(&alice, &mounts).await), vec![a.clone()]);

        // A member without the flag, an administrator without a flagged membership, and a
        // public collection without a grant give no target.
        assert!(targets(&bob, &mounts).await.targets.is_empty());
        assert!(!uploads::can_read_upload_history(&caller(&bob, false), &coll).await.unwrap());
        assert!(targets(&admin.username, &mounts).await.targets.is_empty());
        assert!(uploads::can_read_upload_history(&admin, &coll).await.unwrap());
        assert!(!target_datasets(&targets(&alice, &mounts).await).contains(&p));
        assert!(!uploads::can_read_upload_history(&caller(&alice, false), &public_coll).await.unwrap());

        // A re-add keeps both flags.
        admin_groups::admin_set_group_admin(&admin, group.clone(), alice.clone(), true).await.unwrap();
        admin_groups::admin_add_member(&admin, group.clone(), alice.clone(), false).await.unwrap();
        assert_eq!(stored_flags(&alice, &group).await, Some((true, 1)));

        // The header sync keeps a manual membership with its flags.
        groups::sync_header_memberships(&alice, std::slice::from_ref(&group)).await.unwrap();
        assert_eq!(stored_flags(&alice, &group).await, Some((true, 1)));
        // A new header membership starts clear, keeps a set flag over a second sync, and
        // starts clear again after the proxy removes the group and sends it again.
        groups::sync_header_memberships(&dave, std::slice::from_ref(&group)).await.unwrap();
        assert_eq!(stored_flags(&dave, &group).await, Some((false, 0)));
        admin_groups::admin_set_uploader(&admin, group.clone(), dave.clone(), true).await.unwrap();
        groups::sync_header_memberships(&dave, std::slice::from_ref(&group)).await.unwrap();
        assert_eq!(stored_flags(&dave, &group).await, Some((false, 1)));
        assert_eq!(target_datasets(&targets(&dave, &mounts).await), vec![a.clone()]);
        groups::sync_header_memberships(&dave, &[]).await.unwrap();
        assert_eq!(stored_flags(&dave, &group).await, None);
        assert!(targets(&dave, &mounts).await.targets.is_empty());
        groups::sync_header_memberships(&dave, std::slice::from_ref(&group)).await.unwrap();
        assert_eq!(stored_flags(&dave, &group).await, Some((false, 0)));

        // Turning uploads off and deleting the dataset end the target and keep history.
        dataset_ocr::set_uploads_enabled(&a, false, &mounts).await.unwrap();
        assert!(targets(&alice, &mounts).await.targets.is_empty());
        assert!(uploads::can_read_upload_history(&caller(&alice, false), &coll).await.unwrap());
        dataset_ocr::set_uploads_enabled(&a, true, &mounts).await.unwrap();
        set_dataset(&coll, "a", &format!("{root_path}/a"), 1).await;
        assert!(targets(&alice, &mounts).await.targets.is_empty());
        assert!(uploads::can_read_upload_history(&caller(&alice, false), &coll).await.unwrap());
        // The other dataset accepts uploads on its own.
        dataset_ocr::set_uploads_enabled(&b, true, &mounts).await.unwrap();
        assert_eq!(target_datasets(&targets(&alice, &mounts).await), vec![b.clone()]);
        // A mount without the folder gives no target, and history stays.
        std::fs::remove_dir(root.join("b")).unwrap();
        assert!(targets(&alice, &mounts).await.targets.is_empty());
        assert!(uploads::can_read_upload_history(&caller(&alice, false), &coll).await.unwrap());
        std::fs::create_dir(root.join("b")).unwrap();

        // A revoked membership ends the target and the history access at once.
        admin_groups::admin_remove_member(&admin, group.clone(), alice.clone()).await.unwrap();
        assert!(targets(&alice, &mounts).await.targets.is_empty());
        assert!(!uploads::can_read_upload_history(&caller(&alice, false), &coll).await.unwrap());
        // A revoked grant does the same for a remaining uploader.
        admin_groups::admin_add_member(&admin, group.clone(), alice.clone(), false).await.unwrap();
        assert_eq!(stored_flags(&alice, &group).await, Some((false, 0)), "a membership added after removal starts clear");
        admin_groups::admin_set_uploader(&admin, group.clone(), alice.clone(), true).await.unwrap();
        assert_eq!(target_datasets(&targets(&alice, &mounts).await), vec![b.clone()]);
        db_collections::revoke_permission(&group, &coll).await.unwrap();
        assert!(targets(&alice, &mounts).await.targets.is_empty());
        assert!(!uploads::can_read_upload_history(&caller(&alice, false), &coll).await.unwrap());

        // Remove the test rows.
        dataset_ocr::set_uploads_enabled(&b, false, &mounts).await.unwrap();
        dataset_ocr::set_uploads_enabled(&p, false, &mounts).await.unwrap();
        set_dataset(&coll, "b", &format!("{root_path}/b"), 1).await;
        set_dataset(&public_coll, "p", &format!("{root_path}/p"), 1).await;
        for u in [&alice, &bob, &dave] {
            groups::soft_delete_membership(u, &group).await.unwrap();
        }
        for u in [&alice, &bob, &dave, &admin.username] {
            users::soft_delete_user(u).await.unwrap();
        }
        groups::soft_delete_group(&group).await.unwrap();
        set_collection(&coll, false, 1).await;
        set_collection(&public_coll, true, 1).await;
        std::fs::remove_dir_all(root).unwrap();
    }

    #[tokio::test]
    #[ignore = "needs live stack"]
    async fn concurrent_upload_setting_changes_accept_both_datasets() {
        let s = suffix();
        let coll = format!("w6c_{s}");
        let (root, mounts, _) = scratch_mount("concurrent");
        let root_path = root.to_str().unwrap().to_string();
        set_collection(&coll, false, 0).await;
        let a = set_dataset(&coll, "a", &format!("{root_path}/a"), 0).await;
        let b = set_dataset(&coll, "b", &format!("{root_path}/b"), 0).await;

        let mut accepted = 0;
        for _round in 0..3 {
            let (ra, rb) = tokio::join!(
                dataset_ocr::set_uploads_enabled(&a, true, &mounts),
                dataset_ocr::set_uploads_enabled(&b, true, &mounts),
            );
            assert!(ra.is_ok() && rb.is_ok(), "{ra:?} {rb:?}");
            assert_eq!(uploads::upload_datasets_of_collection(&coll).await.unwrap().len(), 2);
            accepted += 1;
            for d in [&a, &b] {
                dataset_ocr::set_uploads_enabled(d, false, &mounts).await.unwrap();
            }
            assert!(uploads::upload_datasets_of_collection(&coll).await.unwrap().is_empty());
        }
        assert_eq!(accepted, 3);

        set_dataset(&coll, "a", &format!("{root_path}/a"), 1).await;
        set_dataset(&coll, "b", &format!("{root_path}/b"), 1).await;
        set_collection(&coll, false, 1).await;
        std::fs::remove_dir_all(root).unwrap();
    }

    #[tokio::test]
    #[ignore = "needs live stack"]
    async fn membership_flag_updates_end_as_last_written() {
        let s = suffix();
        let admin = caller(&format!("w6-admin2-{s}"), true);
        let user = format!("w6-erin-{s}");
        let group = format!("w6-group2-{s}");
        add_user(&user, false).await;
        add_group(&group).await;
        admin_groups::admin_add_member(&admin, group.clone(), user.clone(), false).await.unwrap();

        // Successive writes, more than one in each second.
        for (admin_flag, uploader) in [(true, true), (false, true), (true, false), (false, false), (true, true)] {
            admin_groups::admin_set_group_admin(&admin, group.clone(), user.clone(), admin_flag).await.unwrap();
            admin_groups::admin_set_uploader(&admin, group.clone(), user.clone(), uploader).await.unwrap();
            assert_eq!(stored_flags(&user, &group).await, Some((admin_flag, u8::from(uploader))));
        }

        // Concurrent writes of the two flags each keep the other flag.
        for (admin_flag, uploader) in [(false, false), (true, true), (false, true), (true, false)] {
            let (ra, rb) = tokio::join!(
                admin_groups::admin_set_group_admin(&admin, group.clone(), user.clone(), admin_flag),
                admin_groups::admin_set_uploader(&admin, group.clone(), user.clone(), uploader),
            );
            ra.unwrap();
            rb.unwrap();
            assert_eq!(stored_flags(&user, &group).await, Some((admin_flag, u8::from(uploader))));
        }

        // A concurrent re-add and flag change keep the flag.
        let (ra, rb) = tokio::join!(
            admin_groups::admin_add_member(&admin, group.clone(), user.clone(), false),
            admin_groups::admin_set_uploader(&admin, group.clone(), user.clone(), true),
        );
        ra.unwrap();
        rb.unwrap();
        assert_eq!(stored_flags(&user, &group).await, Some((true, 1)));

        groups::soft_delete_membership(&user, &group).await.unwrap();
        assert_eq!(stored_flags(&user, &group).await, None);
        users::soft_delete_user(&user).await.unwrap();
        groups::soft_delete_group(&group).await.unwrap();
    }
}

/// The group writers keep the AI flag: a header sync and an admin create leave an existing
/// row as it is, a rename keeps the flag, two writes of one group in one second both keep
/// their change, and a group recreated after a tombstone ahead of the clock is live.
#[tokio::test]
#[ignore = "needs live stack"]
async fn group_writes_keep_the_ai_flag_and_their_order() {
    use backend::api::admin::groups as admin_groups;
    use backend::db_auth::groups;

    let suffix = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).unwrap().as_nanos();
    let group = format!("p104-ai-{suffix}");
    let admin = admin_user();
    let flag = |name: String| async move { groups::get_group(&name).await.unwrap().map(|g| (g.fullname, g.ai_enabled)) };

    // A new group starts with the flag off. A second create (the header sync, the admin
    // page) writes nothing.
    assert!(groups::create_group(&group, "first").await.unwrap());
    assert_eq!(flag(group.clone()).await, Some(("first".into(), 0)));
    assert!(!groups::create_group(&group, "second").await.unwrap());
    assert!(admin_groups::admin_create_group(&admin, group.clone(), "third".into()).await.is_err());
    assert_eq!(flag(group.clone()).await, Some(("first".into(), 0)));

    // A rename keeps a flag that is off and a flag that is on. The header sync keeps it on.
    admin_groups::admin_update_group(&admin, group.clone(), "renamed".into()).await.unwrap();
    assert_eq!(flag(group.clone()).await, Some(("renamed".into(), 0)));
    admin_groups::admin_set_group_ai(&admin, group.clone(), true).await.unwrap();
    assert!(!groups::create_group(&group, &group).await.unwrap());
    assert_eq!(flag(group.clone()).await, Some(("renamed".into(), 1)));

    // The flag goes off, then a rename in the same second: the rename starts from the new row.
    admin_groups::admin_set_group_ai(&admin, group.clone(), false).await.unwrap();
    admin_groups::admin_update_group(&admin, group.clone(), "again".into()).await.unwrap();
    assert_eq!(flag(group.clone()).await, Some(("again".into(), 0)));

    // Overlapping writes of one group: each keeps the change of the other.
    let (a, b) = tokio::join!(groups::rename_group(&group, "overlap"), groups::set_group_ai(&group, true));
    assert!(a.unwrap() && b.unwrap());
    assert_eq!(flag(group.clone()).await, Some(("overlap".into(), 1)));
    let versions: Vec<u32> = get_global_client()
        .query("SELECT toUInt32(updated_at) FROM user_groups WHERE groupname = ? ORDER BY updated_at")
        .bind(&group)
        .fetch_all()
        .await
        .unwrap();
    let mut distinct = versions.clone();
    distinct.dedup();
    assert_eq!(distinct, versions, "every write of the group has its own version");

    // A tombstone ahead of the clock: a recreated group is live with the flag off.
    get_global_client()
        .query("INSERT INTO user_groups (groupname, fullname, created_at, updated_at, is_deleted, ai_enabled) \
                VALUES (?, 'gone', now(), now() + 3600, 1, 1)")
        .bind(&group)
        .execute()
        .await
        .unwrap();
    assert_eq!(flag(group.clone()).await, None);
    assert!(groups::create_group(&group, "back").await.unwrap());
    assert_eq!(flag(group.clone()).await, Some(("back".into(), 0)));

    groups::soft_delete_group(&group).await.unwrap();
    assert_eq!(flag(group.clone()).await, None);
}
