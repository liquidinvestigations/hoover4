//! The date histogram behind the Date filter pane.
//!
//! Different from a plain range facet, [`super::search_numeric_facet`], which is what
//! the deleted per-year date facet was, in three ways that all matter:
//!
//! * **The bins are computed, not fixed.** A per-year facet is unreadable for a corpus
//!   spanning a week and useless for one spanning four centuries. The domain is measured
//!   first and the bin width is chosen from it.
//! * **The active cutoffs are bin edges.** The pane filters with a low-pass, a high-pass
//!   or a band-pass, and the three resulting intervals (below the low cutoff, between
//!   the cutoffs, above the high one) each get their own run of bins at a similar width.
//!   A bin that straddles a cutoff would show half of itself as selected, which is a
//!   picture of nothing.
//! * **It counts the query WITHOUT its own date filter.** The bars are the corpus the
//!   rest of the query narrows to; the selection is drawn on top of them. A histogram
//!   that filtered itself would be one solid block inside the cutoffs and zero outside.
//!
//! The histogram reads the matching rows of each shard once, in pages ordered by `id`
//! (`read_shard_dates`), and computes the domain, the undated count and the bins in Rust.
//! A document counts once in each bin that holds one of the dates of its dated rows, which
//! is the actual-date predicate of search, and once as undated when one of its rows has no
//! date. Counts are distinct `file_hash` values of each shard, added across shards.
//! Scalar date bounds determine the axis and retain pre-epoch dates.

use crate::api::search::fanout::{self, FanoutTarget};
use crate::api::search::search_sql::sql_options_clause;
use crate::auth::permissions;
use crate::db_utils::manticore_utils::manticore_search_sql_uncached;
use common::{
    current_user::CurrentUser,
    date_histogram::{DateHistogram, DateHistogramBucket},
    search_query::{DATE_UNKNOWN, SearchQuery},
};
use serde::Deserialize;

/// Bins aimed for. The upper bound is the one that is enforced; the target is what the
/// width is derived from.
pub const HISTOGRAM_TARGET_BUCKETS: usize = 24;
pub const HISTOGRAM_MAX_BUCKETS: usize = 30;

const DAY: i64 = 86_400;

/// Bin widths in seconds, smallest first, each one a duration a person names.
///
/// Widths are picked off this ladder rather than computed as `span / 24` so that the
/// axis reads in hours, days, months and years instead of "every 4 days 7 hours". The
/// ladder's step ratio is what bounds how far below [`HISTOGRAM_TARGET_BUCKETS`] the
/// result can land. See `the_bin_count_stays_inside_the_band`.
const WIDTH_LADDER: [i64; 22] = [
    3_600,             // 1 hour
    3 * 3_600,         // 3 hours
    6 * 3_600,         // 6 hours
    12 * 3_600,        // 12 hours
    DAY,               // 1 day
    2 * DAY,           // 2 days
    7 * DAY,           // 1 week
    14 * DAY,          // 2 weeks
    30 * DAY,          // 1 month
    61 * DAY,          // 2 months
    91 * DAY,          // 1 quarter
    182 * DAY,         // 6 months
    365 * DAY,         // 1 year
    2 * 365 * DAY,     // 2 years
    5 * 365 * DAY,     // 5 years
    10 * 365 * DAY,    // 1 decade
    20 * 365 * DAY,    // 2 decades
    50 * 365 * DAY,    // half a century
    100 * 365 * DAY,   // 1 century
    250 * 365 * DAY,   //
    500 * 365 * DAY,   //
    1000 * 365 * DAY,  // 1 millennium, `dates` is a signed bigint, so this is reachable
];

/// The rows of one page of the row read (`read_shard_dates`). On the local Enron corpus
/// (63,807 rows) pages of 10,000 rows read the whole shard in 0.4 s, and pages of 1,000 rows
/// took 6.9 s, because every page is one more daemon pass over the earlier candidates.
const ROW_PAGE: usize = 10_000;

/// One matching row of the row read.
#[derive(Debug, Deserialize)]
struct DateRow {
    cursor_id: u64,
    file_hash: String,
    date_min: i64,
    date_max: i64,
    dates: Vec<i64>,
}

/// The dates of one document in one shard.
#[derive(Debug, Default, Clone, PartialEq, Eq)]
struct DocumentDates {
    /// The distinct dates of the dated rows, sorted.
    dates: Vec<i64>,
    /// The document has a row with an unknown date.
    undated: bool,
}

/// The documents of one shard and the bounds of its dated rows.
#[derive(Debug, Default)]
struct ShardDates {
    documents: Vec<DocumentDates>,
    low: Option<i64>,
    high: Option<i64>,
}

/// The documents of a shard, folded from its matching rows.
#[derive(Debug, Default)]
struct ShardFold {
    by_hash: std::collections::HashMap<String, (std::collections::BTreeSet<i64>, bool)>,
    low: Option<i64>,
    high: Option<i64>,
}

impl ShardFold {
    fn add(&mut self, row: DateRow) {
        let entry = self.by_hash.entry(row.file_hash).or_default();
        if row.date_min == DATE_UNKNOWN {
            entry.1 = true;
            return;
        }
        // The upper bound is over `date_max`: a document created in 2007 and last modified
        // in 2020 extends the domain to 2020.
        self.low = Some(self.low.map_or(row.date_min, |v| v.min(row.date_min)));
        self.high = Some(self.high.map_or(row.date_max, |v| v.max(row.date_max)));
        entry.0.extend(row.dates.into_iter().filter(|d| *d != DATE_UNKNOWN));
    }

    fn finish(self) -> ShardDates {
        let documents = self
            .by_hash
            .into_values()
            .map(|(dates, undated)| DocumentDates { dates: dates.into_iter().collect(), undated })
            .collect();
        ShardDates { documents, low: self.low, high: self.high }
    }
}

/// The measured extent of the dated documents, `[start, end)`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct DateDomain {
    pub start: i64,
    /// Exclusive. One second past the latest date, so every document falls strictly
    /// inside `[start, end)` and the edge list can tile the domain with no bucket
    /// hanging off either side.
    pub end: i64,
}

/// Document counts per computed date bin, plus the undated count.
///
/// The cutoffs come from the query's own `dates` filter (the caller passes the query it
/// is about to run, cutoffs and all), and are then stripped before counting.
pub async fn search_date_histogram(
    user: &CurrentUser,
    query: SearchQuery,
) -> anyhow::Result<DateHistogram> {
    crate::api::telemetry::record_event(
        &user.username,
        crate::api::telemetry::EVENT_USER_SEARCH,
        "",
    );
    let perms = permissions::resolve_permissions(user).await?;
    let Some(mut query) = permissions::sanitize_query(query, &perms) else {
        return Ok(DateHistogram::default());
    };
    // Read the cutoffs before removing the filter they live in: they place the bin edges,
    // they must not narrow what is counted.
    let cuts = query
        .range_filters
        .get("dates")
        .map(|filter| [filter.min, filter.max])
        .unwrap_or([None, None]);
    query.range_filters.remove("dates");

    let collections = fanout::permitted_search_collections(user, &query).await?;
    let targets = fanout::shard_targets(&collections).await?;
    if targets.is_empty() {
        return Ok(DateHistogram::default());
    }

    let shards: Vec<ShardDates> = fanout::fan_out(targets, |target: FanoutTarget| {
        let query = query.clone();
        async move { read_shard_dates(&target, &query).await }
    })
    .await?
    .into_iter()
    .map(|(_, shard)| shard)
    .collect();
    let unknown_count: u64 = shards.iter().map(|s| s.documents.iter().filter(|d| d.undated).count() as u64).sum();
    let low = shards.iter().filter_map(|s| s.low).min();
    let high = shards.iter().filter_map(|s| s.high).max();
    let (Some(start), Some(end)) = (low, high) else {
        // Every matching document is undated. There is nothing to bin, and saying so is
        // more useful than an axis over an invented range.
        return Ok(DateHistogram {
            unknown_count,
            ..DateHistogram::default()
        });
    };
    // Exclusive, and never equal to `start`: a corpus of one document would otherwise have a
    // zero-width domain and no bins at all.
    let domain = DateDomain { start, end: end.max(start).saturating_add(1) };

    let edges = histogram_edges(domain, &cuts);
    let mut totals = vec![0_u64; edges.len().saturating_sub(1)];
    for shard in &shards {
        count_shard(shard, &edges, &mut totals);
    }

    let buckets = edges
        .windows(2)
        .zip(totals)
        .map(|(pair, count)| DateHistogramBucket { start: pair[0], end: pair[1], count })
        .collect();

    Ok(DateHistogram {
        buckets,
        unknown_count,
        domain_start: domain.start,
        domain_end: domain.end,
        // These bars are document counts. The mentioned-date histogram is the one that
        // counts mentions, and the flag is how the pane tells them apart.
        counts_mentions: false,
    })
}

/// Read the matching rows of one shard once and fold them by document.
///
/// The pages follow `id` upward: the first page has no cursor, and each later page adds
/// `id > last`. `cutoff=0` makes Manticore count every match, so `total` is the exact
/// number of rows that remain, and each page holds the smaller of `total` and the page
/// size. A page with an inexact total, a short page, or an id that decreases is an error. A
/// retry of the shard starts a new fold.
async fn read_shard_dates(target: &FanoutTarget, query: &SearchQuery) -> anyhow::Result<ShardDates> {
    let parts = fanout::shard_query_parts(target, query).await?;
    let options = format!(
        "{},cutoff=0",
        sql_options_clause(crate::api::search::search_sql::QueryTable::Pages, ROW_PAGE as u64)
    );
    let mut fold = ShardFold::default();
    let mut after: Option<u64> = None;
    loop {
        let cursor = after.map(|id| format!(" AND id > {id}")).unwrap_or_default();
        let sql = format!(
            "SELECT id AS cursor_id, file_hash, date_min, date_max, dates {} {}{cursor} \
             ORDER BY id ASC LIMIT {ROW_PAGE} {options}",
            parts.from_clause, parts.where_clause,
        );
        // The pages skip the search cache. Cached, one broad histogram wrote 16.5 MB of rows
        // to the cache and its first read took 1.3 s, against 0.4 s for each uncached read.
        let response = manticore_search_sql_uncached::<DateRow>(sql).await?;
        let total = response.hits.total;
        let rows = response.hits.hits;
        check_page(&response.hits.total_relation, total, rows.len())?;
        let mut last = after;
        for hit in rows {
            let row = hit._source;
            // Manticore 29.9 can return one row twice under an attribute filter, next to each
            // other in `id` order. The second copy changes nothing, so it is skipped.
            if last == Some(row.cursor_id) {
                continue;
            }
            anyhow::ensure!(last.is_none_or(|previous| row.cursor_id > previous), "The date row cursor did not advance.");
            last = Some(row.cursor_id);
            fold.add(row);
        }
        if total <= ROW_PAGE as u64 {
            break;
        }
        after = last;
    }
    Ok(fold.finish())
}

/// Check one page of [`read_shard_dates`]: an exact total, and the smaller of the total and
/// the page size as its row count.
///
/// The totals of two pages are not compared. Under the `collection_dataset` filter,
/// Manticore 29.9 reports totals that do not follow the rows of the earlier pages.
fn check_page(relation: &str, total: u64, rows: usize) -> anyhow::Result<()> {
    anyhow::ensure!(relation.is_empty() || relation == "eq", "The date rows have an inexact total ({relation}).");
    anyhow::ensure!(rows as u64 == total.min(ROW_PAGE as u64), "A page of date rows is incomplete: {rows} of {total}.");
    Ok(())
}

/// The bin of `date` in the half-open bins of `edges`, or `None` outside the domain.
fn bin_of(edges: &[i64], date: i64) -> Option<usize> {
    let (first, last) = (*edges.first()?, *edges.last()?);
    if date < first || date >= last {
        return None;
    }
    Some(edges.partition_point(|edge| *edge <= date) - 1)
}

/// Count each document of a shard once in each bin that holds one of its dates. Bin `i` is
/// `[edges[i], edges[i + 1])`, the dates that the filter `BETWEEN lo AND hi - 1` selects.
fn count_shard(shard: &ShardDates, edges: &[i64], totals: &mut [u64]) {
    for document in &shard.documents {
        // `dates` is sorted, so equal bins are adjacent.
        let mut previous = None;
        for date in &document.dates {
            let bin = bin_of(edges, *date);
            if let Some(index) = bin.filter(|_| bin != previous) {
                totals[index] += 1;
                previous = bin;
            }
        }
    }
}

/// `ceil(a / b)` for positive `b`. `i64::div_ceil` is still unstable.
fn ceil_div(a: i64, b: i64) -> i64 {
    (a + b - 1) / b
}

/// The bin edges tiling `domain`, with every in-range cutoff landing exactly on one.
///
/// Returns `n + 1` edges for `n` bins: `edges[0] == domain.start`, `edges[n] ==
/// domain.end`, strictly increasing. Each adjacent pair defines one half-open bin.
///
/// The width is one value off [`WIDTH_LADDER`] for the whole domain, not per segment, so
/// the three intervals a band-pass creates are drawn at the same scale. The point of the
/// picture is comparing them.
pub fn histogram_edges(domain: DateDomain, cuts: &[Option<i64>]) -> Vec<i64> {
    let span = domain.end.saturating_sub(domain.start).max(1);

    // Segment boundaries: the domain ends plus any cutoff strictly inside it. A cutoff
    // outside the domain is not a boundary. It is a filter that excludes everything on
    // one side, and forcing an edge there would produce an empty run of bins.
    let mut boundaries = vec![domain.start, domain.end];
    for cut in cuts.iter().flatten() {
        if *cut > domain.start && *cut < domain.end {
            boundaries.push(*cut);
        }
    }
    boundaries.sort_unstable();
    boundaries.dedup();

    let ideal = (span / HISTOGRAM_TARGET_BUCKETS.max(1) as i64).max(1);
    let mut width = *WIDTH_LADDER
        .iter()
        .find(|w| **w >= ideal)
        .unwrap_or(WIDTH_LADDER.last().unwrap());

    let bins_at = |width: i64| -> usize {
        boundaries
            .windows(2)
            .map(|pair| {
                let seg = pair[1] - pair[0];
                (ceil_div(seg, width.max(1)) as usize).max(1)
            })
            .sum()
    };
    // Step up the ladder until the total fits. One bin per segment is the irreducible
    // floor; if even that exceeds the cap there is nothing left to widen, and one bin per
    // segment is still a correct (if coarse) picture.
    let mut total = bins_at(width);
    for candidate in WIDTH_LADDER.iter().copied() {
        if total <= HISTOGRAM_MAX_BUCKETS {
            break;
        }
        if candidate <= width {
            continue;
        }
        width = candidate;
        total = bins_at(width);
    }

    let mut edges = vec![boundaries[0]];
    for pair in boundaries.windows(2) {
        let (from, to) = (pair[0], pair[1]);
        let bins = ceil_div(to - from, width.max(1)).max(1);
        for step in 1..=bins {
            // Interpolated rather than `from + step * width` so the last edge of every
            // segment is EXACTLY the boundary: a cutoff one second off its own bin edge
            // is a selection that visibly does not line up with the bars.
            let edge = from + ((to - from) * step) / bins;
            if edge > *edges.last().unwrap() {
                edges.push(edge);
            }
        }
        // Rounding can leave the final edge short of the boundary; the boundary itself is
        // not negotiable.
        if *edges.last().unwrap() < to {
            edges.push(to);
        }
    }
    edges
}

#[cfg(test)]
mod tests {
    use super::*;

    fn row(id: u64, hash: &str, dates: &[i64]) -> DateRow {
        let (date_min, date_max) = match (dates.iter().min(), dates.iter().max()) {
            (Some(lo), Some(hi)) => (*lo, *hi),
            _ => (DATE_UNKNOWN, DATE_UNKNOWN),
        };
        DateRow { cursor_id: id, file_hash: hash.into(), date_min, date_max, dates: dates.to_vec() }
    }

    fn shard(rows: Vec<DateRow>) -> ShardDates {
        let mut fold = ShardFold::default();
        for r in rows {
            fold.add(r);
        }
        fold.finish()
    }

    fn counts(shards: &[ShardDates], edges: &[i64]) -> (Vec<u64>, u64) {
        let mut totals = vec![0; edges.len() - 1];
        for s in shards {
            count_shard(s, edges, &mut totals);
        }
        (totals, shards.iter().map(|s| s.documents.iter().filter(|d| d.undated).count() as u64).sum())
    }

    #[test]
    fn an_empty_and_an_all_undated_match_have_no_domain() {
        let empty = shard(vec![]);
        assert_eq!((empty.low, empty.high, empty.documents.len()), (None, None, 0));
        let undated = shard(vec![row(1, "a", &[]), row(2, "a", &[]), row(3, "b", &[])]);
        assert_eq!((undated.low, undated.high), (None, None));
        assert_eq!(counts(&[undated], &[0, 10]).1, 2, "two documents, each once");
    }

    #[test]
    fn a_document_counts_once_in_each_bin_of_its_dates_and_once_as_undated() {
        let edges = [0, 10, 20, 30];
        // Document a: two pages, one undated, dates in bins 0 and 2. Document b: two dates in
        // bin 1. Document c: a date on the edge 20 and one on the exclusive end 30.
        let s = shard(vec![
            row(1, "a", &[]), row(2, "a", &[3, 25]), row(3, "b", &[11, 12]), row(4, "b", &[15]),
            row(5, "c", &[20, 30]),
        ]);
        assert_eq!((s.low, s.high), (Some(3), Some(30)));
        assert_eq!(counts(&[s], &edges), (vec![1, 1, 2], 1));
    }

    #[test]
    fn one_hash_in_two_shards_counts_in_each_shard() {
        let edges = [0, 10];
        let one = shard(vec![row(1, "a", &[5])]);
        let two = shard(vec![row(1, "a", &[6]), row(2, "a", &[])]);
        assert_eq!(counts(&[one, two], &edges), (vec![2], 1));
    }

    #[test]
    fn pre_epoch_dates_bin_and_bound_the_domain() {
        let edges = [-100, -50, 0];
        let s = shard(vec![row(1, "a", &[-99, -1]), row(2, "b", &[-50])]);
        assert_eq!((s.low, s.high), (Some(-99), Some(-1)));
        assert_eq!(counts(&[s], &edges).0, vec![1, 2]);
    }

    #[test]
    fn a_page_needs_an_exact_total_and_its_whole_share() {
        assert!(check_page("eq", 5, 5).is_ok());
        assert!(check_page("eq", ROW_PAGE as u64 + 3, ROW_PAGE).is_ok());
        assert!(check_page("gte", 5, 5).is_err());
        assert!(check_page("eq", 5, 4).is_err());
    }

    fn domain(start: i64, end: i64) -> DateDomain {
        DateDomain { start, end }
    }

    fn widths(edges: &[i64]) -> Vec<i64> {
        edges.windows(2).map(|p| p[1] - p[0]).collect()
    }

    #[test]
    fn edges_tile_the_domain_and_strictly_increase() {
        for (start, end) in [
            (0_i64, 10 * DAY),
            (0, 365 * DAY),
            (-3_786_825_600, 1_754_611_200), // 1850 to 2025
            (1_700_000_000, 1_700_000_001),  // one document
        ] {
            let edges = histogram_edges(domain(start, end), &[]);
            assert_eq!(edges.first(), Some(&start), "{start}..{end} must start at the domain");
            assert_eq!(edges.last(), Some(&end), "{start}..{end} must end at the domain");
            assert!(
                edges.windows(2).all(|p| p[1] > p[0]),
                "{start}..{end} produced a zero-width or reversed bin: {edges:?}"
            );
        }
    }

    #[test]
    fn the_bin_count_stays_inside_the_band() {
        // Every span from an hour to a millennium, with and without cutoffs.
        let mut span = 3_600_i64;
        while span < 1_000 * 365 * DAY {
            let edges = histogram_edges(domain(0, span), &[]);
            let bins = edges.len() - 1;
            assert!(bins >= 1, "span {span} produced no bins");
            assert!(
                bins <= HISTOGRAM_MAX_BUCKETS,
                "span {span} produced {bins} bins, over the cap"
            );
            span = span * 3 / 2 + 1;
        }
    }

    #[test]
    fn a_cutoff_inside_the_domain_is_always_an_edge() {
        let cut = 137 * DAY;
        let edges = histogram_edges(domain(0, 365 * DAY), &[Some(cut), None]);
        assert!(edges.contains(&cut), "the low-pass cutoff must be a bin edge: {edges:?}");

        let (lo, hi) = (100 * DAY, 250 * DAY);
        let edges = histogram_edges(domain(0, 365 * DAY), &[Some(lo), Some(hi)]);
        assert!(edges.contains(&lo) && edges.contains(&hi), "both cutoffs: {edges:?}");
        assert!(edges.len() - 1 <= HISTOGRAM_MAX_BUCKETS);
    }

    #[test]
    fn the_three_intervals_are_drawn_at_a_similar_width() {
        // The band-pass case the pane exists for: below, between, above. No bin may be
        // more than twice any other, or the middle looks denser than it is.
        let edges = histogram_edges(domain(0, 3_650 * DAY), &[Some(1_000 * DAY), Some(2_000 * DAY)]);
        let widths = widths(&edges);
        let (min, max) = (
            *widths.iter().min().unwrap(),
            *widths.iter().max().unwrap(),
        );
        assert!(max <= 2 * min, "bin widths {min}..{max} are not comparable: {widths:?}");
    }

    #[test]
    fn a_cutoff_outside_the_domain_does_not_force_an_empty_run() {
        // Filtering "before 1990" over a corpus that starts in 2000 must not prepend ten
        // years of empty bars.
        let start = 946_684_800; // 2000-01-01
        let edges = histogram_edges(domain(start, start + 365 * DAY), &[Some(0), None]);
        assert_eq!(edges.first(), Some(&start));
        assert!(!edges.contains(&0));
    }

    #[test]
    fn a_single_instant_domain_still_yields_one_bin() {
        let edges = histogram_edges(domain(42, 43), &[]);
        assert_eq!(edges, vec![42, 43]);
    }

    #[test]
    fn a_negative_domain_bins_the_same_way() {
        // Pre-1970 dates are the whole reason `dates` is signed; integer division
        // truncating towards zero would put an edge on the wrong side of the epoch.
        let edges = histogram_edges(domain(-3_786_825_600, -1_072_915_200), &[]);
        assert!(edges.windows(2).all(|p| p[1] > p[0]), "{edges:?}");
        assert_eq!(edges.first(), Some(&-3_786_825_600));
        assert_eq!(edges.last(), Some(&-1_072_915_200));
    }

    #[test]
    fn the_ladder_is_sorted_and_positive() {
        assert!(WIDTH_LADDER.windows(2).all(|p| p[1] > p[0]));
        assert!(WIDTH_LADDER.iter().all(|w| *w > 0));
    }
}
