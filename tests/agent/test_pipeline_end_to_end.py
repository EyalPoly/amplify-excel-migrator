"""The pipeline against the real MigrationOrchestrator and DataTransformer. Only the Amplify client, the
uploader and the LLM resolvers are faked, so the column names the pipeline acts on are the ones the
transformer really reports."""

from unittest.mock import MagicMock

import pandas as pd

from amplify_excel_migrator.agent.models import ApprovalResult
from amplify_excel_migrator.agent.pipeline import PreparationPipeline
from amplify_excel_migrator.agent.resolvers.fk import FkResolution
from amplify_excel_migrator.agent.resolvers.missing_required import MissingRequiredResolution
from amplify_excel_migrator.agent.workbook import WorkbookEditor
from amplify_excel_migrator.data import DataTransformer, InMemoryExcelReader
from amplify_excel_migrator.migration import MigrationOrchestrator
from amplify_excel_migrator.schema import FieldParser


def _field(name, type_, is_id=False, **extra):
    return {
        "name": name,
        "type": type_,
        "is_required": True,
        "is_id": is_id,
        "is_list": False,
        "is_scalar": not is_id,
        "is_enum": False,
        "is_custom_type": False,
        **extra,
    }


FIELDS = [
    _field("code", "String"),
    _field("count", "Int"),
    _field("groupId", "ID", is_id=True, related_model="Group"),
]


class ScriptedMissingRequiredResolver:
    def __init__(self, by_field):
        self._by_field = by_field

    def resolve(self, sheet_name, field, samples):
        return self._by_field[field["name"]]


class ScriptedFkResolver:
    def __init__(self, by_value):
        self._by_value = by_value

    def resolve(self, sheet_name, column, bad_value, closest_existing):
        return self._by_value[bad_value]


class NoHeaderResolver:
    def resolve(self, sheet_name, unmatched, candidate_fields, samples):
        return []


class ApproveAllHandler:
    def __init__(self, answers):
        self._answers = list(answers)
        self.questions = []

    def review_value_mappings(self, proposal):
        return ApprovalResult(approved_ids=proposal.mapping_ids())

    def answer(self, question):
        self.questions.append(question)
        return self._answers.pop(0)

    def review_upload(self, ready):
        return set(ready)


def _orchestrator(workbook, uploader):
    client = MagicMock()
    client.get_primary_field_name.return_value = ("code", False, "String")
    client.build_foreign_key_lookups.return_value = {"Group": {"lookup": {"Sharks": "g-1"}}}
    parser = FieldParser()
    orch = MigrationOrchestrator(InMemoryExcelReader(), DataTransformer(parser), client, parser, uploader)
    orch._get_parsed_model_structure = lambda sheet_name: {"fields": FIELDS}
    orch.set_sheets(workbook.sheets())
    return orch


def test_required_fields_are_filled_chained_into_fk_resolution_and_uploaded():
    # 'Count' reaches the transformer as 'count'; groupId has no column, so it is reported as 'group'.
    # The human's group name is misspelled: filling it turns missing_required into fk_not_found on the
    # same rows, which the FK resolver must then get a turn at.
    wb = WorkbookEditor({"Observation": pd.DataFrame({"Code": ["a", "b"], "Count": [3, None]})})
    uploader = MagicMock()
    uploader.upload_records.return_value = (2, 0, [])
    handler = ApproveAllHandler(answers=["Sharkz"])
    pipe = PreparationPipeline(
        provider=None,
        orchestrator=_orchestrator(wb, uploader),
        workbook=wb,
        approval_handler=handler,
        schema_provider=lambda model=None: {"fields": FIELDS},
        event_sink=lambda e: None,
        header_resolver=NoHeaderResolver(),
        fk_resolver=ScriptedFkResolver({"Sharkz": FkResolution("map", "Sharks", 0.8, "typo")}),
        missing_required_resolver=ScriptedMissingRequiredResolver(
            {
                "count": MissingRequiredResolution("default", "1", 0.7, "a sighting counts at least one"),
                "groupId": MissingRequiredResolution("ask_human", None, 0.9, "no data to infer a group from"),
            }
        ),
    )

    report = pipe.run()

    uploader.upload_records.assert_called_once()
    assert uploader.upload_records.call_args.args[0] == [
        {"code": "a", "count": 3, "groupId": "g-1"},
        {"code": "b", "count": 1, "groupId": "g-1"},
    ]
    assert report.uploaded == 2
    assert report.final_clean is True
    assert report.needs_value == []
    assert len(handler.questions) == 1
    sheet = wb.sheets()["Observation"]
    assert sheet["group"].tolist() == ["Sharks", "Sharks"]
    assert sheet["Count"].tolist() == [3, "1"]


def _run_with_group(group, events, handler):
    wb = WorkbookEditor({"Observation": pd.DataFrame({"code": ["a"], "count": [1], "group": [group]})})
    uploader = MagicMock()
    uploader.upload_records.return_value = (1, 0, [])
    PreparationPipeline(
        provider=None,
        orchestrator=_orchestrator(wb, uploader),
        workbook=wb,
        approval_handler=handler,
        schema_provider=lambda model=None: {"fields": FIELDS},
        event_sink=events.append,
        header_resolver=NoHeaderResolver(),
        fk_resolver=ScriptedFkResolver({}),
    ).run()


def test_linked_values_are_reported_once_before_upload():
    events = []
    kinds_at_review = []

    class RecordingHandler(ApproveAllHandler):
        def review_upload(self, ready):
            kinds_at_review.extend(e.kind for e in events)
            return super().review_upload(ready)

    _run_with_group("sharks", events, RecordingHandler(answers=[]))

    [reported] = [e for e in events if e.kind == "fk_links"]
    assert reported.payload == {
        "sheets": {"Observation": [{"column": "group", "value": "sharks", "record_name": "Sharks", "rows": 1}]}
    }
    assert "fk_links" in kinds_at_review


def test_no_fk_links_event_when_every_value_is_spelled_as_stored():
    events = []

    _run_with_group("Sharks", events, ApproveAllHandler(answers=[]))

    assert "fk_links" not in [e.kind for e in events]
