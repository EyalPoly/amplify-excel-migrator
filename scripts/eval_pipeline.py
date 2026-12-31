"""Run the deterministic PreparationPipeline against a workbook and score it, mirroring
scripts/eval_agent_trajectory.py so the two approaches can be compared on the same data.

Example:
    .venv/bin/python scripts/eval_pipeline.py \
        --excel "/path/to/med data 1-5000.xlsx" \
        --sheet-as Observation --model qwen3.5-text:4b \
        --answer groupId=<a group name> \
        --out scripts/pipeline_output.json
"""

import argparse
import json
import logging
import time
from getpass import getpass
from typing import Any, Callable, Dict, List, Optional, Tuple

import pandas as pd

from amplify_excel_migrator.agent.llm.base import RETRY_REASON
from amplify_excel_migrator.agent.models import AgentEvent
from amplify_excel_migrator.agent.pipeline import DEFAULT_REVIEW_BATCH, PreparationPipeline
from amplify_excel_migrator.agent.resolvers.base import RESOLVER_MAX_TOKENS
from amplify_excel_migrator.agent.resolvers.fk import FkResolver
from amplify_excel_migrator.agent.resolvers.fk_jebadiah import (
    DEFAULT_MODEL,
    DEFAULT_URL,
    JebadiahClient,
    JebadiahFkResolver,
    JebadiahUnavailable,
)
from amplify_excel_migrator.agent.resolvers.group_split import GroupSplitResolver
from amplify_excel_migrator.agent.resolvers.header import HeaderResolver
from amplify_excel_migrator.agent.resolvers.missing_required import MissingRequiredResolver
from amplify_excel_migrator.agent.resolvers.value import ValueResolver
from amplify_excel_migrator.agent.schema_provider import build_schema_provider
from amplify_excel_migrator.agent.timing import TimedProvider, TimingRecorder, format_summary, summarize
from amplify_excel_migrator.agent.work_ahead import DEFAULT_WORK_AHEAD
from amplify_excel_migrator.agent.workbook import WorkbookEditor
from amplify_excel_migrator.client import AmplifyClient
from amplify_excel_migrator.core import ConfigManager
from amplify_excel_migrator.data import DataTransformer, InMemoryExcelReader
from amplify_excel_migrator.migration import MigrationOrchestrator
from amplify_excel_migrator.schema import FieldParser

from eval_agent_trajectory import (  # sibling script; scripts/ is sys.path[0] when run directly
    DiscerningReviewer,
    MockUploader,
    _PacedProvider,
    build_field_enum_values,
    build_fk_fields,
    build_provider,
    load_ground_truth,
    parse_answers,
)


def effective_work_ahead(requested: int, turn_delay: float) -> int:
    """Pacing sleeps before every call, so working ahead can overlap at most one request with it."""
    return min(requested, 1) if turn_delay > 0 else requested


class DelayedReviewer:
    """Waits before each prompt, standing in for a person reading it, so that working ahead can be measured."""

    def __init__(self, inner: Any, delay: float, sleep: Callable[[float], None] = time.sleep):
        self._inner, self._delay, self._sleep = inner, delay, sleep

    def review_renames(self, proposal: Any) -> Any:
        self._sleep(self._delay)
        return self._inner.review_renames(proposal)

    def review_value_mappings(self, proposal: Any) -> Any:
        self._sleep(self._delay)
        return self._inner.review_value_mappings(proposal)

    def review_new_records(self, proposal: Any) -> Any:
        self._sleep(self._delay)
        return self._inner.review_new_records(proposal)

    def review_upload(self, ready: Any) -> Any:
        self._sleep(self._delay)
        return self._inner.review_upload(ready)

    def answer(self, question: str, choices: Optional[List[str]] = None) -> str:
        self._sleep(self._delay)
        return self._inner.answer(question, choices)

    def split_groups(self, proposal: Any) -> Any:
        self._sleep(self._delay)
        return self._inner.split_groups(proposal)


def _non_negative_int(text: str) -> int:
    value = int(text)
    if value < 0:
        raise argparse.ArgumentTypeError("must be 0 or more")
    return value


def _positive_int(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be 1 or more")
    return value


class _TimedPacedProvider(_PacedProvider):
    """Records the pacing sleep as its own span so it is reported as pacing, not as local work."""

    def __init__(self, inner: Any, delay: float, recorder: TimingRecorder):
        super().__init__(inner, delay)
        self._recorder = recorder

    def generate(self, system, messages, tools):
        with self._recorder.stage("pace", kind="pacing"):
            time.sleep(self._delay)
        return self._inner.generate(system, messages, tools)


class PromptRecorder:
    """Saves the first attempt of every FK and value question, to replay them against a model server later."""

    def __init__(self, inner: Any, recorder: TimingRecorder, path: str):
        self._inner = inner
        self._recorder = recorder
        self._path = path
        open(path, "w", encoding="utf-8").close()

    def generate(self, system, messages, tools):
        stage = self._recorder.current_stage()
        if stage in ("fk", "value") and RETRY_REASON.get() is None:
            line = {"stage": stage, "system": system, "user": messages[0].content, "tool": vars(tools[0])}
            with open(self._path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(line, ensure_ascii=False) + "\n")
        return self._inner.generate(system, messages, tools)


def describe_run(args: argparse.Namespace) -> Dict[str, str]:
    """What the run used, so that the output files of two runs can be told apart."""
    described = {"model": args.model, "fk_resolver": args.fk_resolver}
    if args.fk_resolver == "jebadiah":
        described["jebadiah_model"] = args.jebadiah_model
    return described


def save_partial(
    path: str, run: Dict[str, str], events: List[Dict[str, Any]], recorder: TimingRecorder, error: BaseException
) -> None:
    """A crashed run still leaves its timing and events behind, since the slow part is often what crashed."""
    out = {
        **run,
        "crashed": f"{type(error).__name__}: {error}",
        "timing": summarize(recorder),
        "events": events,
    }
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(out, fh, ensure_ascii=False, indent=2, default=str)


def stamp_event(event: AgentEvent, recorder: TimingRecorder) -> Dict[str, Any]:
    return {"kind": event.kind, "payload": event.payload, "ts": recorder.now()}


def _bucket(items: List[Dict[str, Any]]) -> Dict[str, Any]:
    rows = sum(item.get("rows", item.get("count", 0)) for item in items)
    return {"groups": len(items), "rows": rows, "items": items}


def rows_by_outcome(report: Any) -> Dict[str, Any]:
    """Row sums per bucket may overlap when a row fails for two reasons; `failing` is the distinct total."""
    unanswered = [v for v in report.needs_value if v["reason"] == "no answer given"]
    no_route = [v for v in report.needs_value if v["reason"] != "no answer given"]
    # A group the pipeline recorded is also still failing, so it would otherwise be counted again as a remaining one.
    recorded = {_group_key(g) for g in [*report.needs_human, *report.needs_create, *report.needs_value]}
    never_asked = [g for g in report.remaining_groups if _group_key(g) not in recorded]
    return {
        "uploaded": report.uploaded,
        "failing": report.failing_rows,
        "waiting_on_human": _bucket([*report.needs_human, *report.needs_create, *unanswered]),
        "no_route": _bucket([*no_route, *never_asked]),
    }


def _group_key(item: Dict[str, Any]) -> Tuple[Any, Any, str]:
    return item["sheet"], item["column"], str(item.get("value"))


def group_forms(events: List[Dict[str, Any]]) -> Dict[str, Any]:
    forms = [e["payload"] for e in events if e["kind"] == "group_form"]
    drafted = sum(1 for form in forms if form["drafted_by_model"])
    return {
        "drafted": drafted,
        "undrafted": len(forms) - drafted,
        "skipped": sum(1 for form in forms if form["outcome"] == "skipped"),
        "forms": [{key: form[key] for key in ("row", "cells", "draft", "outcome")} for form in forms],
    }


def foreign_key_prompts(events: List[Dict[str, Any]]) -> int:
    """How often a person was asked about unmatched foreign keys, mapping proposals aside: single picks and lists of
    new records. Also counts the events of older output files, to compare runs."""
    picks = [
        e
        for e in events
        if e["kind"] == "human_answer" and "matches no record. Pick the one" in e["payload"].get("question", "")
    ]
    return len(picks) + sum(1 for e in events if e["kind"] == "new_record_proposal")


def score(events: List[Dict[str, Any]], report: Any) -> Dict[str, Any]:
    kinds = [e["kind"] for e in events]
    new_record_lists = [e for e in events if e["kind"] == "new_record_proposal"]
    return {
        "finished": kinds[-1] == "report" if kinds else False,
        "uploaded": report.uploaded,
        "final_clean": report.final_clean,
        "rows": rows_by_outcome(report),
        "counts": {
            "rename_batches": kinds.count("rename_proposal"),
            "value_mapping_batches": kinds.count("value_mapping_proposal"),
            "missing_required_resolutions": kinds.count("missing_required_resolution"),
            "value_resolutions": kinds.count("value_resolution"),
            "human_answers": kinds.count("human_answer"),
            "dry_runs": kinds.count("dry_run"),
            "upload_attempts": kinds.count("upload_result"),
            "foreign_key_prompts": foreign_key_prompts(events),
            "new_record_lists": len(new_record_lists),
            "new_records_listed": sum(len(e["payload"]["records"]) for e in new_record_lists),
            "records_created": kinds.count("record_created"),
        },
        "group_forms": group_forms(events),
        "needs_create": report.needs_create,
        "needs_human": report.needs_human,
        "needs_value": report.needs_value,
        "unresolved_headers": report.unresolved_headers,
        "remaining_groups": report.remaining_groups,
    }


def _jebadiah_client(args: argparse.Namespace) -> JebadiahClient:
    return JebadiahClient(model=args.jebadiah_model, base_url=args.jebadiah_url)


def check_fk_resolver(args: argparse.Namespace) -> None:
    if args.fk_resolver != "jebadiah":
        return
    try:
        _jebadiah_client(args).check()
    except JebadiahUnavailable as error:
        raise SystemExit(str(error))


def build_fk_resolver(args: argparse.Namespace, provider: Any, max_tokens: int) -> Any:
    if args.fk_resolver == "jebadiah":
        return JebadiahFkResolver(_jebadiah_client(args))
    return FkResolver(provider, max_tokens=max_tokens)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser()
    p.add_argument("--excel", required=True)
    p.add_argument("--sheet", default=None)
    p.add_argument("--sheet-as", default="Observation")
    p.add_argument("--model", default="qwen3.5-text:4b")
    p.add_argument("--base-url", default="http://localhost:11434/v1")
    p.add_argument("--api-key", default="ollama")
    p.add_argument("--temperature", type=float, default=0.1)
    p.add_argument(
        "--reasoning-effort",
        default="none",
        choices=["none", "low", "medium", "high", "omit"],
        help="'none' turns thinking off; 'omit' does not send the parameter, for backends that reject it.",
    )
    p.add_argument("--max-tokens", type=int, default=None)
    p.add_argument("--max-rounds", type=int, default=5)
    p.add_argument("--turn-delay", type=float, default=0.0)
    p.add_argument(
        "--work-ahead",
        type=_non_negative_int,
        default=DEFAULT_WORK_AHEAD,
        help="Background model requests while a proposal is reviewed; 0 asks each question when reached. "
        "Capped at 1 when --turn-delay is above 0.",
    )
    p.add_argument(
        "--review-batch",
        type=_positive_int,
        default=DEFAULT_REVIEW_BATCH,
        help="Most mappings of one column reviewed in a single proposal; 1 proposes each on its own.",
    )
    p.add_argument(
        "--review-delay",
        type=float,
        default=0.0,
        help="Seconds the scripted reviewer waits before each prompt, to stand in for a person reading it.",
    )
    p.add_argument(
        "--fk-resolver",
        choices=["llm", "jebadiah"],
        default="llm",
        help="What decides unmatched foreign keys: --model, or a local Jebadiah model served by Ollama.",
    )
    p.add_argument("--jebadiah-model", default=DEFAULT_MODEL)
    p.add_argument("--jebadiah-url", default=DEFAULT_URL, help="Ollama root URL; a trailing /v1 is dropped.")
    p.add_argument("--out", default="scripts/pipeline_output.json")
    p.add_argument("--ground-truth", default="evals/header_ground_truth.yaml")
    p.add_argument(
        "--save-prompts",
        metavar="FILE",
        help="Write each first FK and value prompt to FILE as JSON lines. They hold real record names: never commit them.",
    )
    p.add_argument(
        "--answer",
        action="append",
        metavar="FIELD=VALUE",
        help="Scripted human answer for a required field the pipeline asks about (repeatable), e.g. groupId=Sharks.",
    )
    p.add_argument(
        "--pick-first",
        action="store_true",
        help="Answer a foreign-key pick with its first choice (a person named in the cell comes first) instead of declining.",
    )
    return p


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    args = build_parser().parse_args(argv)
    if args.reasoning_effort == "omit":
        args.reasoning_effort = None
    return args


def main() -> None:
    args = parse_args()
    check_fk_resolver(args)

    # Before the Cognito prompt, so a bad fixture path or --answer fails before you type a password.
    ground_truth = load_ground_truth(args.ground_truth)
    answers = parse_answers(args.answer)

    logging.getLogger("amplify_excel_migrator").setLevel(logging.WARNING)

    cfg = ConfigManager().load()
    if not cfg:
        raise SystemExit("No config found. Run 'amplify-migrator config' first.")

    from amplify_auth import CognitoAuthProvider
    from amplify_excel_migrator.core import SUPER_ADMINS

    auth = CognitoAuthProvider(
        user_pool_id=cfg["user_pool_id"],
        client_id=cfg["client_id"],
        region=cfg["region"],
        admin_group_name=cfg.get("admin_group_name") or SUPER_ADMINS,
    )
    if not auth.authenticate(cfg["username"], getpass("Admin Password: ")):
        raise SystemExit("Authentication failed.")

    client = AmplifyClient(
        api_endpoint=cfg["api_endpoint"],
        auth_provider=auth,
        composite_unique_fields=cfg.get("composite_unique_fields", {}),
    )
    field_parser = FieldParser()
    schema_provider, enums = build_schema_provider(client, field_parser)
    field_enum_values = build_field_enum_values(client, field_parser, args.sheet_as, enums)

    df = pd.read_excel(args.excel, sheet_name=args.sheet) if args.sheet else pd.read_excel(args.excel)
    workbook = WorkbookEditor({args.sheet_as: df})

    orchestrator = MigrationOrchestrator(
        excel_reader=InMemoryExcelReader(),
        data_transformer=DataTransformer(
            field_parser,
            default_fk_values=cfg.get("default_fk_values", {}),
            fill_unknown=cfg.get("fill_unknown", False),
        ),
        amplify_client=client,
        field_parser=field_parser,
        batch_uploader=MockUploader(),
    )
    orchestrator.set_sheets(workbook.sheets())

    recorder = TimingRecorder()
    model_provider: Any = build_provider(args)
    if args.save_prompts:
        model_provider = PromptRecorder(model_provider, recorder, args.save_prompts)
    provider: Any = TimedProvider(model_provider, recorder)
    if args.turn_delay > 0:
        # Outside the timed call so the pacing sleep is not counted as model latency.
        provider = _TimedPacedProvider(provider, args.turn_delay, recorder)

    max_tokens = args.max_tokens or RESOLVER_MAX_TOKENS
    events: List[Dict[str, Any]] = []
    reviewer: Any = DiscerningReviewer(
        field_enum_values,
        ground_truth,
        answers=answers,
        pick_first=args.pick_first,
        fk_fields=build_fk_fields(client, field_parser, args.sheet_as),
    )
    if args.review_delay > 0:
        reviewer = DelayedReviewer(reviewer, args.review_delay)
    pipeline = PreparationPipeline(
        provider=provider,
        orchestrator=orchestrator,
        workbook=workbook,
        approval_handler=reviewer,
        schema_provider=schema_provider,
        event_sink=lambda e: events.append(stamp_event(e, recorder)),
        header_resolver=HeaderResolver(provider, max_tokens=max_tokens),
        fk_resolver=build_fk_resolver(args, provider, max_tokens),
        missing_required_resolver=MissingRequiredResolver(provider, max_tokens=max_tokens),
        value_resolver=ValueResolver(provider, max_tokens=max_tokens),
        group_split_resolver=GroupSplitResolver(provider, max_tokens=max_tokens),
        max_rounds=args.max_rounds,
        timing=recorder,
        work_ahead=effective_work_ahead(args.work_ahead, args.turn_delay),
        review_batch=args.review_batch,
    )

    try:
        report = pipeline.run()
    except BaseException as exc:
        save_partial(args.out, describe_run(args), events, recorder, exc)
        print(format_summary(summarize(recorder)))
        raise
    timing = summarize(recorder)
    out = {
        **describe_run(args),
        "score": score(events, report),
        "timing": timing,
        "events": events,
    }
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(out, fh, ensure_ascii=False, indent=2, default=str)
    print(json.dumps(out["score"], ensure_ascii=False, indent=2, default=str))
    print()
    print(format_summary(timing))


if __name__ == "__main__":
    main()
