import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import pytest  # noqa: E402

import eval_pipeline  # noqa: E402
from eval_pipeline import (  # noqa: E402
    build_fk_resolver,
    build_parser,
    describe_run,
    effective_work_ahead,
    parse_args,
)

from amplify_excel_migrator.agent.resolvers.fk import FkResolver  # noqa: E402
from amplify_excel_migrator.agent.resolvers.fk_jebadiah import (  # noqa: E402
    DEFAULT_MODEL,
    DEFAULT_URL,
    JebadiahClient,
    JebadiahFkResolver,
    JebadiahUnavailable,
)


def test_defaults_use_the_qwen35_4b_text_model_with_thinking_off():
    args = build_parser().parse_args(["--excel", "x.xlsx"])

    assert args.model == "qwen3.5-text:4b"
    assert args.reasoning_effort == "none"


def test_pick_first_is_off_unless_asked_for():
    assert build_parser().parse_args(["--excel", "x.xlsx"]).pick_first is False
    assert build_parser().parse_args(["--excel", "x.xlsx", "--pick-first"]).pick_first is True


def test_explicit_flags_override_the_defaults():
    args = build_parser().parse_args(["--excel", "x.xlsx", "--model", "qwen2.5-agent:7b", "--reasoning-effort", "high"])

    assert args.model == "qwen2.5-agent:7b"
    assert args.reasoning_effort == "high"


def test_omit_leaves_reasoning_effort_out_of_the_provider_settings():
    args = parse_args(["--excel", "x.xlsx", "--reasoning-effort", "omit"])

    assert args.reasoning_effort is None


def test_work_ahead_defaults_to_the_pipeline_default():
    from amplify_excel_migrator.agent.work_ahead import DEFAULT_WORK_AHEAD

    args = parse_args(["--excel", "x.xlsx"])

    assert args.work_ahead == DEFAULT_WORK_AHEAD
    assert args.review_delay == 0


def test_negative_work_ahead_is_rejected_by_the_parser(capsys):
    with pytest.raises(SystemExit):
        parse_args(["--excel", "x.xlsx", "--work-ahead=-1"])

    assert "--work-ahead" in capsys.readouterr().err


def test_review_batch_defaults_to_the_pipeline_default():
    assert parse_args(["--excel", "x.xlsx"]).review_batch == 10


def test_review_batch_below_one_is_rejected_by_the_parser(capsys):
    with pytest.raises(SystemExit):
        parse_args(["--excel", "x.xlsx", "--review-batch=0"])

    assert "--review-batch: must be 1 or more" in capsys.readouterr().err


@pytest.mark.parametrize("requested, delay, expected", [(4, 0, 4), (4, 0.5, 1), (0, 0.5, 0), (1, 0.5, 1)])
def test_turn_delay_caps_work_ahead_at_one(requested, delay, expected):
    assert effective_work_ahead(requested, delay) == expected


def test_fk_resolver_defaults_to_the_llm_resolver():
    args = parse_args(["--excel", "x.xlsx"])

    assert args.fk_resolver == "llm"
    assert (args.jebadiah_model, args.jebadiah_url) == (DEFAULT_MODEL, DEFAULT_URL)
    assert isinstance(build_fk_resolver(args, provider=None, max_tokens=100), FkResolver)


def test_jebadiah_flag_builds_the_jebadiah_resolver_with_its_model_and_url():
    args = parse_args(
        ["--excel", "x.xlsx", "--fk-resolver", "jebadiah", "--jebadiah-model", "m", "--jebadiah-url", "http://h:1"]
    )

    resolver = build_fk_resolver(args, provider=None, max_tokens=100)

    assert isinstance(resolver, JebadiahFkResolver)
    assert (resolver.client.model, resolver.client.base_url) == ("m", "http://h:1")


def test_unknown_fk_resolver_is_rejected(capsys):
    with pytest.raises(SystemExit):
        parse_args(["--excel", "x.xlsx", "--fk-resolver", "other"])

    assert "--fk-resolver" in capsys.readouterr().err


def test_unusable_jebadiah_stops_before_the_run(monkeypatch):
    def unusable(self):
        raise JebadiahUnavailable(f"Run: ollama pull {self.model}")

    def not_reached(*args, **kwargs):
        raise AssertionError("the run went on past the check")

    monkeypatch.setattr(JebadiahClient, "check", unusable)
    monkeypatch.setattr(eval_pipeline, "load_ground_truth", not_reached)
    monkeypatch.setattr(eval_pipeline, "getpass", not_reached)
    monkeypatch.setattr("sys.argv", ["eval_pipeline.py", "--excel", "x.xlsx", "--fk-resolver", "jebadiah"])

    with pytest.raises(SystemExit, match="ollama pull"):
        eval_pipeline.main()


def test_llm_resolver_is_not_checked_against_jebadiah(monkeypatch):
    def not_reached(self):
        raise AssertionError("checked a model that is not used")

    monkeypatch.setattr(JebadiahClient, "check", not_reached)

    eval_pipeline.check_fk_resolver(parse_args(["--excel", "x.xlsx"]))


def test_run_description_names_the_default_resolver():
    args = parse_args(["--excel", "x.xlsx"])

    assert describe_run(args) == {"model": "qwen3.5-text:4b", "fk_resolver": "llm"}


def test_run_description_names_the_jebadiah_model():
    args = parse_args(["--excel", "x.xlsx", "--fk-resolver", "jebadiah", "--jebadiah-model", "m"])

    assert describe_run(args) == {"model": "qwen3.5-text:4b", "fk_resolver": "jebadiah", "jebadiah_model": "m"}
