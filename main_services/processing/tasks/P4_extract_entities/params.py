"""Dataclasses for the entity-extraction (NLP/NER) stage."""

from dataclasses import dataclass, field
from typing import List


@dataclass
class ExtractEntitiesForPlanParams:
    collectionname: str
    collection_dataset: str
    plan_hash: str
    op_id: str = ""
    #: The files to read. Empty reads every file of the plan, through `fetch_plan_hashes`.
    item_hashes: List[str] = field(default_factory=list)
    fail_on_errors: bool = False


@dataclass
class ExtractEntitiesParams:
    collectionname: str
    collection_dataset: str
    plan_hash: str
    hashes: list[str]
    op_id: str = ""


@dataclass
class ExtractEntitiesResult:
    text_segments: int
    entity_groups: int


@dataclass
class ScanRegexEntitiesForPlanParams:
    collectionname: str
    collection_dataset: str
    plan_hash: str
    op_id: str = ""
    #: The files to read. Empty reads every file of the plan, through `fetch_plan_hashes`.
    item_hashes: List[str] = field(default_factory=list)
    fail_on_errors: bool = False
    #: True: a file with a text above the scanner request limit does not fail the run under
    #: `fail_on_errors`, and the run returns `{"size_failed_hashes": [...]}`. False: the
    #: run returns a message, and such a file fails the run under `fail_on_errors`.
    report_size_failures: bool = False


@dataclass
class ScanRegexEntitiesParams:
    collectionname: str
    collection_dataset: str
    plan_hash: str
    hashes: list[str]
    op_id: str = ""


@dataclass
class ScanRegexEntitiesResult:
    text_segments: int
    entity_groups: int
    #: The rule set the values were produced under, which is what a rescan compares
    #: against to decide whether anything is stale.
    rule_set_version: int
    #: The files with a text above the scanner request limit. They have no output and no
    #: watermark. Results of earlier code have no such field.
    failed_hashes: List[str] = field(default_factory=list)
