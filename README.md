# Amplify Excel Migrator

[![PyPI version](https://badge.fury.io/py/amplify-excel-migrator.svg)](https://badge.fury.io/py/amplify-excel-migrator)
[![Python versions](https://img.shields.io/pypi/pyversions/amplify-excel-migrator.svg)](https://pypi.org/project/amplify-excel-migrator/)
[![Downloads](https://pepy.tech/badge/amplify-excel-migrator)](https://pepy.tech/project/amplify-excel-migrator)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)

A CLI tool to migrate data from Excel files to AWS Amplify GraphQL API.
Developed for the MECO project - https://github.com/sworgkh/meco-observations-amplify

## Installation

### From PyPI (Recommended)

Install the latest stable version from PyPI:

```bash
pip install amplify-excel-migrator
```

### From Source

Clone the repository and install:

```bash
git clone https://github.com/EyalPoly/amplify-excel-migrator.git
cd amplify-excel-migrator
pip install .
```

## Usage

The tool has six subcommands:

### 1. Configure (First Time Setup)

Save your AWS Amplify configuration:

```bash
amplify-migrator config
```

This will prompt you for:
- Excel file path
- AWS Amplify API endpoint
- AWS Region
- Cognito User Pool ID
- Cognito Client ID
- Admin username
- Whether to fill missing required fields with defaults (`fill_unknown`)
- If `fill_unknown` is enabled: FK fallback IDs — enter model name → ID pairs, press Enter on an empty model name to finish

Configuration is saved to `~/.amplify-migrator/config.json`

### 2. Show Configuration

View your current saved configuration:

```bash
amplify-migrator show
```

### 3. Export Schema

Export your GraphQL schema to an Excel reference workbook:

```bash
# Export all models (produces schema-reference.xlsx)
amplify-migrator export-schema

# Export to a specific file
amplify-migrator export-schema --output my-schema.xlsx

# Export as Markdown instead
amplify-migrator export-schema --output my-schema.md

# Export specific models only
amplify-migrator export-schema --models User Post Comment
```

This generates an Excel workbook with:
- One sheet per model, listing all fields with types and requirements
- An **Enums** sheet with all allowed enum values
- A **Custom Types** sheet with nested type definitions
- Foreign key column names and instructions

Open directly in Excel or Google Sheets — no special software needed.

💡 The exported schema reference can help you prepare your Excel file. For detailed formatting guidelines, see the [Excel Format Specification](docs/EXCEL_FORMAT_SPECIFICATION.md).

### 4. Export Data

Export model records from your Amplify backend to an Excel file:

```bash
# Export a single model's records
amplify-migrator export-data --model Reporter

# Export multiple models (each as a separate sheet)
amplify-migrator export-data --model Reporter Article Comment

# Export all models
amplify-migrator export-data --all

# Export to a specific file
amplify-migrator export-data --model Reporter --output reporter_backup.xlsx
amplify-migrator export-data --all --output full_backup.xlsx
```

Records are sorted by primary field and exported with scalar, enum, and ID fields. When exporting multiple models, each model gets its own sheet in the Excel file. This is useful for backing up data and auditing records. An export is not re-importable as it is: foreign-key columns hold record IDs rather than the names `migrate` looks up, and custom types are in a single cell. Soft-deleted records are included, with `deletedAt` set.

If any model can't be read in full, the command says which and exits with status 1.

### 5. Run Migration

Run the migration using your saved configuration:

```bash
amplify-migrator migrate
```

You'll only be prompted for your password (for security, passwords are never cached).

A foreign-key value that differs from exactly one existing record only in capitals, spacing or invisible characters
(`meron  segev` for `Meron Segev`) is linked to that record. Before the upload question for a sheet, every such pair
is listed with its row count (`photographer: 'meron segev' → 'Meron Segev' (12 rows)`). If two or more records match,
the row fails as before. Matching cannot be turned off, so read the list: a case-sensitive code such as `ab1` is linked
to `AB1` if that is the only match.

### 6. Prepare a Workbook with a Language Model (experimental)

Fix a workbook that `migrate` would reject, approving every fix in the terminal, then upload it. The default model,
`qwen3.5-text:4b`, is one you build in Ollama with `scripts/make_text_only_model.sh` (see
[below](#deterministic-preparation-pipeline-experimental)); name any other installed model with `--model`.

```bash
pip install 'amplify-excel-migrator[agent]'

amplify-migrator prepare                          # the configured workbook
amplify-migrator prepare data.xlsx --dry-run      # review and save fixes, write nothing to Amplify
amplify-migrator prepare data.xlsx --output fixed.xlsx --fk-resolver jebadiah
```

| Option | Meaning |
|---|---|
| `--model` | Model name. Default: `qwen3.5-text:4b` |
| `--base-url` | OpenAI-compatible server. Default: `http://localhost:11434/v1` (Ollama). It must accept `reasoning_effort: none` |
| `--fk-resolver` | `llm` (default) or `jebadiah`, which matches names with a [local Jebadiah model](#jebadiah-foreign-key-resolver-optional) at `http://localhost:11434` |
| `--output`, `-o` | Where to save the fixed workbook. Default: `<workbook>_prepared.xlsx` beside the original |
| `--dry-run` | Reads your backend and lets you review fixes, but never uploads or adds records |
| `--web` | Review in the app instead of the terminal. See [below](#review-in-the-app) |

- **Fixes** come in numbered lists. Answer `all`, `none`, or numbers such as `1,3-5`. Enter alone approves nothing.
- **Questions** the model can't settle show numbered choices. Enter a number, type a value, or press Enter to skip.
- **New records** of one model, such as reporters, come in one list. Choose which to add, then which of the rest to
  skip; you are asked which name each of the others should get, and Enter skips it. A new record on its own is asked
  about as a question.
- **Uploads** need `yes` for each sheet. New records are written to Amplify right away, before the upload question, so
  they need their own `yes`, one per list. Both questions name the backend from your configuration.
- **The original workbook is never changed.** The new file holds cell values only, without formatting or formulas. It is
  also saved when you stop with Ctrl+C or the run fails, with the fixes approved so far.
- With `fill_unknown` on in your configuration, missing required fields are filled as in `migrate`, without a question.
- Cell values and record names are sent to the server in `--base-url`, so they stay on your computer only if it does. If
  that server needs a key, set `AMPLIFY_MIGRATOR_LLM_API_KEY`.

#### Review in the app

With `--web`, the run still starts in the terminal, where you type your password, but every question appears on the
MECO app's **Import review** page, which only super admins can open:

```bash
amplify-migrator prepare data.xlsx --web
```

- The first time, you are asked for the app's address. It is saved as `app_url` in your configuration.
- Open the printed link in a browser on the same computer, and keep the terminal open. Your browser may ask whether the
  app can connect to your computer; allow it. Safari may block such connections; use Chrome, Edge or Firefox.
- The page also shows the [group form](#group-form-optional), which the terminal does not have.
- The workbook's values go straight from this computer to your browser, not through the app's server. The page can only
  be reached from this computer, by the app's address, with the secret in the link. The secret ends with the run, so
  don't share the link while it goes on.

How the pipeline decides what to propose is described [below](#deterministic-preparation-pipeline-experimental).

### Programmatic API (advanced)

The migration core is also usable as a library. `MigrationOrchestrator.build_plan()` returns an
inspectable `MigrationPlan` (per-sheet model match, record counts, and rows that failed to parse)
without uploading anything; `execute(plan, selected_sheets=...)` uploads the chosen sheets and
returns a `MigrationResult` with a merged per-sheet `failures` list. This is the seam that lets
non-interactive callers (such as an automated agent) drive a migration. The `amplify-migrator
migrate` CLI is a thin interactive wrapper over this API and behaves exactly as before.

The agent can additionally propose header renames via `propose_column_renames` to reconcile mismatched
column headers with schema field names before migrating; like value edits, every rename passes through
the same human-approval gate and only approved renames are applied. The agent signals completion with an
explicit `finish` tool call rather than by ending a message, so a turn that only narrates its plan never
terminates the session prematurely.

For value problems that repeat across many rows — the same `#REF!`, an enum/casing mismatch, or blank
required cells — the agent proposes bulk fixes at the `(column, value)` level via `propose_value_mappings`
("in column C, map value X to Y") instead of editing thousands of cells one at a time. The grouped
`dry_run` report hands it the exact column and value of each failure group, the human approves each
mapping once, and every matching row is rewritten; mapping from a null `from_value` fills blank cells or
creates and fills a missing required scalar field. Like every other edit, it passes through the
human-approval gate and only approved mappings are applied. For foreign-key values that match no
existing entity, the `dry_run` report also lists the closest existing entities (`closest_existing`, each
with its name and id), so the agent can map a misspelled or variant name to the right record instead of
guessing.

When a required value cannot be determined from the data and has no sensible default — for example a
required foreign key with no column and no plausible candidate — the agent calls `ask_user` to ask the
human a specific free-form question and uses the answer in a follow-up fix. Unlike edits and uploads,
`ask_user` is not gated: it is an ordinary blocking round-trip that returns the human's answer to the
model, and the agent is instructed to use it only as a last resort.

Because a value fix is only as good as the failures it targets, `propose_changes` and
`propose_value_mappings` are blocked until a `dry_run` has run since the last workbook change: the first
value fix with no prior `dry_run` is refused, and any applied edit (including a column rename) invalidates
an earlier `dry_run`, so the agent must re-run it before the next batch. Header renames themselves stay
ungated, since they normally precede the first `dry_run`.

When a proposed value edit is structurally invalid (unknown sheet or column, a missing or
out-of-range `row`), `propose_changes` returns an instructive error naming the exact problem instead
of a terse failure, so the model can self-correct. A malformed `propose_value_mappings` call is just as
legible: a call missing its `summary` or `mappings` array is refused with the expected shape, and a
single mapping missing a required key (for example `to_value`) becomes a per-item `invalid` entry keyed
by its list index while its valid siblings are still applied.

Two loop guards keep a stuck agent from burning every turn. If the model keeps issuing the *same*
failing tool call, the loop escalates once with a corrective message and then aborts. Separately, if a
run of proposals each applies *no* changes — even when their arguments vary every time — the loop
nudges the agent to re-run `dry_run` and, if it still makes no progress, aborts. Any productive step
(an applied edit, or a `dry_run` between attempts) resets the counter.

### Deterministic preparation pipeline (experimental)

Alongside the conversational agent, `PreparationPipeline` runs the migration as a fixed
sequence and calls the LLM only for the decisions no rule can make: mapping messy headers to
schema fields, resolving foreign-key values that match no existing record, and filling required
fields that have no data. For a required field, the model either proposes a safe default for you to
approve, or — when no default is safe, and always for a foreign key, a date or time, and a number such as a count — the pipeline asks you for the
value. The model also maps each distinct bad cell value (an enum value such as `Alive`, a number such as
`23-26°`, a malformed time or URL) to one the parser accepts, but only by re-expressing what the cell already
says: it never produces a number or date the cell doesn't contain, and never clears a cell. A value with no
valid reading is asked of you instead. A number cell with a unit or word in it is asked of you directly, without
asking the model for a value, unless it may describe several groups (see [Group form](#group-form-optional)). A foreign-key value the model cannot settle (it asked a human, wanted to create the record, gave no
answer, or you rejected its mapping) is put to you as a pick among the closest records; you can also type another record's
name (matched ignoring case and spacing; a name that matches nothing is asked once more, then skipped) or leave it blank
to skip. Your pick is applied without a second approval, and the same value with the same candidates in another column
is not asked again. The pick also offers `Add '<value>' as a new <Model>` when that model needs only a name, plus, if it
is team-scoped or requires a `groupId`, the one team shared by all the rows that refer to the value, in any column of that
model (rows with different teams, or none, get no such choice). Only a value that resembles at least one existing record is
asked about, so a name nothing resembles (or the first record of an empty model) is not offered. It is listed first when the model judged the value new and last otherwise, and you can also type it.
Picking it creates the record in the backend right away, before the upload is reviewed, so it stays even if you then
decline the upload; rows that spell the name differently only in capitals or spacing link to the same record. If the
record cannot be created, or is created but the rows still do not link to it, the value is listed in `needs_create` with
the `error`. A cell that lists several people (`Ran Golan , Naama Alon`, split on `,` `+` `&` `;` `/`, line breaks
and `and`) skips the model and offers each person it names first, because a field holds one person. A cell of four or
more words with no separator (`Chen Zur Omer Asiscovitch`) is searched for record names of two or three words, longest first. A skipped value
stays in `needs_human` (or `needs_create` when the model wanted to create it) with its row count and the question asked;
records that need more than a name are not created. For an enum field the model also sees how the sheet already spells the allowed values (up to 8 cells
of that column that map to one, with their row counts), so `FB` next to many `FB sharks group` and `FB PM` rows can be read
as the remaining value `FACEBOOK` (a one-word cell is also checked against the allowed values it could abbreviate,
its letters appearing in order, that no other label in the column stands for, and the prompt names them); the answer must still be an allowed value, or the question goes to you. A column whose name
matches a field but whose values don't fit it (a `Time` column holding `Light`/`Morning`) is offered for
renaming (here to `timeSpecifier`). Every proposal is human-approved; termination is bounded (no agentic loop).
The model's value and foreign-key mappings for one column are reviewed together, up to 10 per proposal
(`review_batch`; `1` proposes each on its own), so you see a list to approve per column instead of one prompt per value.
You approve or reject each mapping of the list; a rejected one goes on to the question you would have been asked
otherwise, while the approved ones are applied. A required-field default is always proposed on its own.

Values the model judges to be new records are held until the other foreign keys of the round are decided, then reviewed in
lists of up to `review_batch` per model. This needs an approval handler with `review_new_records(proposal)`; without it, or
with `review_batch=1`, each is asked about singly. The handler returns a `NewRecordDecision` per record id:

- `add` creates the record.
- `use` with a `name` writes that name instead. It can be an existing record or one added in the same answer.
- `skip` leaves the cells as they are and lists the value in `needs_create`.

Nothing is created without `add`. A record left out of the answer, or given a name that matches nothing, gets the single
question. A name used in several columns of one model is one item. A record on its own, one whose team is unclear, and one
that needs more than a name are never put in a list.

The model gives no explanation or confidence with a proposal, which keeps its answers short: you judge the old and new value.
Each answer is capped at 600 output tokens (at least 4000 on `ClaudeProvider`, whose thinking counts against the cap). A cut-off
answer is asked again once, from scratch, and each cut-off is logged as a warning. If your model needs more, such as a thinking model, pass `max_tokens` to the
resolvers, or `--max-tokens` to `eval_pipeline.py`.
A column can also go to a field inside a list custom type (`Length (cm)` to `individualGroups.length`, renamed to
`length`, or to the dotted name when the sheet already uses dotted columns for that type). A dash in such a column splits
the row into groups, as in `migrate`. `editorGroups`, `reviewStatus`, `deletedAt`, `deletedBy`, `lastEditedBy` and
`lastEditedAt` are never offered as rename targets. After the renames of a sheet are reviewed, every column still
unplaced (the model found no field, the field was taken, or you rejected the rename) is asked about: pick one of the
free fields, or leave it blank to leave the column out (a column that already matches a field by name keeps it). Text
that names no field is asked once more, then skipped.
Unresolved items — new entities to create in Amplify, ambiguous FKs, required fields and values still without
an answer, and unmapped headers — are reported for a follow-up.
A foreign-key value that differs from one record only in capitals, spacing or invisible characters never reaches the model: it is
linked as in `migrate`, and the linked pairs are reported in one `fk_links` event before the upload is reviewed (the conversational agent emits the same event).
A foreign-key value the model produces no answer for is listed with the ones needing a human decision instead of being left unflagged.
The same unmatched value with the same candidates is sent to the model once per run, even across columns; each column still gets its own approval.
In each round the foreign-key questions come last, and they are not worked on ahead until the round's missing-required questions are answered. While you review a proposal, the model answers the next foreign-key and value questions in the background (`PreparationPipeline(work_ahead=N)`: the number of background requests; `0` asks each question only when it is reached, and the default is 1).
You see the same proposals in the same order either way, and an error from the model server appears at the question it belongs to. More than 1 helps only if the server answers requests in parallel
(`OLLAMA_NUM_PARALLEL` on Ollama); otherwise the extra requests queue. On the test GPU 4 parallel requests were only 1.24x faster than one, so the default stays 1.
Measure it with `scripts/eval_pipeline.py` (same flags as `scripts/eval_agent_trajectory.py`, plus
`--answer FIELD=VALUE` to script the answers a human would give, e.g. `--answer groupId=Sharks`).
`--save-prompts FILE` saves each FK and value question as JSON lines; they hold real record names, so never commit them.
`--work-ahead N` sets the number of background requests (default 1; with `--turn-delay` above 0 it is capped at 1) and `--review-batch N` sets the most mappings of one column reviewed in a single proposal (default 10; `1` proposes each on its own) and `--review-delay S` makes the scripted reviewer wait S seconds before each prompt, standing in for a person reading it, so the effect of working ahead shows in the `Waits` line. `--pick-first` answers each foreign-key pick with its first choice (a person named in the cell comes first) instead of declining, and the `human_answer` events record the `choices` offered. For a value the model judged new, the first choice is
`Add ... as a new <Model>`: the eval uploads through a mock, so nothing is written (those rows stay failing and are listed in
`needs_create`) and the score counts the picks in `records_created`. In a real run the same pick creates the record.
The scripted reviewer approves a foreign-key mapping only when the record is a spelling variant of what the cell says (a similarity of at least 0.85); a record with a different name, or one that adds another person's, is rejected and goes on to the pick, so `uploaded` no longer counts rows linked to a different record. `--pick-first` still takes the first choice by design, so leave it out when you want the rows that need a person counted as such.
The score's `group_forms` block counts the group forms the model drafted (`drafted`), those it could not draft (`undrafted`) and those left unsaved (`skipped`), and lists each draft. The scripted reviewer saves a draft as it is, dividing the row's total evenly for the counts, and skips a form without a draft.
`foreign_key_prompts` in the score counts the picks and new-record lists a person was shown (mapping proposals are counted
in `value_mapping_batches`); `new_record_lists` and `new_records_listed` count the lists and their items. The scripted
reviewer adds every listed record with `--pick-first` and skips it otherwise, unless `--answer` names its column.
The score's `rows` block counts rows by outcome: `uploaded`, `failing` (distinct rows of the last dry run), `waiting_on_human` (questions asked and left unanswered, with their text) and `no_route` (groups the pipeline never asked); the last two may overlap when a row fails for two reasons.
`scripts/compare_eval_decisions.py OLD.json NEW.json` lists the FK and value decisions that differ between two runs.
It uses the local `qwen3.5-text:4b` model by default, with thinking turned off by sending `reasoning_effort: none` to
Ollama's `/v1` endpoint (override with `--model` and `--reasoning-effort`; `--reasoning-effort omit` leaves the parameter out for backends that reject it). The context size (`num_ctx`) must be baked
into the model, because `/v1` cannot set it.

Each run also reports where its time went. `eval_pipeline.py` prints a summary after the score and writes it
to the output JSON under `timing`: total wall-clock split into time waiting on the model, local work (`build_plan` dry-runs, approvals, upload), `--turn-delay` pacing
and other (the parts add up to the total), per-stage totals (inclusive of nested stages, each with the LLM time inside it) (`headers`, `build_plan`, `fk`, `group_split`, `missing_required`, `approval`,
`final_build_plan`, `upload`), LLM call latency (total, mean, p50, p95, max, slowest calls; the total can exceed the run time when calls overlap, and only the main thread's own time is split, so background calls are never subtracted), token counts, re-asks (a second attempt after the model returned no valid tool call, with the reason for each) and failed calls. Each stage with model calls also shows how many and their mean answer length, and a `Waits` line shows what a person reviewing would have waited: time to the first prompt, and the total and longest gap between prompts. Retries done inside the OpenAI SDK are part of one call's latency. A run that crashes still writes its timing and events to the output file.
Every event also carries a `ts` (seconds since the run started). Use it to compare models or flow changes by runtime.

#### Group form (optional)

One cell sometimes describes several groups of animals (`3 at 50 and 1 at 30`). With a `GroupSplitResolver`, the
pipeline asks the model whether such a cell is one value or several groups, and opens a form for the row when it is
groups:

```python
pipeline = PreparationPipeline(
    ..., value_resolver=value_resolver, group_split_resolver=GroupSplitResolver(provider)
)
```

It is off without `group_split_resolver`. With it, `value_resolver` is required and your approval handler must
implement `split_groups(proposal)`.

- **Which cells:** a cell that fails to parse, contains a digit, belongs to a list of custom types (such as
  `individualGroups.width`), and is in a row whose total (`count`) is not 1. Each row is sent to the model once. A cell
  the model calls one value goes on to the ordinary value question.
- **What the form gets:** a `GroupSplitProposal` with the original text, the whole row, the drafted groups, the row as
  one group, and the shared values that could not be read. The model drafts only the sizes and labels. The counts are
  blank unless the sheet gives one per group, because the model often got them wrong. Forms open last in each round.
- **What it returns:** the groups to save, or `None` to skip. The pipeline checks every value and reopens an invalid
  form up to 3 times with the entered values and the errors. A range inside a group becomes its midpoint. Counts that
  don't add up to the row's total are allowed.
- **Where it goes:** the saved groups are written as JSON to the row's `individualGroups` cell, which `migrate` reads
  too (see [Custom Types](docs/EXCEL_FORMAT_SPECIFICATION.md#custom-types)). A skipped row is listed in `needs_value`.

`scripts/check_group_split.py` runs the model on hand-labelled cells and reports how many it splits correctly, counts
aside. Its cases file (`scripts/group_split_cases.json`) holds real data and is not committed.

#### Jebadiah foreign-key resolver (optional)

`JebadiahFkResolver` decides unmatched foreign-key values with a local
[Jebadiah 4B](https://huggingface.co/frontier-infra/jebadiah-4b-v2-GGUF) model instead of the pipeline's main model.
For each of the 3 closest records it asks one yes/no question, "same person or place?", and reads the probability of
"yes" from the answer. The best record at 0.5 or above is proposed as a mapping; if none reaches it, the value is
treated as new. You still approve every mapping and every new record. If Ollama fails during a run, the value is put
to you as usual.

```bash
ollama pull hf.co/frontier-infra/jebadiah-4b-v2-GGUF:Q8_0
scripts/eval_pipeline.py ... --fk-resolver jebadiah   # --jebadiah-model and --jebadiah-url override the defaults
```

The eval's output file records the resolver as `fk_resolver`, with `jebadiah_model` when it is used.

In code, call `check()` first, so that a missing model or a stopped Ollama fails before the run, and pass the resolver
to the pipeline:

```python
fk_resolver = JebadiahFkResolver()
fk_resolver.client.check()
pipeline = PreparationPipeline(..., fk_resolver=fk_resolver)
```

- On an 8 GB GPU, `qwen3.5-text:4b` (2.9 GB) and Jebadiah (4.7 GB) do not stay loaded together. Ollama swaps them,
  at about 4 to 6 seconds each time, which is why foreign keys are asked last in each round.
- Its calls go to Ollama directly, not through the provider, so `--save-prompts` and the call, token and per-stage
  LLM figures of a run do not include them. Time spent waiting for a background Jebadiah answer does count as waiting on
  the model; with `--work-ahead 0` it counts as local time.
- Measured with the 0.5 rule: on 197 generated cases (misspelled and new names built from real record names) it was
  right on 93%, proposed creating 13 records that already existed and linked 1 to a wrong record. On foreign-key
  values recorded from a real run it was right on 56 of 58 hand-labelled ones. The cases are generated and the labels
  are by hand, so treat these as indications. The model card claims English only.

The prompt format and temperature come from Frontier Infra's Jebadiah (Apache-2.0).

#### Local model

```bash
ollama pull qwen3.5:4b
scripts/make_text_only_model.sh qwen3.5:4b qwen3.5-text:4b   # optional third argument: num_ctx, default 4096
```

The script drops the vision projector (and any `DRAFT` drafter, which crashes Gemma on an 8 GB GPU) to save VRAM, and
bakes in `num_ctx`, which `/v1` cannot set.

### Quick Start

```bash
# First time: configure the tool
amplify-migrator config

# View current configuration
amplify-migrator show

# Export schema documentation (share with team)
amplify-migrator export-schema

# Export existing records to Excel
amplify-migrator export-data --model Reporter
amplify-migrator export-data --all

# Run migration (uses saved config)
amplify-migrator migrate

# View help
amplify-migrator --help
```

📋 For detailed Excel format requirements, see the [Excel Format Specification](docs/EXCEL_FORMAT_SPECIFICATION.md).

### Example: Configuration

```
╔════════════════════════════════════════════════════╗
║        Amplify Migrator - Configuration Setup      ║
╚════════════════════════════════════════════════════╝

📋 Configuration Setup:
------------------------------------------------------
Excel file path [data.xlsx]: my-data.xlsx
AWS Amplify API endpoint: https://xxx.appsync-api.us-east-1.amazonaws.com/graphql
AWS Region [us-east-1]:
Cognito User Pool ID: us-east-1_xxxxx
Cognito Client ID: your-client-id
Admin Username: admin@example.com

✅ Configuration saved successfully!
💡 You can now run 'amplify-migrator migrate' to start the migration.
```

### Example: Migration

```
╔════════════════════════════════════════════════════╗
║             Migrator Tool for Amplify              ║
╠════════════════════════════════════════════════════╣
║   This tool requires admin privileges to execute   ║
╚════════════════════════════════════════════════════╝

🔐 Authentication:
------------------------------------------------------
Admin Password: ********
```

## Requirements

- Python 3.11+
- AWS Amplify GraphQL API
- AWS Cognito User Pool
- A Cognito user in the `SUPER_ADMINS` group (configurable via `admin_group_name`)

## Features

### Data Processing & Conversion
- **Automatic type parsing** - Smart field type detection for all GraphQL types including scalars, enums, and custom types
- **Custom types and enums** - Full support for Amplify custom types with automatic conversion
- **Value checks in the dry run** - Enum values and `AWSTime`/`AWSURL`/`AWSEmail` formats are checked before upload, so a bad value fails the dry run (including plain `migrate`) instead of the upload
- **Duplicate detection** - Automatically skips existing records to prevent duplicates
- **Foreign key resolution** - Automatic relationship handling with pre-fetching for performance; differences in capitals or spacing are linked and listed before upload

### AWS Integration
- **Configuration caching** - Save your setup, reuse it for multiple migrations
- **MFA support** - Works with multi-factor authentication
- **Admin group validation** - Ensures proper authorization before migration
- **Team-scoped permissions** - Creates records through team-aware mutations and stamps team groups where the backend requires them

### Performance
- **Async uploads** - Fast parallel uploads with configurable batch size
- **Connection pooling** - Efficient HTTP connection reuse for better performance
- **Pagination support** - Handles large datasets efficiently

### User Experience
- **Interactive prompts** - Easy step-by-step configuration
- **Progress reporting** - Real-time feedback on migration status
- **Detailed error messages** - Clear context for troubleshooting failures
- **Schema export** - Generate an Excel workbook documenting your GraphQL schema, viewable without special software
- **Data export** - Export existing model records to Excel for backup, auditing, or correction

## Excel Format Requirements

Your Excel file must follow specific formatting guidelines for sheet names, column headers, data types, and special field handling. For comprehensive format requirements, examples, and troubleshooting, see:

📋 **[Excel Format Specification Guide](docs/EXCEL_FORMAT_SPECIFICATION.md)**

## Advanced Features

- **Foreign Key Resolution** - Automatically resolves relationships between models with pre-fetching for optimal performance
- **Schema Introspection** - Dynamically queries your GraphQL schema to understand model structures and field types; each type is fetched once per run, so schema changes made during a run are not picked up
- **Configurable Batch Processing** - Tune upload performance with adjustable batch sizes (default: 20 records per batch)
- **Progress Reporting** - Real-time batch progress with per-sheet confirmation prompts before upload

## Error Handling & Recovery

When records fail to upload, the tool provides a robust recovery mechanism to help you identify and fix issues without starting over.

### How It Works

1. **Automatic Error Capture** - Each failed record is logged with detailed error messages explaining what went wrong
2. **Failed Records Export** - After migration completes, you'll be prompted to export failed records to a new Excel file with a timestamp (e.g., `data_failed_records_20251201_143022.xlsx`)
3. **Easy Retry** - Fix the issues in the exported file and run the migration again using only the failed records
4. **Progress Visibility** - Detailed summary shows success/failure counts, percentages, and specific error reasons for each failed record

The tool tracks which records succeeded and failed, providing row-level context to help you quickly identify and resolve issues. Simply export the failed records, fix the errors in the Excel file, and re-run the migration with the corrected file.

### Handling Records with Missing Data

Sometimes records are genuinely incomplete — for example, some observations have no known reporter or photographer. Two config options let you migrate these records instead of failing them.

#### Fill unknown (for missing required non-FK fields)

If non-FK required fields are blank, enable `fill_unknown` via `amplify-migrator config` (answer `yes` when prompted) to substitute a type-appropriate placeholder instead of failing the record:

| Field type | Placeholder |
|------------|-------------|
| `String`, `AWSEmail`, `AWSURL`, enum, … | `"UNKNOWN"` |
| `Int`, `AWSTimestamp` | `0` |
| `Float` | `0.0` |
| `Boolean` | `false` |
| `AWSDate` | `"1970-01-01"` |
| `AWSDateTime` | `"1970-01-01T00:00:00.000Z"` |

#### Default FK values (for missing foreign keys)

If a required FK field (e.g. `reporter`, `photographer`) is blank, configure a fallback ID so the record is linked to a placeholder instead of failing. Steps:

1. Create a placeholder record in Amplify for each model (e.g. a Reporter named "Unknown") — you can use the local helper script `scripts/create_placeholders.py` to do this.
2. Run `amplify-migrator config`, answer `yes` to `fill_unknown`, then enter each model name and its placeholder ID when prompted.

Run `amplify-migrator show` to confirm everything was picked up.

Both options are off by default and designed for re-migration runs against the exported failed-records file, not for the initial clean migration.

### Duplicate detection

By default, every record is checked against existing Amplify data before it's created, and skipped
if it's already there. Skipped records are counted in the summary. For models with a review step or
soft delete, a row is reported as a **failure** instead when the existing record is not approved
(`reviewStatus` is `NEW`) or has been deleted; the existing record is left unchanged.

`SpeciesCommonName` counts as a duplicate only when the group and name match too, and `Individual`
only when both names match, unless you configure other composite keys for them.

Disable this entirely by answering `no` to "Enable duplicate detection
before creating records" in `amplify-migrator config`, or set `"enable_duplicate_check": false` in
`~/.amplify-migrator/config.json`. Any configured composite keys are left untouched while disabled,
so they're ready to use again once you re-enable it.

#### Composite duplicate detection

With duplicate detection on, a record is considered an existing duplicate if another record shares
the model's primary/secondary-index field. When the same field value can legitimately repeat, add
discriminator fields so a record only counts as a duplicate when **all** of them also match. (MECO
itself numbers `Observation.sequentialId` from one counter shared by all countries and teams.)

Configure it interactively with `amplify-migrator config` (answer `yes` to "Configure composite
duplicate-detection keys", then enter the model name and comma-separated fields), or edit
`~/.amplify-migrator/config.json` directly:

```json
{
  "enable_duplicate_check": true,
  "composite_unique_fields": {
    "Observation": ["country"]
  }
}
```

Field names may be given as the relation name (`country`) or the FK column (`countryId`); both
resolve to the stored `countryId`. Run `amplify-migrator show` to confirm. Omit the key (default)
for unchanged single-field behaviour.

### Team-scoped permissions

The migrator authenticates as a member of `SUPER_ADMINS`, the all-teams role of the team-based
permission model (Cognito groups `SUPER_ADMINS`, `<TEAM>_USER`, `<TEAM>_ADMIN`). To require a
different group, set `admin_group_name` in `~/.amplify-migrator/config.json`:

```json
{
  "admin_group_name": "SUPER_ADMINS"
}
```

Team-scoped models are detected from the schema and handled automatically during `migrate`; the
row's team comes from its `group` column (the `Group` record's `slug`, or its upper-cased name if
the slug is unset):

An account outside `SUPER_ADMINS` can only create `submit<Model>` records for its own team, because
the backend ignores `teamSlug` for it. Rows for another team are rejected before anything is sent.

- **Models written through a `submit<Model>` mutation with a `teamSlug` argument** (e.g.
  `Observation`) are created through that mutation instead of the generated `create<Model>`, which
  the backend denies. Only the columns the mutation accepts are sent; any others (e.g. `checkDate`,
  `checkedByUser`, `reviewStatus`) are listed in a warning and not migrated. If a `review<Model>`
  mutation exists, each created record is approved right after it is created; a record whose
  approval fails is reported as a failure that names the created ID, so it can be approved in the app.
- **Models with both `editorGroups` and `groupId` fields** (e.g. `SpeciesCommonName`) get
  `editorGroups` set to the team's `<TEAM>_USER` / `<TEAM>_ADMIN` groups unless the sheet provides it.

## Troubleshooting

### Authentication & AWS Configuration

**Authentication Errors:**
- Verify your Cognito User Pool ID and Client ID are correct
- Ensure your username and password are valid
- Check that your user is in the SUPER_ADMINS group (or the group set as `admin_group_name`)

**MFA Issues:**
- Enable MFA in your Cognito User Pool settings if required
- Ensure your user has MFA set up (SMS or software token)

**AWS Credentials:**
- Set up AWS credentials in `~/.aws/credentials`
- Or set environment variables: `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_DEFAULT_REGION`
- Or use `aws configure` to set up your default profile

**Permission Errors:**
- Add your user to the SUPER_ADMINS group in Cognito User Pool
- A row failing with `Cannot resolve the team of groupId` means its `group` value matches no `Group` record with a slug or name
- Contact your AWS administrator if you don't have permission

### Excel Format & Validation Issues

For errors related to Excel file format, data types, sheet naming, required fields, or foreign keys, see the comprehensive troubleshooting guide:

📋 **[Common Issues and Solutions](docs/EXCEL_FORMAT_SPECIFICATION.md#common-issues-and-solutions)**

## License

MIT