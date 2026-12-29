import datetime
import json
import math

import pytest
import requests

from amplify_excel_migrator.agent.resolvers.fk_jebadiah import (
    SAME_PERSON_QUESTION,
    JebadiahClient,
    JebadiahUnavailable,
    build_prompt,
)


def logprobs_for(p):
    return (1.3319 * math.log(p / (1 - p)), 0.0)


def state_of(prompt):
    return prompt.split("STATE:\n")[1].split("\n\nQUESTION")[0]


def tokens(**logprobs):
    return [{"token": token, "logprob": logprob} for token, logprob in logprobs.items()]


class FakeReply:
    def __init__(self, payload=None, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} error")

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


class FakeOllama:
    """Answers /api/generate by the record name in the prompt, and /api/show by `show_status`."""

    def __init__(self, probabilities=None, top_logprobs=None, status=200, show_status=200, error=None, payload=None):
        self.probabilities = probabilities or {}
        self.top_logprobs = top_logprobs
        self.status = status
        self.show_status = show_status
        self.error = error
        self.payload = payload
        self.calls = []

    def __call__(self, url, json=None, timeout=None):
        self.calls.append({"url": url, "json": json, "timeout": timeout})
        if self.error is not None:
            raise self.error
        if url.endswith("/api/show"):
            return FakeReply({}, self.show_status)
        if self.payload is not None:
            return FakeReply(self.payload, self.status)
        return FakeReply({"logprobs": [{"top_logprobs": self._top_logprobs(json["prompt"])}]}, self.status)

    def _top_logprobs(self, prompt):
        if self.top_logprobs is not None:
            return self.top_logprobs
        a, b = logprobs_for(self.probabilities[_record_of(prompt)])
        return tokens(A=a, B=b)

    @property
    def records_asked(self):
        return [_record_of(c["json"]["prompt"]) for c in self.calls]


def _record_of(prompt):
    return json.loads(state_of(prompt))["existing record"]


def test_prompt_matches_the_models_chat_format():
    expected = (
        "<|im_start|>system\nYou are a decision function. Answer with the single letter of the best option and "
        'nothing else.<|im_end|>\n<|im_start|>user\nSTATE:\n{"cell":"דרור גילט","existing record":"דרור גלעד"}'
        "\n\nQUESTION: " + SAME_PERSON_QUESTION + "\n\nOPTIONS:\nA. true: yes\nB. false: no\n\n"
        "Answer with the label of one option and nothing else.<|im_end|>\n<|im_start|>assistant\n"
        "<think>\n\n</think>\n\n"
    )

    assert build_prompt("דרור גילט", "דרור גלעד") == expected


def test_question_wording_is_the_one_from_the_spike():
    assert SAME_PERSON_QUESTION == (
        "The cell and the existing record name the same person or place, and differ only by a spelling variant, "
        "a typo, transliteration, a missing or added title, or punctuation."
    )


def test_state_stays_one_json_line_for_awkward_text():
    state = state_of(build_prompt('ab"c\nd', "גלעד ״ x"))

    assert "\n" not in state
    assert json.loads(state) == {"cell": 'ab"c\nd', "existing record": "גלעד ״ x"}


@pytest.mark.parametrize("cell, in_state", [(42, 42), (None, None), (datetime.date(2026, 1, 2), "2026-01-02")])
def test_non_string_cells_do_not_crash(cell, in_state):
    assert json.loads(state_of(build_prompt(cell, "x")))["cell"] == in_state


def test_yes_probability_applies_the_noul_temperature():
    client = JebadiahClient(post=FakeOllama(top_logprobs=tokens(A=-0.1, B=-3.0)))

    assert client.yes_probability("a", "b") == pytest.approx(0.8982, abs=1e-3)


def test_request_asks_ollama_for_one_raw_token_with_logprobs():
    fake = FakeOllama(probabilities={"b": 0.5})

    JebadiahClient(model="m", base_url="http://host:1/", post=fake).yes_probability("a", "b")

    call = fake.calls[0]
    assert call["url"] == "http://host:1/api/generate"
    assert call["timeout"] == 300.0
    assert call["json"] == {
        "model": "m",
        "prompt": build_prompt("a", "b"),
        "raw": True,
        "stream": False,
        "think": False,
        "logprobs": True,
        "top_logprobs": 20,
        "options": {"num_predict": 1, "temperature": 0},
    }


def test_first_occurrence_of_a_token_wins():
    repeated = [{"token": "A", "logprob": -0.1}, {"token": "B", "logprob": -3.0}, {"token": "A", "logprob": -9.0}]
    client = JebadiahClient(post=FakeOllama(top_logprobs=repeated))

    assert client.yes_probability("a", "b") == pytest.approx(0.8982, abs=1e-3)


def test_missing_label_is_floored_at_the_lowest_returned_logprob():
    missing = JebadiahClient(post=FakeOllama(top_logprobs=tokens(A=-0.1, x=-9.0)))
    present = JebadiahClient(post=FakeOllama(top_logprobs=tokens(A=-0.1, B=-9.0)))

    assert missing.yes_probability("a", "b") == pytest.approx(present.yes_probability("a", "b"))


@pytest.mark.parametrize(
    "fake",
    [
        FakeOllama(top_logprobs=tokens(x=-0.1, y=-3.0)),
        FakeOllama(top_logprobs=[]),
        FakeOllama(payload={"logprobs": []}),
        FakeOllama(payload={"response": "A"}),
        FakeOllama(payload={"logprobs": None}),
    ],
    ids=["neither label", "no tokens", "empty logprobs", "no logprobs key", "null logprobs"],
)
def test_reply_without_labels_raises_unavailable(fake):
    with pytest.raises(JebadiahUnavailable):
        JebadiahClient(post=fake).yes_probability("a", "b")


def test_http_error_raises_unavailable():
    client = JebadiahClient(post=FakeOllama(probabilities={"b": 0.9}, status=500))

    with pytest.raises(JebadiahUnavailable):
        client.yes_probability("a", "b")


@pytest.mark.parametrize("error", [requests.ConnectionError("refused"), requests.Timeout("too slow")])
def test_connection_error_and_timeout_raise_unavailable(error):
    with pytest.raises(JebadiahUnavailable):
        JebadiahClient(post=FakeOllama(error=error)).yes_probability("a", "b")


def test_non_json_reply_raises_unavailable():
    client = JebadiahClient(post=FakeOllama(payload=ValueError("not json")))

    with pytest.raises(JebadiahUnavailable):
        client.yes_probability("a", "b")


def test_check_passes_when_the_model_is_present():
    fake = FakeOllama()

    JebadiahClient(model="m", base_url="http://host:1", post=fake).check()

    assert [(c["url"], c["json"]) for c in fake.calls] == [("http://host:1/api/show", {"model": "m"})]


def test_check_names_the_pull_command_when_the_model_is_missing():
    client = JebadiahClient(model="m", post=FakeOllama(show_status=404))

    with pytest.raises(JebadiahUnavailable, match="ollama pull m"):
        client.check()


def test_check_names_the_url_when_ollama_is_unreachable():
    client = JebadiahClient(base_url="http://host:1", post=FakeOllama(error=requests.ConnectionError("refused")))

    with pytest.raises(JebadiahUnavailable, match="http://host:1"):
        client.check()


def test_check_reports_other_http_errors_without_the_pull_command():
    client = JebadiahClient(post=FakeOllama(show_status=500))

    with pytest.raises(JebadiahUnavailable) as raised:
        client.check()

    assert "500" in str(raised.value)
    assert "ollama pull" not in str(raised.value)
