"""The review server as the page uses it: over HTTP, with the browser's headers."""

import http.client
import json
import threading
import time

import numpy as np
import pandas as pd
import pytest

from amplify_excel_migrator.agent.models import (
    AgentEvent,
    ColumnRename,
    ColumnRenameProposal,
    GroupFormField,
    GroupSplitProposal,
    NewRecord,
    NewRecordDecision,
    NewRecordProposal,
    ValueMapping,
    ValueMappingProposal,
)
from amplify_excel_migrator.cli.web_approval import WebApprovalHandler, app_origin, plain

APP = "https://app.example.test"


class Page:
    def __init__(self, handler, origin=APP):
        self.port, _, self.token = handler.link.partition("connect=")[2].partition(".")
        self.origin = origin

    def send(self, method, path, body=None, **headers):
        connection = http.client.HTTPConnection("127.0.0.1", int(self.port), timeout=5)
        sent = {"Origin": self.origin, "Authorization": f"Bearer {self.token}", **headers}
        data = body if isinstance(body, (bytes, type(None))) else json.dumps(body)
        connection.request(method, path, data, {k: v for k, v in sent.items() if v is not None})
        response = connection.getresponse()
        text = response.read()
        connection.close()
        return response, json.loads(text) if text else None

    def state(self):
        return self.send("GET", "/state")[1]

    def request(self):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            request = self.state()["request"]
            if request:
                return request
            time.sleep(0.01)
        raise AssertionError("nothing was asked")

    def answer(self, request_id, answer):
        return self.send("POST", "/answer", {"id": request_id, "answer": answer})[0].status


@pytest.fixture
def handler():
    handler = WebApprovalHandler(APP, backend="https://backend.test/graphql")
    yield handler
    handler.finish({}, wait=0)


@pytest.fixture
def ask(handler):
    """Calls the handler as the pipeline does, answers as the page does, and returns both sides."""

    def run(call, answer):
        returned = []
        pipeline = threading.Thread(target=lambda: returned.append(call()), daemon=True)
        pipeline.start()
        page = Page(handler)
        request = page.request()
        assert page.answer(request["id"], answer) == 204
        pipeline.join(5)
        return request, returned[0]

    return run


def _renames():
    return ColumnRenameProposal("2 renames", [ColumnRename(i, "Obs", f"old {i}", f"new {i}", "") for i in ("a", "b")])


def _records():
    return NewRecordProposal(
        "3 new",
        [NewRecord(i, "Reporter", f"name {i}", ["Obs.reporter"], 1, None, ["Dana"]) for i in ("a", "b", "c")],
    )


def test_items_not_approved_are_rejected(handler, ask):
    request, result = ask(lambda: handler.review_renames(_renames()), {"approved": ["b"]})
    assert request["kind"] == "approve"
    assert request["items"][0]["before"] == "old a"
    assert (result.approved_ids, result.rejected_ids) == (["b"], ["a"])


def test_values_json_cannot_hold_still_reach_the_page(handler, ask):
    proposal = ValueMappingProposal("1 value", [ValueMapping("a", "Obs", "count", float("nan"), np.int64(3), "", 2)])
    request, _ = ask(lambda: handler.review_value_mappings(proposal), {"approved": []})
    assert (request["items"][0]["before"], request["items"][0]["after"]) == (None, 3)


def test_a_question_returns_the_text(handler, ask):
    request, text = ask(lambda: handler.answer("Who?", ["Dana"]), {"text": " Dana "})
    assert (request["question"], request["choices"], text) == ("Who?", ["Dana"], "Dana")


def test_new_records_are_confirmed_only_when_added(handler, ask):
    decisions = {"a": {"action": "add", "name": None}, "b": {"action": "use", "name": "name a"}}
    _, result = ask(lambda: handler.review_new_records(_records()), {"decisions": decisions})
    assert result == {"a": NewRecordDecision("add"), "b": NewRecordDecision("use", "name a")}
    assert handler.confirmed_records == {("Reporter", "name a")}


@pytest.mark.parametrize("groups", [None, [{"count": "3", "width": None}]])
def test_groups_are_returned_as_typed_or_skipped(handler, ask, groups):
    proposal = GroupSplitProposal(
        "Obs",
        4,
        "individualGroups",
        {"Width": "3 at 50"},
        {"Date": pd.Timestamp("2024-05-01")},
        3,
        [GroupFormField("count", "Int", True, [])],
        [{}],
        True,
        {"count": 3},
        {},
    )
    request, saved = ask(lambda: handler.split_groups(proposal), {"groups": groups})
    assert request["proposal"]["context"]["Date"].startswith("2024-05-01")
    assert request["proposal"]["fields"][0]["allowed_values"] == []
    assert saved == groups


def test_the_upload_shows_the_values_linked_by_spelling(handler, ask):
    link = {"column": "reporter", "value": "dana", "record_name": "Dana", "rows": 2}
    handler.on_event(AgentEvent("fk_links", {"sheets": {"Obs": [link]}}))
    request, selected = ask(lambda: handler.review_upload({"Obs": 3, "Other": 1}), {"sheets": ["Obs"]})
    assert request["links"] == [{"where": "Obs.reporter", "before": "dana", "after": "Dana", "rows": 2}]
    assert selected == {"Obs"}


def test_a_dry_run_never_offers_the_upload():
    handler = WebApprovalHandler(APP, "backend", dry_run=True)
    assert handler.review_upload({"Obs": 3}) == set()
    handler.finish({}, wait=0)


def test_only_a_real_yes_confirms(handler):
    returned = []
    threading.Thread(target=lambda: returned.append(handler.confirm("Add?")), daemon=True).start()
    page = Page(handler)
    request = page.request()
    assert page.answer(request["id"], {"yes": "no"}) == 400
    assert returned == []
    assert page.answer(request["id"], {"yes": False}) == 204


@pytest.mark.parametrize(
    "answer", [None, [], {}, {"approved": "a"}, {"approved": ["other"]}, {"approved": [["a"]]}, {"approved": None}]
)
def test_an_unreadable_answer_leaves_the_question_open(handler, answer):
    threading.Thread(target=lambda: handler.review_renames(_renames()), daemon=True).start()
    page = Page(handler)
    request = page.request()
    assert page.answer(request["id"], answer) == 400
    assert page.state()["request"]["id"] == request["id"]
    assert page.answer(request["id"], {"approved": []}) == 204


def test_a_late_answer_does_not_reach_the_next_question(handler, ask):
    first, _ = ask(lambda: handler.answer("One?"), {"text": "1"})
    assert Page(handler).answer(first["id"], {"text": "again"}) == 409
    second, text = ask(lambda: handler.answer("Two?"), {"text": "2"})
    assert second["id"] != first["id"]
    assert text == "2"


@pytest.mark.parametrize(
    "headers, status",
    [
        ({"Origin": "https://evil.test"}, 403),
        ({"Origin": None}, 403),
        ({"Host": "evil.test"}, 403),
        ({"Authorization": None}, 401),
        ({"Authorization": "Bearer wrong"}, 401),
        ({"Authorization": "Bearer é".encode()}, 401),
    ],
)
def test_other_sites_and_programs_are_refused(handler, headers, status):
    for method, path in (("GET", "/state"), ("POST", "/answer")):
        response, body = Page(handler).send(method, path, **headers)
        assert (response.status, body) == (status, None)


def test_the_preflight_allows_only_the_app(handler):
    response, _ = Page(handler).send("OPTIONS", "/state", Authorization=None)
    assert response.status == 204
    assert response.getheader("Access-Control-Allow-Origin") == APP
    assert response.getheader("Access-Control-Allow-Private-Network") == "true"
    response, _ = Page(handler, origin="https://evil.test").send("OPTIONS", "/state", Authorization=None)
    assert response.status == 403
    assert response.getheader("Access-Control-Allow-Origin") is None


@pytest.mark.parametrize("body", [None, b"", b"{", b"[]", b'{"id": 1}', b"x" * 1_000_001])
def test_a_malformed_message_is_refused(handler, body):
    assert Page(handler).send("POST", "/answer", body)[0].status == 400


def test_the_result_is_kept_until_the_page_has_it(handler):
    waiting = threading.Thread(target=lambda: handler.finish({"uploaded": 2}), daemon=True)
    waiting.start()
    page = Page(handler)
    while (state := page.state())["result"] is None:
        time.sleep(0.01)
    assert state["result"] == {"uploaded": 2}
    waiting.join(3)
    assert not waiting.is_alive()


@pytest.mark.parametrize("url", ["http://app.example.test", "app.example.test", "", "ftp://localhost", "https://"])
def test_an_app_address_that_is_not_safe_is_refused(url):
    with pytest.raises(ValueError):
        app_origin(url)


def test_the_origin_ignores_the_path():
    assert app_origin("https://App.example.test/some/#/page") == APP
    assert app_origin("http://localhost:5173") == "http://localhost:5173"


def test_plain_goes_into_lists_and_keeps_text():
    assert plain({"a": [np.float64("inf"), True, "é"], 1: np.bool_(False)}) == {"a": [None, True, "é"], "1": False}
