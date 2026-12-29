import datetime
import json
import logging
import math

import pytest
import requests

from amplify_excel_migrator.agent.resolvers.fk import FkResolution
from amplify_excel_migrator.agent.resolvers.fk_jebadiah import (
    DEFAULT_MODEL,
    DEFAULT_URL,
    SAME_PERSON_QUESTION,
    JebadiahClient,
    JebadiahFkResolver,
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


def candidates(*names):
    return [{"name": name, "id": f"id-{i}", "score": 0.5} for i, name in enumerate(names)]


def resolver_for(fake, **kwargs):
    return JebadiahFkResolver(JebadiahClient(post=fake), **kwargs)


def resolve(resolver, *names, value="דרור גילט"):
    return resolver.resolve("Observation", "reporter", value, candidates(*names))


def test_clear_match_maps_to_the_candidate_name():
    fake = FakeOllama({"דרור גלעד": 0.9})

    assert resolve(resolver_for(fake), "דרור גלעד") == FkResolution("map", "דרור גלעד")


def test_best_candidate_wins_even_when_it_is_second():
    fake = FakeOllama({"a": 0.6, "b": 0.9, "c": 0.7})

    assert resolve(resolver_for(fake), "a", "b", "c") == FkResolution("map", "b")


def test_tie_keeps_the_earlier_candidate():
    fake = FakeOllama({"a": 0.8, "b": 0.8})

    assert resolve(resolver_for(fake), "a", "b") == FkResolution("map", "a")


@pytest.mark.parametrize(
    "p, expected",
    [
        (0.501, FkResolution("map", "a")),
        (0.499, FkResolution("create", None)),
        (0.05, FkResolution("create", None)),
    ],
)
def test_thresholds(p, expected):
    assert resolve(resolver_for(FakeOllama({"a": p})), "a") == expected


def test_exactly_the_threshold_maps():
    fake = FakeOllama(top_logprobs=tokens(A=-1.0, B=-1.0))

    assert resolve(resolver_for(fake), "a") == FkResolution("map", "a")


def test_only_the_top_three_candidates_are_asked():
    fake = FakeOllama({"a": 0.1, "b": 0.2, "c": 0.3, "d": 0.9, "e": 0.9})

    result = resolve(resolver_for(fake), "a", "b", "c", "d", "e")

    assert result == FkResolution("create", None)
    assert fake.records_asked == ["a", "b", "c"]


def test_fewer_than_three_candidates_asks_each_once():
    fake = FakeOllama({"a": 0.1, "b": 0.2})

    resolve(resolver_for(fake), "a", "b")

    assert fake.records_asked == ["a", "b"]


def test_no_candidates_returns_none_without_a_call():
    fake = FakeOllama()

    assert resolve(resolver_for(fake)) is None
    assert fake.calls == []


def test_ollama_failure_returns_none_and_stops_asking(caplog):
    fake = FakeOllama({"a": 0.9, "b": 0.1}, error=requests.Timeout("too slow"))
    resolver = resolver_for(fake)

    with caplog.at_level(logging.WARNING):
        assert resolve(resolver, "a", "b") is None

    assert len(fake.calls) == 1
    assert resolver.client.model in caplog.text and resolver.client.base_url in caplog.text

    fake.error = None
    assert resolve(resolver, "a", "b") == FkResolution("map", "a")


def test_failure_after_a_match_does_not_keep_the_partial_answer():
    class FailsOnSecondCall(FakeOllama):
        def __call__(self, url, json=None, timeout=None):
            if len(self.calls) == 1:
                self.error = requests.ConnectionError("gone")
            return super().__call__(url, json=json, timeout=timeout)

    fake = FailsOnSecondCall({"a": 0.9, "b": 0.1, "c": 0.1})

    assert resolve(resolver_for(fake), "a", "b", "c") is None
    assert len(fake.calls) == 2


def test_repeat_question_asks_ollama_once_across_sheets_and_columns():
    fake = FakeOllama({"a": 0.9, "b": 0.1, "c": 0.1})
    resolver = resolver_for(fake)

    first = resolver.resolve("Observation", "reporter", "v", candidates("a", "b", "c"))
    second = resolver.resolve("Sighting", "photographer", "v", candidates("a", "b", "c"))

    assert first == second == FkResolution("map", "a")
    assert len(fake.calls) == 3


def test_custom_threshold_and_top_n_are_used():
    fake = FakeOllama({"a": 0.6, "b": 0.9})

    result = resolve(resolver_for(fake, map_threshold=0.7, top_n=1), "a", "b")

    assert result == FkResolution("create", None)
    assert fake.records_asked == ["a"]


@pytest.mark.parametrize("kwargs", [{"map_threshold": -0.1}, {"map_threshold": 1.1}, {"top_n": 0}])
def test_invalid_arguments_raise_value_error(kwargs):
    with pytest.raises(ValueError):
        JebadiahFkResolver(**kwargs)


def test_default_resolver_uses_the_default_model_and_url():
    client = JebadiahFkResolver().client

    assert (client.model, client.base_url) == (DEFAULT_MODEL, DEFAULT_URL)


@pytest.mark.parametrize("url", ["http://host:1/v1", "http://host:1/v1/"])
def test_a_trailing_v1_is_dropped_from_the_url(url):
    fake = FakeOllama()

    JebadiahClient(base_url=url, post=fake).check()

    assert fake.calls[0]["url"] == "http://host:1/api/show"


@pytest.mark.parametrize("url", ["http://v1:11434", "http://host/v1/ollama", "http://host/apiv1"])
def test_v1_elsewhere_in_the_url_is_kept(url):
    assert JebadiahClient(base_url=url).base_url == url
