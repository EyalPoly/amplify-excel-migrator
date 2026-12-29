import pytest
import pandas as pd

from amplify_excel_migrator.agent.models import ApprovalResult
from amplify_excel_migrator.agent.pipeline import PreparationPipeline, enum_in_use, unmatched_headers
from amplify_excel_migrator.agent.resolvers.header import HeaderMapping
from amplify_excel_migrator.agent.timing import TimingRecorder
from amplify_excel_migrator.agent.work_ahead import WorkAhead
from amplify_excel_migrator.agent.workbook import WorkbookEditor
from amplify_excel_migrator.schema import FieldParser


class FakeHeaderResolver:
    def __init__(self, mappings):
        self._mappings = mappings

    def resolve(self, sheet_name, unmatched, candidate_fields, samples, run_all=None):
        return self._mappings


def _schema_provider(model=None):
    return {
        "fields": [
            {"name": "byUserId", "type": "ID", "is_required": True},
            {"name": "count", "type": "Int", "is_required": True},
        ]
    }


def _pipeline(workbook, approval, header_resolver):
    return PreparationPipeline(
        provider=None,
        orchestrator=None,
        workbook=workbook,
        approval_handler=approval,
        schema_provider=_schema_provider,
        event_sink=lambda e: None,
        header_resolver=header_resolver,
        fk_resolver=None,
    )


class ApprovingHandler:
    def __init__(self):
        self.seen_rename_proposals = []

    def review_renames(self, proposal):
        self.seen_rename_proposals.append(proposal)
        return ApprovalResult(approved_ids=[r.id for r in proposal.renames], rejected_ids=[])

    def answer(self, question, choices=None):
        return ""


def test_unmatched_headers_uses_camel_case():
    fields = [
        {"name": "byUserId", "type": "ID", "is_required": True, "is_id": True},
        {"name": "count", "type": "Int", "is_required": True, "is_id": False},
    ]
    unmatched, uncovered = unmatched_headers(["By", "count"], fields)
    assert unmatched == ["By"]
    assert uncovered == ["byUserId"]


def test_unmatched_headers_matches_fk_column_by_id_stripping():
    # A 'Reporter' column resolves the is_id field 'reporterId' via Id-stripping — no rename needed,
    # so it must NOT be reported as unmatched, and 'reporterId' must NOT be offered as a rename target.
    fields = [
        {"name": "reporterId", "type": "ID", "is_required": True, "is_id": True},
        {"name": "count", "type": "Int", "is_required": True, "is_id": False},
    ]
    unmatched, uncovered = unmatched_headers(["Reporter", "count"], fields)
    assert unmatched == []
    assert "reporterId" not in uncovered


def test_unmatched_headers_ignores_field_named_only_id():
    # 'Id'[:-2] is '', which must not become a stripped-FK key that a blank column header matches.
    fields = [{"name": "Id", "type": "ID", "is_required": True, "is_id": True}]
    unmatched, uncovered = unmatched_headers([""], fields)
    assert unmatched == [""]
    assert uncovered == ["Id"]


def test_reconcile_rejects_rename_onto_field_a_column_already_covers():
    # 'Reporter' already feeds reporterId via Id-stripping, so renaming 'Notes' onto reporterId
    # would leave two columns writing the same field.
    def schema_provider(model=None):
        return {
            "fields": [
                {"name": "reporterId", "type": "ID", "is_required": True, "is_id": True},
                {"name": "count", "type": "Int", "is_required": True, "is_id": False},
            ]
        }

    wb = WorkbookEditor({"Observation": pd.DataFrame({"Reporter": ["x"], "Notes": ["y"]})})
    approval = ApprovingHandler()
    pipe = PreparationPipeline(
        provider=None,
        orchestrator=None,
        workbook=wb,
        approval_handler=approval,
        schema_provider=schema_provider,
        event_sink=lambda e: None,
        header_resolver=FakeHeaderResolver([HeaderMapping("Notes", "reporterId")]),
        fk_resolver=None,
    )

    unresolved = pipe._reconcile_headers()

    assert list(wb.sheets()["Observation"].columns) == ["Reporter", "Notes"]
    assert unresolved == [{"sheet": "Observation", "header": "Notes", "samples": ["y"]}]
    assert approval.seen_rename_proposals == []


def test_reconcile_renames_approved_header():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"By": ["u1"], "count": [3]})})
    approval = ApprovingHandler()
    resolver = FakeHeaderResolver([HeaderMapping("By", "byUserId")])
    pipe = _pipeline(wb, approval, resolver)

    unresolved = pipe._reconcile_headers()

    assert "byUserId" in wb.sheets()["Observation"].columns
    assert unresolved == []
    assert len(approval.seen_rename_proposals) == 1


def test_reconcile_records_unresolved_header():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"Mystery": ["x"], "count": [3]})})
    approval = ApprovingHandler()
    resolver = FakeHeaderResolver([HeaderMapping("Mystery", None)])
    pipe = _pipeline(wb, approval, resolver)

    unresolved = pipe._reconcile_headers()

    assert unresolved == [{"sheet": "Observation", "header": "Mystery", "samples": ["x"]}]
    assert approval.seen_rename_proposals == []  # nothing valid to propose


def test_reconcile_drops_mapping_to_nonexistent_field():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"By": ["u1"], "count": [3]})})
    approval = ApprovingHandler()
    resolver = FakeHeaderResolver([HeaderMapping("By", "notAField")])
    pipe = _pipeline(wb, approval, resolver)

    unresolved = pipe._reconcile_headers()

    assert {"sheet": "Observation", "header": "By", "samples": ["u1"]} in unresolved
    assert "By" in wb.sheets()["Observation"].columns  # not renamed


from amplify_excel_migrator.agent.pipeline import fk_workbook_column
from amplify_excel_migrator.agent.resolvers.fk import FkResolution
from amplify_excel_migrator.migration.models import (
    FieldError,
    MigrationPlan,
    NewRecordShape,
    RecordFailure,
    SheetPlan,
)


class FakeOrchestrator:
    """Returns scripted plans in order; records execute() calls."""

    def __init__(self, plans, names=None, shapes=None, create_error=None):
        self._plans = list(plans)
        self._names = names or {}
        self._shapes = shapes or {}
        self._create_error = create_error
        self.executed = []
        self.created = []

    def lookup_names(self, model):
        return self._names.get(model, {})

    def new_record_shape(self, model):
        return self._shapes.get(model)

    def create_record(self, model, data):
        self.created.append((model, data))
        return self._create_error

    def build_plan(self):
        return self._plans.pop(0) if len(self._plans) > 1 else self._plans[0]

    def record_names(self, related_model):
        return self._names.get(related_model, {})

    def execute(self, plan, selected_sheets=None):
        self.executed.append(selected_sheets)
        raise AssertionError("execute not expected in these tests")


class FakeFkResolver:
    def __init__(self, resolutions):
        self._resolutions = list(resolutions)
        self.calls = 0

    def resolve(self, sheet_name, column, bad_value, closest_existing):
        self.calls += 1
        return self._resolutions.pop(0)


class ApprovingValueHandler(ApprovingHandler):
    def __init__(self):
        super().__init__()
        self.seen_value_mapping_proposals = []

    def review_value_mappings(self, proposal):
        self.seen_value_mapping_proposals.append(proposal)
        return ApprovalResult(approved_ids=[m.id for m in proposal.mappings], rejected_ids=[])

    def answer(self, question, choices=None):
        return ""


def _pick_question(value, column="reporter", rows=1, sheet="Observation"):
    return (
        f"Sheet '{sheet}': '{value}' in '{column}' ({rows} row(s)) matches no record. "
        "Pick the one it means, type a name, or leave blank to skip."
    )


def _fk_failure(column, value, candidates):
    fe = FieldError(column=column, value=value, kind="fk_not_found", message="x", closest_existing=candidates)
    return RecordFailure(primary_field="k", primary_field_value=1, error="e", original_row={}, field_errors=[fe])


def _plan(sheet_name, failures):
    return MigrationPlan(
        sheets=[
            SheetPlan(
                sheet_name=sheet_name,
                status="ready",
                skip_reason=None,
                total_rows=1,
                record_count=0,
                records=[],
                parsing_failures=failures,
                parsed_model_structure={"fields": []},
                row_dict_by_primary={},
            )
        ]
    )


def test_fk_workbook_column_prefers_id_suffix():
    df = pd.DataFrame({"reporterId": ["דודו"], "count": [1]})
    assert fk_workbook_column(df, "reporter", "דודו") == "reporterId"


def test_fk_workbook_column_falls_back_to_value_scan():
    df = pd.DataFrame({"who": ["דודו"], "count": [1]})
    assert fk_workbook_column(df, "reporter", "דודו") == "who"


def test_resolve_loop_maps_fk_group():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"reporterId": ["Drorr"], "count": [1]})})
    candidates = [{"name": "Dror Gilat", "id": "id-1", "score": 0.7}]
    clean = _plan("Observation", [])
    orch = FakeOrchestrator([_plan("Observation", [_fk_failure("reporter", "Drorr", candidates)]), clean])
    approval = ApprovingValueHandler()
    fk = FakeFkResolver([FkResolution("map", "Dror Gilat")])
    pipe = PreparationPipeline(None, orch, wb, approval, _schema_provider, lambda e: None, None, fk)
    pipe._needs_create, pipe._needs_human = [], []

    pipe._resolve_failures()

    assert wb.sheets()["Observation"]["reporterId"].tolist() == ["Dror Gilat"]
    assert len(approval.seen_value_mapping_proposals) == 1


def _no_output_pipeline(orch, resolutions, events=None, values=("Drorr",)):
    wb = WorkbookEditor({"Observation": pd.DataFrame({"reporterId": list(values), "count": [1] * len(values)})})
    approval = ApprovingValueHandler()
    fk = FakeFkResolver(resolutions)
    sink = events.append if events is not None else lambda e: None
    pipe = PreparationPipeline(None, orch, wb, approval, _schema_provider, sink, None, fk)
    pipe._needs_create, pipe._needs_human = [], []
    return pipe, wb, approval, fk


_DROR = [{"name": "Dror Gilat", "id": "id-1", "score": 0.7}]
_DRORR_NEEDS_HUMAN = [
    {"sheet": "Observation", "column": "reporter", "value": "Drorr", "rows": 1, "question": _pick_question("Drorr")}
]


def test_fk_resolver_without_output_is_left_for_a_human():
    orch = FakeOrchestrator([_plan("Observation", [_fk_failure("reporter", "Drorr", _DROR)])])
    pipe, wb, approval, _ = _no_output_pipeline(orch, [None])

    pipe._resolve_failures()

    assert pipe._needs_human == _DRORR_NEEDS_HUMAN
    assert pipe._needs_create == []
    assert approval.seen_value_mapping_proposals == []
    assert wb.sheets()["Observation"]["reporterId"].tolist() == ["Drorr"]


def test_fk_records_carry_the_row_count():
    failures = [_fk_failure("reporter", "Drorr", _DROR) for _ in range(3)]
    orch = FakeOrchestrator([_plan("Observation", failures)])
    pipe, _, _, _ = _no_output_pipeline(orch, [None], values=("Drorr",))

    pipe._resolve_failures()

    assert pipe._needs_human == [{**_DRORR_NEEDS_HUMAN[0], "rows": 3, "question": _pick_question("Drorr", rows=3)}]


def test_create_verdict_record_carries_rows():
    orch = FakeOrchestrator([_plan("Observation", [_fk_failure("reporter", "Drorr", _DROR)] * 2)])
    pipe, _, _, _ = _no_output_pipeline(orch, [FkResolution("create", None)])

    pipe._resolve_failures()

    assert pipe._needs_create == [{**_DRORR_NEEDS_HUMAN[0], "rows": 2, "question": _pick_question("Drorr", rows=2)}]


def test_fk_no_output_event_keeps_the_no_output_action():
    events = []
    orch = FakeOrchestrator([_plan("Observation", [_fk_failure("reporter", "Drorr", _DROR)])])
    pipe, _, _, _ = _no_output_pipeline(orch, [None], events)

    pipe._resolve_failures()

    payload = next(e.payload for e in events if e.kind == "fk_resolution")
    assert payload["action"] == "no_output"
    assert payload["to_value"] is None


def test_fk_no_output_is_recorded_once_across_rounds():
    drorr = _fk_failure("reporter", "Drorr", _DROR)
    other = _fk_failure("reporter", "Dror G", _DROR)
    # Mapping the second value is progress, so a second round runs with "Drorr" still failing.
    orch = FakeOrchestrator([_plan("Observation", [drorr, other]), _plan("Observation", [drorr])])
    resolutions = [None, FkResolution("map", "Dror Gilat")]
    pipe, _, _, fk = _no_output_pipeline(orch, resolutions, values=("Drorr", "Dror G"))

    pipe._resolve_failures()

    assert fk.calls == 2  # one per distinct value; "Drorr" is not asked again
    assert pipe._needs_human == _DRORR_NEEDS_HUMAN


def test_resolve_loop_records_create_and_stops():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"reporterId": ["New Person"], "count": [1]})})
    candidates = [{"name": "Dror Gilat", "id": "id-1", "score": 0.3}]
    failing = _plan("Observation", [_fk_failure("reporter", "New Person", candidates)])
    orch = FakeOrchestrator([failing])  # same plan every round → stall guard must stop it
    approval = ApprovingValueHandler()
    fk = FakeFkResolver([FkResolution("create", None), FkResolution("create", None)])
    pipe = PreparationPipeline(None, orch, wb, approval, _schema_provider, lambda e: None, None, fk)
    pipe._needs_create, pipe._needs_human = [], []

    pipe._resolve_failures()

    assert pipe._needs_create == [
        {
            "sheet": "Observation",
            "column": "reporter",
            "value": "New Person",
            "rows": 1,
            "question": _pick_question("New Person"),
        }
    ]
    assert fk.calls == 1  # stopped after the zero-progress round; no duplicate recording


from amplify_excel_migrator.migration.models import MigrationResult, SheetResult


class UploadingOrchestrator:
    def __init__(self, plans, total_success):
        self._plans = list(plans)
        self._total_success = total_success
        self.executed_selected = None

    def build_plan(self):
        return self._plans.pop(0) if len(self._plans) > 1 else self._plans[0]

    def record_names(self, related_model):
        return {}

    def execute(self, plan, selected_sheets=None):
        self.executed_selected = selected_sheets
        return MigrationResult(
            sheets=[SheetResult(sheet_name="Observation", success_count=self._total_success, failures=[])],
            total_success=self._total_success,
        )


class FullHandler(ApprovingValueHandler):
    def review_upload(self, ready):
        return set(ready)


def test_run_end_to_end_uploads_when_clean():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"byUserId": ["u1"], "count": [1]})})
    clean = _plan("Observation", [])
    clean.sheets[0].record_count = 1
    orch = UploadingOrchestrator([clean], total_success=1)
    approval = FullHandler()
    pipe = PreparationPipeline(
        None,
        orch,
        wb,
        approval,
        _schema_provider,
        lambda e: None,
        FakeHeaderResolver([]),
        FakeFkResolver([]),
    )

    report = pipe.run()

    assert report.final_clean is True
    assert report.uploaded == 1
    assert orch.executed_selected == {"Observation"}


def test_reconcile_emits_header_resolution_event():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"By": ["u1"], "count": [3]})})
    approval = ApprovingHandler()
    resolver = FakeHeaderResolver([HeaderMapping("By", "byUserId")])
    events = []
    pipe = PreparationPipeline(
        provider=None,
        orchestrator=None,
        workbook=wb,
        approval_handler=approval,
        schema_provider=_schema_provider,
        event_sink=events.append,
        header_resolver=resolver,
        fk_resolver=None,
    )

    pipe._reconcile_headers()

    header_events = [e for e in events if e.kind == "header_resolution"]
    assert len(header_events) == 1
    assert header_events[0].payload["sheet"] == "Observation"
    assert header_events[0].payload["mappings"] == [{"header": "By", "field": "byUserId"}]


def test_resolve_loop_emits_fk_resolution_event():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"reporterId": ["Drorr"], "count": [1]})})
    candidates = [{"name": "Dror Gilat", "id": "id-1", "score": 0.7}]
    clean = _plan("Observation", [])
    orch = FakeOrchestrator([_plan("Observation", [_fk_failure("reporter", "Drorr", candidates)]), clean])
    approval = ApprovingValueHandler()
    fk = FakeFkResolver([FkResolution("map", "Dror Gilat")])
    events = []
    pipe = PreparationPipeline(None, orch, wb, approval, _schema_provider, events.append, None, fk)
    pipe._needs_create, pipe._needs_human = [], []

    pipe._resolve_failures()

    fk_events = [e for e in events if e.kind == "fk_resolution"]
    assert len(fk_events) == 1
    assert fk_events[0].payload["action"] == "map"
    assert fk_events[0].payload["to_value"] == "Dror Gilat"
    assert fk_events[0].payload["column"] == "reporter"
    assert fk_events[0].payload["value"] == "Drorr"


def test_same_row_count_with_changed_failures_keeps_resolving():
    # Round 1's fix turns one failure into another on the same row: the count holds at 1 but the
    # failure changed, so the FK resolver must get a turn at the new one.
    wb = WorkbookEditor({"Observation": pd.DataFrame({"reporterId": ["Drorr", "Gilat D"], "count": [1, 1]})})
    candidates = [{"name": "Dror Gilat", "id": "id-1", "score": 0.7}]
    orch = FakeOrchestrator(
        [
            _plan("Observation", [_fk_failure("reporter", "Drorr", candidates)]),
            _plan("Observation", [_fk_failure("reporter", "Gilat D", candidates)]),
            _plan("Observation", []),
        ]
    )
    approval = ApprovingValueHandler()
    fk = FakeFkResolver([FkResolution("map", "Dror Gilat"), FkResolution("map", "Dror Gilat")])
    pipe = PreparationPipeline(None, orch, wb, approval, _schema_provider, lambda e: None, None, fk)
    pipe._needs_create, pipe._needs_human = [], []

    pipe._resolve_failures()

    assert fk.calls == 2
    assert wb.sheets()["Observation"]["reporterId"].tolist() == ["Dror Gilat", "Dror Gilat"]


def test_unchanged_failures_stop_the_loop_even_after_an_applied_fix():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"reporterId": ["Drorr"], "count": [1]})})
    candidates = [{"name": "Dror Gilat", "id": "id-1", "score": 0.7}]
    orch = FakeOrchestrator([_plan("Observation", [_fk_failure("reporter", "Drorr", candidates)])])
    approval = ApprovingValueHandler()
    fk = FakeFkResolver([FkResolution("map", "Dror Gilat")])  # a 2nd call would IndexError
    pipe = PreparationPipeline(None, orch, wb, approval, _schema_provider, lambda e: None, None, fk)
    pipe._needs_create, pipe._needs_human = [], []

    pipe._resolve_failures()

    assert fk.calls == 1


from amplify_excel_migrator.agent.pipeline import field_for_failure_column, workbook_column_for
from amplify_excel_migrator.agent.resolvers.missing_required import MissingRequiredResolution

MISSING_FIELDS = [
    {"name": "code", "type": "String", "is_required": True, "is_id": False},
    {"name": "count", "type": "Int", "is_required": True, "is_id": False},
    {"name": "groupId", "type": "ID", "is_required": True, "is_id": True, "related_model": "Group"},
]


def _missing_schema_provider(model=None):
    return {"fields": MISSING_FIELDS}


def _missing_failure(column):
    fe = FieldError(column=column, value=None, kind="missing_required", message=f"Required field '{column}' is missing")
    return RecordFailure(primary_field="code", primary_field_value="a", error="e", original_row={}, field_errors=[fe])


class FakeMissingRequiredResolver:
    def __init__(self, by_field):
        self._by_field = by_field
        self.calls = []

    def resolve(self, sheet_name, field, samples):
        self.calls.append((sheet_name, field, samples))
        return self._by_field.get(field["name"])


class AnsweringHandler:
    def __init__(self, answers=(), approve=lambda mapping: True):
        self._answers = list(answers)
        self._approve = approve
        self.seen_value_mapping_proposals = []
        self.seen_questions = []
        self.seen_choices = []

    def review_value_mappings(self, proposal):
        self.seen_value_mapping_proposals.append(proposal)
        return ApprovalResult(
            approved_ids=[m.id for m in proposal.mappings if self._approve(m)],
            rejected_ids=[m.id for m in proposal.mappings if not self._approve(m)],
        )

    def answer(self, question, choices=None):
        self.seen_choices.append(choices)
        self.seen_questions.append(question)
        return self._answers.pop(0)

    def review_upload(self, ready):
        return set(ready)


def _missing_pipeline(wb, orch, approval, resolver, events=None, fk_resolver=None):
    pipe = PreparationPipeline(
        provider=None,
        orchestrator=orch,
        workbook=wb,
        approval_handler=approval,
        schema_provider=_missing_schema_provider,
        event_sink=events.append if events is not None else (lambda e: None),
        header_resolver=None,
        fk_resolver=fk_resolver,
        missing_required_resolver=resolver,
    )
    pipe._needs_create, pipe._needs_human, pipe._needs_value = [], [], []
    return pipe


def test_field_for_failure_column_maps_id_stripped_name_to_fk_field():
    assert field_for_failure_column("group", MISSING_FIELDS)["name"] == "groupId"
    assert field_for_failure_column("groupId", MISSING_FIELDS)["name"] == "groupId"
    assert field_for_failure_column("count", MISSING_FIELDS)["name"] == "count"


def test_field_for_failure_column_needs_is_id_for_the_id_suffix_match():
    fields = [{"name": "codeId", "type": "String", "is_required": True, "is_id": False}]
    assert field_for_failure_column("code", fields) is None
    assert field_for_failure_column("nothing", MISSING_FIELDS) is None


def test_workbook_column_for_matches_camel_cased_header():
    df = pd.DataFrame({"Code": ["a"], "Count": [1]})
    assert workbook_column_for(df, "count") == "Count"
    assert workbook_column_for(df, "group") is None


def test_default_fills_blank_cells_of_existing_column():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"code": ["a", "b"], "Count": [3, None]})})
    orch = FakeOrchestrator([_plan("Observation", [_missing_failure("count")]), _plan("Observation", [])])
    approval = AnsweringHandler()
    resolver = FakeMissingRequiredResolver({"count": MissingRequiredResolution("default", 1)})

    _missing_pipeline(wb, orch, approval, resolver)._resolve_failures()

    assert wb.sheets()["Observation"]["Count"].tolist() == [3, 1]
    (proposal,) = approval.seen_value_mapping_proposals
    assert [(m.column, m.from_value, m.to_value) for m in proposal.mappings] == [("Count", None, 1)]
    assert approval.seen_questions == []


def test_resolver_sees_the_schema_field_and_sample_rows_without_blanks():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"code": ["a"], "Count": [None]})})
    orch = FakeOrchestrator([_plan("Observation", [_missing_failure("count")]), _plan("Observation", [])])
    resolver = FakeMissingRequiredResolver({"count": MissingRequiredResolution("default", 1)})

    _missing_pipeline(wb, orch, AnsweringHandler(), resolver)._resolve_failures()

    ((sheet_name, schema_field, samples),) = resolver.calls
    assert sheet_name == "Observation"
    assert schema_field == {"name": "count", "type": "Int", "required": True, "is_id": False}
    assert samples == [{"code": "a"}]


def test_fk_without_column_asks_human_and_adds_the_column():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"code": ["a", "b"]})})
    orch = FakeOrchestrator([_plan("Observation", [_missing_failure("group")]), _plan("Observation", [])])
    approval = AnsweringHandler(answers=[" Sharks "])
    resolver = FakeMissingRequiredResolver({"groupId": MissingRequiredResolution("ask_human", None)})

    _missing_pipeline(wb, orch, approval, resolver)._resolve_failures()

    assert wb.sheets()["Observation"]["group"].tolist() == ["Sharks", "Sharks"]
    (question,) = approval.seen_questions
    assert "required field 'groupId'" in question
    assert "Group" in question
    assert approval.seen_value_mapping_proposals == []  # the human's own answer needs no second approval


def test_human_answer_fills_blanks_in_existing_column():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"code": ["a", "b"], "Group": ["Rays", None]})})
    orch = FakeOrchestrator([_plan("Observation", [_missing_failure("group")]), _plan("Observation", [])])
    approval = AnsweringHandler(answers=["Sharks"])
    resolver = FakeMissingRequiredResolver({"groupId": MissingRequiredResolution("ask_human", None)})

    _missing_pipeline(wb, orch, approval, resolver)._resolve_failures()

    assert wb.sheets()["Observation"]["Group"].tolist() == ["Rays", "Sharks"]


def test_rejected_default_is_recorded_and_not_applied():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"code": ["a"], "Count": [None]})})
    orch = FakeOrchestrator([_plan("Observation", [_missing_failure("count")])])
    approval = AnsweringHandler(approve=lambda mapping: False)
    resolver = FakeMissingRequiredResolver({"count": MissingRequiredResolution("default", 0)})
    pipe = _missing_pipeline(wb, orch, approval, resolver)

    pipe._resolve_failures()

    assert pd.isna(wb.sheets()["Observation"]["Count"].iloc[0])
    assert pipe._needs_value == [
        {
            "sheet": "Observation",
            "column": "count",
            "value": None,
            "rows": 1,
            "reason": "default rejected",
            "question": None,
        }
    ]


def test_resolver_without_output_is_recorded():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"code": ["a"], "Count": [None]})})
    orch = FakeOrchestrator([_plan("Observation", [_missing_failure("count")])])
    approval = AnsweringHandler()
    pipe = _missing_pipeline(wb, orch, approval, FakeMissingRequiredResolver({}))

    pipe._resolve_failures()

    assert pipe._needs_value == [
        {
            "sheet": "Observation",
            "column": "count",
            "value": None,
            "rows": 1,
            "reason": "resolver produced no output",
            "question": None,
        }
    ]
    assert approval.seen_questions == [] and approval.seen_value_mapping_proposals == []


def test_blank_human_answer_is_recorded_not_filled():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"code": ["a"]})})
    orch = FakeOrchestrator([_plan("Observation", [_missing_failure("group")])])
    approval = AnsweringHandler(answers=["   "])
    resolver = FakeMissingRequiredResolver({"groupId": MissingRequiredResolution("ask_human", None)})
    pipe = _missing_pipeline(wb, orch, approval, resolver)

    pipe._resolve_failures()

    assert "group" not in wb.sheets()["Observation"].columns
    assert pipe._needs_value == [
        {
            "sheet": "Observation",
            "column": "group",
            "value": None,
            "rows": 1,
            "reason": "no answer given",
            "question": approval.seen_questions[0],
        }
    ]


def test_unknown_field_is_recorded_without_calling_the_resolver():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"code": ["a"]})})
    orch = FakeOrchestrator([_plan("Observation", [_missing_failure("mystery")])])
    resolver = FakeMissingRequiredResolver({})
    pipe = _missing_pipeline(wb, orch, AnsweringHandler(), resolver)

    pipe._resolve_failures()

    assert resolver.calls == []
    assert pipe._needs_value == [
        {
            "sheet": "Observation",
            "column": "mystery",
            "rows": 1,
            "reason": "no schema field matches this column",
            "question": None,
        }
    ]


def test_missing_required_resolution_and_human_answer_events_are_emitted():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"code": ["a"]})})
    orch = FakeOrchestrator([_plan("Observation", [_missing_failure("group")]), _plan("Observation", [])])
    resolver = FakeMissingRequiredResolver({"groupId": MissingRequiredResolution("ask_human", None)})
    events = []

    _missing_pipeline(wb, orch, AnsweringHandler(answers=["Sharks"]), resolver, events)._resolve_failures()

    (resolution,) = [e.payload for e in events if e.kind == "missing_required_resolution"]
    assert resolution == {
        "sheet": "Observation",
        "column": "group",
        "field": "groupId",
        "action": "ask_human",
        "value": None,
    }
    (answer,) = [e.payload for e in events if e.kind == "human_answer"]
    assert answer["column"] == "group" and answer["answer"] == "Sharks"
    assert "required field 'groupId'" in answer["question"]


def test_missing_field_is_attempted_once_across_rounds():
    # Round 1 rejects the count default but maps an FK, so the loop runs again. The count failure is
    # still there; asking the resolver again would only repeat the rejected proposal.
    wb = WorkbookEditor(
        {"Observation": pd.DataFrame({"code": ["a", "b"], "Count": [None, 1], "reporterId": ["x", "Drorr"]})}
    )
    candidates = [{"name": "Dror Gilat", "id": "id-1", "score": 0.7}]
    orch = FakeOrchestrator(
        [
            _plan("Observation", [_missing_failure("count"), _fk_failure("reporter", "Drorr", candidates)]),
            _plan("Observation", [_missing_failure("count")]),
        ]
    )
    approval = AnsweringHandler(approve=lambda mapping: mapping.from_value is not None)
    resolver = FakeMissingRequiredResolver({"count": MissingRequiredResolution("default", 0)})
    fk = FakeFkResolver([FkResolution("map", "Dror Gilat")])
    pipe = _missing_pipeline(wb, orch, approval, resolver, fk_resolver=fk)

    pipe._resolve_failures()

    assert len(resolver.calls) == 1
    assert wb.sheets()["Observation"]["reporterId"].tolist() == ["x", "Dror Gilat"]
    assert pipe._needs_value == [
        {
            "sheet": "Observation",
            "column": "count",
            "value": None,
            "rows": 1,
            "reason": "default rejected",
            "question": None,
        }
    ]


def test_missing_required_is_left_alone_without_a_resolver():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"code": ["a"], "Count": [None]})})
    orch = FakeOrchestrator([_plan("Observation", [_missing_failure("count")])])
    pipe = _missing_pipeline(wb, orch, AnsweringHandler(), resolver=None)

    pipe._resolve_failures()

    assert pipe._needs_value == []
    assert pd.isna(wb.sheets()["Observation"]["Count"].iloc[0])


def test_run_reports_needs_value_and_keeps_the_group_in_remaining():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"code": ["a"], "count": [None]})})
    orch = FakeOrchestrator([_plan("Observation", [_missing_failure("count")])])
    pipe = PreparationPipeline(
        None,
        orch,
        wb,
        AnsweringHandler(),
        _missing_schema_provider,
        lambda e: None,
        FakeHeaderResolver([]),
        FakeFkResolver([]),
        missing_required_resolver=FakeMissingRequiredResolver({}),
    )

    report = pipe.run()

    assert report.needs_value == [
        {
            "sheet": "Observation",
            "column": "count",
            "value": None,
            "rows": 1,
            "reason": "resolver produced no output",
            "question": None,
        }
    ]
    assert [(g["column"], g["kind"]) for g in report.remaining_groups] == [("count", "missing_required")]


def test_rejected_fk_mapping_is_proposed_once_across_rounds():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"code": ["a"], "Count": [None], "reporterId": ["Drorr"]})})
    candidates = [{"name": "Dror Gilat", "id": "id-1", "score": 0.7}]
    orch = FakeOrchestrator(
        [
            _plan("Observation", [_missing_failure("count"), _fk_failure("reporter", "Drorr", candidates)]),
            _plan("Observation", [_fk_failure("reporter", "Drorr", candidates)]),
        ]
    )
    approval = AnsweringHandler(answers=[""], approve=lambda mapping: mapping.from_value is None)
    resolver = FakeMissingRequiredResolver({"count": MissingRequiredResolution("default", 1)})
    fk = FakeFkResolver([FkResolution("map", "Dror Gilat")] * 2)
    pipe = _missing_pipeline(wb, orch, approval, resolver, fk_resolver=fk)

    pipe._resolve_failures()

    assert fk.calls == 1
    fk_proposals = [p for p in approval.seen_value_mapping_proposals if p.mappings[0].from_value == "Drorr"]
    assert len(fk_proposals) == 1
    assert pipe._needs_human == [
        {"sheet": "Observation", "column": "reporter", "value": "Drorr", "rows": 1, "question": _pick_question("Drorr")}
    ]


def test_default_for_a_required_fk_is_replaced_by_a_question():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"code": ["a", "b"]})})
    orch = FakeOrchestrator([_plan("Observation", [_missing_failure("group")]), _plan("Observation", [])])
    approval = AnsweringHandler(answers=["Sharks"])
    resolver = FakeMissingRequiredResolver({"groupId": MissingRequiredResolution("default", "Sharks")})

    pipe = _missing_pipeline(wb, orch, approval, resolver)
    pipe._resolve_failures()

    assert len(approval.seen_questions) == 1
    assert approval.seen_value_mapping_proposals == []
    assert wb.sheets()["Observation"]["group"].tolist() == ["Sharks", "Sharks"]


def test_no_resolver_output_for_a_required_fk_still_asks_the_human():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"code": ["a", "b"]})})
    orch = FakeOrchestrator([_plan("Observation", [_missing_failure("group")]), _plan("Observation", [])])
    approval = AnsweringHandler(answers=["Sharks"])

    pipe = _missing_pipeline(wb, orch, approval, FakeMissingRequiredResolver({}))
    pipe._resolve_failures()

    assert len(approval.seen_questions) == 1
    assert pipe._needs_value == []
    assert wb.sheets()["Observation"]["group"].tolist() == ["Sharks", "Sharks"]


from amplify_excel_migrator.agent.resolvers.value import ValueResolution, ValueResolver


def _vf(name, type_, **kw):
    return {
        "name": name,
        "type": type_,
        "is_required": False,
        "is_list": False,
        "is_scalar": True,
        "is_id": False,
        "is_enum": False,
        "is_custom_type": False,
        "inline_enum_values": [],
        **kw,
    }


VALUE_FIELDS = [
    _vf("temperature", "Float"),
    _vf("depth", "Float"),
    _vf("count", "Int"),
    _vf("individualGroups", "IndividualGroup", is_custom_type=True, is_list=True, is_scalar=False),
]
IG_FIELDS = [_vf("width", "Float"), _vf("count", "Int")]


def _value_schema_provider(model=None):
    return {"fields": IG_FIELDS if model == "IndividualGroup" else VALUE_FIELDS}


def _parse_failure(*pairs):
    errors = [FieldError(column=c, value=v, kind="parse", message="bad") for c, v in pairs]
    return RecordFailure(primary_field="code", primary_field_value="a", error="e", original_row={}, field_errors=errors)


class FakeValueResolver:
    def __init__(self, by_value):
        self._by_value, self.calls, self.in_use_seen = by_value, [], []

    def resolve(self, sheet_name, field, bad_value, rows, in_use=None):
        self.calls.append((field, bad_value, rows))
        self.in_use_seen.append(in_use)
        return self._by_value.get(bad_value)


def _value_pipeline(wb, orch, approval, resolver, events=None, max_failure_groups=50, **settings):
    pipe = PreparationPipeline(
        None,
        orch,
        wb,
        approval,
        _value_schema_provider,
        events.append if events is not None else (lambda e: None),
        None,
        None,
        value_resolver=resolver,
        max_failure_groups=max_failure_groups,
        **settings,
    )
    pipe._needs_create, pipe._needs_human, pipe._needs_value = [], [], []
    return pipe


def _ask():
    return ValueResolution("ask_human", None)


def _fix(value):
    return ValueResolution("map", value)


def _failing_then_clean(*failures):
    return FakeOrchestrator([_plan("Observation", list(failures)), _plan("Observation", [])])


def _column(wb, name):
    return wb.sheets()["Observation"][name].tolist()


PLATFORM_FIELD = _vf(
    "mediaPlatfrom",
    "ObservationMediaPlatfrom",
    is_enum=True,
    inline_enum_values=["FACEBOOK", "FB_SHARKS_GROUP", "FB_PM"],
)
PLATFORM_CELLS = ["FB sharks group"] * 3 + ["FB PM"] * 2 + ["FB"] + ["junk"] * 4 + [None]


def _platform_frame(cells=PLATFORM_CELLS):
    return pd.DataFrame({"mediaPlatfrom": cells})


def test_enum_in_use_lists_cells_that_parse_with_their_counts():
    in_use = enum_in_use(_platform_frame(), "mediaPlatfrom", PLATFORM_FIELD, FieldParser())

    assert in_use == [("FB sharks group", "FB_SHARKS_GROUP", 3), ("FB PM", "FB_PM", 2)]


def test_enum_in_use_skips_cells_that_already_are_an_allowed_value():
    cells = ["FACEBOOK"] * 9 + ["FB PM"] * 2 + ["FB"]

    in_use = enum_in_use(_platform_frame(cells), "mediaPlatfrom", PLATFORM_FIELD, FieldParser())

    assert in_use == [("FB PM", "FB_PM", 2)]


def test_enum_in_use_is_limited_to_the_most_frequent():
    field = {**PLATFORM_FIELD, "inline_enum_values": [f"V_{i}" for i in range(5)] + ["OTHER"]}
    cells = [f"v {i}" for i in range(5) for _ in range(i + 1)]

    in_use = enum_in_use(_platform_frame(cells), "mediaPlatfrom", field, FieldParser(), limit=2)

    assert in_use == [("v 4", "V_4", 5), ("v 3", "V_3", 4)]


@pytest.mark.parametrize(
    "field",
    [
        {**PLATFORM_FIELD, "is_enum": False},
        {**PLATFORM_FIELD, "in_groups": True},
        {**PLATFORM_FIELD, "inline_enum_values": []},
    ],
)
def test_enum_in_use_is_empty_for_non_enum_and_grouped_fields(field):
    assert enum_in_use(_platform_frame(), "mediaPlatfrom", field, FieldParser()) == []


@pytest.mark.parametrize("cells", [["FB"] * 3 + ["junk"] * 2, ["FB"] * 3, ["junk", None]])
def test_enum_in_use_is_empty_when_no_other_cell_parses(cells):
    assert enum_in_use(_platform_frame(cells), "mediaPlatfrom", PLATFORM_FIELD, FieldParser()) == []


def _enum_value_pipeline(resolver, work_ahead):
    wb = WorkbookEditor({"Observation": _platform_frame(["FB", "FB sharks group", "FB sharks group", "FB PM"])})
    orch = _failing_then_clean(_parse_failure(("mediaPlatfrom", "FB")))
    pipe = _value_pipeline(wb, orch, AnsweringHandler(), resolver)
    pipe.schema_provider = lambda model=None: {"fields": [PLATFORM_FIELD]}
    if work_ahead:
        pipe._work_ahead = WorkAhead(1)
    return pipe


@pytest.mark.parametrize("work_ahead", [False, True])
def test_pipeline_passes_the_evidence_to_the_resolver(work_ahead):
    resolver = FakeValueResolver({"FB": _fix("FACEBOOK")})
    pipe = _enum_value_pipeline(resolver, work_ahead)
    try:
        pipe._resolve_failures()
    finally:
        if pipe._work_ahead:
            pipe._work_ahead.close()

    assert resolver.in_use_seen == [[("FB sharks group", "FB_SHARKS_GROUP", 2), ("FB PM", "FB_PM", 1)]]


def test_parse_group_map_is_approved_and_applied():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"Temperature": ["23-26°", 20]})})
    approval = AnsweringHandler()
    resolver = FakeValueResolver({"23-26°": _fix("23-26")})
    pipe = _value_pipeline(wb, _failing_then_clean(_parse_failure(("temperature", "23-26°"))), approval, resolver)

    pipe._resolve_failures()

    assert _column(wb, "Temperature")[0] == "23-26"
    assert "Replace '23-26°' with '23-26'" in approval.seen_value_mapping_proposals[0].summary
    assert approval.seen_questions == []


def test_rejected_map_asks_the_human_and_writes_the_answer():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"Temperature": ["23-26°", 20]})})
    approval = AnsweringHandler(answers=["24"], approve=lambda m: False)
    resolver = FakeValueResolver({"23-26°": _fix("23-26")})
    pipe = _value_pipeline(wb, _failing_then_clean(_parse_failure(("temperature", "23-26°"))), approval, resolver)

    pipe._resolve_failures()

    assert _column(wb, "Temperature")[0] == "24"
    assert len(approval.seen_questions) == 1 and "'temperature'" in approval.seen_questions[0]


def test_ask_human_answer_is_written_without_a_second_approval():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"Depth": ["Shallow"]})})
    approval = AnsweringHandler(answers=["3"])
    resolver = FakeValueResolver({"Shallow": _ask()})
    pipe = _value_pipeline(wb, _failing_then_clean(_parse_failure(("depth", "Shallow"))), approval, resolver)

    pipe._resolve_failures()

    assert _column(wb, "Depth") == ["3"]
    assert approval.seen_value_mapping_proposals == []


def test_no_resolver_output_asks_the_human():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"Depth": ["Shallow"]})})
    approval = AnsweringHandler(answers=["3"])
    resolver = FakeValueResolver({})
    pipe = _value_pipeline(wb, _failing_then_clean(_parse_failure(("depth", "Shallow"))), approval, resolver)

    pipe._resolve_failures()

    assert _column(wb, "Depth") == ["3"]
    assert len(resolver.calls) == 1


def test_unanswered_question_is_recorded_with_its_text():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"Depth": ["Shallow", "Shallow"]})})
    approval = AnsweringHandler(answers=[""])
    resolver = FakeValueResolver({"Shallow": _ask()})
    failures = [_parse_failure(("depth", "Shallow")), _parse_failure(("depth", "Shallow"))]
    pipe = _value_pipeline(wb, FakeOrchestrator([_plan("Observation", failures)]), approval, resolver)

    pipe._resolve_failures()

    (record,) = pipe._needs_value
    assert record["reason"] == "no answer given"
    assert record["rows"] == 2
    assert record["value"] == "Shallow"
    assert record["question"] == approval.seen_questions[0]


def test_record_without_a_question_says_so():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"Depth": ["Shallow"]})})
    pipe = _value_pipeline(
        wb,
        FakeOrchestrator([_plan("Observation", [_parse_failure(("nope", "Shallow"))])]),
        AnsweringHandler(),
        FakeValueResolver({}),
    )

    pipe._resolve_failures()

    assert pipe._needs_value[0]["question"] is None


def test_blank_answer_records_needs_value():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"Depth": ["Shallow"]})})
    approval = AnsweringHandler(answers=[""])
    resolver = FakeValueResolver({"Shallow": _ask()})
    pipe = _value_pipeline(
        wb, FakeOrchestrator([_plan("Observation", [_parse_failure(("depth", "Shallow"))])]), approval, resolver
    )

    pipe._resolve_failures()

    assert pipe._needs_value == [
        {
            "sheet": "Observation",
            "column": "depth",
            "value": "Shallow",
            "rows": 1,
            "reason": "no answer given",
            "question": approval.seen_questions[0],
        }
    ]
    assert _column(wb, "Depth") == ["Shallow"]


def test_sub_field_fix_goes_to_the_bare_column():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"Width": ["25/40"]})})
    resolver = FakeValueResolver({"25/40": _fix("25-40")})
    failure = _parse_failure(("individualGroups.width", "25/40"))
    pipe = _value_pipeline(wb, _failing_then_clean(failure), AnsweringHandler(), resolver)

    pipe._resolve_failures()

    assert _column(wb, "Width") == ["25-40"]
    assert "individualGroups.width" not in wb.sheets()["Observation"].columns
    field = resolver.calls[0][0]
    assert field["type"] == "Float" and field["in_groups"] is True and field["name"] == "individualGroups.width"


def test_sub_field_fix_prefers_a_dotted_column_when_present():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"individualGroups.width": ["25/40"], "Width": ["25/40"]})})
    resolver = FakeValueResolver({"25/40": _fix("25-40")})
    failure = _parse_failure(("individualGroups.width", "25/40"))
    pipe = _value_pipeline(wb, _failing_then_clean(failure), AnsweringHandler(), resolver)

    pipe._resolve_failures()

    assert _column(wb, "individualGroups.width") == ["25-40"]
    assert _column(wb, "Width") == ["25/40"]


def test_unknown_field_is_recorded_without_calling_the_resolver():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"Depth": ["x"]})})
    resolver = FakeValueResolver({})
    orch = FakeOrchestrator([_plan("Observation", [_parse_failure(("nonsense", "x"))])])
    pipe = _value_pipeline(wb, orch, AnsweringHandler(), resolver)

    pipe._resolve_failures()

    assert resolver.calls == []
    assert [n["reason"] for n in pipe._needs_value] == ["no schema field matches this column"]


def test_dotted_column_without_a_custom_type_parent_is_recorded():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"Depth": ["x"]})})
    resolver = FakeValueResolver({})
    orch = FakeOrchestrator([_plan("Observation", [_parse_failure(("depth.width", "x"))])])
    pipe = _value_pipeline(wb, orch, AnsweringHandler(), resolver)

    pipe._resolve_failures()

    assert resolver.calls == []
    assert pipe._needs_value[0]["reason"] == "no schema field matches this column"


def test_value_missing_from_the_column_is_recorded_not_raised():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"Depth": ["other"]})})
    resolver = FakeValueResolver({"Shallow": _ask()})
    orch = FakeOrchestrator([_plan("Observation", [_parse_failure(("depth", "Shallow"))])])
    pipe = _value_pipeline(wb, orch, AnsweringHandler(answers=["3"]), resolver)

    pipe._resolve_failures()

    assert pipe._needs_value[0]["reason"] == "value not found in column"
    assert _column(wb, "Depth") == ["other"]


def test_cell_with_surrounding_whitespace_is_fixed():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"Depth": ["Shallow "]})})
    resolver = FakeValueResolver({"Shallow": _ask()})
    pipe = _value_pipeline(
        wb, _failing_then_clean(_parse_failure(("depth", "Shallow"))), AnsweringHandler(answers=["3"]), resolver
    )

    pipe._resolve_failures()

    assert _column(wb, "Depth") == ["3"]


def test_same_cell_failing_under_two_fields_is_resolved_once_as_the_total():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"Count": ["80+"]})})
    resolver = FakeValueResolver({"80+": _fix("80")})
    failure = _parse_failure(("individualGroups.count", "80+"), ("count", "80+"))
    pipe = _value_pipeline(wb, _failing_then_clean(failure), AnsweringHandler(), resolver)

    pipe._resolve_failures()

    assert len(resolver.calls) == 1
    assert resolver.calls[0][0]["name"] == "count" and resolver.calls[0][0]["in_groups"] is False
    assert pipe._needs_value == []
    assert _column(wb, "Count") == ["80"]


def test_value_group_is_attempted_once_across_rounds():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"Depth": ["Shallow"], "Temperature": ["23-26°"]})})
    resolver = FakeValueResolver({"Shallow": _ask(), "23-26°": _fix("23-26")})
    orch = FakeOrchestrator(
        [
            _plan("Observation", [_parse_failure(("depth", "Shallow")), _parse_failure(("temperature", "23-26°"))]),
            _plan("Observation", [_parse_failure(("depth", "Shallow"))]),
        ]
    )
    pipe = _value_pipeline(wb, orch, AnsweringHandler(answers=[""]), resolver)

    pipe._resolve_failures()

    assert [c[1] for c in resolver.calls].count("Shallow") == 1


def test_routing_sees_groups_beyond_max_failure_groups():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"Depth": ["Shallow"], "Temperature": ["hot"]})})
    resolver = FakeValueResolver({"Shallow": _ask(), "hot": _ask()})
    failures = [_parse_failure(("depth", "Shallow")), _parse_failure(("temperature", "hot"))]
    pipe = _value_pipeline(
        wb, _failing_then_clean(*failures), AnsweringHandler(answers=["3", "20"]), resolver, max_failure_groups=1
    )

    pipe._resolve_failures()

    assert len(resolver.calls) == 2


def test_parse_groups_are_left_alone_without_a_value_resolver():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"Depth": ["Shallow"]})})
    approval = AnsweringHandler()
    orch = FakeOrchestrator([_plan("Observation", [_parse_failure(("depth", "Shallow"))])])
    pipe = _value_pipeline(wb, orch, approval, None)

    pipe._resolve_failures()

    assert _column(wb, "Depth") == ["Shallow"]
    assert approval.seen_questions == []


def test_value_resolution_event_is_emitted():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"Temperature": ["23-26°"]})})
    events = []
    resolver = FakeValueResolver({"23-26°": _fix("23-26")})
    orch = _failing_then_clean(_parse_failure(("temperature", "23-26°")))
    pipe = _value_pipeline(wb, orch, AnsweringHandler(), resolver, events=events)

    pipe._resolve_failures()

    (event,) = [e.payload for e in events if e.kind == "value_resolution"]
    assert event["action"] == "map" and event["to_value"] == "23-26"


from amplify_excel_migrator.agent.pipeline import mismatched_columns
from amplify_excel_migrator.schema import FieldParser

import pytest


class RecordingHeaderResolver:
    def __init__(self, mappings):
        self._mappings, self.calls = mappings, []

    def resolve(self, sheet_name, unmatched, candidate_fields, samples, run_all=None):
        self.calls.append((list(unmatched), [f["name"] for f in candidate_fields]))
        return self._mappings


IG_PARENT = _vf("individualGroups", "IndividualGroup", is_custom_type=True, is_list=True, is_scalar=False)
TIME_FIELDS = [
    _vf("time", "AWSTime"),
    _vf(
        "timeSpecifier",
        "ObservationTimeSpecifier",
        is_enum=True,
        is_scalar=False,
        inline_enum_values=["LIGHT", "MORNING", "NIGHT"],
    ),
    _vf("reporterId", "ID", is_id=True),
]


def _header_pipeline(wb, approval, resolver, fields_by_model):
    return PreparationPipeline(
        provider=None,
        orchestrator=None,
        workbook=wb,
        approval_handler=approval,
        schema_provider=lambda model=None: {"fields": fields_by_model[model]},
        event_sink=lambda e: None,
        header_resolver=resolver,
        fk_resolver=None,
    )


def _time_pipeline(df, mappings):
    wb = WorkbookEditor({"Observation": df})
    approval, resolver = ApprovingHandler(), RecordingHeaderResolver(mappings)
    return _header_pipeline(wb, approval, resolver, {"Observation": TIME_FIELDS}), wb, approval, resolver


def test_sub_field_columns_count_as_matched():
    unmatched, uncovered = unmatched_headers(
        ["Stage", "Width", "Mystery"], [IG_PARENT], {"individualGroups": ["stage", "width"]}
    )
    assert unmatched == ["Mystery"]
    assert uncovered == []


def test_dotted_sub_field_column_counts_as_matched():
    unmatched, _ = unmatched_headers(["individualGroups.width"], [IG_PARENT], {"individualGroups": ["stage", "width"]})
    assert unmatched == []


def test_custom_type_field_is_never_a_rename_target():
    _, uncovered = unmatched_headers(["Mystery"], [IG_PARENT, _vf("notes", "String")])
    assert uncovered == ["notes"]


def test_name_match_with_daypart_values_is_offered_for_renaming():
    df = pd.DataFrame({"Time": ["Light", "Morning", "Night"]})
    pipe, wb, approval, resolver = _time_pipeline(df, [HeaderMapping("Time", "timeSpecifier")])

    pipe._reconcile_headers()

    assert "Time" in resolver.calls[0][0]
    assert "timeSpecifier" in resolver.calls[0][1] and "time" in resolver.calls[0][1]
    assert "timeSpecifier" in wb.sheets()["Observation"].columns


def test_clean_name_match_is_not_offered():
    pipe, _, _, resolver = _time_pipeline(pd.DataFrame({"Time": ["14:30", "09:00"]}), [])

    pipe._reconcile_headers()

    assert resolver.calls == []


def test_fk_name_match_is_never_content_checked():
    pipe, _, _, resolver = _time_pipeline(pd.DataFrame({"Reporter": ["Dror Gilat"]}), [])

    pipe._reconcile_headers()

    assert all("Reporter" not in unmatched for unmatched, _ in resolver.calls)


def test_all_empty_name_matched_column_is_not_flagged():
    assert mismatched_columns(pd.DataFrame({"Time": [None, None]}), TIME_FIELDS, FieldParser()) == {}


@pytest.mark.parametrize("target", ["time", None])
def test_mismatched_column_mapped_back_or_to_nothing_is_kept(target):
    df = pd.DataFrame({"Time": ["Light", "Morning", "Night"]})
    pipe, wb, approval, _ = _time_pipeline(df, [HeaderMapping("Time", target)])

    unresolved = pipe._reconcile_headers()

    assert approval.seen_rename_proposals == []
    assert "Time" in wb.sheets()["Observation"].columns
    assert unresolved == []


def test_reconcile_asks_the_schema_for_custom_type_sub_fields():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"Stage": ["Adult"]})})
    resolver = RecordingHeaderResolver([])
    stage = _vf("stage", "IndividualGroupStage", is_enum=True)
    pipe = _header_pipeline(wb, ApprovingHandler(), resolver, {"Observation": [IG_PARENT], "IndividualGroup": [stage]})

    unresolved = pipe._reconcile_headers()

    assert resolver.calls == []
    assert unresolved == []


def _timed_pipeline(wb, orch, recorder, header_resolver=None, fk_resolver=None, approval=None, **settings):
    return PreparationPipeline(
        None,
        orch,
        wb,
        approval or FullHandler(),
        _schema_provider,
        lambda e: None,
        header_resolver or FakeHeaderResolver([]),
        fk_resolver or FakeFkResolver([]),
        timing=recorder,
        **settings,
    )


def _clean_ready_plan():
    plan = _plan("Observation", [])
    plan.sheets[0].record_count = 1
    return plan


def _span_stages(recorder):
    return [r["stage"] for r in recorder.records if r["type"] == "span"]


def test_run_without_timing_is_unchanged():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"byUserId": ["u1"], "count": [1]})})
    pipe = _timed_pipeline(wb, UploadingOrchestrator([_clean_ready_plan()], 1), None)

    report = pipe.run()

    assert report.uploaded == 1


def test_run_with_timing_records_stage_spans():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"byUserId": ["u1"], "count": [1]})})
    recorder = TimingRecorder()
    _timed_pipeline(wb, UploadingOrchestrator([_clean_ready_plan()], 1), recorder).run()

    stages = _span_stages(recorder)
    assert {"headers", "build_plan", "final_build_plan", "approval", "upload"} <= set(stages)


def test_rename_approval_is_nested_under_headers():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"By": ["u1"], "count": [1]})})
    recorder = TimingRecorder()
    resolver = FakeHeaderResolver([HeaderMapping("By", "byUserId")])
    _timed_pipeline(wb, UploadingOrchestrator([_clean_ready_plan()], 1), recorder, header_resolver=resolver).run()

    assert "headers/approval" in _span_stages(recorder)


def test_resolver_stage_spans_wrap_fk_and_its_approval():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"byUserId": ["x"], "count": [1]})})
    plans = [
        _plan("Observation", [_fk_failure("byUserId", "x", [{"name": "u1", "id": "id-u1", "score": 0.7}])]),
        _clean_ready_plan(),
    ]
    recorder = TimingRecorder()
    fk = FakeFkResolver([FkResolution("map", "u1")])
    _timed_pipeline(wb, UploadingOrchestrator(plans, 1), recorder, fk_resolver=fk, review_batch=1).run()

    stages = _span_stages(recorder)
    assert "fk" in stages
    assert "fk/approval" in stages


class RaisingFkResolver:
    def resolve(self, sheet_name, column, bad_value, closest_existing):
        raise RuntimeError("model down")


def test_spans_unwound_when_resolver_raises():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"byUserId": ["x"], "count": [1]})})
    plans = [_plan("Observation", [_fk_failure("byUserId", "x", [{"name": "u1", "id": "id-u1", "score": 0.7}])])]
    recorder = TimingRecorder()
    pipe = _timed_pipeline(wb, FakeOrchestrator(plans), recorder, fk_resolver=RaisingFkResolver())

    with pytest.raises(RuntimeError):
        pipe.run()

    assert recorder.current_stage() == ""


def _run_missing_required(recorder):
    wb = WorkbookEditor({"Observation": pd.DataFrame({"code": ["a"]})})
    orch = FakeOrchestrator([_plan("Observation", [_missing_failure("group")]), _plan("Observation", [])])
    resolver = FakeMissingRequiredResolver({"groupId": MissingRequiredResolution("ask_human", None)})
    events = []
    pipe = _missing_pipeline(wb, orch, AnsweringHandler(answers=["Sharks"]), resolver, events)
    pipe.timing = recorder
    pipe._resolve_failures()
    return [(e.kind, e.payload) for e in events], wb


def test_recorder_does_not_change_events_or_workbook():
    plain_events, plain_wb = _run_missing_required(None)
    timed_events, timed_wb = _run_missing_required(TimingRecorder())

    assert timed_events == plain_events
    assert timed_wb.sheets()["Observation"].equals(plain_wb.sheets()["Observation"])


def test_missing_required_spans_cover_resolver_and_human_answer():
    recorder = TimingRecorder()
    _run_missing_required(recorder)

    stages = _span_stages(recorder)
    assert "missing_required" in stages
    assert "missing_required/approval" in stages


def test_value_resolution_runs_inside_a_value_timing_span():
    recorder = TimingRecorder()
    wb = WorkbookEditor({"Observation": pd.DataFrame({"Depth": ["Shallow"]})})
    pipe = _value_pipeline(
        wb,
        _failing_then_clean(_parse_failure(("depth", "Shallow"))),
        AnsweringHandler(answers=["3"]),
        FakeValueResolver({"Shallow": _ask()}),
    )
    pipe.timing = recorder

    pipe._resolve_failures()

    assert "value" in _span_stages(recorder)
    assert "value/approval" in _span_stages(recorder)


def _keys(payload):
    if isinstance(payload, dict):
        return set(payload) | {k for v in payload.values() for k in _keys(v)}
    if isinstance(payload, list):
        return {k for v in payload for k in _keys(v)}
    return set()


def test_events_carry_no_rationale():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"By": ["u1"], "reporterId": ["Drorr"], "count": [1]})})
    orch = FakeOrchestrator([_plan("Observation", [_fk_failure("reporter", "Drorr", _DROR)]), _plan("Observation", [])])

    class Handler(ApprovingValueHandler):
        def review_renames(self, proposal):
            return ApprovalResult(approved_ids=[r.id for r in proposal.renames])

    events = []
    pipe = PreparationPipeline(
        None,
        orch,
        wb,
        Handler(),
        _schema_provider,
        events.append,
        FakeHeaderResolver([HeaderMapping("By", "byUserId")]),
        FakeFkResolver([FkResolution("map", "Dror Gilat")]),
    )

    pipe._reconcile_headers()
    pipe._resolve_failures()

    kinds = {e.kind for e in events}
    assert {"header_resolution", "rename_proposal", "fk_resolution", "value_mapping_proposal"} <= kinds
    assert not any("rationale" in _keys(e.payload) for e in events)


def test_missing_value_question_gives_no_reason():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"count": [None, None]})})
    orch = FakeOrchestrator(
        [_plan("Observation", [_missing_failure("count"), _missing_failure("count")]), _plan("Observation", [])]
    )
    approval = AnsweringHandler(answers=["3"])
    resolver = FakeMissingRequiredResolver({"count": MissingRequiredResolution("ask_human", None)})

    _missing_pipeline(wb, orch, approval, resolver)._resolve_failures()

    assert approval.seen_questions == [
        "Sheet 'Observation': required field 'count' is empty in 2 row(s) and has no safe default. "
        "It is of type Int. What value should fill it?"
    ]


def test_number_cell_with_a_unit_is_recorded_as_ask_human():
    class ExplodingProvider:
        def generate(self, system, messages, tools):
            raise AssertionError("the model must not be called")

    wb = WorkbookEditor({"Observation": pd.DataFrame({"Temperature": ["23C"]})})
    events = []
    approval = AnsweringHandler(answers=["23"])
    orch = _failing_then_clean(_parse_failure(("temperature", "23C")))
    pipe = _value_pipeline(wb, orch, approval, ValueResolver(ExplodingProvider()), events=events)

    pipe._resolve_failures()

    (event,) = [e.payload for e in events if e.kind == "value_resolution"]
    assert event["action"] == "ask_human"
    assert len(approval.seen_questions) == 1


def _failed_row(n):
    fe = FieldError(column="depth", value="x", kind="parse", message="bad")
    return RecordFailure(primary_field="code", primary_field_value=n, error="e", original_row={}, field_errors=[fe])


def test_report_carries_the_distinct_failing_rows():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"byUserId": ["u1"], "count": [1]})})
    orch = FakeOrchestrator([_plan("Observation", [_failed_row(n) for n in range(3)])])
    pipe = PreparationPipeline(
        None, orch, wb, ApprovingValueHandler(), _schema_provider, lambda e: None, FakeHeaderResolver([]), None
    )

    report = pipe.run()

    assert report.failing_rows == 3


def _fk_schema_provider(model=None):
    return {
        "fields": [
            _vf("reporterId", "ID", is_id=True, is_scalar=False, related_model="Reporter"),
            _vf("photographerId", "ID", is_id=True, is_scalar=False, related_model="Photographer"),
            _vf("count", "Int"),
        ]
    }


DROR_AND_ARIK = [
    {"name": "Dror Gilat", "id": "id-1", "score": 0.7},
    {"name": "Arik", "id": "id-2", "score": 0.4},
]
ASK_HUMAN = FkResolution("ask_human", None)


def _pick_pipeline(
    df,
    failures,
    approval,
    resolutions,
    names=None,
    work_ahead=0,
    events=None,
    orch=None,
    schema_provider=_fk_schema_provider,
):
    wb = WorkbookEditor({"Observation": df})
    orch = orch or FakeOrchestrator([_plan("Observation", failures), _plan("Observation", [])], names=names)
    fk = FakeFkResolver(resolutions)
    pipe = PreparationPipeline(
        None,
        orch,
        wb,
        approval,
        schema_provider,
        events.append if events is not None else (lambda e: None),
        None,
        fk,
        work_ahead=work_ahead,
    )
    return pipe, wb, fk


def _reporter_frame(*values, column="reporterId"):
    return pd.DataFrame({column: list(values), "count": [1] * len(values)})


def _cell(wb, column="reporterId"):
    return wb.sheets()["Observation"][column].tolist()


def test_unresolved_fk_is_put_to_the_human_with_choices():
    approval = AnsweringHandler(answers=["Dror Gilat"])
    failures = [_fk_failure("reporter", "Drorr", DROR_AND_ARIK)]
    pipe, wb, _ = _pick_pipeline(_reporter_frame("Drorr"), failures, approval, [ASK_HUMAN])

    pipe._resolve_failures()

    assert approval.seen_questions == [_pick_question("Drorr")]
    assert approval.seen_choices == [["Dror Gilat", "Arik"]]
    assert _cell(wb) == ["Dror Gilat"]
    assert pipe._needs_human == []
    assert approval.seen_value_mapping_proposals == []


def test_create_verdict_still_asks_and_a_blank_pick_keeps_it_in_needs_create():
    approval = AnsweringHandler(answers=[""])
    failures = [_fk_failure("reporter", "New Person", DROR_AND_ARIK)]
    pipe, wb, _ = _pick_pipeline(_reporter_frame("New Person"), failures, approval, [FkResolution("create", None)])

    pipe._resolve_failures()

    assert len(approval.seen_questions) == 1
    assert pipe._needs_human == []
    assert pipe._needs_create == [
        {
            "sheet": "Observation",
            "column": "reporter",
            "value": "New Person",
            "rows": 1,
            "question": _pick_question("New Person"),
        }
    ]
    assert _cell(wb) == ["New Person"]


def test_create_verdict_accepts_a_pick():
    approval = AnsweringHandler(answers=["Arik"])
    failures = [_fk_failure("reporter", "Ari", DROR_AND_ARIK)]
    pipe, wb, _ = _pick_pipeline(_reporter_frame("Ari"), failures, approval, [FkResolution("create", None)])

    pipe._resolve_failures()

    assert _cell(wb) == ["Arik"]
    assert pipe._needs_create == []


def test_model_without_output_still_asks_the_human():
    approval = AnsweringHandler(answers=["Arik"])
    failures = [_fk_failure("reporter", "Ari", DROR_AND_ARIK)]
    pipe, wb, _ = _pick_pipeline(_reporter_frame("Ari"), failures, approval, [None])

    pipe._resolve_failures()

    assert _cell(wb) == ["Arik"]


def test_blank_pick_skips_without_a_second_question():
    approval = AnsweringHandler(answers=[""])
    failures = [_fk_failure("reporter", "Drorr", DROR_AND_ARIK)]
    pipe, wb, _ = _pick_pipeline(_reporter_frame("Drorr"), failures, approval, [ASK_HUMAN])

    pipe._resolve_failures()

    assert len(approval.seen_questions) == 1
    assert pipe._needs_human == [
        {
            "sheet": "Observation",
            "column": "reporter",
            "value": "Drorr",
            "rows": 1,
            "question": _pick_question("Drorr"),
        }
    ]
    assert _cell(wb) == ["Drorr"]


def test_rejected_model_mapping_falls_through_to_the_pick():
    approval = AnsweringHandler(answers=["Arik"], approve=lambda mapping: False)
    failures = [_fk_failure("reporter", "Drorr", DROR_AND_ARIK)]
    pipe, wb, _ = _pick_pipeline(_reporter_frame("Drorr"), failures, approval, [FkResolution("map", "Dror Gilat")])

    pipe._resolve_failures()

    assert len(approval.seen_value_mapping_proposals) == 1
    assert approval.seen_questions == [_pick_question("Drorr")]
    assert _cell(wb) == ["Arik"]


PEOPLE_IN_CELL = [
    {"name": "Ran Golan", "id": "id-a", "score": 1.0, "part": True},
    {"name": "Naama Alon", "id": "id-b", "score": 1.0, "part": True},
    {"name": "Dror Gilat", "id": "id-1", "score": 0.3},
]


def test_multi_person_cell_skips_the_model_and_asks_with_each_person():
    cell = "Ran Golan , Naama Alon"
    approval = AnsweringHandler(answers=["Naama Alon"])
    events = []
    failures = [_fk_failure("reporter", cell, PEOPLE_IN_CELL)]
    pipe, wb, fk = _pick_pipeline(_reporter_frame(cell), failures, approval, [], events=events)

    pipe._resolve_failures()

    assert fk.calls == 0
    assert approval.seen_choices == [["Ran Golan", "Naama Alon", "Dror Gilat"]]
    assert _cell(wb) == ["Naama Alon"]
    (payload,) = [e.payload for e in events if e.kind == "fk_resolution"]
    assert payload["action"] == "ask_human"


def test_people_in_a_cell_come_first_even_when_listed_after_similar_names():
    cell = "Ran Golan , Naama Alon"
    candidates = [PEOPLE_IN_CELL[2], *PEOPLE_IN_CELL[:2]]
    approval = AnsweringHandler(answers=[""])
    pipe, _, _ = _pick_pipeline(_reporter_frame(cell), [_fk_failure("reporter", cell, candidates)], approval, [])

    pipe._resolve_failures()

    assert approval.seen_choices == [["Ran Golan", "Naama Alon", "Dror Gilat"]]


def test_same_value_in_two_columns_is_asked_once():
    df = pd.DataFrame({"reporterId": ["Drorr"], "photographerId": ["Drorr"], "count": [1]})
    approval = AnsweringHandler(answers=["Dror Gilat"])
    failures = [
        _fk_failure("reporter", "Drorr", DROR_AND_ARIK),
        _fk_failure("photographer", "Drorr", DROR_AND_ARIK),
    ]
    pipe, wb, _ = _pick_pipeline(df, failures, approval, [ASK_HUMAN, ASK_HUMAN])

    pipe._resolve_failures()

    assert len(approval.seen_questions) == 1
    assert _cell(wb, "reporterId") == ["Dror Gilat"]
    assert _cell(wb, "photographerId") == ["Dror Gilat"]


def test_a_skipped_value_in_two_columns_is_not_asked_twice_and_stays_recorded_for_both():
    df = pd.DataFrame({"reporterId": ["Drorr"], "photographerId": ["Drorr"], "count": [1]})
    approval = AnsweringHandler(answers=[""])
    failures = [
        _fk_failure("reporter", "Drorr", DROR_AND_ARIK),
        _fk_failure("photographer", "Drorr", DROR_AND_ARIK),
    ]
    pipe, _, _ = _pick_pipeline(df, failures, approval, [ASK_HUMAN, ASK_HUMAN])

    pipe._resolve_failures()

    assert len(approval.seen_questions) == 1
    assert [r["column"] for r in pipe._needs_human] == ["reporter", "photographer"]


def test_same_value_with_different_candidates_is_asked_again():
    df = pd.DataFrame({"reporterId": ["Drorr"], "photographerId": ["Drorr"], "count": [1]})
    photographers = [{"name": "Dror Gilad", "id": "id-5", "score": 0.7}]
    approval = AnsweringHandler(answers=["Dror Gilat", "Dror Gilad"])
    failures = [
        _fk_failure("reporter", "Drorr", DROR_AND_ARIK),
        _fk_failure("photographer", "Drorr", photographers),
    ]
    pipe, wb, _ = _pick_pipeline(df, failures, approval, [ASK_HUMAN, ASK_HUMAN])

    pipe._resolve_failures()

    assert approval.seen_choices == [["Dror Gilat", "Arik"], ["Dror Gilad"]]
    assert _cell(wb, "reporterId") == ["Dror Gilat"]
    assert _cell(wb, "photographerId") == ["Dror Gilad"]


def test_typed_name_matching_a_record_apart_from_case_is_accepted():
    names = {"Reporter": {"Dror Gilat": "id-1", "Naama Alon": "id-9"}}
    approval = AnsweringHandler(answers=["naama   ALON"])
    failures = [_fk_failure("reporter", "Drorr", DROR_AND_ARIK)]
    pipe, wb, _ = _pick_pipeline(_reporter_frame("Drorr"), failures, approval, [ASK_HUMAN], names=names)

    pipe._resolve_failures()

    assert len(approval.seen_questions) == 1
    assert _cell(wb) == ["Naama Alon"]


def test_typed_name_matching_a_choice_apart_from_case_is_accepted():
    approval = AnsweringHandler(answers=["arik"])
    failures = [_fk_failure("reporter", "Drorr", DROR_AND_ARIK)]
    pipe, wb, _ = _pick_pipeline(_reporter_frame("Drorr"), failures, approval, [ASK_HUMAN])

    pipe._resolve_failures()

    assert _cell(wb) == ["Arik"]


def test_typed_name_matching_nothing_is_asked_again_once_then_skipped():
    approval = AnsweringHandler(answers=["Nobody", "Still nobody"])
    events = []
    failures = [_fk_failure("reporter", "Drorr", DROR_AND_ARIK)]
    pipe, wb, _ = _pick_pipeline(_reporter_frame("Drorr"), failures, approval, [ASK_HUMAN], events=events)

    pipe._resolve_failures()

    assert len(approval.seen_questions) == 2
    assert "'reporter'" in approval.seen_questions[1]
    assert "Nobody" in approval.seen_questions[1]
    assert _cell(wb) == ["Drorr"]
    assert [r["question"] for r in pipe._needs_human] == [approval.seen_questions[0]]
    assert len([e for e in events if e.kind == "human_answer"]) == 2


def test_second_attempt_can_fix_a_typed_name():
    approval = AnsweringHandler(answers=["Nobody", "Arik"])
    failures = [_fk_failure("reporter", "Drorr", DROR_AND_ARIK)]
    pipe, wb, _ = _pick_pipeline(_reporter_frame("Drorr"), failures, approval, [ASK_HUMAN])

    pipe._resolve_failures()

    assert _cell(wb) == ["Arik"]
    assert pipe._needs_human == []


def test_fk_without_a_workbook_column_is_recorded_without_asking():
    df = pd.DataFrame({"other": ["x"], "count": [1]})
    approval = AnsweringHandler(answers=[])
    failures = [_fk_failure("reporter", "Drorr", DROR_AND_ARIK)]
    pipe, _, _ = _pick_pipeline(df, failures, approval, [ASK_HUMAN])

    pipe._resolve_failures()

    assert approval.seen_questions == []
    assert pipe._needs_human == [
        {"sheet": "Observation", "column": "reporter", "value": "Drorr", "rows": 1, "question": None}
    ]


def test_picks_are_forgotten_between_runs():
    failures = [_fk_failure("reporter", "Drorr", DROR_AND_ARIK)]
    pipe, _, _ = _pick_pipeline(_reporter_frame("Drorr"), failures, AnsweringHandler(answers=[""]), [ASK_HUMAN])
    pipe.header_resolver = FakeHeaderResolver([])
    pipe._fk_picks = {("stale", frozenset()): ("Arik", "q")}

    pipe.run()

    assert pipe._fk_picks.keys() != {("stale", frozenset())}


def _depth_failures(count):
    return [_parse_failure(("depth", f"d{i}")) for i in range(count)]


def _depth_pipeline(count, approval=None, events=None, **settings):
    wb = WorkbookEditor({"Observation": pd.DataFrame({"Depth": [f"d{i}" for i in range(count)]})})
    resolver = FakeValueResolver({f"d{i}": _fix(str(i)) for i in range(count)})
    approval = approval or AnsweringHandler()
    pipe = _value_pipeline(wb, _failing_then_clean(*_depth_failures(count)), approval, resolver, events, **settings)
    return pipe, wb, approval


def _proposed(approval):
    return [[m.from_value for m in p.mappings] for p in approval.seen_value_mapping_proposals]


def test_mappings_of_one_column_are_reviewed_together():
    pipe, wb, approval = _depth_pipeline(12, review_batch=10)

    pipe._resolve_failures()

    assert _proposed(approval) == [[f"d{i}" for i in range(10)], ["d10", "d11"]]
    assert [p.summary for p in approval.seen_value_mapping_proposals] == [
        "Replace 10 values in Observation.Depth",
        "Replace 2 values in Observation.Depth",
    ]
    assert _column(wb, "Depth") == [str(i) for i in range(12)]


def test_a_batch_of_one_keeps_todays_summary():
    pipe, _, approval = _depth_pipeline(11, review_batch=10)

    pipe._resolve_failures()

    assert _proposed(approval) == [[f"d{i}" for i in range(10)], ["d10"]]
    assert (
        approval.seen_value_mapping_proposals[-1].summary == "Replace 'd10' with '10' in Observation.Depth (1 row(s))"
    )


def test_review_batch_one_keeps_one_proposal_per_mapping_with_todays_summary():
    pipe, _, approval = _depth_pipeline(3, review_batch=1)

    pipe._resolve_failures()

    assert _proposed(approval) == [["d0"], ["d1"], ["d2"]]
    assert [p.summary for p in approval.seen_value_mapping_proposals] == [
        f"Replace 'd{i}' with '{i}' in Observation.Depth (1 row(s))" for i in range(3)
    ]


def test_proposal_event_carries_every_mapping_of_the_batch():
    events = []
    pipe, _, _ = _depth_pipeline(3, events=events)

    pipe._resolve_failures()

    (proposal,) = [e.payload for e in events if e.kind == "value_mapping_proposal"]
    assert [m["from_value"] for m in proposal["mappings"]] == ["d0", "d1", "d2"]
    assert [m["rows"] for m in proposal["mappings"]] == [1, 1, 1]


def test_rejected_mapping_in_a_batch_goes_to_the_human_and_the_rest_are_applied():
    approval = AnsweringHandler(answers=["7"], approve=lambda mapping: mapping.from_value != "d1")
    pipe, wb, approval = _depth_pipeline(3, approval)

    pipe._resolve_failures()

    assert _proposed(approval) == [["d0", "d1", "d2"]]
    assert len(approval.seen_questions) == 1 and "'d1'" in approval.seen_questions[0]
    assert _column(wb, "Depth") == ["0", "7", "2"]


def test_a_batch_with_only_rejections_still_counts_as_progress_when_the_human_answers():
    events = []
    approval = AnsweringHandler(answers=["5"], approve=lambda mapping: False)
    pipe, wb, _ = _depth_pipeline(1, approval, events)

    pipe._resolve_failures()

    assert _column(wb, "Depth") == ["5"]
    assert len([e for e in events if e.kind == "dry_run"]) == 2


def test_applied_batch_counts_as_progress_so_another_round_runs():
    events = []
    pipe, _, _ = _depth_pipeline(2, events=events)

    pipe._resolve_failures()

    assert len([e for e in events if e.kind == "dry_run"]) == 2


def test_batch_is_flushed_when_the_column_changes():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"Depth": ["d0", "d1"], "Temperature": ["t0", "t1"]})})
    resolver = FakeValueResolver({"d0": _fix("0"), "d1": _fix("1"), "t0": _fix("2")})
    failures = [
        _parse_failure(("depth", "d0")),
        _parse_failure(("depth", "d1")),
        _parse_failure(("temperature", "t0")),
    ]
    approval = AnsweringHandler()
    pipe = _value_pipeline(wb, _failing_then_clean(*failures), approval, resolver)

    pipe._resolve_failures()

    assert [[(m.column, m.from_value) for m in p.mappings] for p in approval.seen_value_mapping_proposals] == [
        [("Depth", "d0"), ("Depth", "d1")],
        [("Temperature", "t0")],
    ]


def test_batch_is_flushed_before_a_missing_required_step():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"Depth": ["d0"], "code": ["a"]})})
    approval = AnsweringHandler()
    pipe = PreparationPipeline(
        None,
        _failing_then_clean(_parse_failure(("depth", "d0")), _missing_failure("count")),
        wb,
        approval,
        _value_schema_provider,
        lambda e: None,
        None,
        None,
        missing_required_resolver=FakeMissingRequiredResolver({"count": MissingRequiredResolution("default", 1)}),
        value_resolver=FakeValueResolver({"d0": _fix("0")}),
    )

    pipe._resolve_failures()

    assert _proposed(approval) == [["d0"], [None]]


def test_foreign_key_mappings_of_one_column_are_reviewed_together():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"reporterId": ["Drorr", "Arikk"], "count": [1, 1]})})
    failures = [_fk_failure("reporter", "Drorr", DROR_AND_ARIK), _fk_failure("reporter", "Arikk", DROR_AND_ARIK)]
    approval = AnsweringHandler()
    pipe, wb, _ = _pick_pipeline(
        wb.sheets()["Observation"],
        failures,
        approval,
        [FkResolution("map", "Dror Gilat"), FkResolution("map", "Arik")],
    )

    pipe._resolve_failures()

    assert _proposed(approval) == [["Drorr", "Arikk"]]
    assert _cell(wb) == ["Dror Gilat", "Arik"]


def _capitalized_frame(reporter, photographer):
    return pd.DataFrame({"Reporter": [reporter], "Photographer": [photographer], "count": [1]})


def test_fk_column_is_found_by_its_camel_cased_header_before_scanning_for_the_value():
    df = _capitalized_frame("Drorr", "Drorr")

    assert fk_workbook_column(df, "photographer", "Drorr") == "Photographer"
    assert fk_workbook_column(df, "reporter", "Drorr") == "Reporter"


def test_same_unmatched_value_mapped_in_two_capitalized_columns_is_applied_to_each():
    failures = [
        _fk_failure("reporter", "Drorr", DROR_AND_ARIK),
        _fk_failure("photographer", "Drorr", DROR_AND_ARIK),
    ]
    approval = AnsweringHandler()
    resolutions = [FkResolution("map", "Dror Gilat"), FkResolution("map", "Arik")]
    pipe, wb, _ = _pick_pipeline(_capitalized_frame("Drorr", "Drorr"), failures, approval, resolutions)

    pipe._resolve_failures()

    assert _cell(wb, "Reporter") == ["Dror Gilat"]
    assert _cell(wb, "Photographer") == ["Arik"]


def test_pick_for_the_second_column_is_not_written_into_the_first():
    photographers = [{"name": "Dror Gilad", "id": "id-5", "score": 0.7}]
    failures = [
        _fk_failure("reporter", "Drorr", DROR_AND_ARIK),
        _fk_failure("photographer", "Drorr", photographers),
    ]
    approval = AnsweringHandler(answers=["", "Dror Gilad"])
    pipe, wb, _ = _pick_pipeline(_capitalized_frame("Drorr", "Drorr"), failures, approval, [ASK_HUMAN, ASK_HUMAN])

    pipe._resolve_failures()

    assert _cell(wb, "Reporter") == ["Drorr"]
    assert _cell(wb, "Photographer") == ["Dror Gilad"]


def test_the_pick_event_records_the_choices_offered():
    events = []
    approval = AnsweringHandler(answers=["Dror Gilat"])
    failures = [_fk_failure("reporter", "Drorr", DROR_AND_ARIK)]
    pipe, _, _ = _pick_pipeline(_reporter_frame("Drorr"), failures, approval, [ASK_HUMAN], events=events)

    pipe._resolve_failures()

    (answer,) = [e.payload for e in events if e.kind == "human_answer"]
    assert answer["choices"] == ["Dror Gilat", "Arik"]


def test_skipped_pick_reused_for_another_column_names_that_column_in_its_question():
    failures = [
        _fk_failure("reporter", "Drorr", DROR_AND_ARIK),
        _fk_failure("photographer", "Drorr", DROR_AND_ARIK),
    ]
    approval = AnsweringHandler(answers=[""])
    pipe, _, _ = _pick_pipeline(_capitalized_frame("Drorr", "Drorr"), failures, approval, [ASK_HUMAN, ASK_HUMAN])

    pipe._resolve_failures()

    assert len(approval.seen_questions) == 1
    assert [(r["column"], r["question"]) for r in pipe._needs_human] == [
        ("reporter", _pick_question("Drorr", column="reporter")),
        ("photographer", _pick_question("Drorr", column="photographer")),
    ]


@pytest.mark.parametrize("raw", ["Drorr ", "‏Drorr", " Drorr‏ "])
def test_pick_replaces_a_cell_the_transformer_reported_in_cleaned_form(raw):
    approval = AnsweringHandler(answers=["Arik"])
    failures = [_fk_failure("reporter", "Drorr", DROR_AND_ARIK)]
    pipe, wb, _ = _pick_pipeline(_reporter_frame(raw), failures, approval, [ASK_HUMAN])

    pipe._resolve_failures()

    assert _cell(wb) == ["Arik"]


def test_approved_model_mapping_replaces_a_cell_with_surrounding_spaces():
    failures = [_fk_failure("reporter", "Drorr", DROR_AND_ARIK)]
    pipe, wb, _ = _pick_pipeline(
        _reporter_frame("Drorr "), failures, AnsweringHandler(), [FkResolution("map", "Dror Gilat")]
    )

    pipe._resolve_failures()

    assert _cell(wb) == ["Dror Gilat"]


def test_review_batch_below_one_is_rejected():
    with pytest.raises(ValueError):
        PreparationPipeline(None, None, None, None, None, lambda e: None, None, None, review_batch=0)


ADD_REPORTER = "Add 'New Person' as a new Reporter"
CREATE = FkResolution("create", None)


def _one_reporter_model(model=None):
    return {
        "fields": [
            _vf("reporterId", "ID", is_id=True, is_scalar=False, related_model="Reporter"),
            _vf("photographerId", "ID", is_id=True, is_scalar=False, related_model="Reporter"),
            _vf("count", "Int"),
        ]
    }


def _add_as_new(
    df=None,
    answers=(ADD_REPORTER,),
    verdicts=(CREATE,),
    team_model=None,
    names=None,
    failures=None,
    value="New Person",
    create_error=None,
    **pipeline_settings,
):
    """A pipeline whose Reporter model can be created from a name, after resolving its failures."""
    df = _reporter_frame(value) if df is None else df
    failures = failures or [_fk_failure("reporter", value, DROR_AND_ARIK)]
    orch = FakeOrchestrator(
        [_plan("Observation", failures), _plan("Observation", [])],
        names=names,
        shapes={"Reporter": NewRecordShape("name", team_model)},
        create_error=create_error,
    )
    approval = AnsweringHandler(answers=list(answers))
    events = []
    pipe, wb, _ = _pick_pipeline(df, failures, approval, list(verdicts), orch=orch, events=events, **pipeline_settings)
    pipe._resolve_failures()
    return pipe, wb, orch, approval, events


def test_create_verdict_lists_add_as_new_first():
    _, _, _, approval, _ = _add_as_new(answers=[""])

    assert approval.seen_choices == [[ADD_REPORTER, "Dror Gilat", "Arik"]]


def test_ask_human_verdict_lists_add_as_new_last():
    _, _, _, approval, _ = _add_as_new(answers=[""], verdicts=[ASK_HUMAN])

    assert approval.seen_choices == [["Dror Gilat", "Arik", ADD_REPORTER]]


def test_rejected_model_mapping_offers_add_as_new_last():
    approval = AnsweringHandler(answers=[""], approve=lambda mapping: False)
    failures = [_fk_failure("reporter", "New Person", DROR_AND_ARIK)]
    orch = FakeOrchestrator(
        [_plan("Observation", failures), _plan("Observation", [])], shapes={"Reporter": NewRecordShape("name", None)}
    )
    pipe, _, _ = _pick_pipeline(
        _reporter_frame("New Person"), failures, approval, [FkResolution("map", "Arik")], orch=orch
    )

    pipe._resolve_failures()

    assert approval.seen_choices == [["Dror Gilat", "Arik", ADD_REPORTER]]


def test_no_add_as_new_when_the_model_needs_more_fields():
    approval = AnsweringHandler(answers=[""])
    failures = [_fk_failure("reporter", "New Person", DROR_AND_ARIK)]
    pipe, _, _ = _pick_pipeline(_reporter_frame("New Person"), failures, approval, [CREATE])

    pipe._resolve_failures()

    assert approval.seen_choices == [["Dror Gilat", "Arik"]]
    assert pipe.orchestrator.created == []


def test_add_as_new_creates_the_record_and_reports_it():
    pipe, wb, orch, approval, events = _add_as_new()

    assert orch.created == [("Reporter", {"name": "New Person"})]
    assert len(approval.seen_questions) == 1
    assert _cell(wb) == ["New Person"]
    assert pipe._needs_create == []
    (payload,) = [e.payload for e in events if e.kind == "record_created"]
    assert payload == {"sheet": "Observation", "column": "reporter", "model": "Reporter", "value": "New Person"}


def test_create_verdict_alone_never_writes():
    _, _, orch, _, _ = _add_as_new(answers=[""])

    assert orch.created == []


def test_typed_label_in_other_case_also_creates():
    _, _, orch, _, _ = _add_as_new(answers=["add 'new person' as a new reporter"])

    assert orch.created == [("Reporter", {"name": "New Person"})]


def test_add_as_new_in_two_columns_creates_once():
    df = pd.DataFrame({"reporterId": ["New Person"], "photographerId": ["New Person"], "count": [1]})
    failures = [_fk_failure(column, "New Person", DROR_AND_ARIK) for column in ("reporter", "photographer")]

    pipe, _, orch, approval, events = _add_as_new(
        df=df, failures=failures, verdicts=[CREATE, CREATE], schema_provider=_one_reporter_model
    )

    assert len(orch.created) == 1
    assert len(approval.seen_questions) == 1
    assert [e.kind for e in events].count("record_created") == 1
    assert pipe._needs_create == []


def test_add_as_new_for_two_spellings_of_a_name_creates_once():
    # The next dry run matches names apart from case and spacing, so a second record would be a duplicate.
    df = _reporter_frame("New Person", "new  person")
    failures = [_fk_failure("reporter", value, DROR_AND_ARIK) for value in ("New Person", "new  person")]

    _, _, orch, _, _ = _add_as_new(
        df=df,
        failures=failures,
        verdicts=[CREATE, CREATE],
        answers=[ADD_REPORTER, "Add 'new  person' as a new Reporter"],
    )

    assert orch.created == [("Reporter", {"name": "New Person"})]


def test_a_name_added_as_new_can_be_typed_for_a_later_question():
    df = _reporter_frame("New Person", "Nu Person")
    failures = [_fk_failure("reporter", value, DROR_AND_ARIK) for value in ("New Person", "Nu Person")]

    _, wb, _, approval, _ = _add_as_new(
        df=df, failures=failures, verdicts=[CREATE, ASK_HUMAN], answers=[ADD_REPORTER, "new person"]
    )

    assert len(approval.seen_questions) == 2
    assert _cell(wb) == ["New Person", "New Person"]


def test_failed_create_goes_to_needs_create_with_the_error():
    pipe, wb, _, _, events = _add_as_new(create_error="denied", verdicts=[ASK_HUMAN])

    assert pipe._needs_create == [
        {
            "sheet": "Observation",
            "column": "reporter",
            "value": "New Person",
            "rows": 1,
            "question": _pick_question("New Person"),
            "error": "denied",
        }
    ]
    assert pipe._needs_human == []
    assert _cell(wb) == ["New Person"]
    assert "record_created" not in [e.kind for e in events]


def test_add_as_new_reused_in_a_column_that_cannot_create_it_is_left_alone():
    df = pd.DataFrame({"reporterId": ["New Person"], "photographerId": ["New Person"], "count": [1]})
    failures = [_fk_failure(column, "New Person", DROR_AND_ARIK) for column in ("reporter", "photographer")]

    # _fk_schema_provider sends photographer to a model that has no shape.
    pipe, wb, orch, _, _ = _add_as_new(df=df, failures=failures, verdicts=[CREATE, CREATE])

    assert len(orch.created) == 1
    assert [(g["column"], g["value"]) for g in pipe._needs_create] == [("photographer", "New Person")]
    assert _cell(wb, "photographerId") == ["New Person"]


def test_no_add_as_new_for_a_cell_naming_several_people():
    cell = "Ran Golan , Naama Alon"
    approval = AnsweringHandler(answers=[""])
    failures = [_fk_failure("reporter", cell, PEOPLE_IN_CELL)]
    orch = FakeOrchestrator(
        [_plan("Observation", failures), _plan("Observation", [])], shapes={"Reporter": NewRecordShape("name", None)}
    )
    pipe, _, _ = _pick_pipeline(_reporter_frame(cell), failures, approval, [], orch=orch)

    pipe._resolve_failures()

    assert approval.seen_choices == [["Ran Golan", "Naama Alon", "Dror Gilat"]]


TEAMS = {"Group": {"Dolphins": "g-1", "Sharks": "g-2"}}


def _team_frame(column="groupId", teams=("g-1", "g-1"), reporters=("New Person", "New Person")):
    return pd.DataFrame({"reporterId": list(reporters), column: list(teams), "count": [1] * len(reporters)})


@pytest.mark.parametrize(
    "column, teams",
    [
        ("groupId", ("g-1", "g-1")),
        ("groupId", ("Dolphins", "Dolphins")),
        ("group", ("dolphins", "Dolphins ")),
        ("Group", ("g-1", "Dolphins")),
        ("group", ("Dolphins", None)),
    ],
)
def test_add_as_new_copies_the_rows_single_group(column, teams):
    _, _, orch, _, _ = _add_as_new(df=_team_frame(column, teams), team_model="Group", names=TEAMS)

    assert orch.created == [("Reporter", {"name": "New Person", "groupId": "g-1"})]


def test_add_as_new_ignores_the_group_of_rows_without_the_value():
    df = _team_frame(teams=("g-1", "g-2"), reporters=("New Person", "Arik"))

    _, _, orch, _, _ = _add_as_new(df=df, team_model="Group", names=TEAMS)

    assert orch.created == [("Reporter", {"name": "New Person", "groupId": "g-1"})]


@pytest.mark.parametrize(
    "df",
    [
        _team_frame(teams=("g-1", "g-2")),
        _team_frame(teams=("Whales", "Whales")),
        _team_frame(teams=("g-1", "Whales")),
        _team_frame(teams=(None, None)),
        _reporter_frame("New Person", "New Person"),
    ],
    ids=["two groups", "unknown group", "one unknown", "blank group", "no group column"],
)
def test_no_add_as_new_without_one_known_group(df):
    _, _, orch, approval, _ = _add_as_new(df=df, team_model="Group", names=TEAMS, answers=[""])

    assert approval.seen_choices == [["Dror Gilat", "Arik"]]
    assert orch.created == []


def test_a_new_run_forgets_the_records_the_last_one_added():
    pipe, _, orch, _, _ = _add_as_new()
    orch._plans = [_plan("Observation", [])]

    pipe.header_resolver = FakeHeaderResolver([])
    pipe.run()

    assert pipe._created == {}


@pytest.mark.parametrize(
    "df",
    [
        pd.DataFrame(
            {
                "reporterId": ["New Person", "Arik"],
                "photographerId": ["Arik", "New Person"],
                "groupId": ["g-1", "g-2"],
                "count": [1, 1],
            }
        ),
        _team_frame(teams=("g-1", "g-2"), reporters=("New Person", "new person")),
    ],
    ids=["another column of the same model", "another spelling"],
)
def test_no_add_as_new_when_another_referring_row_is_in_another_team(df):
    _, _, orch, approval, _ = _add_as_new(
        df=df, team_model="Group", names=TEAMS, answers=[""], schema_provider=_one_reporter_model
    )

    assert approval.seen_choices == [["Dror Gilat", "Arik"]]
    assert orch.created == []


def test_no_add_as_new_when_another_sheet_refers_from_another_team():
    failures = [_fk_failure("reporter", "New Person", DROR_AND_ARIK)]
    orch = FakeOrchestrator(
        [_plan("Observation", failures), _plan("Observation", [])],
        names=TEAMS,
        shapes={"Reporter": NewRecordShape("name", "Group")},
    )
    approval = AnsweringHandler(answers=[""])
    pipe, wb, _ = _pick_pipeline(_team_frame(teams=("g-1", "g-1")), failures, approval, [CREATE], orch=orch)
    wb.sheets()["Sighting"] = _team_frame(teams=("g-2", "g-2"))

    pipe._resolve_failures()

    assert approval.seen_choices == [["Dror Gilat", "Arik"]]


def _run_with_rows_still_failing(failures, answers, verdicts, schema_provider=_fk_schema_provider):
    """Every dry run returns the same failures, as when the lookup never returns the new record."""
    orch = FakeOrchestrator([_plan("Observation", failures)], shapes={"Reporter": NewRecordShape("name", None)})
    pipe, _, _ = _pick_pipeline(
        pd.DataFrame({"reporterId": ["New Person"], "photographerId": ["New Person"], "count": [1]}),
        failures,
        AnsweringHandler(answers=list(answers)),
        list(verdicts),
        orch=orch,
        schema_provider=schema_provider,
    )
    return pipe.run(), orch


def test_a_created_record_the_rows_still_miss_is_reported():
    failures = [_fk_failure("reporter", "New Person", DROR_AND_ARIK)]

    report, orch = _run_with_rows_still_failing(failures, [ADD_REPORTER], [CREATE])

    assert len(orch.created) == 1
    (entry,) = report.needs_create
    assert (entry["sheet"], entry["column"], entry["value"], entry["rows"]) == (
        "Observation",
        "reporter",
        "New Person",
        1,
    )
    assert "was added" in entry["error"]


def test_every_column_that_still_misses_a_created_record_is_reported_once():
    failures = [_fk_failure(column, "New Person", DROR_AND_ARIK) for column in ("reporter", "photographer")]

    report, _ = _run_with_rows_still_failing(failures, [ADD_REPORTER], [CREATE, CREATE], _one_reporter_model)

    assert [entry["column"] for entry in report.needs_create] == ["reporter", "photographer"]


def test_a_column_left_blank_is_not_reported_twice():
    other = [{"name": "Nadav", "id": "id-3", "score": 0.5}]
    failures = [
        _fk_failure("reporter", "New Person", DROR_AND_ARIK),
        _fk_failure("photographer", "New Person", other),
    ]

    report, _ = _run_with_rows_still_failing(failures, [ADD_REPORTER, ""], [CREATE, CREATE], _one_reporter_model)

    assert sorted((entry["column"], "error" in entry) for entry in report.needs_create) == [
        ("photographer", False),
        ("reporter", True),
    ]


def test_foreign_keys_are_asked_after_the_other_kinds():
    asked = []

    class Fk:
        def resolve(self, sheet_name, column, bad_value, closest_existing):
            asked.append(bad_value)
            return FkResolution("map", closest_existing[0]["name"])

    class Value(FakeValueResolver):
        def resolve(self, sheet_name, field, bad_value, rows, in_use=None):
            asked.append(bad_value)
            return super().resolve(sheet_name, field, bad_value, rows, in_use)

    class Missing(FakeMissingRequiredResolver):
        def resolve(self, sheet_name, field, samples):
            asked.append(field["name"])
            return super().resolve(sheet_name, field, samples)

    wb = WorkbookEditor(
        {"Observation": pd.DataFrame({"reporterId": ["Drorr", "Arikk"], "Depth": ["d0", "d1"], "code": ["a", "b"]})}
    )
    failures = [
        _fk_failure("reporter", "Drorr", DROR_AND_ARIK),
        _parse_failure(("depth", "d0")),
        _missing_failure("count"),
        _fk_failure("reporter", "Arikk", DROR_AND_ARIK),
        _parse_failure(("depth", "d1")),
    ]
    pipe = PreparationPipeline(
        None,
        _failing_then_clean(*failures),
        wb,
        AnsweringHandler(),
        _value_schema_provider,
        lambda e: None,
        None,
        Fk(),
        missing_required_resolver=Missing({"count": MissingRequiredResolution("default", 1)}),
        value_resolver=Value({"d0": _fix("0"), "d1": _fix("1")}),
    )

    pipe._resolve_failures()

    assert asked == ["d0", "count", "d1", "Drorr", "Arikk"]
