import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from eval_pipeline import build_parser  # noqa: E402


def test_defaults_use_the_qwen35_4b_text_model_with_thinking_off():
    args = build_parser().parse_args(["--excel", "x.xlsx"])

    assert args.model == "qwen3.5-text:4b"
    assert args.reasoning_effort == "none"


def test_explicit_flags_override_the_defaults():
    args = build_parser().parse_args(["--excel", "x.xlsx", "--model", "qwen2.5-agent:7b", "--reasoning-effort", "high"])

    assert args.model == "qwen2.5-agent:7b"
    assert args.reasoning_effort == "high"
