import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import pytest  # noqa: E402

from eval_pipeline import build_parser, effective_work_ahead, parse_args  # noqa: E402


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
