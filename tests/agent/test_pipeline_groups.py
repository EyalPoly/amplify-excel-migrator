"""The group form against the real MigrationOrchestrator and DataTransformer. The model and the person are scripted."""

import json
import threading
from io import BytesIO
from unittest.mock import MagicMock

import pandas as pd
import pytest

from amplify_excel_migrator.agent.models import ApprovalResult
from amplify_excel_migrator.agent.pipeline import PreparationPipeline
from amplify_excel_migrator.agent.resolvers.group_split import GroupSplit
from amplify_excel_migrator.agent.resolvers.missing_required import MissingRequiredResolution
from amplify_excel_migrator.agent.resolvers.value import ValueResolution
from amplify_excel_migrator.agent.workbook import WorkbookEditor
from amplify_excel_migrator.data import DataTransformer, InMemoryExcelReader
from amplify_excel_migrator.migration import MigrationOrchestrator
from amplify_excel_migrator.schema import FieldParser
from tests.agent.test_pipeline import FakeValueResolver
from tests.agent.test_pipeline_end_to_end import NoHeaderResolver, ScriptedMissingRequiredResolver, _field

TEXT = "3 ברוחב 50 ו-1 ברוחב 30"
SPLIT = GroupSplit("groups", [{"width": "50"}, {"width": "30"}])
SAVED = [{"count": 2, "width": 50}, {"count": 1, "width": 30}]
ONE_VALUE = GroupSplit("one_value", [])


def _optional(name, type_, **extra):
    return _field(name, type_, **{"is_required": False, **extra})


def _enum(name, type_, values):
    return _optional(name, type_, is_enum=True, is_scalar=False, inline_enum_values=values)


def _schema(count_required=True):
    sub_fields = [
        _optional("count", "Int", is_required=count_required),
        _optional("width", "Float"),
        _optional("length", "Float"),
        _enum("sex", "Sex", ["NA", "MALE", "FEMALE", "BOTH"]),
        _enum("condition", "Condition", ["ALIVE_AND_FREE", "FOUND_DEAD"]),
    ]
    groups = _optional("individualGroups", "IndividualGroup", is_custom_type=True, is_list=True, is_scalar=False)
    fields = [
        _field("code", "String"),
        _optional("count", "Int", is_required=count_required),
        _optional("depth", "Float"),
        {**groups, "custom_type_fields": sub_fields},
    ]
    return {"Observation": fields, "IndividualGroup": sub_fields}


class FakeGroupSplitResolver:
    def __init__(self, by_text):
        self._by_text = by_text
        self.rows = []
        self.threads = []

    def resolve(self, sheet_name, row):
        self.rows.append(row)
        self.threads.append(threading.current_thread().name)
        return self._by_text.get(row.cells[row.failing[0]])


class Person:
    """Approves every mapping and gives scripted answers. `log` holds every prompt in order."""

    def __init__(self, forms=(), answers=None):
        self._forms, self._answers = list(forms), dict(answers or {})
        self.log = []
        self.proposals = []

    @property
    def questions(self):
        return [text for kind, text in self.log if kind == "question"]

    def review_value_mappings(self, proposal):
        self.log.append(("mapping", proposal.summary))
        return ApprovalResult(approved_ids=proposal.mapping_ids())

    def answer(self, question, choices=None):
        self.log.append(("question", question))
        return next((answer for text, answer in self._answers.items() if text in question), "")

    def split_groups(self, proposal):
        self.log.append(("form", proposal.row))
        self.proposals.append(proposal)
        form = self._forms.pop(0)
        return form(proposal) if callable(form) else form

    def review_upload(self, ready):
        return set(ready)


class PersonWithoutForms:
    def __init__(self, person):
        self.answer, self.review_value_mappings = person.answer, person.review_value_mappings
        self.review_upload = person.review_upload


class Run:
    def __init__(self, frame, person, split, values=None, missing=None, schema=None, use_forms=True, **settings):
        schema = schema or _schema()
        frame = {"code": [f"r{i}" for i in range(len(next(iter(frame.values()))))], **frame}
        self.workbook = WorkbookEditor({"Observation": pd.DataFrame(frame)})
        self.events = []
        self.uploader = MagicMock()
        self.uploader.upload_records.side_effect = lambda records, *args, **kwargs: (len(records), 0, [])
        self.splitter = FakeGroupSplitResolver(split)
        self.values = FakeValueResolver(values or {})
        parser = FieldParser()
        client = MagicMock()
        client.get_primary_field_name.return_value = ("code", False, "String")
        client.build_foreign_key_lookups.return_value = {}
        orchestrator = MigrationOrchestrator(
            InMemoryExcelReader(), DataTransformer(parser), client, parser, self.uploader
        )
        orchestrator._get_parsed_model_structure = lambda sheet_name: {"fields": schema[sheet_name]}
        orchestrator.set_sheets(self.workbook.sheets())
        self.pipeline = PreparationPipeline(
            provider=None,
            orchestrator=orchestrator,
            workbook=self.workbook,
            approval_handler=person if use_forms else PersonWithoutForms(person),
            schema_provider=lambda model=None: {"fields": schema[model]},
            event_sink=self.events.append,
            header_resolver=NoHeaderResolver(),
            fk_resolver=None,
            missing_required_resolver=ScriptedMissingRequiredResolver(missing or {}),
            value_resolver=self.values,
            group_split_resolver=self.splitter if use_forms else None,
            **{"work_ahead": 0, **settings},
        )
        self.report = self.pipeline.run()

    @property
    def records(self):
        return {record["code"]: record for call in self.uploader.upload_records.call_args_list for record in call[0][0]}

    def column(self, name):
        return self.workbook.sheets()["Observation"][name].tolist()

    def payloads(self, kind):
        return [event.payload for event in self.events if event.kind == kind]


def test_saved_groups_are_uploaded_exactly():
    person = Person(forms=[SAVED])
    run = Run({"Count": [4], "Width": [TEXT], "Sex": ["Both"]}, person, {TEXT: SPLIT})

    [proposal] = person.proposals
    assert proposal.groups == [{"width": 50.0, "sex": "BOTH"}, {"width": 30.0, "sex": "BOTH"}]
    assert (proposal.row, proposal.field_name, proposal.total) == (2, "individualGroups", 4)
    assert proposal.cells == {"Width": TEXT}
    assert proposal.context == {"code": "r0", "Count": 4, "Width": TEXT, "Sex": "Both"}
    assert run.records["r0"] == {
        "code": "r0",
        "count": 4,
        "individualGroups": [{"count": 2, "width": 50.0}, {"count": 1, "width": 30.0}],
    }
    assert run.column("Width") == [TEXT]
    assert person.questions == [] and run.values.calls == []
    assert run.report.final_clean and run.report.needs_value == []


@pytest.mark.parametrize("verdict", [ONE_VALUE, None])
def test_a_cell_that_is_not_groups_goes_on_to_the_value_resolver(verdict):
    person = Person()
    run = Run({"count": [4], "width": ["100+"]}, person, {"100+": verdict}, {"100+": ValueResolution("map", "100")})
    assert person.proposals == []
    assert [call[1] for call in run.values.calls] == ["100+"]
    assert run.records["r0"]["individualGroups"] == [{"count": 4, "width": 100.0}]


@pytest.mark.parametrize(
    "frame, bad",
    [
        ({"count": [1], "width": ["60,30"]}, "60,30"),
        ({"count": ["1"], "width": ["60,30"]}, "60,30"),
        ({"count": [4], "width": ["Small"]}, "Small"),
        ({"count": [4], "depth": ["60,30"]}, "60,30"),
        ({"count": ["80+"], "width": [50]}, "80+"),
    ],
)
def test_cells_that_are_not_checked(frame, bad):
    person = Person()
    run = Run(frame, person, {bad: SPLIT})
    assert run.splitter.rows == [] and person.proposals == []
    assert any(bad in question for question in person.questions)


def test_a_blank_total_is_checked():
    person = Person(forms=[SAVED])
    run = Run({"count": [None], "width": [TEXT]}, person, {TEXT: SPLIT}, schema=_schema(count_required=False))
    assert person.proposals[0].total is None
    assert len(run.records["r0"]["individualGroups"]) == 2


@pytest.mark.parametrize("count", ["inf", "many"])
def test_an_unreadable_total_is_checked(count):
    person = Person(forms=[SAVED], answers={"many": "4"})
    run = Run({"count": [count], "width": ["60 80"]}, person, {"60 80": SPLIT})
    assert [row.total for row in run.splitter.rows] == [None]


def test_same_text_on_two_rows_opens_two_forms():
    other = [{"count": 3, "width": 60}]
    person = Person(forms=[SAVED, other])
    run = Run({"count": [4, 3], "width": [TEXT, TEXT]}, person, {TEXT: SPLIT})
    assert person.log == [("form", 2), ("form", 3)]
    assert run.records["r0"]["individualGroups"][0]["count"] == 2
    assert run.records["r1"]["individualGroups"] == [{"count": 3, "width": 60.0}]


def test_an_answer_for_a_count_1_row_leaves_the_form_row_alone():
    person = Person(forms=[None], answers={"60,30": "45"})
    run = Run({"count": [1, 4], "width": ["60,30", "60,30"]}, person, {"60,30": SPLIT})
    [question] = person.questions
    assert "(1 row(s))" in question
    assert run.column("width") == ["45", "60,30"]
    assert run.records["r0"]["individualGroups"] == [{"count": 1, "width": 45.0}]
    assert [record["value"] for record in run.report.needs_value] == ["60,30"]


def test_an_approved_mapping_for_a_count_1_row_leaves_the_form_row_alone():
    run = Run(
        {"count": [1, 4], "width": ["60,30", "60,30"]},
        Person(forms=[None]),
        {"60,30": SPLIT},
        {"60,30": ValueResolution("map", "60")},
    )
    assert run.column("width") == ["60", "60,30"]


def test_two_skipped_rows_with_the_same_text_are_both_reported():
    # the depth answer makes sure there is a second round
    person = Person(forms=[None, None], answers={"deep": "12"})
    run = Run({"count": [4, 4], "width": [TEXT, TEXT], "depth": ["deep", 3]}, person, {TEXT: SPLIT})
    assert len(run.payloads("dry_run")) >= 2
    assert [kind for kind, _ in person.log] == ["question", "form", "form"]
    assert [(r["column"], r["value"], r["rows"], r["reason"]) for r in run.report.needs_value] == [
        ("individualGroups.width", TEXT, 1, "no answer given")
    ] * 2
    assert "row 2:" in run.report.needs_value[0]["question"] and "row 3:" in run.report.needs_value[1]["question"]


def test_a_row_that_surfaces_after_a_save_is_still_asked():
    person = Person(forms=[SAVED], answers={"60,30": "45"})
    run = Run(
        {"count": [4, None], "width": ["60,30", "60,30"]},
        person,
        {"60,30": SPLIT},
        missing={"count": MissingRequiredResolution("default", "1")},
    )
    assert [kind for kind, _ in person.log] == ["mapping", "form", "question"]
    assert run.records["r1"]["individualGroups"] == [{"count": 1, "width": 45.0}]


def test_two_failing_cells_in_a_row_open_one_form():
    person = Person(forms=[SAVED])
    run = Run({"count": [4], "width": ["60 80"], "length": ["20 30"]}, person, {"60 80": SPLIT, "20 30": SPLIT})
    [row] = run.splitter.rows
    assert sorted(row.failing) == ["length", "width"]
    [proposal] = person.proposals
    assert proposal.cells == {"width": "60 80", "length": "20 30"}
    assert person.questions == [] and run.report.final_clean


def test_two_failing_cells_in_a_skipped_row_are_both_reported():
    run = Run({"count": [4], "width": ["60 80"], "length": ["20 30"]}, Person([None]), {"60 80": SPLIT, "20 30": SPLIT})
    assert sorted(r["column"] for r in run.report.needs_value) == ["individualGroups.length", "individualGroups.width"]


def test_forms_open_after_the_rounds_mappings():
    person = Person(forms=[SAVED])
    Run(
        {"count": [4, 2], "width": [TEXT, 50], "condition": ["Alive", "Alive"]},
        person,
        {TEXT: SPLIT},
        {"Alive": ValueResolution("map", "ALIVE_AND_FREE")},
    )
    assert [kind for kind, _ in person.log] == ["mapping", "form"]
    assert person.proposals[0].groups[0]["condition"] == "ALIVE_AND_FREE"


@pytest.mark.parametrize("other_count", [4, 1])
def test_a_total_that_becomes_1_gives_the_ordinary_question(other_count):
    person = Person(forms=[SAVED], answers={"1 shark": "1", "60,30": "45"})
    run = Run({"count": ["1 shark", other_count], "width": ["60,30", "60,30"]}, person, {"60,30": SPLIT})
    assert run.splitter.rows[0].total is None
    assert ("form", 2) not in person.log
    assert run.records["r0"]["individualGroups"] == [{"count": 1, "width": 45.0}]


def test_a_failed_draft_opens_the_form_with_shared_values():
    person = Person(forms=[SAVED])
    Run({"count": [4], "width": [TEXT], "sex": ["Male"]}, person, {TEXT: GroupSplit("groups", [])})
    [proposal] = person.proposals
    assert proposal.groups == [{"sex": "MALE"}] * 2 and proposal.drafted_by_model is False


def test_an_invalid_save_reopens_with_the_values_and_errors():
    bad = [{"count": "two", "width": "50"}, {"count": 1, "width": 30}]
    person = Person(forms=[bad, SAVED])
    run = Run({"count": [4], "width": [TEXT]}, person, {TEXT: SPLIT})
    first, second = person.proposals
    assert first.errors == []
    assert second.groups == bad
    assert [(e.group, e.field) for e in second.errors] == [(0, "count")]
    assert len(run.records["r0"]["individualGroups"]) == 2
    assert run.payloads("group_form")[0]["shown"] == 2


def test_an_answer_that_is_not_groups_reopens_with_the_draft():
    person = Person(forms=["text", SAVED])
    Run({"count": [4], "width": [TEXT]}, person, {TEXT: SPLIT})
    assert person.proposals[1].groups == person.proposals[0].groups and person.proposals[1].errors


def test_the_form_is_shown_at_most_four_times():
    person = Person(forms=[[]] * 5)
    run = Run({"count": [4], "width": [TEXT]}, person, {TEXT: SPLIT})
    [form] = run.payloads("group_form")
    assert (len(person.proposals), form["shown"], form["outcome"]) == (4, 4, "skipped")
    assert len(run.report.needs_value) == 1


def test_one_group_is_stored():
    person = Person(forms=[lambda proposal: [{**proposal.single_group, "width": "80-90"}]])
    run = Run({"count": [4], "width": [TEXT]}, person, {TEXT: SPLIT})
    assert run.records["r0"]["individualGroups"] == [{"count": 4, "width": 85.0}]


def test_groups_survive_saving_the_workbook():
    first = Run({"count": [4, 2], "width": [TEXT, 50]}, Person(forms=[SAVED]), {TEXT: SPLIT})
    buffer = BytesIO()
    first.workbook.save(buffer)
    frame = pd.read_excel(buffer).drop(columns="code").to_dict("list")
    person = Person()
    assert Run(frame, person, {}).records == first.records
    assert person.log == []


def test_a_row_with_written_out_groups_is_not_checked():
    cell = json.dumps(SAVED)
    person = Person(forms=[None])
    run = Run({"count": [4, 4], "width": [TEXT, TEXT], "individualGroups": [cell, None]}, person, {TEXT: SPLIT})
    assert person.log == [("form", 3)]
    assert len(run.records["r0"]["individualGroups"]) == 2


def test_dotted_columns_are_read_without_the_bare_ones():
    person = Person(forms=[SAVED])
    run = Run(
        {
            "count": [4],
            "sex": ["Male"],
            "individualGroups.count": [4],
            "individualGroups.width": [TEXT],
        },
        person,
        {TEXT: SPLIT},
    )
    assert run.splitter.rows[0].cells == {"count": 4, "width": TEXT}
    assert person.proposals[0].cells == {"individualGroups.width": TEXT}
    assert len(run.records["r0"]["individualGroups"]) == 2


def test_events_report_the_form():
    run = Run({"count": [4, 4], "width": [TEXT, "60 80"]}, Person(forms=[SAVED, None]), {TEXT: SPLIT})
    assert run.payloads("group_split_resolution") == [
        {"sheet": "Observation", "row": 2, "cells": {"width": TEXT}, "action": "groups", "groups": SPLIT.groups},
        {"sheet": "Observation", "row": 3, "cells": {"width": "60 80"}, "action": "no_output", "groups": []},
    ]
    [form] = run.payloads("group_form")
    assert form == {
        "sheet": "Observation",
        "row": 2,
        "field": "individualGroups",
        "cells": {"width": TEXT},
        "drafted_by_model": True,
        "draft": [{"width": 50.0}, {"width": 30.0}],
        "outcome": "saved",
        "saved": [{"count": 2, "width": 50.0}, {"count": 1, "width": 30.0}],
        "shown": 1,
    }
    skipped = Run({"count": [4], "width": [TEXT]}, Person(forms=[None]), {TEXT: SPLIT}).payloads("group_form")
    assert (skipped[0]["outcome"], skipped[0]["saved"]) == ("skipped", None)
    json.dumps([event.payload for event in run.events if event.kind.startswith("group_")] + skipped)


def test_group_split_needs_a_value_resolver():
    with pytest.raises(ValueError, match="value_resolver"):
        PreparationPipeline(None, None, None, None, None, None, None, None, group_split_resolver=object())


def test_without_the_resolver_nothing_changes():
    person = Person(answers={"60,30": "45"})
    run = Run({"count": [4, 1], "width": ["60,30", "60,30"]}, person, {"60,30": SPLIT}, use_forms=False)
    [question] = person.questions
    assert "(2 row(s))" in question
    assert run.column("width") == ["45", "45"]


def test_split_questions_are_asked_in_the_background():
    run = Run({"count": [4], "width": [TEXT]}, Person(forms=[SAVED]), {TEXT: SPLIT}, work_ahead=1)
    assert run.splitter.threads != [] and threading.main_thread().name not in run.splitter.threads


def test_the_same_prompts_come_in_the_same_order_with_and_without_work_ahead():
    def prompts(work_ahead):
        person = Person(forms=[SAVED], answers={"100+": "100"})
        frame = {"count": [4, 3, 1, 2], "width": [TEXT, "100+", TEXT, 5], "condition": ["Alive"] * 3 + ["FOUND_DEAD"]}
        split = {TEXT: SPLIT, "100+": ONE_VALUE}
        run = Run(frame, person, split, {"Alive": ValueResolution("map", "ALIVE_AND_FREE")}, work_ahead=work_ahead)
        return person.log, [call[1:] for call in run.values.calls]

    log, calls = prompts(0)
    assert {kind for kind, _ in log} == {"mapping", "question", "form"}
    background_log, background_calls = prompts(1)
    assert background_log == log
    assert sorted(background_calls) == sorted(calls)


@pytest.mark.parametrize("work_ahead", [0, 1])
def test_a_row_is_sent_to_the_model_once(work_ahead):
    person = Person(forms=[None], answers={"deep": "12"})
    frame = {"count": [4, 4], "width": [TEXT, "100+"], "depth": ["deep", 3]}
    run = Run(frame, person, {TEXT: SPLIT, "100+": ONE_VALUE}, work_ahead=work_ahead)
    assert len(run.payloads("dry_run")) >= 2
    assert len(run.splitter.rows) == 2


def test_a_skipped_rows_text_is_not_queued_for_the_value_resolver():
    person = Person(forms=[None], answers={"deep": "12"})
    run = Run({"count": [4], "width": [TEXT], "depth": ["deep"]}, person, {TEXT: SPLIT}, work_ahead=1)
    assert len(run.payloads("dry_run")) >= 2
    assert TEXT not in [call[1] for call in run.values.calls]
