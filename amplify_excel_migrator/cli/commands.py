"""CLI command handlers for Amplify Excel Migrator."""

import argparse
import sys
from dataclasses import asdict
from pathlib import Path

import pandas as pd

from amplify_excel_migrator.cli.prepare import DEFAULT_LLM_MODEL, DEFAULT_LLM_URL, cmd_prepare
from amplify_excel_migrator.client import AmplifyClient
from amplify_excel_migrator.core import ConfigManager, SUPER_ADMINS
from amplify_excel_migrator.schema import FieldParser, SchemaExporter
from amplify_excel_migrator.data import ExcelReader, DataTransformer
from amplify_excel_migrator.migration import (
    FailureTracker,
    ProgressReporter,
    BatchUploader,
    MigrationOrchestrator,
)
from amplify_auth import CognitoAuthProvider


def _admin_group_name(config) -> str:
    return config.get("admin_group_name") or SUPER_ADMINS


def cmd_show(args=None):
    print("""
    ╔════════════════════════════════════════════════════╗
    ║        Amplify Migrator - Current Configuration    ║
    ╚════════════════════════════════════════════════════╝
    """)

    config_manager = ConfigManager()
    cached_config = config_manager.load()

    if not cached_config:
        print("\n❌ No configuration found!")
        print("💡 Run 'amplify-migrator config' first to set up your configuration.")
        return

    print("\n📋 Cached Configuration:")
    print("-" * 54)
    print(f"Excel file path:      {cached_config.get('excel_path', 'N/A')}")
    print(f"API endpoint:         {cached_config.get('api_endpoint', 'N/A')}")
    print(f"AWS Region:           {cached_config.get('region', 'N/A')}")
    print(f"User Pool ID:         {cached_config.get('user_pool_id', 'N/A')}")
    print(f"Client ID:            {cached_config.get('client_id', 'N/A')}")
    print(f"Admin Username:       {cached_config.get('username', 'N/A')}")
    print(f"Required group:       {_admin_group_name(cached_config)}")
    print(f"Fill unknown:         {ConfigManager.coerce_bool(cached_config.get('fill_unknown', False))}")
    default_fk = cached_config.get("default_fk_values", {})
    if default_fk:
        print(f"Default FK values:")
        for model, fk_id in default_fk.items():
            print(f"  {model}: {fk_id}")
    else:
        print(f"Default FK values:    (none)")
    duplicate_check_enabled = ConfigManager.coerce_bool(cached_config.get("enable_duplicate_check", True))
    print(f"Duplicate detection:  {'enabled' if duplicate_check_enabled else 'disabled'}")
    composite = cached_config.get("composite_unique_fields", {})
    if composite:
        print("Composite unique fields:")
        for model, fields in composite.items():
            print(f"  - {model}: {', '.join(fields)}")
    else:
        print("Composite unique fields: N/A")
    print("-" * 54)
    print(f"\n📍 Config location: {config_manager.config_path}")
    print(f"💡 Run 'amplify-migrator config' to update configuration.")


def cmd_config(args=None):
    print("""
    ╔════════════════════════════════════════════════════╗
    ║        Amplify Migrator - Configuration Setup      ║
    ╚════════════════════════════════════════════════════╝
    """)

    config_manager = ConfigManager()
    cached_config = config_manager.load()

    current_fill_unknown = "yes" if ConfigManager.coerce_bool(cached_config.get("fill_unknown", False)) else "no"

    config = {
        **cached_config,
        "excel_path": config_manager.prompt_for_value("Excel file path", cached_config.get("excel_path", "")),
        "api_endpoint": config_manager.prompt_for_value(
            "AWS Amplify API endpoint", cached_config.get("api_endpoint", "")
        ),
        "region": config_manager.prompt_for_value("AWS Region", cached_config.get("region", "")),
        "user_pool_id": config_manager.prompt_for_value("Cognito User Pool ID", cached_config.get("user_pool_id", "")),
        "client_id": config_manager.prompt_for_value("Cognito Client ID", cached_config.get("client_id", "")),
        "username": config_manager.prompt_for_value("Admin Username", cached_config.get("username", "")),
        "fill_unknown": config_manager.prompt_for_value(
            "Fill missing required fields with defaults (yes/no)", current_fill_unknown
        )
        .strip()
        .lower()
        == "yes",
    }

    if config["fill_unknown"]:
        print("\nFK fallback IDs (for missing required foreign keys):")
        print("  Enter model name then ID, or press Enter to finish.")
        default_fk_values = dict(cached_config.get("default_fk_values", {}))
        while True:
            model = input("  Model name (or Enter to finish): ").strip()
            if not model:
                break
            current_id = default_fk_values.get(model, "")
            fk_id = config_manager.prompt_for_value(f"  ID for {model}", current_id)
            if fk_id:
                default_fk_values[model] = fk_id
        config["default_fk_values"] = default_fk_values

    current_enable_duplicate_check = (
        "yes" if ConfigManager.coerce_bool(cached_config.get("enable_duplicate_check", True)) else "no"
    )
    enable_duplicate_check = (
        config_manager.prompt_for_value(
            "Enable duplicate detection before creating records (yes/no)", current_enable_duplicate_check
        )
        .strip()
        .lower()
        == "yes"
    )
    config["enable_duplicate_check"] = enable_duplicate_check

    if enable_duplicate_check:
        current_composite = "yes" if cached_config.get("composite_unique_fields") else "no"
        configure_composite = (
            config_manager.prompt_for_value("Configure composite duplicate-detection keys (yes/no)", current_composite)
            .strip()
            .lower()
            == "yes"
        )
        if configure_composite:
            print("\nComposite duplicate keys (extra fields that must also match to count as a duplicate):")
            print("  Enter model name then comma-separated fields, or press Enter to finish.")
            composite_unique_fields = dict(cached_config.get("composite_unique_fields", {}))
            while True:
                model = input("  Model name (or Enter to finish): ").strip()
                if not model:
                    break
                current_fields = ", ".join(composite_unique_fields.get(model, []))
                raw = config_manager.prompt_for_value(f"  Fields for {model} (comma-separated)", current_fields)
                fields = [f.strip() for f in raw.split(",") if f.strip()]
                if fields:
                    composite_unique_fields[model] = fields
            config["composite_unique_fields"] = composite_unique_fields
        else:
            config["composite_unique_fields"] = {}

    config_manager.save(config)
    print("\n✅ Configuration saved successfully!")
    print(f"💡 You can now run 'amplify-migrator migrate' to start the migration.")


def _collect_failures_by_sheet(plan, result):
    executed = {sheet_result.sheet_name: sheet_result for sheet_result in result.sheets}
    failures_by_sheet = {}
    for sheet_plan in plan.sheets:
        if sheet_plan.status != "ready":
            continue
        if sheet_plan.sheet_name in executed:
            failures_by_sheet[sheet_plan.sheet_name] = list(executed[sheet_plan.sheet_name].failures)
        else:
            failures_by_sheet[sheet_plan.sheet_name] = list(sheet_plan.parsing_failures)
    return failures_by_sheet


def run_interactive_migration(orchestrator, progress_reporter, excel_path):
    plan = orchestrator.build_plan()

    selected_sheets = set()
    for sheet_plan in plan.sheets:
        if sheet_plan.status == "skipped":
            print(f"\n⚠️  Skipping sheet '{sheet_plan.sheet_name}': no matching model found in schema.")
            continue
        if sheet_plan.fk_links:
            print(f"\nValues in {sheet_plan.sheet_name} linked to a record spelled differently:")
            for link in sheet_plan.fk_links:
                print(f"  {link}")
        confirm = input(f"\nUpload {sheet_plan.record_count} records of {sheet_plan.sheet_name} to Amplify? (yes/no): ")
        if confirm.lower() == "yes":
            selected_sheets.add(sheet_plan.sheet_name)

    result = orchestrator.execute(plan, selected_sheets=selected_sheets)

    plan_by_name = {sheet_plan.sheet_name: sheet_plan for sheet_plan in plan.sheets}
    for sheet_result in result.sheets:
        sheet_plan = plan_by_name[sheet_result.sheet_name]
        parsing_failures = len(sheet_plan.parsing_failures)
        upload_failures = len(sheet_result.failures) - parsing_failures
        progress_reporter.print_sheet_result(
            sheet_name=sheet_result.sheet_name,
            success_count=sheet_result.success_count,
            total_rows=sheet_plan.total_rows,
            parsing_failures=parsing_failures,
            upload_failures=upload_failures,
            skipped_count=sheet_result.skipped_count,
        )

    _display_migration_summary(plan, result, excel_path, progress_reporter)


def _display_migration_summary(plan, result, excel_path, progress_reporter):
    failures_by_sheet = _collect_failures_by_sheet(plan, result)
    summary_failures = {
        sheet_name: [asdict(failure) for failure in failures] for sheet_name, failures in failures_by_sheet.items()
    }

    progress_reporter.print_migration_summary(
        len(plan.sheets),
        result.total_success,
        summary_failures,
        total_skipped=sum(sheet.skipped_count for sheet in result.sheets),
    )

    if not any(failures_by_sheet.values()):
        return

    export_confirm = input("\nExport failed records to Excel? (yes/no): ")
    if export_confirm.lower() != "yes":
        print("Failed records export skipped.")
        print("=" * 60)
        return

    tracker = FailureTracker.from_failures_by_sheet(failures_by_sheet)
    failed_records_file = tracker.export_to_excel(excel_path)
    if not failed_records_file:
        return

    print(f"📁 Failed records exported to: {failed_records_file}")
    print("=" * 60)

    update_config = input("\nUpdate config to use this failed records file for next run? (yes/no): ")
    if update_config.lower() == "yes":
        config_manager = ConfigManager()
        config_manager.update({"excel_path": failed_records_file})
        print(f"✅ Config updated! Next 'migrate' will use: {Path(failed_records_file).name}")
        print("=" * 60)


def cmd_migrate(args=None):
    print("""
    ╔════════════════════════════════════════════════════╗
    ║             Migrator Tool for Amplify              ║
    ╠════════════════════════════════════════════════════╣
    ║   This tool requires admin privileges to execute   ║
    ╚════════════════════════════════════════════════════╝
    """)

    config_manager = ConfigManager()
    cached_config = config_manager.load()

    if not cached_config:
        print("\n❌ No configuration found!")
        print("💡 Run 'amplify-migrator config' first to set up your configuration.")
        sys.exit(1)

    excel_path = config_manager.get_or_prompt("excel_path", "Excel file path", "data.xlsx")
    api_endpoint = config_manager.get_or_prompt("api_endpoint", "AWS Amplify API endpoint")
    region = config_manager.get_or_prompt("region", "AWS Region", "us-east-1")
    user_pool_id = config_manager.get_or_prompt("user_pool_id", "Cognito User Pool ID")
    client_id = config_manager.get_or_prompt("client_id", "Cognito Client ID")
    username = config_manager.get_or_prompt("username", "Admin Username")

    print("\n🔐 Authentication:")
    print("-" * 54)
    password = config_manager.prompt_for_value("Admin Password", secret=True)

    from amplify_auth import CognitoAuthProvider

    auth_provider = CognitoAuthProvider(
        user_pool_id=user_pool_id,
        client_id=client_id,
        region=region,
        admin_group_name=_admin_group_name(cached_config),
    )

    composite_unique_fields = cached_config.get("composite_unique_fields", {})
    enable_duplicate_check = ConfigManager.coerce_bool(cached_config.get("enable_duplicate_check", True))

    amplify_client = AmplifyClient(
        api_endpoint=api_endpoint,
        auth_provider=auth_provider,
        composite_unique_fields=composite_unique_fields,
        enable_duplicate_check=enable_duplicate_check,
    )

    if not auth_provider.authenticate(username, password):
        return

    field_parser = FieldParser()
    default_fk_values = cached_config.get("default_fk_values", {})
    fill_unknown = ConfigManager.coerce_bool(cached_config.get("fill_unknown", False))

    orchestrator = MigrationOrchestrator(
        excel_reader=ExcelReader(excel_path),
        data_transformer=DataTransformer(field_parser, default_fk_values=default_fk_values, fill_unknown=fill_unknown),
        amplify_client=amplify_client,
        field_parser=field_parser,
        batch_uploader=BatchUploader(amplify_client),
    )

    try:
        run_interactive_migration(orchestrator, ProgressReporter(), excel_path)
    except (FileNotFoundError, ConnectionError) as e:
        print(f"\n❌ {e}")
        sys.exit(1)


def cmd_export_schema(args=None):
    print("""
    ╔════════════════════════════════════════════════════╗
    ║         Amplify Migrator - Schema Export           ║
    ╚════════════════════════════════════════════════════╝
    """)

    config_manager = ConfigManager()
    cached_config = config_manager.load()

    if not cached_config:
        print("\n❌ No configuration found!")
        print("💡 Run 'amplify-migrator config' first to set up your configuration.")
        sys.exit(1)

    api_endpoint = config_manager.get_or_prompt("api_endpoint", "AWS Amplify API endpoint")
    region = config_manager.get_or_prompt("region", "AWS Region", "us-east-1")
    user_pool_id = config_manager.get_or_prompt("user_pool_id", "Cognito User Pool ID")
    client_id = config_manager.get_or_prompt("client_id", "Cognito Client ID")
    username = config_manager.get_or_prompt("username", "Admin Username")

    output_path = args.output if args else "schema-reference.xlsx"

    print("\n🔐 Authentication:")
    print("-" * 54)
    password = config_manager.prompt_for_value("Admin Password", secret=True)

    auth_provider = CognitoAuthProvider(
        user_pool_id=user_pool_id,
        client_id=client_id,
        region=region,
        admin_group_name=_admin_group_name(cached_config),
    )

    amplify_client = AmplifyClient(
        api_endpoint=api_endpoint,
        auth_provider=auth_provider,
    )

    if not auth_provider.authenticate(username, password):
        return

    print("\n📋 Exporting schema...")
    print("-" * 54)

    field_parser = FieldParser()
    schema_exporter = SchemaExporter(amplify_client, field_parser)

    try:
        if Path(output_path).suffix.lower() == ".md":
            schema_exporter.export_to_markdown(output_path, models=args.models if args and args.models else None)
        else:
            schema_exporter.export_to_excel(output_path, models=args.models if args and args.models else None)
        print(f"\n✅ Schema exported successfully to: {output_path}")
        print("💡 Open this file in Excel or Google Sheets to view your schema.")
    except Exception as e:
        print(f"\n❌ Failed to export schema: {e}")
        sys.exit(1)


def cmd_export_data(args=None):
    print("""
    ╔════════════════════════════════════════════════════╗
    ║         Amplify Migrator - Export Data             ║
    ╚════════════════════════════════════════════════════╝
    """)

    config_manager = ConfigManager()
    cached_config = config_manager.load()

    if not cached_config:
        print("\n❌ No configuration found!")
        print("💡 Run 'amplify-migrator config' first to set up your configuration.")
        sys.exit(1)

    api_endpoint = config_manager.get_or_prompt("api_endpoint", "AWS Amplify API endpoint")
    region = config_manager.get_or_prompt("region", "AWS Region", "us-east-1")
    user_pool_id = config_manager.get_or_prompt("user_pool_id", "Cognito User Pool ID")
    client_id = config_manager.get_or_prompt("client_id", "Cognito Client ID")
    username = config_manager.get_or_prompt("username", "Admin Username")

    print("\n🔐 Authentication:")
    print("-" * 54)
    password = config_manager.prompt_for_value("Admin Password", secret=True)

    auth_provider = CognitoAuthProvider(
        user_pool_id=user_pool_id,
        client_id=client_id,
        region=region,
        admin_group_name=_admin_group_name(cached_config),
    )

    amplify_client = AmplifyClient(
        api_endpoint=api_endpoint,
        auth_provider=auth_provider,
    )

    if not auth_provider.authenticate(username, password):
        return

    field_parser = FieldParser()

    if getattr(args, "all", False):
        schema_exporter = SchemaExporter(amplify_client, field_parser)
        model_names = schema_exporter.discover_models()
        if not model_names:
            print("\n⚠️  No models discovered.")
            return
    else:
        model_names = args.model

    is_multi = len(model_names) > 1
    if args.output:
        output_path = args.output
    elif is_multi:
        output_path = "all_models_records.xlsx"
    else:
        output_path = f"{model_names[0]}_records.xlsx"

    print(f"\n📋 Exporting {len(model_names)} model(s)...")
    print("-" * 54)

    dataframes: dict[str, pd.DataFrame] = {}
    failed_models: list[str] = []

    for model_name in model_names:
        try:
            records, primary_field = amplify_client.get_model_records(model_name, field_parser)
        except Exception as e:
            print(f"\n❌ Failed to fetch records for '{model_name}': {e}")
            failed_models.append(model_name)
            continue

        if not records:
            print(f"  ⚠️  No records found for model '{model_name}', skipping.")
            continue

        df = pd.DataFrame(records)

        cols = list(df.columns)
        leading = []
        for col in ["id", primary_field]:
            if col in cols:
                cols.remove(col)
                leading.append(col)
        df = df[leading + cols]

        if primary_field in df.columns:
            sort_key = df[primary_field].apply(lambda x: str(x).lower())
            df = df.iloc[sort_key.argsort()]

        dataframes[model_name] = df
        print(f"  ✅ {model_name}: {len(records)} records")

    if not dataframes:
        print("\n⚠️  No records found for any model.")
    else:
        with pd.ExcelWriter(output_path, engine="openpyxl") as writer:
            for model_name, df in dataframes.items():
                df.to_excel(writer, index=False, sheet_name=model_name)

        print(f"\n✅ Exported to: {output_path}")
        if is_multi:
            total = sum(len(df) for df in dataframes.values())
            print(f"💡 {len(dataframes)} model(s), {total} total records")

    if failed_models:
        print(f"\n❌ Export is incomplete: {', '.join(failed_models)} could not be read.")
        sys.exit(1)


def main():
    parser = argparse.ArgumentParser(
        description="Amplify Excel Migrator - Migrate Excel data to AWS Amplify GraphQL API",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    subparsers = parser.add_subparsers(dest="command", help="Available commands")

    config_parser = subparsers.add_parser("config", help="Configure the migration tool")
    config_parser.set_defaults(func=cmd_config)

    show_parser = subparsers.add_parser("show", help="Show current configuration")
    show_parser.set_defaults(func=cmd_show)

    migrate_parser = subparsers.add_parser("migrate", help="Run the migration")
    migrate_parser.set_defaults(func=cmd_migrate)

    prepare_parser = subparsers.add_parser(
        "prepare", help="Fix a workbook with a language model, approving each fix, then upload it"
    )
    prepare_parser.add_argument("workbook", nargs="?", help="Excel file to prepare (default: the configured one)")
    prepare_parser.add_argument("--model", default=DEFAULT_LLM_MODEL, help="Model name (default: %(default)s)")
    prepare_parser.add_argument(
        "--base-url", default=DEFAULT_LLM_URL, help="OpenAI-compatible model server (default: %(default)s)"
    )
    prepare_parser.add_argument(
        "--fk-resolver",
        choices=["llm", "jebadiah"],
        default="llm",
        help="What matches names to records: --model, or a local Jebadiah model in Ollama (default: %(default)s)",
    )
    prepare_parser.add_argument(
        "--output", "-o", default=None, help="Where to save the fixed workbook (default: {workbook}_prepared.xlsx)"
    )
    prepare_parser.add_argument(
        "--dry-run", action="store_true", help="Review and save fixes without writing anything to Amplify"
    )
    prepare_parser.add_argument(
        "--web", action="store_true", help="Review in the app's Import review page instead of the terminal"
    )
    prepare_parser.set_defaults(func=cmd_prepare)

    export_parser = subparsers.add_parser("export-schema", help="Export GraphQL schema to Excel reference workbook")
    export_parser.add_argument(
        "--output",
        "-o",
        default="schema-reference.xlsx",
        help="Output file path (.xlsx for Excel, .md for Markdown; default: schema-reference.xlsx)",
    )
    export_parser.add_argument(
        "--models",
        "-m",
        nargs="*",
        help="Specific models to export (default: all models)",
    )
    export_parser.set_defaults(func=cmd_export_schema)

    export_data_parser = subparsers.add_parser("export-data", help="Export model records to Excel")
    export_data_model_group = export_data_parser.add_mutually_exclusive_group(required=True)
    export_data_model_group.add_argument(
        "--model",
        "-m",
        nargs="+",
        help="Model name(s) to export (e.g., Reporter User)",
    )
    export_data_model_group.add_argument(
        "--all",
        "-a",
        action="store_true",
        help="Export all models",
    )
    export_data_parser.add_argument(
        "--output",
        "-o",
        default=None,
        help="Output file path (default: {model}_records.xlsx or all_models_records.xlsx)",
    )
    export_data_parser.set_defaults(func=cmd_export_data)

    args = parser.parse_args()

    if args.command is None:
        parser.print_help()
        sys.exit(1)

    args.func(args)


if __name__ == "__main__":
    main()
