"""The comparison of the `search_terms` step: one activity for each searchable field.

`compare_search_terms_field` reads the terms of one field in one streaming read and compares
them with the indexed copy in batches of `TERM_BATCH` ids. It sends a heartbeat with its
field and its count of checked terms after each batch. Until the first batch ends, a
pump sends that heartbeat at a fixed interval. A retry compares the field again from
its first term. A row count or a part time can change while a merge keeps the same data, so
neither proves that a checked range is still current.

The result of a field holds its counts, its examples and the operation, the dataset and
the fingerprint that it belongs to. `settle_field_results` accepts only results of the
settled step, with one result for each searchable field.
"""

import contextlib
from dataclasses import dataclass
from typing import List, Tuple

from temporalio import activity

from tasks.heartbeat import heartbeat_pump, stop_if_worker_is_stopping


@dataclass
class SearchTermsFieldParams:
    op_id: str
    collectionname: str
    collection_dataset: str
    #: The fingerprint of the step that the result belongs to.
    fingerprint: str
    term_field: str


@activity.defn
def compare_search_terms_field(params: SearchTermsFieldParams) -> dict:
    """Compare the terms of one field with the indexed copy. See the module docstring."""
    from database.clickhouse import get_collection_client
    from database.manticore import create_entities_table, get_manticore_client
    from tasks.P_admin.updates.selectors import compare_term_field

    # The first block of a large field can take longer than the heartbeat timeout, so a
    # pump beats until the first batch ends. The batches then send their own progress.
    waiting = contextlib.ExitStack()

    def progress(checked: int) -> None:
        if checked:
            waiting.close()
        activity.heartbeat({"term_field": params.term_field, "checked": checked})
        stop_if_worker_is_stopping()

    progress(0)
    table = create_entities_table(params.collectionname)
    with waiting:
        waiting.enter_context(heartbeat_pump({"term_field": params.term_field, "checked": 0}))
        with get_collection_client(params.collectionname) as client, get_manticore_client() as connection:
            result = compare_term_field(client, connection.cursor(), table, params.collection_dataset,
                                        params.term_field, on_batch=progress)
    return {**result, "op_id": params.op_id, "collection_dataset": params.collection_dataset,
            "fingerprint": params.fingerprint}


def settle_field_results(results: List[dict], op_id: str, collection_dataset: str,
                         fingerprint: str) -> Tuple[bool, str]:
    """Settle the step from the field results of its operation."""
    from tasks.P6_index_data.activities import SEARCHABLE_TERM_FIELDS

    bound = [r for r in results if (r.get("op_id"), r.get("collection_dataset"), r.get("fingerprint"))
             == (op_id, collection_dataset, fingerprint)]
    fields = sorted(r.get("term_field", "") for r in bound)
    if len(bound) != len(results) or fields != sorted(SEARCHABLE_TERM_FIELDS):
        return False, ("The filter term comparison has no result of this operation for each field. "
                       "Start the step again.")
    wrong = sum(int(r["wrong"]) for r in bound)
    absent = sum(int(r["absent"]) for r in bound)
    checked = sum(int(r["checked"]) for r in bound)
    if not wrong and not absent:
        return True, f"{checked} filter terms are current."
    examples = [example for r in bound for example in r["examples"]][:5]
    return False, (f"{absent} filter terms are absent and {wrong} have an incorrect value, "
                   f"for example {', '.join(examples)}.")
