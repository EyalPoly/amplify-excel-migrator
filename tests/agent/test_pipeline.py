import pytest
import pandas as pd

from amplify_excel_migrator.agent.models import ApprovalResult
from amplify_excel_migrator.agent.pipeline import PreparationPipeline, unmatched_headers
from amplify_excel_migrator.agent.resolvers.header import HeaderMapping
from amplify_excel_migrator.agent.timing import TimingRecorder
from amplify_excel_migrator.agent.workbook import WorkbookEditor


class FakeHeaderResolver:
    def __init__(self, mappings):
        self._mappings = mappings

    def resolve(self, sheet_name, unmatched, candidate_fields, samples):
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
        header_resolver=FakeHeaderResolver([HeaderMapping("Notes", "reporterId", 0.9, "wrong")]),
        fk_resolver=None,
    )

    unresolved = pipe._reconcile_headers()

    assert list(wb.sheets()["Observation"].columns) == ["Reporter", "Notes"]
    assert unresolved == [{"sheet": "Observation", "header": "Notes", "samples": ["y"]}]
    assert approval.seen_rename_proposals == []


def test_reconcile_renames_approved_header():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"By": ["u1"], "count": [3]})})
    approval = ApprovingHandler()
    resolver = FakeHeaderResolver([HeaderMapping("By", "byUserId", 0.8, "author")])
    pipe = _pipeline(wb, approval, resolver)

    unresolved = pipe._reconcile_headers()

    assert "byUserId" in wb.sheets()["Observation"].columns
    assert unresolved == []
    assert len(approval.seen_rename_proposals) == 1


def test_reconcile_records_unresolved_header():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"Mystery": ["x"], "count": [3]})})
    approval = ApprovingHandler()
    resolver = FakeHeaderResolver([HeaderMapping("Mystery", None, 0.0, "no idea")])
    pipe = _pipeline(wb, approval, resolver)

    unresolved = pipe._reconcile_headers()

    assert unresolved == [{"sheet": "Observation", "header": "Mystery", "samples": ["x"]}]
    assert approval.seen_rename_proposals == []  # nothing valid to propose


def test_reconcile_drops_mapping_to_nonexistent_field():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"By": ["u1"], "count": [3]})})
    approval = ApprovingHandler()
    resolver = FakeHeaderResolver([HeaderMapping("By", "notAField", 0.9, "wrong")])
    pipe = _pipeline(wb, approval, resolver)

    unresolved = pipe._reconcile_headers()

    assert {"sheet": "Observation", "header": "By", "samples": ["u1"]} in unresolved
    assert "By" in wb.sheets()["Observation"].columns  # not renamed


from amplify_excel_migrator.agent.pipeline import fk_workbook_column
from amplify_excel_migrator.agent.resolvers.fk import FkResolution
from amplify_excel_migrator.migration.models import FieldError, MigrationPlan, RecordFailure, SheetPlan


class FakeOrchestrator:
    """Returns scripted plans in order; records execute() calls."""

    def __init__(self, plans):
        self._plans = list(plans)
        self.executed = []

    def build_plan(self):
        return self._plans.pop(0) if len(self._plans) > 1 else self._plans[0]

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
    fk = FakeFkResolver([FkResolution("map", "Dror Gilat", 0.7, "typo")])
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
_DRORR_NEEDS_HUMAN = [{"sheet": "Observation", "column": "reporter", "value": "Drorr"}]


def test_fk_resolver_without_output_is_left_for_a_human():
    orch = FakeOrchestrator([_plan("Observation", [_fk_failure("reporter", "Drorr", _DROR)])])
    pipe, wb, approval, _ = _no_output_pipeline(orch, [None])

    pipe._resolve_failures()

    assert pipe._needs_human == _DRORR_NEEDS_HUMAN
    assert pipe._needs_create == []
    assert approval.seen_value_mapping_proposals == []
    assert wb.sheets()["Observation"]["reporterId"].tolist() == ["Drorr"]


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
    resolutions = [None, FkResolution("map", "Dror Gilat", 0.9, "short")]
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
    fk = FakeFkResolver([FkResolution("create", None, 0.9, "new"), FkResolution("create", None, 0.9, "new")])
    pipe = PreparationPipeline(None, orch, wb, approval, _schema_provider, lambda e: None, None, fk)
    pipe._needs_create, pipe._needs_human = [], []

    pipe._resolve_failures()

    assert pipe._needs_create == [{"sheet": "Observation", "column": "reporter", "value": "New Person"}]
    assert fk.calls == 1  # stopped after the zero-progress round; no duplicate recording


from amplify_excel_migrator.migration.models import MigrationResult, SheetResult


class UploadingOrchestrator:
    def __init__(self, plans, total_success):
        self._plans = list(plans)
        self._total_success = total_success
        self.executed_selected = None

    def build_plan(self):
        return self._plans.pop(0) if len(self._plans) > 1 else self._plans[0]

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
    resolver = FakeHeaderResolver([HeaderMapping("By", "byUserId", 0.8, "author")])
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
    assert header_events[0].payload["mappings"] == [
        {"header": "By", "field": "byUserId", "confidence": 0.8, "rationale": "author"}
    ]


def test_resolve_loop_emits_fk_resolution_event():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"reporterId": ["Drorr"], "count": [1]})})
    candidates = [{"name": "Dror Gilat", "id": "id-1", "score": 0.7}]
    clean = _plan("Observation", [])
    orch = FakeOrchestrator([_plan("Observation", [_fk_failure("reporter", "Drorr", candidates)]), clean])
    approval = ApprovingValueHandler()
    fk = FakeFkResolver([FkResolution("map", "Dror Gilat", 0.7, "typo")])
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
    fk = FakeFkResolver(
        [FkResolution("map", "Dror Gilat", 0.7, "typo"), FkResolution("map", "Dror Gilat", 0.7, "word order")]
    )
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
    fk = FakeFkResolver([FkResolution("map", "Dror Gilat", 0.7, "typo")])  # a 2nd call would IndexError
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

    def review_value_mappings(self, proposal):
        self.seen_value_mapping_proposals.append(proposal)
        return ApprovalResult(
            approved_ids=[m.id for m in proposal.mappings if self._approve(m)],
            rejected_ids=[m.id for m in proposal.mappings if not self._approve(m)],
        )

    def answer(self, question):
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
    resolver = FakeMissingRequiredResolver(
        {"count": MissingRequiredResolution("default", 1, 0.8, "a sighting counts at least one")}
    )

    _missing_pipeline(wb, orch, approval, resolver)._resolve_failures()

    assert wb.sheets()["Observation"]["Count"].tolist() == [3, 1]
    (proposal,) = approval.seen_value_mapping_proposals
    assert [(m.column, m.from_value, m.to_value) for m in proposal.mappings] == [("Count", None, 1)]
    assert approval.seen_questions == []


def test_resolver_sees_the_schema_field_and_sample_rows_without_blanks():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"code": ["a"], "Count": [None]})})
    orch = FakeOrchestrator([_plan("Observation", [_missing_failure("count")]), _plan("Observation", [])])
    resolver = FakeMissingRequiredResolver({"count": MissingRequiredResolution("default", 1, 0.8, "x")})

    _missing_pipeline(wb, orch, AnsweringHandler(), resolver)._resolve_failures()

    ((sheet_name, schema_field, samples),) = resolver.calls
    assert sheet_name == "Observation"
    assert schema_field == {"name": "count", "type": "Int", "required": True, "is_id": False}
    assert samples == [{"code": "a"}]


def test_fk_without_column_asks_human_and_adds_the_column():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"code": ["a", "b"]})})
    orch = FakeOrchestrator([_plan("Observation", [_missing_failure("group")]), _plan("Observation", [])])
    approval = AnsweringHandler(answers=[" Sharks "])
    resolver = FakeMissingRequiredResolver(
        {"groupId": MissingRequiredResolution("ask_human", None, 0.9, "no data to infer a group from")}
    )

    _missing_pipeline(wb, orch, approval, resolver)._resolve_failures()

    assert wb.sheets()["Observation"]["group"].tolist() == ["Sharks", "Sharks"]
    (question,) = approval.seen_questions
    assert "required field 'groupId'" in question
    assert "Group" in question and "no data to infer a group from" in question
    assert approval.seen_value_mapping_proposals == []  # the human's own answer needs no second approval


def test_human_answer_fills_blanks_in_existing_column():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"code": ["a", "b"], "Group": ["Rays", None]})})
    orch = FakeOrchestrator([_plan("Observation", [_missing_failure("group")]), _plan("Observation", [])])
    approval = AnsweringHandler(answers=["Sharks"])
    resolver = FakeMissingRequiredResolver({"groupId": MissingRequiredResolution("ask_human", None, 0.9, "x")})

    _missing_pipeline(wb, orch, approval, resolver)._resolve_failures()

    assert wb.sheets()["Observation"]["Group"].tolist() == ["Rays", "Sharks"]


def test_rejected_default_is_recorded_and_not_applied():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"code": ["a"], "Count": [None]})})
    orch = FakeOrchestrator([_plan("Observation", [_missing_failure("count")])])
    approval = AnsweringHandler(approve=lambda mapping: False)
    resolver = FakeMissingRequiredResolver({"count": MissingRequiredResolution("default", 0, 0.4, "guess")})
    pipe = _missing_pipeline(wb, orch, approval, resolver)

    pipe._resolve_failures()

    assert pd.isna(wb.sheets()["Observation"]["Count"].iloc[0])
    assert pipe._needs_value == [{"sheet": "Observation", "column": "count", "rows": 1, "reason": "default rejected"}]


def test_resolver_without_output_is_recorded():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"code": ["a"], "Count": [None]})})
    orch = FakeOrchestrator([_plan("Observation", [_missing_failure("count")])])
    approval = AnsweringHandler()
    pipe = _missing_pipeline(wb, orch, approval, FakeMissingRequiredResolver({}))

    pipe._resolve_failures()

    assert pipe._needs_value == [
        {"sheet": "Observation", "column": "count", "rows": 1, "reason": "resolver produced no output"}
    ]
    assert approval.seen_questions == [] and approval.seen_value_mapping_proposals == []


def test_blank_human_answer_is_recorded_not_filled():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"code": ["a"]})})
    orch = FakeOrchestrator([_plan("Observation", [_missing_failure("group")])])
    approval = AnsweringHandler(answers=["   "])
    resolver = FakeMissingRequiredResolver({"groupId": MissingRequiredResolution("ask_human", None, 0.9, "x")})
    pipe = _missing_pipeline(wb, orch, approval, resolver)

    pipe._resolve_failures()

    assert "group" not in wb.sheets()["Observation"].columns
    assert pipe._needs_value == [{"sheet": "Observation", "column": "group", "rows": 1, "reason": "no answer given"}]


def test_unknown_field_is_recorded_without_calling_the_resolver():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"code": ["a"]})})
    orch = FakeOrchestrator([_plan("Observation", [_missing_failure("mystery")])])
    resolver = FakeMissingRequiredResolver({})
    pipe = _missing_pipeline(wb, orch, AnsweringHandler(), resolver)

    pipe._resolve_failures()

    assert resolver.calls == []
    assert pipe._needs_value == [
        {"sheet": "Observation", "column": "mystery", "rows": 1, "reason": "no schema field matches this column"}
    ]


def test_missing_required_resolution_and_human_answer_events_are_emitted():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"code": ["a"]})})
    orch = FakeOrchestrator([_plan("Observation", [_missing_failure("group")]), _plan("Observation", [])])
    resolver = FakeMissingRequiredResolver({"groupId": MissingRequiredResolution("ask_human", None, 0.9, "why")})
    events = []

    _missing_pipeline(wb, orch, AnsweringHandler(answers=["Sharks"]), resolver, events)._resolve_failures()

    (resolution,) = [e.payload for e in events if e.kind == "missing_required_resolution"]
    assert resolution == {
        "sheet": "Observation",
        "column": "group",
        "field": "groupId",
        "action": "ask_human",
        "value": None,
        "rationale": "why",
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
    resolver = FakeMissingRequiredResolver({"count": MissingRequiredResolution("default", 0, 0.4, "guess")})
    fk = FakeFkResolver([FkResolution("map", "Dror Gilat", 0.7, "typo")])
    pipe = _missing_pipeline(wb, orch, approval, resolver, fk_resolver=fk)

    pipe._resolve_failures()

    assert len(resolver.calls) == 1
    assert wb.sheets()["Observation"]["reporterId"].tolist() == ["x", "Dror Gilat"]
    assert pipe._needs_value == [{"sheet": "Observation", "column": "count", "rows": 1, "reason": "default rejected"}]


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
        {"sheet": "Observation", "column": "count", "rows": 1, "reason": "resolver produced no output"}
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
    approval = AnsweringHandler(approve=lambda mapping: mapping.from_value is None)
    resolver = FakeMissingRequiredResolver({"count": MissingRequiredResolution("default", 1, 0.8, "x")})
    fk = FakeFkResolver([FkResolution("map", "Dror Gilat", 0.7, "typo")] * 2)
    pipe = _missing_pipeline(wb, orch, approval, resolver, fk_resolver=fk)

    pipe._resolve_failures()

    assert fk.calls == 1
    fk_proposals = [p for p in approval.seen_value_mapping_proposals if p.mappings[0].from_value == "Drorr"]
    assert len(fk_proposals) == 1
    assert pipe._needs_human == [{"sheet": "Observation", "column": "reporter", "value": "Drorr"}]


def test_default_for_a_required_fk_is_replaced_by_a_question():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"code": ["a", "b"]})})
    orch = FakeOrchestrator([_plan("Observation", [_missing_failure("group")]), _plan("Observation", [])])
    approval = AnsweringHandler(answers=["Sharks"])
    resolver = FakeMissingRequiredResolver({"groupId": MissingRequiredResolution("default", "Sharks", 0.5, "x")})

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


def _timed_pipeline(wb, orch, recorder, header_resolver=None, fk_resolver=None, approval=None):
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
    resolver = FakeHeaderResolver([HeaderMapping("By", "byUserId", 0.8, "author")])
    _timed_pipeline(wb, UploadingOrchestrator([_clean_ready_plan()], 1), recorder, header_resolver=resolver).run()

    assert "headers/approval" in _span_stages(recorder)


def test_resolver_stage_spans_wrap_fk_and_its_approval():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"byUserId": ["x"], "count": [1]})})
    plans = [_plan("Observation", [_fk_failure("byUserId", "x", ["u1"])]), _clean_ready_plan()]
    recorder = TimingRecorder()
    fk = FakeFkResolver([FkResolution("map", "u1", 0.7, "typo")])
    _timed_pipeline(wb, UploadingOrchestrator(plans, 1), recorder, fk_resolver=fk).run()

    stages = _span_stages(recorder)
    assert "fk" in stages
    assert "fk/approval" in stages


class RaisingFkResolver:
    def resolve(self, sheet_name, column, bad_value, closest_existing):
        raise RuntimeError("model down")


def test_spans_unwound_when_resolver_raises():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"byUserId": ["x"], "count": [1]})})
    plans = [_plan("Observation", [_fk_failure("byUserId", "x", ["u1"])])]
    recorder = TimingRecorder()
    pipe = _timed_pipeline(wb, FakeOrchestrator(plans), recorder, fk_resolver=RaisingFkResolver())

    with pytest.raises(RuntimeError):
        pipe.run()

    assert recorder.current_stage() == ""


def _run_missing_required(recorder):
    wb = WorkbookEditor({"Observation": pd.DataFrame({"code": ["a"]})})
    orch = FakeOrchestrator([_plan("Observation", [_missing_failure("group")]), _plan("Observation", [])])
    resolver = FakeMissingRequiredResolver({"groupId": MissingRequiredResolution("ask_human", None, 0.9, "why")})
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
