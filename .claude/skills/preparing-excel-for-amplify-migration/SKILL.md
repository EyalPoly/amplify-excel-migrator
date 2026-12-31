---
name: preparing-excel-for-amplify-migration
description: Use when preparing, cleaning, or fixing an Excel/spreadsheet file to be ingested by the amplify-excel-migrator tool (amplify-migrator migrate) into an AWS Amplify GraphQL backend — covers sheet naming, column headers, foreign keys, types, required/missing fields, and pre-flight checks.
---

# Preparing Excel for Amplify Migration

## Overview

The `amplify-excel-migrator` tool (`amplify-migrator migrate`) reads an Excel workbook and uploads each row as a record to an AWS Amplify Gen 2 GraphQL API. "Ready to migrate" means the workbook's sheets, headers, and cell values map cleanly onto the live schema. This skill encodes the tool's actual ingestion rules — several of which are counter-intuitive.

**Core principle: never guess the schema.** Start by exporting it.

## Step 0 — Get the authoritative schema (do this first)

```bash
amplify-migrator export-schema            # → schema-reference.xlsx (one sheet per model + Enums + Custom Types)
amplify-migrator export-data --model X    # → a real example row in the exact expected format
```

The reference lists every model, field name, type, required (`!`) flag, enum values, custom-type fields, and FK column names. Match against it — do not infer field names from memory.

## The rules that bite (verified against the tool's parser)

**Sheet name = model name.** Exact, case-sensitive, singular PascalCase (`Observation`, not `Observations`/`observation`). A non-matching sheet is silently **skipped**, not errored.

**Headers auto-convert** snake_case / kebab-case / "space separated" / camelCase → camelCase. So pick a header that converts to the *real field name*. Trap: `Species Name` → `speciesName`, which is **not** the field `species`. When unsure, name the header exactly as the schema field.

**Foreign keys — this is the most common mistake:**
- Column name is the relationship name **without** the `Id` suffix: `reporter`, not `reporterId` (both are accepted, but no-`Id` is preferred and is what `export-schema` emits).
- The cell value is the related record's **primary/identifying field value** (e.g. `reporter_1`), **NOT** the Amplify UUID. The tool resolves it via a lookup cache.
- The referenced record **must already exist in the backend** (the tool pre-fetches FK lookups from Amplify, not from sibling sheets). Migrate parent models in a separate run first: all sheets are resolved before any is uploaded, so sheet order does not help.
- An unknown FK value fails the row. The one exception: a value differing from exactly one record only in capitals, spacing or invisible characters is linked to it, and listed before the upload question. A blank required FK fails too, unless `default_fk_values` is configured (see below).
- Soft-deleted records are not matched.

**MECO team permissions:**
- `Observation` and `SpeciesCommonName` sheets need a `Group` column; it decides the owning team.
- Observations are submitted and then approved, which needs a `SUPER_ADMINS` account. Review and deletion columns (`checkDate`, `reviewStatus`, `deletedAt`, …) are not migrated.
- A row whose existing record is unapproved or deleted is reported as a failure, not skipped.

**Remove auto-generated columns:** `id`, `createdAt`, `updatedAt`, `owner`. Including them causes errors or noise.

**Types** (full table: `docs/EXCEL_FORMAT_SPECIFICATION.md`):
- Booleans accept `true/false`, `1/0`, `yes/no`, `y/n`, `v/x` (case-insensitive). No need to normalize to lowercase `true`.
- Dates accept ISO `2023-06-15`, `15/06/2023` (DD/MM/YYYY), or `15-06-2023` (DD-MM-YYYY).
- Lists accept JSON `["a","b"]`, semicolon, comma, or space separated. **Pipe `|` does NOT work.** Empty elements are dropped.
- Enums auto-uppercase with underscores (`in progress` → `IN_PROGRESS`). Value must exist in the schema's enum.
- Custom types: one column per sub-field via dot notation (`individualGroups.stage`); for a *list* of custom types use ` - ` dash-separated values per column. Once dotted columns exist, bare names are ignored for that type. When groups differ in count, or one group's size is a range, write the list out as JSON in a column named just `individualGroups`: `[{"count": 3, "width": "80-90"}, {"count": 1, "width": 30}]`. That cell replaces the row's other columns for the type, and a range in it is its midpoint. Any other value in that column is an error.
- `AWSDateTime` keeps the time; values without a zone are taken as UTC.

**Number ranges:** a range like `12-25` in a top-level number column is stored as its mean (`18.5`; Int fields round half up), including ranges Excel turned into dates. The exception is a total of custom-type groups (`count` next to `individualGroups`), which sums: `3-2` → `5`. In custom-type columns (`length`, `diskLength`, `width`, …) a dash splits the row into groups, and a single `count` is divided between them, extras to the first groups (`count 3`, `width 40-60` → 2 animals at 40 and 1 at 60). With fewer animals than groups (`count 1`, `width 50-100`) the tool merges them into one group at the mean size and drops the range, so add the range to `comments` yourself. A different non-number value per group in that case (`sex M-F` with `count 1`) fails the row.

## Required & missing data

Fields marked `!` in the schema must have a value in every row, else the row fails. For genuinely incomplete data, configure (via `amplify-migrator config`) instead of dropping rows:
- `fill_unknown: true` — substitutes typed placeholders for missing required non-FK fields (`String`→`"UNKNOWN"`, `Int`→`0`, `Boolean`→`false`, `AWSDate`→`"1970-01-01"`, …).
- `default_fk_values` — fallback Amplify record ID per model for missing required FKs (create an "Unknown" placeholder record first).

Leave *optional* missing fields as **empty cells** — never `"N/A"`, `"-"`, or `"null"` (those fail type validation).

**Duplicate detection:** the tool skips a row whose primary/index field already exists. If that value legitimately repeats, set `composite_unique_fields` so it only counts as a duplicate when the discriminator also matches. MECO numbers `sequentialId` from one counter for all countries, so don't assume it repeats per country.

## Pre-flight checklist

- [ ] Ran `export-schema`; have the model/field/type reference open
- [ ] Each sheet renamed to exact, singular, case-correct model name
- [ ] `id`, `createdAt`, `updatedAt`, `owner` columns removed
- [ ] Every header converts to a real schema field (watch `Species Name`→`speciesName`)
- [ ] FK columns named without `Id`; values are the parent's identifying value, not UUIDs
- [ ] FK parent records already exist in backend
- [ ] Required (`!`) fields non-blank, or `fill_unknown`/`default_fk_values` configured
- [ ] Dates, booleans, lists, enums in an accepted format; no `|` in lists; size ranges with fewer animals than groups have the range noted in `comments`
- [ ] Migrate a small subset first to confirm mapping before the full file

After migrating, `amplify-migrator export-data` plus the failed-records workbook let you fix and re-upload rejected rows.