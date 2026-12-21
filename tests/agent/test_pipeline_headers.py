import pandas as pd
import pytest

from amplify_excel_migrator.agent.models import ApprovalResult
from amplify_excel_migrator.agent.pipeline import (
    PreparationPipeline,
    header_question,
    sub_field_targets,
    unmatched_headers,
)
from amplify_excel_migrator.agent.resolvers.header import HeaderMapping
from amplify_excel_migrator.agent.workbook import WorkbookEditor


def _field(name, type_="String", **flags):
    return {"name": name, "type": type_, "is_required": False, **flags}


GROUPS = _field("individualGroups", "IndividualGroup", is_custom_type=True, is_list=True)
SUB = [
    _field("count", "Int"),
    _field("stage", "Stage", is_enum=True),
    _field("length", "Float"),
]
FIELDS = [_field("count", "Int"), _field("distance", "Int"), _field("notes"), GROUPS]


def _names(targets):
    return [t["name"] for t in targets]


def test_an_unfed_sub_field_is_a_target_and_the_total_is_not():
    targets = sub_field_targets(["Stage", "Count"], FIELDS, {"individualGroups": SUB})

    assert targets == [{"name": "length", "type": "Float", "required": False}]


def test_a_dotted_sheet_offers_dotted_targets_including_the_total():
    targets = sub_field_targets(["individualGroups.stage", "Count"], FIELDS, {"individualGroups": SUB})

    assert _names(targets) == ["individualGroups.count", "individualGroups.length"]


def test_a_bare_sub_field_column_is_unmatched_in_a_dotted_sheet():
    unmatched, _ = unmatched_headers(
        ["individualGroups.stage", "Length"],
        FIELDS,
        {"individualGroups": ["stage", "length"]},
    )

    assert unmatched == ["Length"]


@pytest.mark.parametrize(
    "parent, sub",
    [
        (_field("one", "One", is_custom_type=True, is_list=False), _field("length")),
        (GROUPS, _field("nested", "Nested", is_custom_type=True)),
        (GROUPS, _field("speciesId", "ID", is_id=True)),
        (GROUPS, _field("reporter")),
    ],
)
def test_sub_fields_that_cannot_be_filled_from_one_column_are_not_targets(parent, sub):
    fields = [parent, _field("reporterId", "ID", is_id=True)]

    assert sub_field_targets([], fields, {parent["name"]: [sub]}) == []


def test_a_name_shared_by_two_custom_types_is_offered_once():
    other = _field("others", "Other", is_custom_type=True, is_list=True)

    targets = sub_field_targets([], [GROUPS, other], {"individualGroups": [SUB[2]], "others": [SUB[2]]})

    assert _names(targets) == ["length"]


def test_system_fields_are_never_targets():
    system = [
        "editorGroups",
        "reviewStatus",
        "deletedAt",
        "deletedBy",
        "lastEditedBy",
        "lastEditedAt",
    ]

    _, uncovered = unmatched_headers(["Mystery"], [_field(name) for name in [*system, "notes"]])

    assert uncovered == ["notes"]


class Resolver:
    def __init__(self, proposals):
        self.proposals, self.candidates = proposals, []

    def resolve(self, sheet_name, headers, candidate_fields, samples, run_all=None):
        self.candidates = [c["name"] for c in candidate_fields]
        return [HeaderMapping(h, self.proposals.get(h)) for h in headers]


class Human:
    def __init__(self, answers=(), reject=()):
        self.answers, self.reject, self.asked = list(answers), set(reject), []

    def review_renames(self, proposal):
        return ApprovalResult(
            approved_ids=[r.id for r in proposal.renames if r.current_name not in self.reject],
            rejected_ids=[r.id for r in proposal.renames if r.current_name in self.reject],
        )

    def answer(self, question, choices=None):
        self.asked.append((question, choices))
        return self.answers.pop(0) if self.answers else ""


def _run(columns, proposals, human, fields=FIELDS):
    workbook = WorkbookEditor({"Observation": pd.DataFrame(columns)})
    resolver, events = Resolver(proposals), []
    pipeline = PreparationPipeline(
        provider=None,
        orchestrator=None,
        workbook=workbook,
        approval_handler=human,
        schema_provider=lambda model=None: {"fields": {"Observation": fields, "IndividualGroup": SUB}[model]},
        event_sink=events.append,
        header_resolver=resolver,
        fk_resolver=None,
    )
    unresolved = pipeline._reconcile_headers()
    return (
        list(workbook.sheets()["Observation"].columns),
        [u["header"] for u in unresolved],
        resolver,
        events,
    )


def test_a_column_is_renamed_to_a_sub_field():
    columns, unresolved, resolver, _ = _run({"Length (cm)": [80]}, {"Length (cm)": "length"}, Human())

    assert "length" in resolver.candidates
    assert columns == ["length"]
    assert unresolved == []


def test_a_column_the_model_cannot_place_is_asked():
    human = Human(["notes"])

    columns, unresolved, _, events = _run({"Remark": ["a", "b"]}, {}, human)

    question, choices = human.asked[0]
    assert question == header_question("Observation", "Remark", ["a", "b"])
    assert choices == ["count", "distance", "notes", "stage", "length"]
    assert columns == ["notes"]
    assert unresolved == []
    assert [e.payload["choices"] for e in events if e.kind == "human_answer"] == [choices]


def test_a_rejected_field_is_free_for_the_other_column():
    human = Human(["", "distance"], reject=["Length (cm)"])

    columns, unresolved, _, _ = _run(
        {"Length (cm)": [80], "Distance [m]": [5]},
        {"Length (cm)": "distance", "Distance [m]": "distance"},
        human,
    )

    assert "distance" not in human.asked[0][1]
    assert "distance" in human.asked[1][1]
    assert columns == ["Length (cm)", "distance"]
    assert unresolved == ["Length (cm)"]


def test_a_field_given_to_one_column_is_not_offered_to_the_next():
    human = Human(["notes"])

    _run({"A": [1], "B": [2]}, {}, human)

    assert "notes" not in human.asked[1][1]


def test_text_that_is_no_choice_is_asked_once_more_then_skipped():
    human = Human(["lenght", ""])

    columns, unresolved, _, _ = _run({"Remark": ["a"]}, {}, human)

    assert len(human.asked) == 2
    assert human.asked[1][0].startswith("No field is named 'lenght'. ")
    assert columns == ["Remark"]
    assert unresolved == ["Remark"]


def test_the_answer_may_differ_in_case():
    columns, _, _, _ = _run({"Remark": ["a"]}, {}, Human(["NOTES"]))

    assert columns == ["notes"]


def test_nothing_is_asked_when_no_field_is_free():
    human = Human()

    columns, unresolved, _, _ = _run({"Remark": ["a"], "notes": ["b"]}, {}, human, fields=[_field("notes")])

    assert human.asked == []
    assert unresolved == ["Remark"]


TIME = [
    _field("time", "AWSTime"),
    _field("timeSpecifier", is_enum=True, inline_enum_values=["LIGHT", "NIGHT"]),
]


def test_a_mismatched_column_the_model_keeps_is_not_asked():
    human = Human()

    columns, unresolved, _, _ = _run({"Time": ["Light", "Night"]}, {}, human, fields=TIME)

    assert human.asked == []
    assert unresolved == []


def test_skipping_a_rejected_mismatched_column_keeps_it():
    human = Human(reject=["Time"])

    columns, unresolved, _, _ = _run({"Time": ["Light", "Night"]}, {"Time": "timeSpecifier"}, human, fields=TIME)

    assert human.asked == []
    assert columns == ["Time"]
    assert unresolved == []


def test_a_mismatched_question_says_blank_keeps_the_column():
    human = Human(reject=["Time"])

    columns, unresolved, _, _ = _run(
        {"Time": ["Light", "Night"]},
        {"Time": "timeSpecifier"},
        human,
        fields=[*TIME, _field("notes")],
    )

    question, choices = human.asked[0]
    assert question.endswith("Leave blank to keep it as 'time'.")
    assert choices == ["notes"]
    assert columns == ["Time"]
    assert unresolved == []
