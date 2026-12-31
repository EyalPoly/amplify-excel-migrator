"""New records reviewed as a list: what is asked, what is created, and what goes back to the single question."""

import pandas as pd
import pytest

from amplify_excel_migrator.agent.approval import RecordingApprovalHandler
from amplify_excel_migrator.agent.models import ApprovalResult, NewRecordDecision
from amplify_excel_migrator.agent.pipeline import PreparationPipeline
from amplify_excel_migrator.agent.resolvers.fk import FkResolution
from amplify_excel_migrator.agent.workbook import WorkbookEditor
from amplify_excel_migrator.migration.models import FieldError, MigrationPlan, RecordFailure, SheetPlan
from amplify_excel_migrator.migration.orchestrator import NewRecordShape

ADD = NewRecordDecision("add")
SKIP = NewRecordDecision("skip")
CANDIDATES = [{"name": "Dror Gilat", "id": "id-1", "score": 0.7}, {"name": "Arik", "id": "id-2", "score": 0.4}]


def _use(name):
    return NewRecordDecision("use", name)


def _schema(model=None):
    def fk(name, related_model):
        return {
            "name": name,
            "type": "ID",
            "is_id": True,
            "is_required": False,
            "is_scalar": False,
            "related_model": related_model,
        }

    return {"fields": [fk("reporterId", "Reporter"), fk("photographerId", "Reporter"), fk("siteId", "Site")]}


class Orchestrator:
    def __init__(self, failures, shapes=None, names=None, errors=None):
        self._plans = [self._plan(failures), self._plan([])]
        self._shapes = shapes or {"Reporter": NewRecordShape("name", None), "Site": NewRecordShape("name", None)}
        self._names = names or {}
        self._errors = errors or {}
        self.created = []

    @staticmethod
    def _plan(failures):
        return MigrationPlan(
            sheets=[
                SheetPlan(
                    sheet_name="Observation",
                    status="ready",
                    skip_reason=None,
                    total_rows=1,
                    record_count=1,
                    records=[],
                    parsing_failures=failures,
                    parsed_model_structure={},
                    row_dict_by_primary={},
                )
            ]
        )

    def build_plan(self):
        return self._plans.pop(0) if len(self._plans) > 1 else self._plans[0]

    def record_names(self, model):
        return self._names.get(model, {})

    lookup_names = record_names

    def new_record_shape(self, model):
        return self._shapes.get(model)

    def create_record(self, model, data):
        error = self._errors.get(data["name"])
        if error is None:
            self.created.append((model, data))
        return error


class Verdicts:
    def __init__(self, verdicts):
        self._verdicts = verdicts

    def resolve(self, sheet_name, column, bad_value, closest_existing):
        return self._verdicts.get(bad_value, FkResolution("create", None))


class SinglesOnly:
    """A handler written before the list existed."""

    def __init__(self, answers):
        self._answers = list(answers)
        self.seen_questions = []

    def answer(self, question, choices=None):
        self.seen_questions.append(question)
        return self._answers.pop(0)


def _run(columns, decisions=(), answers=(), verdicts=None, approval=None, mappings=(), **settings):
    """Every cell of `columns` fails to match; `decisions` holds one dict per list, by the name shown."""
    pipeline_settings = {key: settings.pop(key) for key in ("review_batch",) if key in settings}
    extra = settings.pop("extra", {})
    df = pd.DataFrame({f"{name}Id": values for name, values in columns.items()} | extra)
    failures = [
        RecordFailure(
            primary_field="k",
            primary_field_value=1,
            error="e",
            original_row={},
            field_errors=[
                FieldError(column=name, value=value, kind="fk_not_found", message="x", closest_existing=CANDIDATES)
            ],
        )
        for name, values in columns.items()
        for value in values
    ]
    orchestrator = Orchestrator(failures, **settings)
    approval = approval or RecordingApprovalHandler(
        [],
        [],
        value_mapping_results=list(mappings),
        answers=list(answers),
        new_record_results=[{f"Reporter:{name}": d for name, d in by_name.items()} for by_name in decisions],
    )
    events = []
    pipe = PreparationPipeline(
        None,
        orchestrator,
        WorkbookEditor({"Observation": df}),
        approval,
        _schema,
        events.append,
        None,
        Verdicts(verdicts or {}),
        work_ahead=0,
        **pipeline_settings,
    )
    pipe._resolve_failures()
    return pipe, orchestrator, approval, events


def _cells(pipe, column="reporterId"):
    return pipe.workbook.sheets()["Observation"][column].tolist()


def _names(proposal):
    return [record.name for record in proposal.records]


def test_a_list_shows_what_a_person_needs_to_decide():
    _, _, approval, _ = _run({"reporter": ["Dana", "Dana", "Omer"]}, [{"Dana": SKIP, "Omer": SKIP}])

    (proposal,) = approval.seen_new_record_proposals
    assert proposal.summary == "2 new Reporter records"
    dana = proposal.records[0]
    assert (dana.model, dana.name, dana.rows, dana.team) == ("Reporter", "Dana", 2, None)
    assert dana.columns == ["Observation.reporter"]
    assert dana.closest_existing == ["Dror Gilat", "Arik"]


def test_each_item_gets_its_own_decision_without_a_further_question():
    pipe, orchestrator, approval, _ = _run(
        {"reporter": ["Dana", "Drorr", "Noa"]}, [{"Dana": ADD, "Drorr": _use("Dror Gilat"), "Noa": SKIP}]
    )

    assert orchestrator.created == [("Reporter", {"name": "Dana"})]
    assert _cells(pipe) == ["Dana", "Dror Gilat", "Noa"]
    assert [entry["value"] for entry in pipe._needs_create] == ["Noa"]
    assert approval.seen_questions == []


def test_an_item_can_use_a_name_added_in_the_same_list_whatever_the_order():
    pipe, orchestrator, approval, _ = _run(
        {"reporter": ["Dana Levy", "Dana Levi"]}, [{"Dana Levy": _use("dana levi"), "Dana Levi": ADD}]
    )

    assert orchestrator.created == [("Reporter", {"name": "Dana Levi"})]
    assert _cells(pipe) == ["Dana Levi", "Dana Levi"]
    assert approval.seen_questions == []


@pytest.mark.parametrize(
    "decision", [None, _use("Nobody"), _use(None), _use("  "), NewRecordDecision("approve")], ids=str
)
def test_an_item_without_a_usable_decision_is_never_created_but_asked_about(decision):
    decisions = {"Dana": ADD} if decision is None else {"Dana": ADD, "Omer": decision}
    pipe, orchestrator, approval, _ = _run({"reporter": ["Dana", "Omer"]}, [decisions], answers=[""])

    assert orchestrator.created == [("Reporter", {"name": "Dana"})]
    assert len(approval.seen_questions) == 1
    assert "'Omer'" in approval.seen_questions[0]
    assert [entry["value"] for entry in pipe._needs_create] == ["Omer"]


def test_an_empty_answer_creates_nothing():
    _, orchestrator, approval, _ = _run({"reporter": ["Dana", "Omer"]}, [{}], answers=["", ""])

    assert orchestrator.created == []
    assert len(approval.seen_questions) == 2


def test_a_failed_creation_is_reported_and_the_rest_continue():
    pipe, orchestrator, approval, _ = _run(
        {"reporter": ["Dana", "Omer", "Danna"]},
        [{"Dana": ADD, "Omer": ADD, "Danna": _use("Dana")}],
        answers=[""],
        errors={"Dana": "denied"},
    )

    assert orchestrator.created == [("Reporter", {"name": "Omer"})]
    assert [(entry["value"], entry.get("error")) for entry in pipe._needs_create] == [
        ("Dana", "denied"),
        ("Danna", None),
    ]
    assert len(approval.seen_questions) == 1


def test_a_name_in_two_columns_is_one_item_with_the_rows_added_up():
    pipe, orchestrator, approval, _ = _run(
        {"reporter": ["Dana", "Dana"], "photographer": ["Dana", "Omer"]}, [{"Dana": _use("Arik"), "Omer": ADD}]
    )

    (proposal,) = approval.seen_new_record_proposals
    assert [(r.name, r.rows, r.columns) for r in proposal.records] == [
        ("Dana", 3, ["Observation.reporter", "Observation.photographer"]),
        ("Omer", 1, ["Observation.photographer"]),
    ]
    assert _cells(pipe) == ["Arik", "Arik"]
    assert _cells(pipe, "photographerId") == ["Arik", "Omer"]


def test_spellings_that_differ_only_in_case_are_one_item_created_once():
    _, orchestrator, approval, _ = _run({"reporter": ["Dana Levi", "dana  levi", "Omer"]}, [{"Dana Levi": ADD}], [""])

    assert _names(approval.seen_new_record_proposals[0]) == ["Dana Levi", "Omer"]
    assert orchestrator.created == [("Reporter", {"name": "Dana Levi"})]


def test_lists_hold_at_most_review_batch_items():
    names = [f"Person {i}" for i in range(12)]
    _, orchestrator, approval, _ = _run(
        {"reporter": names}, [{n: ADD for n in names[:10]}, {n: ADD for n in names[10:]}]
    )

    assert [len(p.records) for p in approval.seen_new_record_proposals] == [10, 2]
    assert len(orchestrator.created) == 12


def test_a_single_new_record_keeps_the_single_question():
    _, orchestrator, approval, _ = _run({"reporter": ["Dana"]}, answers=["Add 'Dana' as a new Reporter"])

    assert approval.seen_new_record_proposals == []
    assert orchestrator.created == [("Reporter", {"name": "Dana"})]


def test_review_batch_one_keeps_the_single_questions():
    _, _, approval, _ = _run({"reporter": ["Dana", "Omer"]}, answers=["", ""], review_batch=1)

    assert approval.seen_new_record_proposals == []
    assert len(approval.seen_questions) == 2


def test_a_handler_without_lists_is_asked_one_at_a_time():
    approval = SinglesOnly(["Add 'Dana' as a new Reporter", ""])

    _, orchestrator, _, _ = _run({"reporter": ["Dana", "Omer"]}, approval=approval)

    assert orchestrator.created == [("Reporter", {"name": "Dana"})]
    assert len(approval.seen_questions) == 2


def test_each_model_has_its_own_list():
    decisions = [{"Dana": SKIP, "Omer": SKIP}, {}]
    _, _, approval, _ = _run({"reporter": ["Dana", "Omer"], "site": ["Reef", "Bay"]}, decisions, answers=["", ""])

    assert [_names(p) for p in approval.seen_new_record_proposals] == [["Dana", "Omer"], ["Reef", "Bay"]]


def test_a_record_that_needs_more_than_a_name_is_asked_about_singly():
    _, _, approval, _ = _run({"reporter": ["Dana", "Omer"]}, answers=["", ""], shapes={"Site": None})

    assert approval.seen_new_record_proposals == []
    assert len(approval.seen_questions) == 2


def test_the_team_is_shown_by_name_and_an_unclear_one_is_asked_about_singly():
    _, orchestrator, approval, _ = _run(
        {"reporter": ["Dana", "Omer", "Noa", "Noa"]},
        [{"Dana": ADD, "Omer": SKIP}],
        answers=[""],
        extra={"groupId": ["g-1", "g-2", "g-1", "g-2"]},
        shapes={"Reporter": NewRecordShape("name", "Group")},
        names={"Group": {"Dolphins": "g-1", "Sharks": "g-2"}},
    )

    (proposal,) = approval.seen_new_record_proposals
    assert [(r.name, r.team) for r in proposal.records] == [("Dana", "Dolphins"), ("Omer", "Sharks")]
    assert orchestrator.created == [("Reporter", {"name": "Dana", "groupId": "g-1"})]
    assert "'Noa'" in approval.seen_questions[0]


def test_values_the_model_did_not_judge_new_stay_out_of_the_list():
    verdicts = {"Ask": FkResolution("ask_human", None), "Arikk": FkResolution("map", "Arik")}
    _, _, approval, _ = _run(
        {"reporter": ["Ask", "Dana", "Arikk", "Omer"]},
        [{"Dana": ADD, "Omer": SKIP}],
        answers=["", "Dana"],
        verdicts=verdicts,
        mappings=[ApprovalResult()],
    )

    assert _names(approval.seen_new_record_proposals[0]) == ["Dana", "Omer"]
    assert len(approval.seen_questions) == 2


def test_the_list_and_its_decisions_are_in_the_events():
    _, _, _, events = _run({"reporter": ["Dana", "Omer"]}, [{"Dana": ADD, "Omer": _use("Arik")}])

    payloads = {e.kind: e.payload for e in events}
    assert [r["name"] for r in payloads["new_record_proposal"]["records"]] == ["Dana", "Omer"]
    assert payloads["new_record_review"]["decisions"] == {
        "Reporter:Dana": {"action": "add", "name": None},
        "Reporter:Omer": {"action": "use", "name": "Arik"},
    }
