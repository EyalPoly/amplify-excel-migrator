"""The `prepare` command: run the LLM pipeline on a workbook with a person approving every fix, in the terminal or the
app's Import review page."""

import logging
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, NoReturn, Optional, Set, Tuple

import pandas as pd

from amplify_auth import CognitoAuthProvider

from amplify_excel_migrator.agent.llm.openai_compatible import OpenAICompatibleProvider
from amplify_excel_migrator.agent.models import AgentEvent
from amplify_excel_migrator.agent.pipeline import PipelineReport, PreparationPipeline
from amplify_excel_migrator.agent.resolvers.fk import FkResolver
from amplify_excel_migrator.agent.resolvers.fk_jebadiah import JebadiahClient, JebadiahFkResolver, JebadiahUnavailable
from amplify_excel_migrator.agent.resolvers.group_split import GroupSplitResolver
from amplify_excel_migrator.agent.resolvers.header import HeaderResolver
from amplify_excel_migrator.agent.resolvers.missing_required import MissingRequiredResolver
from amplify_excel_migrator.agent.resolvers.value import ValueResolver
from amplify_excel_migrator.agent.schema_provider import build_schema_provider
from amplify_excel_migrator.agent.workbook import WorkbookEditor
from amplify_excel_migrator.cli.terminal_approval import TerminalApprovalHandler, confirmed, printable
from amplify_excel_migrator.cli.web_approval import WebApprovalHandler, app_origin
from amplify_excel_migrator.client import AmplifyClient
from amplify_excel_migrator.core import SUPER_ADMINS, ConfigManager
from amplify_excel_migrator.data import DataTransformer, ExcelReader, InMemoryExcelReader
from amplify_excel_migrator.migration import BatchUploader, MigrationOrchestrator
from amplify_excel_migrator.migration.models import MigrationPlan, MigrationResult
from amplify_excel_migrator.schema import FieldParser

DEFAULT_LLM_MODEL = "qwen3.5-text:4b"
DEFAULT_LLM_URL = "http://localhost:11434/v1"
# Not OPENAI_API_KEY, which would send a real OpenAI key to whatever server --base-url names.
API_KEY_VARIABLE = "AMPLIFY_MIGRATOR_LLM_API_KEY"

Sheets = Dict[str, pd.DataFrame]


class DryRunUploader:
    """Every write goes through the uploader, so refusing here is what makes a dry run safe."""

    def upload_records(self, records: Any, sheet_name: str, parsed_model_structure: Any) -> Any:
        raise RuntimeError("dry run: nothing was written")


class ConfirmingOrchestrator(MigrationOrchestrator):
    """Asks before adding a record, because the pipeline writes it before the upload is reviewed."""

    def __init__(
        self,
        *args: Any,
        backend: str,
        dry_run: bool,
        confirmed_records: Optional[Set[Tuple[str, str]]] = None,
        confirm: Callable[[str], bool] = confirmed,
        **kwargs: Any,
    ):
        super().__init__(*args, **kwargs)
        self._backend = backend
        self._dry_run = dry_run
        # Filled by the approval handler while the run goes on.
        self._confirmed = confirmed_records if confirmed_records is not None else set()
        self._confirm = confirm
        self._declined: Set[Tuple[str, str]] = set()
        self.upload_started = False
        self.upload_result: Optional[MigrationResult] = None

    def create_record(self, model: str, data: Dict[str, Any]) -> Optional[str]:
        # The value comes first; a team id may follow it.
        name = str(next(iter(data.values())))
        if self._dry_run:
            print(f"Dry run: {name!r} was not added as a new {model}.")
        elif (model, name) in self._declined:
            return "you chose not to add it"
        elif (model, name) not in self._confirmed and not self._confirm(
            f"Add {printable(repr(name))} as a new {model} in {self._backend} now? It stays even if you skip the upload."
        ):
            self._declined.add((model, name))
            return "you chose not to add it"
        return super().create_record(model, data)

    def execute(self, plan: MigrationPlan, selected_sheets: Optional[Set[str]] = None) -> MigrationResult:
        self.upload_started = bool(selected_sheets)
        self.upload_result = super().execute(plan, selected_sheets=selected_sheets or set())
        return self.upload_result


def resolve_output(excel_path: str, output: Optional[str]) -> Path:
    source = Path(excel_path)
    target = Path(output) if output else source.with_name(f"{source.stem}_prepared.xlsx")
    if target.suffix.lower() != ".xlsx":
        sys.exit(f"❌ The output file must end in .xlsx: {target}")
    if not target.parent.is_dir():
        sys.exit(f"❌ The output folder does not exist: {target.parent}")
    if target.exists():
        if target.samefile(source):
            sys.exit("❌ The output file is the original workbook. Choose another name with --output.")
        if not confirmed(f"{target} already exists. Overwrite it?"):
            sys.exit("Nothing was changed. Choose another name with --output.")
    return target


def read_workbook(excel_path: str) -> Sheets:
    try:
        return ExcelReader(excel_path).read_all_sheets()
    except Exception as error:
        sys.exit(f"❌ Cannot read the workbook: {error}")


def build_provider(model: str, base_url: str) -> OpenAICompatibleProvider:
    """Checks the server first, so that a stopped one fails before the password prompt."""
    try:
        from openai import APIConnectionError, OpenAI, OpenAIError
    except ImportError:
        sys.exit("❌ This command needs the agent extra: pip install 'amplify-excel-migrator[agent]'")

    client = OpenAI(base_url=base_url, api_key=os.environ.get(API_KEY_VARIABLE) or "ollama")
    try:
        client.models.list()
    except APIConnectionError:
        sys.exit(f"❌ Cannot reach the model server at {base_url}. Is Ollama running?")
    except OpenAIError:
        # Not every compatible server lists its models.
        pass
    return OpenAICompatibleProvider(
        client=client, model=model, tool_choice="auto", temperature=0.1, reasoning_effort="none"
    )


def build_fk_resolver(kind: str, provider: OpenAICompatibleProvider) -> Any:
    if kind != "jebadiah":
        return FkResolver(provider)
    client = JebadiahClient()
    try:
        client.check()
    except JebadiahUnavailable as error:
        sys.exit(f"❌ {error}")
    return JebadiahFkResolver(client)


def sheets_with_a_model(sheets: Sheets, client: AmplifyClient) -> Sheets:
    matched = {}
    for name, df in sheets.items():
        if client.get_model_structure(name):
            matched[name] = df
        else:
            print(f"⚠️  Skipping sheet '{printable(name)}': no matching model found in schema.")
    return matched


def print_event(event: AgentEvent) -> None:
    if event.kind == "dry_run" and event.payload["total_failed_rows"]:
        print(f"\n🔎 {event.payload['total_failed_rows']} row(s) need a fix. Asking the model...")
    elif event.kind == "record_created":
        print(f"✅ Added {event.payload['value']!r} as a new {event.payload['model']}.")
    elif event.kind == "fk_links":
        for sheet_name, links in event.payload["sheets"].items():
            print(f"\nValues in {printable(sheet_name)} linked to a record spelled differently:")
            for link in links:
                print(f"  {link['column']}: {link['value']!r} → {link['record_name']!r} ({link['rows']} row(s))")


def save_result(original: Sheets, workbook: WorkbookEditor, target: Path) -> Optional[Path]:
    """Where the fixed workbook is, None when nothing changed."""
    edited = workbook.sheets()
    if all(df.equals(original[name]) for name, df in edited.items()):
        print("\nNo fixes were applied, so no file was saved.")
        return None
    result = WorkbookEditor({name: edited.get(name, df) for name, df in original.items()})
    try:
        result.save(target)
    except OSError as error:
        # Excel on Windows locks an open workbook; an hour of review must not be lost to that.
        fallback = target.with_name(f"{target.stem}-{datetime.now():%Y%m%d-%H%M%S}.xlsx")
        print(f"\n⚠️  Cannot write {target}: {error}")
        result.save(fallback)
        target = fallback
    print(f"\n📁 Fixed workbook saved to: {target}")
    return target


def _unresolved_lines(report: PipelineReport) -> List[str]:
    lines: Dict[Tuple[str, str, str], str] = {}
    for item in [*report.needs_create, *report.needs_human, *report.needs_value, *report.remaining_groups]:
        key = (item["sheet"], item["column"], str(item["value"]))
        reason = item.get("error") or item.get("reason") or item.get("kind") or "no matching record"
        value = "(empty)" if item["value"] is None else repr(item["value"])
        rows = item.get("rows", item.get("count"))
        lines.setdefault(key, f"{item['sheet']}.{item['column']}: {value} ({rows} row(s)): {reason}")
    return list(lines.values())


def print_report(report: PipelineReport, result: Optional[MigrationResult]) -> None:
    print("\n" + "=" * 60)
    print(f"Uploaded records: {report.uploaded}")
    for sheet in result.sheets if result else []:
        if sheet.skipped_count:
            print(f"  {printable(sheet.sheet_name)}: {sheet.skipped_count} already existed and were skipped")
        for failure in sheet.failures:
            if not failure.field_errors:
                print(f"  ❌ {printable(sheet.sheet_name)} {failure.primary_field_value!r}: {printable(failure.error)}")
    print(f"Rows that still need a fix: {report.failing_rows}")
    for line in _unresolved_lines(report):
        print(f"  {printable(line)}")
    if report.unresolved_headers:
        print("Columns left out:")
        for item in report.unresolved_headers:
            print(f"  {printable(item['sheet'])}: {printable(item['header'])}")
    print("=" * 60)


def resolve_app_url(config_manager: ConfigManager) -> str:
    app_url = config_manager.get_or_prompt("app_url", "Address of the app, such as https://app.example.org")
    try:
        app_origin(app_url)
    except ValueError as error:
        sys.exit(f"❌ {error}")
    if not config_manager.get("app_url"):
        config_manager.update({"app_url": app_url})
    return app_url


def cmd_prepare(args: Any) -> None:
    config_manager = ConfigManager()
    config = config_manager.load()
    if not config:
        print("\n❌ No configuration found!")
        print("💡 Run 'amplify-migrator config' first to set up your configuration.")
        sys.exit(1)

    # Info logs would land in the middle of the questions.
    for name in ("amplify_excel_migrator", "httpx", "openai"):
        logging.getLogger(name).setLevel(logging.WARNING)
    # It logs every failing row on every check; the questions and the report cover the same rows.
    logging.getLogger("amplify_excel_migrator.data.transformer").setLevel(logging.CRITICAL)

    excel_path = args.workbook or config_manager.get_or_prompt("excel_path", "Excel file path", "data.xlsx")
    original = read_workbook(excel_path)
    target = resolve_output(excel_path, args.output)
    app_url = resolve_app_url(config_manager) if args.web else None
    provider = build_provider(args.model, args.base_url)
    fk_resolver = build_fk_resolver(args.fk_resolver, provider)

    auth_provider = CognitoAuthProvider(
        user_pool_id=config_manager.get_or_prompt("user_pool_id", "Cognito User Pool ID"),
        client_id=config_manager.get_or_prompt("client_id", "Cognito Client ID"),
        region=config_manager.get_or_prompt("region", "AWS Region", "us-east-1"),
        admin_group_name=config.get("admin_group_name") or SUPER_ADMINS,
    )
    api_endpoint = config_manager.get_or_prompt("api_endpoint", "AWS Amplify API endpoint")
    print(f"\nBackend: {api_endpoint}" + (" (dry run: nothing is written)" if args.dry_run else ""))
    username = config_manager.get_or_prompt("username", "Admin Username")
    if not auth_provider.authenticate(username, config_manager.prompt_for_value("Admin Password", secret=True)):
        sys.exit(1)

    client = AmplifyClient(
        api_endpoint=api_endpoint,
        auth_provider=auth_provider,
        composite_unique_fields=config.get("composite_unique_fields", {}),
        enable_duplicate_check=ConfigManager.coerce_bool(config.get("enable_duplicate_check", True)),
    )
    field_parser = FieldParser()
    try:
        workbook = WorkbookEditor(sheets_with_a_model(original, client))
        schema_provider, _ = build_schema_provider(client, field_parser)
    except ConnectionError as error:
        sys.exit(f"❌ {error}")
    if not workbook.sheet_names():
        sys.exit("❌ No sheet matches a model in the schema.")

    web = WebApprovalHandler(app_url, backend=api_endpoint, dry_run=args.dry_run) if app_url else None
    approval = web or TerminalApprovalHandler(backend=api_endpoint, dry_run=args.dry_run)

    def on_event(event: AgentEvent) -> None:
        print_event(event)
        if web:
            web.on_event(event)

    orchestrator = ConfirmingOrchestrator(
        excel_reader=InMemoryExcelReader(workbook.sheets()),
        data_transformer=DataTransformer(
            field_parser,
            default_fk_values=config.get("default_fk_values", {}),
            fill_unknown=ConfigManager.coerce_bool(config.get("fill_unknown", False)),
        ),
        amplify_client=client,
        field_parser=field_parser,
        batch_uploader=DryRunUploader() if args.dry_run else BatchUploader(client),
        backend=api_endpoint,
        dry_run=args.dry_run,
        confirmed_records=approval.confirmed_records,
        confirm=web.confirm if web else confirmed,
    )
    pipeline = PreparationPipeline(
        provider=provider,
        orchestrator=orchestrator,
        workbook=workbook,
        approval_handler=approval,
        schema_provider=schema_provider,
        event_sink=on_event,
        header_resolver=HeaderResolver(provider),
        fk_resolver=fk_resolver,
        missing_required_resolver=MissingRequiredResolver(provider),
        value_resolver=ValueResolver(provider),
        group_split_resolver=GroupSplitResolver(provider) if web else None,
    )

    def stop_early(message: str, code: int) -> NoReturn:
        outcome = _stopped_early(message, orchestrator)
        saved = save_result(original, workbook, target)
        if web:
            web.finish(
                {
                    "error": f"{message} {outcome}",
                    "uploaded": None,
                    "failing_rows": None,
                    "unresolved": [],
                    "saved_to": saved and str(saved),
                }
            )
        sys.exit(code)

    print("\n🔎 Checking the workbook. Press Ctrl+C to stop; approved fixes are saved.")
    if web:
        print(f"\n🔗 Review the fixes in the app. Keep this window open and don't share the link:\n{web.link}")
    try:
        report = pipeline.run()
    except (KeyboardInterrupt, EOFError):
        stop_early("Stopped.", 130)
    except Exception as error:
        logging.getLogger(__name__).debug("The pipeline failed", exc_info=True)
        stop_early(f"The run failed: {type(error).__name__}: {error}", 1)
    print_report(report, orchestrator.upload_result)
    saved = save_result(original, workbook, target)
    if web:
        web.finish(
            {
                "error": None,
                "uploaded": report.uploaded,
                "failing_rows": report.failing_rows,
                "unresolved": _unresolved_lines(report),
                "saved_to": saved and str(saved),
            }
        )


def _stopped_early(message: str, orchestrator: ConfirmingOrchestrator) -> str:
    print(f"\n❌ {message}")
    if orchestrator.upload_started:
        outcome = "The upload had already started, so some records may be in Amplify."
        print(f"⚠️  {outcome}")
    else:
        outcome = "No sheet was uploaded."
        print(outcome)
    return outcome
