import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from eval_agent_trajectory import MockUploader  # noqa: E402
from eval_pipeline import rows_by_outcome, score  # noqa: E402

from amplify_excel_migrator.agent.pipeline import PipelineReport  # noqa: E402


def test_rows_by_outcome_splits_waiting_from_no_route():
    waiting = {"sheet": "Observation", "column": "mediaPlatfrom", "rows": 655, "reason": "no answer given"}
    no_field = {"sheet": "Observation", "column": "x", "rows": 4, "reason": "no schema field matches this column"}
    remaining = {"sheet": "Observation", "column": "y", "value": "v", "kind": "parse", "count": 2}
    report = PipelineReport(
        uploaded=3768, needs_value=[waiting, no_field], remaining_groups=[remaining], failing_rows=922
    )

    rows = rows_by_outcome(report)

    assert rows["uploaded"] == 3768
    assert rows["failing"] == 922
    assert rows["waiting_on_human"] == {"groups": 1, "rows": 655, "items": [waiting]}
    assert rows["no_route"] == {"groups": 2, "rows": 6, "items": [no_field, remaining]}


def test_an_asked_group_is_not_also_counted_as_no_route():
    asked = {"sheet": "S", "column": "mediaPlatfrom", "value": "FB", "rows": 5, "reason": "no answer given"}
    no_field = {"sheet": "S", "column": "x", "value": "v", "rows": 4, "reason": "no schema field matches this column"}
    still_failing = [
        {"sheet": "S", "column": "mediaPlatfrom", "value": "FB", "kind": "parse", "count": 5},
        {"sheet": "S", "column": "x", "value": "v", "kind": "parse", "count": 4},
        {"sheet": "S", "column": "y", "value": "w", "kind": "parse", "count": 2},
    ]

    rows = rows_by_outcome(PipelineReport(needs_value=[asked, no_field], remaining_groups=still_failing))

    assert (rows["waiting_on_human"]["groups"], rows["waiting_on_human"]["rows"]) == (1, 5)
    assert (rows["no_route"]["groups"], rows["no_route"]["rows"]) == (2, 6)


def test_waiting_on_human_includes_unanswered_foreign_keys():
    unanswered = {"sheet": "S", "column": "reporter", "value": "Ran", "rows": 12, "question": "Pick?"}
    to_create = {"sheet": "S", "column": "reporter", "value": "New", "rows": 3, "question": None}

    rows = rows_by_outcome(PipelineReport(needs_human=[unanswered], needs_create=[to_create]))

    assert rows["waiting_on_human"]["groups"] == 2
    assert rows["waiting_on_human"]["rows"] == 15
    assert rows["no_route"] == {"groups": 0, "rows": 0, "items": []}


def test_score_carries_the_rows_block():
    result = score([{"kind": "report"}], PipelineReport(uploaded=5, failing_rows=1))

    assert result["rows"]["uploaded"] == 5
    assert result["rows"]["failing"] == 1


def test_score_counts_created_records():
    events = [{"kind": "record_created"}, {"kind": "record_created"}, {"kind": "report"}]

    assert score(events, PipelineReport())["counts"]["records_created"] == 2


def test_the_simulated_upload_failure_waits_for_the_sheet_upload():
    uploader = MockUploader()

    assert uploader.upload_records([{"name": "New Person"}], "Reporter", {}) == (1, 0, [])

    success, errors, failed = uploader.upload_records([{}] * 5, "Observation", {})
    assert (success, errors, len(failed)) == (3, 2, 2)


def test_score_counts_group_forms():
    def form(row, drafted, outcome):
        draft = [{"width": 50.0}, {"width": 30.0}] if drafted else [{}, {}]
        payload = {"row": row, "cells": {"width": "x"}, "drafted_by_model": drafted, "draft": draft}
        return {"kind": "group_form", "payload": {**payload, "outcome": outcome, "saved": None, "shown": 1}}

    events = [form(2, True, "saved"), form(3, True, "skipped"), form(4, False, "skipped"), {"kind": "report"}]

    forms = score(events, PipelineReport())["group_forms"]

    assert (forms["drafted"], forms["undrafted"], forms["skipped"]) == (2, 1, 2)
    assert forms["forms"][0] == {
        "row": 2,
        "cells": {"width": "x"},
        "draft": [{"width": 50.0}, {"width": 30.0}],
        "outcome": "saved",
    }


def test_score_without_group_forms():
    forms = score([{"kind": "report"}], PipelineReport())["group_forms"]
    assert forms == {"drafted": 0, "undrafted": 0, "skipped": 0, "forms": []}


def test_score_counts_foreign_key_prompts_as_picks_and_lists():
    events = [
        {
            "kind": "human_answer",
            "payload": {"question": "Sheet 'O': 'x' in 'r' (1 row(s)) matches no record. Pick the one"},
        },
        {"kind": "human_answer", "payload": {"question": "What value should fill it?"}},
        {"kind": "new_record_proposal", "payload": {"records": [{}, {}, {}]}},
    ]

    counts = score(events, PipelineReport())["counts"]

    assert (counts["foreign_key_prompts"], counts["new_record_lists"], counts["new_records_listed"]) == (2, 1, 3)
