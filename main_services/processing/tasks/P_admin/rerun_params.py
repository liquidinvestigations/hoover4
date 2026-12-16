"""Temporal parameters for selecting and reconciling historical Error rows."""

from dataclasses import dataclass, field


@dataclass
class SelectErrorsParams:
    op_id: str
    collectionname: str
    collection_dataset: str
    task_name: str = ""
    hash: str = ""
    #: Error names to select, for a processing update. Empty selects by the two filters
    #: above. A selection uses either this list or those filters.
    task_names: list[str] = field(default_factory=list)
    #: The automatic OCR errors (stage `ocr_plan`) go to a scoped `retry` run. Their files
    #: get no reopened plan and keep their NLP and regex state, unless another selected
    #: error names the file.
    scoped_ocr: bool = False


@dataclass
class SelectionResult:
    selected_errors: int = 0
    errors_before_run: int = 0
    removed_stage_off_errors: int = 0
    without_plan_errors: int = 0
    plan_hashes: list[str] = field(default_factory=list)


@dataclass
class ReconcileErrorsParams:
    op_id: str
    collectionname: str
    collection_dataset: str
    #: The `retry` selection generation of the operation. Its `applied` and `reused` rows
    #: prove the recovery of the automatic OCR errors of their files.
    retry_generation: str = ""
