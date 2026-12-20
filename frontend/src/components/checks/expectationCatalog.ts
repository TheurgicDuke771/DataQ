/** Curated catalog of GX expectations the check editor exposes in v1. */

import {
  DATASOURCE_CATEGORY,
  isFileDatasource,
  isSqlQueryable,
  runsSqlBatch,
  supportsMonitors,
  type ConnectionType,
} from '../../api/connections';
import { CUSTOM_SQL_EXPECTATION_TYPE, CUSTOM_SQL_QUERY_KEY } from './customSql';

export type ConfigFieldType =
  | 'string'
  | 'number'
  | 'list'
  | 'sql'
  | 'select'
  | 'boolean'
  | 'dmf_function'
  /** Ids of workspace seasonal-calendar entries, picked from the calendar. */
  | 'calendar';

/** A customer-defined Snowflake DMF, named by its fully qualified identifier. */
export const CUSTOM_DMF_EXPECTATION_TYPE = 'dmf:custom';

/** The check `kind` (ADR 0012). `expectation` (incl. custom-SQL) is GX; the
 *  monitor kinds run a scalar SQL aggregate instead. Sent to the backend. */
export type CheckKind =
  | 'expectation'
  | 'freshness'
  | 'volume'
  | 'schema_drift'
  | 'anomaly'
  | 'aggregate'
  | 'pii_drift'
  | 'comparison';

/**
 * Expectation categories — the GX-Cloud-style classification the check editor groups by. v1 ships
 * value-level GX expectations + custom-SQL (ADR 0019) + the freshness/volume monitor kinds (ADR 00
 */
export type ExpectationCategory =
  | 'Column values'
  | 'Table shape'
  | 'Freshness'
  | 'Volume'
  | 'Aggregate'
  | 'Schema'
  | 'Anomaly'
  | 'Privacy'
  | 'Custom SQL'
  | 'Comparison'
  | 'Snowflake DMF'
  | 'Databricks DQX';

/** Check engine (ADR 0036). */
export type CheckEngine = 'gx' | 'dmf' | 'dqx';

export const EXPECTATION_CATEGORIES: ExpectationCategory[] = [
  'Column values',
  'Table shape',
  'Freshness',
  'Volume',
  'Aggregate',
  'Schema',
  'Snowflake DMF',
  'Databricks DQX',
  'Anomaly',
  'Privacy',
  'Custom SQL',
  'Comparison',
];

/** The comparison expectation types (ADR 0015): row-level records and column-level columns. */
export const COMPARISON_EXPECTATION_TYPE = 'comparison:records';
export const COMPARISON_COLUMNS_EXPECTATION_TYPE = 'comparison:columns';

/**
 * Monitor categories (ADR 0012) — gated by `supportsMonitors` (below), which is BROADER than SQL-
 * queryable: Iceberg and flat files (adls_gen2/s3) also offer them. 'Privacy' (pii_drift) rides
 * the same gate: it profiles the target, and the profiler reaches exactly the monitor-capable set.
 */
export const MONITOR_CATEGORIES: ExpectationCategory[] = [
  'Freshness',
  'Volume',
  'Aggregate',
  'Privacy',
];

/** The seven canonical DQ dimensions (ADR 0038) — the *semantic quality aspect* a check measures. */
export const DQ_DIMENSIONS = [
  'accuracy',
  'completeness',
  'consistency',
  'integrity',
  'timeliness',
  'uniqueness',
  'validity',
] as const;

export type DqDimension = (typeof DQ_DIMENSIONS)[number];

/** One-line "what does this dimension mean" help for the editor's select. */
export const DQ_DIMENSION_HELP: Record<DqDimension, string> = {
  accuracy: 'Does the data match reality / a trusted source?',
  completeness: 'Is all the expected data present?',
  consistency: 'Do related datasets agree with each other?',
  integrity: 'Do relationships between datasets hold?',
  timeliness: 'Is the data recent enough?',
  uniqueness: 'Are there unexpected duplicates?',
  validity: 'Does the data conform to its rules and formats?',
};

/** Static display labels for the seven dimensions — a closed vocabulary needs no runtime
 *  capitalize helper (that duplicated across `checkBadges.tsx`/`ScorecardPanel.tsx` before). */
export const DIMENSION_LABEL: Record<DqDimension, string> = {
  accuracy: 'Accuracy',
  completeness: 'Completeness',
  consistency: 'Consistency',
  integrity: 'Integrity',
  timeliness: 'Timeliness',
  uniqueness: 'Uniqueness',
  validity: 'Validity',
};

/** The anomaly metrics that watch one calendar period at a time (backend `PERIOD_METRICS`). */
const PERIOD_METRICS = ['period_row_count', 'period_sum'];
/** The anomaly metrics that take yearly seasonality (backend `YEARLY_METRICS`). */
const YEARLY_METRICS = ['row_count', 'freshness_age_hours', ...PERIOD_METRICS];

export interface ConfigField {
  /** Key in the GX `config` kwargs object. */
  name: string;
  label: string;
  type: ConfigFieldType;
  optional?: boolean;
  help?: string;
  /**
   * Inline STATIC bounds for a `number` field (the backend is authoritative — e.g. anomaly's
   * `window` is 3-90; #593).
   */
  min?: number;
  max?: number;
  /** Increment for a `number` field's stepper; the antd default of 1 is unusable on a 0–1 range. */
  step?: number;
  /** Value/label options for a `select` field. */
  options?: { value: string; label: string }[];
  /**
   * For a `number` field: an ADDITIONAL dynamic ceiling — this field's max is also capped by a
   * SIBLING config field's live value (read off the same `configValues` `showWhen` reads).
   */
  maxFrom?: string;
  /** Friendly name of the `maxFrom` field, for the validation message. */
  maxFromLabel?: string;
  /**
   * CREATE-mode pre-filled value, mirroring the backend's own default (e.g. anomaly's `window`
   * defaults to 14 server-side) so an untouched field submits the same value the backend would
   */
  defaultValue?: unknown;
  /**
   * Show (and submit) this field only when a SIBLING config field equals a given value — a generic
   * conditional-field mechanism.
   */
  showWhen?: ShowWhen | ShowWhen[];
  /** A `string` field picked from a list: the target's columns, or the IANA time zones. */
  picker?: 'column' | 'timezone';
}

/** One sibling condition; a list of them must all hold. */
export interface ShowWhen {
  field: string;
  equals?: unknown;
  oneOf?: unknown[];
}

/**
 * True when `field` should render/submit given the current sibling config values (see
 * `ConfigField.showWhen`).
 */
export function fieldVisible(
  field: ConfigField,
  configValues: Record<string, unknown> | undefined,
): boolean {
  if (!field.showWhen) return true;
  const conditions = Array.isArray(field.showWhen) ? field.showWhen : [field.showWhen];
  return conditions.every((c) => {
    const value = (configValues ?? {})[c.field];
    return c.oneOf ? c.oneOf.includes(value) : value === c.equals;
  });
}

/** Severity-threshold semantics for a monitor kind (ADR 0012/0016). */
export interface MonitorThresholdSpec {
  /** What the warn/fail/critical numbers mean for this kind. */
  help: string;
  /** Upper bound on the inputs (omit = unbounded, e.g. freshness age-hours). */
  max?: number;
  /** Require a fail or critical threshold (freshness has no in-config bound, so
   *  without one it can never fail — the #426 silent-green guard). */
  requireFailOrCritical?: boolean;
  /** Values the NEW-check form starts with (the editor keeps whatever is stored on edit). A kind
   *  whose binary fallback already fails on the first unit (pii_drift) still states them, so the
   *  author sees the bands rather than inferring them. */
  defaults?: { warn?: number; fail?: number; critical?: number };
}

export interface ExpectationSpec {
  /** snake_case GX expectation type (or `monitor:<kind>`) sent to the backend. */
  type: string;
  /** Check kind (ADR 0012); defaults to `expectation` when omitted. */
  kind?: CheckKind;
  label: string;
  description: string;
  category: ExpectationCategory;
  /** The DQ dimension this check type measures (ADR 0038) — the editor's derived default. */
  dimension?: DqDimension;
  fields: ConfigField[];
  /** Present for monitor kinds — drives the threshold block's help/bounds/required. */
  thresholds?: MonitorThresholdSpec;
  /** Engine (ADR 0036); omitted = `gx`. Fixed `dmf` for the `dmf:*` types below. */
  engine?: CheckEngine;
  /** The backend rejects any threshold on this type; the editor hides the block. */
  noThresholds?: boolean;
  /**
   * GX has no SqlAlchemy metric provider for this type, so it errors on a SQL batch. Mirrors the
   * backend's `gx_runner.DATAFRAME_ONLY_EXPECTATION_TYPES`, which 422s it at author time — this
   * flag only keeps it out of the picker.
   */
  dataframeOnly?: boolean;
  /**
   * Connection types whose SQL dialect GX has no translation for this type on (regex on SQL
   * Server). Mirrors the backend engine spec's `unsupported_expectation_types`, which 422s it.
   */
  unsupportedOn?: ConnectionType[];
}

/** Freshness's type — same string for both engines, so it's a choice rather than a second entry. */
export const FRESHNESS_EXPECTATION_TYPE = 'monitor:freshness';

/** Mirrors `engines_for('snowflake')` (`backend/app/datasources/engines.py`). */
export function offersDmfEngine(connectionType: ConnectionType | undefined): boolean {
  return connectionType === 'snowflake';
}

/** Mirrors `engines_for('unity_catalog')` (`backend/app/datasources/engines.py`). */
export function offersDqxEngine(connectionType: ConnectionType | undefined): boolean {
  return connectionType === 'unity_catalog';
}

/** True only for Freshness on a Snowflake connection — the one spec with an engine choice. */
export function showEngineChoiceFor(
  spec: ExpectationSpec | undefined,
  connectionType: ConnectionType | undefined,
): boolean {
  return spec?.type === FRESHNESS_EXPECTATION_TYPE && offersDmfEngine(connectionType);
}

/** The engine a check actually runs on. */
export function effectiveEngineFor(
  spec: ExpectationSpec | undefined,
  connectionType: ConnectionType | undefined,
  engineChoice: string | undefined,
): CheckEngine {
  if (spec?.engine) return spec.engine;
  if (showEngineChoiceFor(spec, connectionType)) return (engineChoice as CheckEngine) ?? 'gx';
  return 'gx';
}

const COLUMN: ConfigField = { name: 'column', label: 'Column', type: 'string' };

const AGGREGATE_OPTIONS = [
  { value: 'mean', label: 'Mean' },
  { value: 'median', label: 'Median' },
  { value: 'sum', label: 'Sum' },
  { value: 'stdev', label: 'Standard deviation' },
  { value: 'min', label: 'Minimum' },
  { value: 'max', label: 'Maximum' },
];

/** Mirrors the backend engine specs' `exact_median = False`: only an approximate percentile
 *  (Trino, Athena), an exact one that runs the whole table on one worker (BigQuery), or none
 *  (MySQL). */
const NO_EXACT_MEDIAN: ConnectionType[] = ['mysql', 'trino', 'athena', 'bigquery'];

/** Every DQX check: read the whole table, or only the rows appended since the last run. */
const DQX_MODE: ConfigField = {
  name: 'mode',
  label: 'Read',
  type: 'select',
  optional: true,
  defaultValue: 'snapshot',
  help:
    'Snapshot reads the whole table every run. Stream reads the table as a Delta stream and ' +
    'counts only rows appended since the last successful run (needs the connection’s DQX ' +
    'checkpoint volume).',
  options: [
    { value: 'snapshot', label: 'Snapshot (whole table)' },
    { value: 'stream', label: 'Stream (new rows since the last run)' },
  ],
};

/** GX's row-wise tolerance kwarg — a fraction, not a percentage. */
export const MOSTLY_FIELD_NAME = 'mostly';

const MOSTLY_HELP =
  'Optional tolerance: the fraction of rows that must conform for the check to succeed — e.g. 0.95 = pass if ≥95% of rows conform. Leave blank to require every row. Severity thresholds still band the FULL unexpected-%, so a threshold below this tolerance can still warn/fail a run GX itself passed.';

/**
 * The `mostly` tolerance, offered on every row-wise expectation GX accepts it on. GX's own floor
 * is 0, which succeeds unconditionally forever — a check that can never fail is the #426
 * silent-green class, so the editor stops one step above it.
 */
const MOSTLY: ConfigField = {
  name: MOSTLY_FIELD_NAME,
  label: 'Tolerance',
  type: 'number',
  optional: true,
  min: 0.01,
  max: 1,
  step: 0.01,
  help: MOSTLY_HELP,
};

/** GX's own default is `any`; stated here so an untouched field submits what GX would do. */
const MATCH_ON: ConfigField = {
  name: 'match_on',
  label: 'Match on',
  type: 'select',
  optional: true,
  defaultValue: 'any',
  help: 'Whether a value must match ANY regex in the list (the default) or ALL of them.',
  options: [
    { value: 'any', label: 'Any regex in the list' },
    { value: 'all', label: 'Every regex in the list' },
  ],
};

/**
 * The type checks reach `mostly` only down GX's row-wise fallback; the whole-column dtype compare
 * it prefers is all-or-nothing, so the tolerance is inert there.
 */
const MOSTLY_TYPE_CHECK: ConfigField = {
  ...MOSTLY,
  help: `${MOSTLY_HELP} On a type check it applies only when GX falls back to its row-wise compare (see the Type hint above), not to the whole-column dtype compare.`,
};

/**
 * `type_` config-field name for `expect_column_values_to_be_of_type` — GX's own kwarg (trailing
 * underscore to dodge shadowing the Python builtin).
 */
export const TYPE_FIELD_NAME = 'type_';

const TYPE_FIELD_DEFAULT_HELP =
  'The exact type string GX compares against — it depends on the datasource’s execution engine (SQL dialect type vs pandas dtype), not the connection’s advertised column type. Pick a suite with a known connection to see a tailored hint.';

// GX's `expect_column_values_to_be_of_type` validates against a *different* type vocabulary
// depending on which execution engine the runner builds its GX batch on.
const SQL_ENGINE_TYPE_HINT =
  'Use the engine’s fully-qualified type exactly as the dialect reports it — e.g. Snowflake NUMBER is `DECIMAL(38, 0)`, a PostgreSQL numeric(12,2) is `NUMERIC(12, 2)`. Run a dry-run: the failing result’s observed_value shows the exact expected string.';

// MySQL / MariaDB: GX matches the SQLAlchemy type CLASS, not a rendered type string.
const CLASS_NAME_TYPE_HINT =
  'Use the SQLAlchemy type name for the column — e.g. `DECIMAL` for DECIMAL(12,2), `VARCHAR`, `INTEGER`, `TIMESTAMP`, `DATETIME`; a BOOLEAN column is TINYINT(1), so `TINYINT`. Run a dry-run: a passing result’s observed_value shows the name GX matched.';

// SQL Server: GX matches the SQLAlchemy type NAME, not a rendered type string (live-verified:
// `DECIMAL` passes for a decimal(12,2) column, `DATETIMEOFFSET` for a datetimeoffset one).
const MSSQL_TYPE_HINT =
  'Use the type name without its size — e.g. `DECIMAL` for decimal(12,2) (not `DECIMAL(12, 2)`), `INTEGER` for int (not `INT`), `NVARCHAR`, `DATETIME2`, `DATETIMEOFFSET`, `BIT`. Run a dry-run: the result’s observed_value shows the exact name GX reads.';

const DATAFRAME_ENGINE_TYPE_HINT =
  'Compares pandas dtypes or Python value type names — numerics report `int64`/`float64` (integer columns containing NULLs report `float64`); string columns on Unity Catalog and CSV reads are `object` dtype, so `object` or `str` both pass, while Parquet/Iceberg/JSON reads are Arrow-backed and can report different names. Dry-run to calibrate: a failing result’s observed_value shows the expected dtype — but if Observed shows “—”, your guess fell to GX’s row-wise compare; use `object` or a Python value type name (full cheat-sheet in the check-authoring docs).';

/** `type_list` config-field name — `to_be_of_type`'s sibling, same type vocabulary (#1509). */
export const TYPE_LIST_FIELD_NAME = 'type_list';

/** The type-vocabulary fields, all of which take the datasource-tailored `typeFieldHint`. */
export const TYPE_FIELD_NAMES: string[] = [TYPE_FIELD_NAME, TYPE_LIST_FIELD_NAME];

/** Datasource-tailored help for the `type_` field (issue #768. */
export function typeFieldHint(connectionType: ConnectionType | undefined): string {
  if (!connectionType || !DATASOURCE_CATEGORY[connectionType]) return TYPE_FIELD_DEFAULT_HELP;
  if (connectionType === 'mysql') return CLASS_NAME_TYPE_HINT;
  if (connectionType === 'mssql') return MSSQL_TYPE_HINT;
  return runsSqlBatch(connectionType) ? SQL_ENGINE_TYPE_HINT : DATAFRAME_ENGINE_TYPE_HINT;
}

export const EXPECTATION_CATALOG: ExpectationSpec[] = [
  {
    type: 'expect_column_values_to_not_be_null',
    dimension: 'completeness',
    label: 'Column values not null',
    description: 'Every value in the column is non-null.',
    category: 'Column values',
    fields: [COLUMN, MOSTLY],
  },
  {
    type: 'expect_column_values_to_be_unique',
    dimension: 'uniqueness',
    label: 'Column values unique',
    description: 'Values in the column are distinct (no duplicates).',
    category: 'Column values',
    fields: [COLUMN, MOSTLY],
  },
  {
    type: 'expect_column_values_to_be_between',
    dimension: 'validity',
    label: 'Column values in range',
    description: 'Numeric values fall within [min, max].',
    category: 'Column values',
    fields: [
      COLUMN,
      { name: 'min_value', label: 'Minimum', type: 'number', optional: true },
      { name: 'max_value', label: 'Maximum', type: 'number', optional: true },
      MOSTLY,
    ],
  },
  {
    type: 'expect_column_values_to_be_in_set',
    dimension: 'validity',
    label: 'Column values in set',
    description: 'Every value is one of an allowed set.',
    category: 'Column values',
    fields: [
      COLUMN,
      {
        name: 'value_set',
        label: 'Allowed values',
        type: 'list',
        help: 'Comma-separated list of permitted values.',
      },
      MOSTLY,
    ],
  },
  {
    type: 'expect_column_values_to_be_null',
    dimension: 'validity',
    label: 'Column values null',
    description:
      'Every value in the column is null — for a deprecated or not-yet-populated column that should stay empty. The inverse of “Column values not null”.',
    category: 'Column values',
    fields: [COLUMN, MOSTLY],
  },
  {
    type: 'expect_column_values_to_not_be_in_set',
    dimension: 'validity',
    label: 'Column values not in set',
    description:
      'No value is one of a forbidden set — e.g. a status that should never reach this table, or placeholder values like “N/A” and “UNKNOWN”.',
    category: 'Column values',
    fields: [
      COLUMN,
      {
        name: 'value_set',
        label: 'Forbidden values',
        type: 'list',
        help: 'Comma-separated list of values that must not appear.',
      },
      MOSTLY,
    ],
  },
  {
    type: 'expect_column_value_lengths_to_be_between',
    dimension: 'validity',
    label: 'Column value lengths in range',
    description: 'String lengths fall within [min, max].',
    category: 'Column values',
    fields: [
      COLUMN,
      { name: 'min_value', label: 'Min length', type: 'number', optional: true },
      { name: 'max_value', label: 'Max length', type: 'number', optional: true },
      MOSTLY,
    ],
  },
  {
    type: 'expect_column_value_lengths_to_equal',
    dimension: 'validity',
    label: 'Column value lengths equal',
    description:
      'Every value is exactly the given number of characters — for a fixed-width code (ISO country, SKU, account number).',
    category: 'Column values',
    fields: [COLUMN, { name: 'value', label: 'Exact length', type: 'number' }, MOSTLY],
  },
  {
    type: 'expect_column_values_to_match_regex',
    unsupportedOn: ['mssql'],
    dimension: 'validity',
    label: 'Column values match regex',
    description: 'Every value matches the given regular expression.',
    category: 'Column values',
    fields: [COLUMN, { name: 'regex', label: 'Regex', type: 'string' }, MOSTLY],
  },
  {
    type: 'expect_column_values_to_not_match_regex',
    unsupportedOn: ['mssql'],
    dimension: 'validity',
    label: 'Column values do not match regex',
    description:
      'No value matches the given regular expression — for catching a pattern that should never appear (a stray delimiter, an unredacted identifier).',
    category: 'Column values',
    fields: [COLUMN, { name: 'regex', label: 'Regex', type: 'string' }, MOSTLY],
  },
  {
    type: 'expect_column_values_to_match_regex_list',
    unsupportedOn: ['mssql'],
    dimension: 'validity',
    label: 'Column values match a list of regexes',
    description:
      'Every value matches the regexes in the list — by default ANY one of them is enough, for a column carrying several legitimate formats (e.g. two phone-number conventions).',
    category: 'Column values',
    fields: [
      COLUMN,
      {
        name: 'regex_list',
        label: 'Regexes',
        type: 'list',
        help: 'Comma-separated regular expressions.',
      },
      MATCH_ON,
      MOSTLY,
    ],
  },
  {
    type: 'expect_column_values_to_not_match_regex_list',
    unsupportedOn: ['mssql'],
    dimension: 'validity',
    label: 'Column values match none of a list of regexes',
    description: 'No value matches ANY regex in the list — a deny-list of forbidden formats.',
    category: 'Column values',
    fields: [
      COLUMN,
      {
        name: 'regex_list',
        label: 'Regexes',
        type: 'list',
        help: 'Comma-separated regular expressions, none of which may match.',
      },
      MOSTLY,
    ],
  },
  {
    type: 'expect_column_values_to_be_json_parseable',
    dimension: 'validity',
    dataframeOnly: true,
    label: 'Column values are valid JSON',
    description:
      'Every value parses as JSON — for a payload/metadata column stored as text. Not offered on Snowflake, PostgreSQL, MySQL, Trino, SQL Server, Athena, Redshift or BigQuery: Great Expectations implements this one only for dataframe batches, so a SQL batch would error on every run. Use a custom-SQL check there (or, on Snowflake, a VARIANT column).',
    category: 'Column values',
    fields: [COLUMN, MOSTLY],
  },
  {
    type: 'expect_column_values_to_be_of_type',
    dimension: 'validity',
    label: 'Column values are of type',
    description: 'Every value in the column matches the given data type.',
    category: 'Column values',
    fields: [
      COLUMN,
      {
        name: TYPE_FIELD_NAME,
        label: 'Type',
        type: 'string',
        help: TYPE_FIELD_DEFAULT_HELP,
      },
      MOSTLY_TYPE_CHECK,
    ],
  },
  {
    type: 'expect_column_values_to_be_in_type_list',
    dimension: 'validity',
    label: 'Column values are of one of several types',
    description:
      'Every value in the column matches at least one of the given data types — the tolerant sibling of “Column values are of type”, for a column whose type legitimately varies by datasource or load.',
    category: 'Column values',
    fields: [
      COLUMN,
      {
        name: TYPE_LIST_FIELD_NAME,
        label: 'Types',
        type: 'list',
        help: TYPE_FIELD_DEFAULT_HELP,
      },
      MOSTLY_TYPE_CHECK,
    ],
  },
  {
    type: 'expect_compound_columns_to_be_unique',
    dimension: 'uniqueness',
    label: 'Compound columns unique',
    description:
      'The COMBINATION of values across the listed columns is distinct on every row — a multi-column primary or business key. Each column on its own may repeat freely.',
    category: 'Column values',
    fields: [
      {
        name: 'column_list',
        label: 'Columns',
        type: 'list',
        help: 'Comma-separated columns forming the compound key.',
      },
      MOSTLY,
    ],
  },
  {
    type: 'expect_column_pair_values_a_to_be_greater_than_b',
    dimension: 'validity',
    label: 'Column A greater than column B',
    description:
      'Row by row, column A is greater than column B — e.g. ended_at > started_at, or total >= discount.',
    category: 'Column values',
    fields: [
      { name: 'column_A', label: 'Column A', type: 'string' },
      { name: 'column_B', label: 'Column B', type: 'string' },
      {
        name: 'or_equal',
        label: 'Allow equal',
        type: 'boolean',
        optional: true,
        help: 'Accept rows where A equals B (>= instead of >).',
      },
      MOSTLY,
    ],
  },
  {
    type: 'expect_column_pair_values_to_be_equal',
    dimension: 'validity',
    label: 'Column A equals column B',
    description:
      'Row by row, the two columns hold the same value — e.g. a denormalised copy that must agree with its source, or a total that must match a recomputed one.',
    category: 'Column values',
    fields: [
      { name: 'column_A', label: 'Column A', type: 'string' },
      { name: 'column_B', label: 'Column B', type: 'string' },
      MOSTLY,
    ],
  },
  {
    type: 'expect_select_column_values_to_be_unique_within_record',
    dimension: 'uniqueness',
    label: 'Values unique within each row',
    description:
      'Within a single row, the listed columns all hold different values — e.g. a transfer whose source and destination account must not be the same. This is per-row; use “Compound columns unique” for uniqueness ACROSS rows.',
    category: 'Column values',
    fields: [
      {
        name: 'column_list',
        label: 'Columns',
        type: 'list',
        help: 'Comma-separated columns that must differ from each other within a row.',
      },
      MOSTLY,
    ],
  },
  {
    type: 'expect_multicolumn_sum_to_equal',
    dimension: 'validity',
    label: 'Columns sum to a total',
    description:
      'Row by row, the listed columns add up to the given total — e.g. subtotal + tax + shipping = total.',
    category: 'Column values',
    fields: [
      {
        name: 'column_list',
        label: 'Columns',
        type: 'list',
        help: 'Comma-separated columns whose per-row values are summed.',
      },
      { name: 'sum_total', label: 'Expected sum', type: 'number' },
      MOSTLY,
    ],
  },
  {
    type: 'expect_column_distinct_values_to_be_in_set',
    dimension: 'validity',
    label: 'Column distinct values in set',
    description:
      'Every DISTINCT value present in the column is one of an allowed set — reports WHICH unexpected values exist rather than how many rows carry them. Use “Column values in set” when you care about the row count.',
    category: 'Column values',
    fields: [
      COLUMN,
      {
        name: 'value_set',
        label: 'Allowed values',
        type: 'list',
        help: 'Comma-separated list of permitted values.',
      },
    ],
    noThresholds: true,
  },
  {
    type: 'expect_column_distinct_values_to_contain_set',
    dimension: 'completeness',
    label: 'Column distinct values contain set',
    description:
      'Every value in the given set appears at least once in the column — catches a category that stopped arriving. The column may also contain other values.',
    category: 'Column values',
    fields: [
      COLUMN,
      {
        name: 'value_set',
        label: 'Required values',
        type: 'list',
        help: 'Comma-separated list of values that must each appear at least once.',
      },
    ],
    noThresholds: true,
  },
  {
    type: 'expect_column_values_to_match_strftime_format',
    dimension: 'validity',
    dataframeOnly: true,
    label: 'Column values match a date format',
    description:
      'Every value parses under the given strftime format — for a date or timestamp stored as text. Not offered on Snowflake, PostgreSQL, MySQL, Trino, SQL Server, Athena, Redshift or BigQuery: Great Expectations implements this one only for dataframe batches, so a SQL batch would error on every run. Use a custom-SQL check there.',
    category: 'Column values',
    fields: [
      COLUMN,
      {
        name: 'strftime_format',
        label: 'Date format',
        type: 'string',
        help: 'Python strftime format, e.g. %Y-%m-%d or %Y-%m-%dT%H:%M:%S.',
      },
      MOSTLY,
    ],
  },
  {
    type: 'expect_table_row_count_to_be_between',
    dimension: 'completeness',
    label: 'Table row count in range',
    description: 'The table’s row count falls within [min, max].',
    category: 'Table shape',
    fields: [
      { name: 'min_value', label: 'Minimum rows', type: 'number', optional: true },
      { name: 'max_value', label: 'Maximum rows', type: 'number', optional: true },
    ],
  },
  {
    type: 'monitor:freshness',
    dimension: 'timeliness',
    kind: 'freshness',
    label: 'Freshness',
    description:
      'How stale is the target? Measures hours since the latest timestamp in the data — or, on a flat file with no column set, since the file last landed.',
    category: 'Freshness',
    fields: [
      {
        name: 'column',
        label: 'Timestamp column',
        type: 'string',
        help: 'The load/updated timestamp column whose MAX() dates the table.',
      },
    ],
    thresholds: {
      help: 'Band the age in HOURS since the latest row (higher = staler). A fail or critical threshold is required — without one a freshness check can never fail.',
      requireFailOrCritical: true,
    },
  },
  {
    type: 'monitor:volume',
    dimension: 'completeness',
    kind: 'volume',
    label: 'Volume',
    description:
      'Did the load deliver the expected row count? Flags a count outside an allowed range.',
    category: 'Volume',
    fields: [
      { name: 'min_rows', label: 'Minimum rows', type: 'number' },
      { name: 'max_rows', label: 'Maximum rows', type: 'number' },
    ],
    thresholds: {
      // No max: a shortfall caps at 100% but a spike is unbounded (e.g. 10× the
      // ceiling = 900% deviation), so the band inputs must allow > 100.
      help: 'Set a minimum, a maximum, or both — a blank bound is open. Band the % the row count falls outside them (higher = worse; a spike can exceed 100%). Leave the thresholds blank for a binary in-range pass/fail.',
    },
  },
  {
    type: 'monitor:aggregate',
    // No `dimension` (mirrors backend `check_dimension._BY_KIND`, which has no `aggregate`
    // entry): whether a column statistic speaks to accuracy, validity or consistency depends on
    // why the author wrote it.
    kind: 'aggregate',
    label: 'Aggregate statistic',
    description:
      'A column statistic — mean, median, sum, standard deviation, min or max — stays inside two-sided bands. The value itself is recorded every run, so it trends. An empty table or an all-NULL column reports error, never a made-up 0.',
    category: 'Aggregate',
    fields: [
      {
        name: 'aggregate',
        label: 'Statistic',
        type: 'select',
        options: AGGREGATE_OPTIONS,
        help: 'Standard deviation is the sample one (n − 1). Median is exact, so it is not offered on MySQL, Trino or Athena, which have only an approximate percentile, or on BigQuery, whose exact percentile does not scale to a large table.',
      },
      { ...COLUMN, help: 'A numeric column. NULLs are skipped, as SQL aggregates do.' },
      {
        name: 'min_value',
        label: 'Fail below',
        type: 'number',
        optional: true,
        help: 'Fail when the statistic is below this. Set at least one bound on any tier.',
      },
      {
        name: 'max_value',
        label: 'Fail above',
        type: 'number',
        optional: true,
        help: 'Fail when the statistic is above this.',
      },
      {
        name: 'warn_min',
        label: 'Warn below',
        type: 'number',
        optional: true,
        help: 'Warn when below this (inside the fail band, so at or above "Fail below").',
      },
      {
        name: 'warn_max',
        label: 'Warn above',
        type: 'number',
        optional: true,
        help: 'Warn when above this (at or below "Fail above").',
      },
      {
        name: 'critical_min',
        label: 'Critical below',
        type: 'number',
        optional: true,
        help: 'Critical when below this (outside the fail band, so at or below "Fail below").',
      },
      {
        name: 'critical_max',
        label: 'Critical above',
        type: 'number',
        optional: true,
        help: 'Critical when above this (at or above "Fail above").',
      },
    ],
    // Its bands are two-sided and live in config; the backend refuses the one-sided thresholds.
    noThresholds: true,
  },
  {
    type: 'monitor:schema_drift',
    dimension: 'consistency',
    kind: 'schema_drift',
    label: 'Schema drift',
    description:
      'Did the table\u2019s column shape change? Diffs the live columns (names + types) against a baseline captured on the first run. Works on every datasource \u2014 warehouses via information_schema, flat files via the file header/footer, Iceberg from table metadata.',
    category: 'Schema',
    fields: [
      {
        name: 'ignore_columns',
        label: 'Ignored columns',
        type: 'list',
        optional: true,
        help: 'Columns excluded from the diff (housekeeping/audit columns that churn by design). Matched case-insensitively.',
      },
    ],
    thresholds: {
      help: 'Band the drifted-column count (added + removed + type-changed; higher = worse). Leave blank for a binary no-drift pass/fail.',
    },
  },
  {
    type: 'monitor:pii_drift',
    // No `dimension`: a privacy signal is none of the seven DQ dimensions (ADR 0038 / ADR 0049).
    kind: 'pii_drift',
    label: 'PII drift',
    description:
      'Did a column start carrying personal data that nobody classified? Every run profiles every column, keeps what looks like email addresses or encoded blobs as a classification of the asset, and counts the columns that are new against the baseline and carry no warehouse tag, no inherited classification and no entry in this suite\u2019s pii_columns (the identifier column is not exempt). The first run only learns the current set and reports skip; the baseline never moves on its own, so the check keeps failing until the column is classified, dismissed or ignored, or the check is re-baselined.',
    category: 'Privacy',
    fields: [
      {
        name: 'ignore_columns',
        label: 'Ignored columns',
        type: 'list',
        optional: true,
        help: 'Columns never counted (ids and tokens that trip the encoded-blob detector by design). Matched case-insensitively.',
      },
    ],
    thresholds: {
      help: 'Band the NUMBER of newly PII-looking unclassified columns (higher = worse). Defaults to warn and fail at 1, so one such column fails the check.',
      defaults: { warn: 1, fail: 1 },
    },
  },
  {
    type: 'monitor:anomaly',
    // No `dimension` (mirrors backend `check_dimension._BY_KIND`, which has no `anomaly` entry):
    // the metric it watches — row count vs freshness age — is a per-check author choice.
    kind: 'anomaly',
    label: 'Anomaly',
    description:
      'Learns a rolling baseline (mean/stddev) from this check’s own metric history and flags how far this run deviates (a z-score). Reports skip, never a fake pass/fail, until enough history accrues.',
    category: 'Anomaly',
    fields: [
      {
        name: 'target_metric',
        label: 'Target metric',
        type: 'select',
        options: [
          { value: 'row_count', label: 'Row count' },
          { value: 'freshness_age_hours', label: 'Freshness age (hours)' },
          { value: 'column_profile', label: 'Column profile (every column)' },
          { value: 'period_row_count', label: 'Rows per period (by a date column)' },
          { value: 'period_sum', label: 'Sum per period (by a date column)' },
        ],
        help: 'What this check measures every run and learns a baseline for. Column profile measures every column’s null rate and distinct count in one query and names the columns that moved; a distinct count is flagged only when it falls. The per-period metrics watch one calendar day or week at a time, for a table that only grows.',
      },
      {
        name: 'date_column',
        label: 'Date column',
        type: 'string',
        picker: 'column',
        help: 'The column that dates a row. A row counts toward the day the warehouse returns for it.',
        showWhen: { field: 'target_metric', oneOf: PERIOD_METRICS },
      },
      {
        name: 'value_column',
        label: 'Column to sum',
        type: 'string',
        picker: 'column',
        help: 'The numeric column summed over each period. A period with no rows sums to 0.',
        showWhen: { field: 'target_metric', equals: 'period_sum' },
      },
      {
        name: 'period',
        label: 'Period',
        type: 'select',
        optional: true,
        defaultValue: 'day',
        options: [
          { value: 'day', label: 'Day' },
          { value: 'week', label: 'Week (Monday to Sunday)' },
        ],
        help: 'Each period gets one point, stored the first time it is judged. Changing this, or either column, starts the history again.',
        showWhen: { field: 'target_metric', oneOf: PERIOD_METRICS },
      },
      {
        name: 'timezone',
        label: 'Time zone of the dates',
        type: 'string',
        picker: 'timezone',
        optional: true,
        defaultValue: 'UTC',
        help: 'An IANA name such as UTC or Europe/London: the zone the date column’s values are written in. It decides when a day is over. Set it ahead of the data’s own zone and a day is judged before it has finished.',
        showWhen: { field: 'target_metric', oneOf: PERIOD_METRICS },
      },
      {
        name: 'settle_hours',
        label: 'Hours to wait after a period closes',
        type: 'number',
        optional: true,
        min: 0,
        max: 168,
        defaultValue: 6,
        help: 'A period is judged only once it has been closed this long, so a run just after midnight does not judge yesterday before the nightly load lands. Rows that arrive later do not revise a judged period.',
        showWhen: { field: 'target_metric', oneOf: PERIOD_METRICS },
      },
      {
        name: 'backfill',
        label: 'Seed history from the table',
        type: 'boolean',
        optional: true,
        defaultValue: true,
        help: 'On its first run the check reads up to three years of past periods from the table’s own rows, in one query, so it can score straight away. Switch off for a warehouse that bills per query or a table whose old rows are archived; the check then starts empty.',
        showWhen: { field: 'target_metric', oneOf: PERIOD_METRICS },
      },
      {
        name: 'column',
        label: 'Timestamp column',
        type: 'string',
        help: 'The load/updated timestamp column whose MAX() the freshness-age-hours metric measures.',
        // Backend `anomaly_params`: required when target_metric is
        // freshness_age_hours, and REJECTED (not just ignored) otherwise.
        showWhen: { field: 'target_metric', equals: 'freshness_age_hours' },
      },
      {
        name: 'window',
        label: 'Window (observations)',
        type: 'number',
        optional: true,
        min: 3,
        max: 90,
        defaultValue: 14,
        help: 'How many prior observations the baseline is scored against (3–90). Default 14.',
      },
      {
        name: 'min_points',
        label: 'Minimum points before scoring',
        type: 'number',
        optional: true,
        min: 3,
        // No static `max` — the ceiling is `window`'s live value (backend:
        // `3 <= min_points <= window`). See `ConfigField.maxFrom`.
        maxFrom: 'window',
        maxFromLabel: 'window',
        defaultValue: 7,
        help: 'Below this many observations the check reports skip, never a verdict. Must be ≤ window. Default 7.',
      },
      {
        name: 'seasonality',
        label: 'Day-of-week seasonality',
        type: 'boolean',
        optional: true,
        defaultValue: false,
        help: 'Score against history from the same weekday instead of the raw rolling window (retains window × 7 observations).',
      },
      {
        name: 'spread_floor_pct',
        label: 'Spread floor (% of the mean)',
        type: 'number',
        optional: true,
        min: 0,
        max: 100,
        step: 0.1,
        // No pre-fill: an empty field leaves the key out, so the check follows the default.
        help: 'The spread a run is scored against is never taken below this percent of the mean, so a table that barely moves is not failed for a change of a few rows. 0 scores the history’s own spread alone. Empty: the default, 0.2%.',
        showWhen: { field: 'target_metric', oneOf: ['row_count', ...PERIOD_METRICS] },
      },
      {
        name: 'spread_floor_hours',
        label: 'Spread floor (hours)',
        type: 'number',
        optional: true,
        min: 0,
        max: 720,
        step: 0.25,
        // No pre-fill: an empty field leaves the key out, so the check follows the default.
        help: 'The spread a run is scored against is never taken below this many hours, so a pipeline that lands like clockwork is not failed for a few minutes’ delay. 0 scores the history’s own spread alone. Empty: the default, 0.25 (15 minutes).',
        showWhen: { field: 'target_metric', equals: 'freshness_age_hours' },
      },
      {
        name: 'yearly',
        label: 'Yearly seasonality',
        type: 'boolean',
        optional: true,
        defaultValue: false,
        help: 'Also compare with the same time in earlier years: a peak that came last year is expected this year, and one that fails to arrive is flagged. It applies once the history reaches back a year. For a per-period metric, seeding from the table can supply that at once; a row count or freshness age keeps a daily history from the day this is switched on, so it waits a year. Until then the check scores as usual and each result says why. Needed for attaching calendar entries.',
        showWhen: { field: 'target_metric', oneOf: YEARLY_METRICS },
      },
      {
        name: 'seasonal_periods',
        label: 'Declared seasonal periods',
        type: 'calendar',
        optional: true,
        help: 'Workspace calendar entries that apply to this table. A day inside one is compared with the same day of the period’s previous occurrence, and the period is left out of the level the days after it are judged against. An entry changes no check until it is attached here.',
        showWhen: { field: 'target_metric', oneOf: YEARLY_METRICS },
      },
    ],
    thresholds: {
      help: 'Band the anomaly z-score — how many standard deviations this run is from the learned baseline (higher = worse). A fail or critical threshold is required. The check reports skip (not a verdict) until the minimum points of history accrue.',
      requireFailOrCritical: true,
    },
  },
  {
    type: CUSTOM_SQL_EXPECTATION_TYPE,
    label: 'Custom SQL',
    description: 'A SQL query that should return no rows — any rows it returns are failures.',
    category: 'Custom SQL',
    fields: [
      {
        name: CUSTOM_SQL_QUERY_KEY,
        label: 'SQL query',
        type: 'sql',
        help: 'Use {batch} for the suite’s target table. The check passes when the query returns no rows. Read-only (SELECT / WITH) only.',
      },
    ],
  },
  {
    type: COMPARISON_EXPECTATION_TYPE,
    dimension: 'consistency',
    kind: 'comparison',
    label: 'Records reconciliation',
    description:
      'Diff this suite’s dataset (the target under test) against a baseline on another connection, joined on key columns — matched / mismatched / additional-per-side ROW buckets.',
    category: 'Comparison',
    // Authored via the dedicated side-by-side form (ComparisonCheckForm), not
    // the generic field list.
    fields: [],
    thresholds: {
      help: 'Band the mismatch-% (non-matching rows over all logical rows; higher = worse, 0–100). Leave blank for a binary reconciled pass/fail.',
      max: 100,
    },
  },
  {
    type: COMPARISON_COLUMNS_EXPECTATION_TYPE,
    dimension: 'consistency',
    kind: 'comparison',
    label: 'Column-level reconciliation',
    description:
      'Same key-joined diff, counted per VALUE: each column reports its own matched / mismatched / additional-per-side counts. Pick this when you need to know WHICH columns drift, not just which rows.',
    category: 'Comparison',
    fields: [],
    thresholds: {
      help: 'Band the mismatch-% (non-matching value slots over all compared slots; higher = worse, 0–100). Leave blank for a binary reconciled pass/fail.',
      max: 100,
    },
  },
  // Snowflake DMF (ADR 0036 §6) — own expectation types, not a GX toggle.
  {
    type: 'dmf:null_count',
    engine: 'dmf',
    dimension: 'completeness',
    label: 'Null count (DMF)',
    description:
      'Snowflake’s system NULL_COUNT metric function, computed natively in the warehouse.',
    category: 'Snowflake DMF',
    fields: [COLUMN],
    thresholds: {
      help: 'Band the NULL count (higher = worse). A fail or critical threshold is required.',
      requireFailOrCritical: true,
    },
  },
  {
    type: 'dmf:null_percent',
    engine: 'dmf',
    dimension: 'completeness',
    label: 'Null percent (DMF)',
    description:
      'Snowflake’s system NULL_PERCENT metric function (0–100), computed natively in the warehouse.',
    category: 'Snowflake DMF',
    fields: [COLUMN],
    thresholds: {
      help: 'Band the NULL percent (0–100, higher = worse). A fail or critical threshold is required.',
      max: 100,
      requireFailOrCritical: true,
    },
  },
  {
    type: 'dmf:duplicate_count',
    engine: 'dmf',
    dimension: 'uniqueness',
    label: 'Duplicate count (DMF)',
    description:
      'Snowflake’s system DUPLICATE_COUNT metric function, computed natively in the warehouse.',
    category: 'Snowflake DMF',
    fields: [COLUMN],
    thresholds: {
      help: 'Band the duplicate count (higher = worse). A fail or critical threshold is required.',
      requireFailOrCritical: true,
    },
  },
  {
    type: 'dmf:blank_count',
    engine: 'dmf',
    dimension: 'completeness',
    label: 'Blank count (DMF)',
    description:
      'Snowflake’s system BLANK_COUNT metric function, computed natively in the warehouse — counts empty or space-only strings (not NULLs; tabs/newlines aren’t treated as blank). VARCHAR columns only.',
    category: 'Snowflake DMF',
    fields: [COLUMN],
    thresholds: {
      help: 'Band the blank-value count (higher = worse). A fail or critical threshold is required.',
      requireFailOrCritical: true,
    },
  },
  {
    type: 'dmf:future_timestamp_percent',
    engine: 'dmf',
    dimension: 'validity',
    label: 'Future timestamp percent (DMF)',
    description:
      'Snowflake’s system FUTURE_TIMESTAMP_PERCENT metric function (0–100): the share of rows dated after the evaluation time. DATE, TIMESTAMP_LTZ and TIMESTAMP_TZ columns only.',
    category: 'Snowflake DMF',
    fields: [COLUMN],
    thresholds: {
      help: 'Band the future-dated percent (0–100, higher = worse). A fail or critical threshold is required.',
      max: 100,
      requireFailOrCritical: true,
    },
  },
  {
    type: 'dmf:accepted_values',
    engine: 'dmf',
    dimension: 'validity',
    label: 'Accepted values (DMF)',
    description:
      'Snowflake’s system ACCEPTED_VALUES metric function, evaluated in the warehouse: counts rows whose value is not in the list. NULLs are not counted as violations.',
    category: 'Snowflake DMF',
    fields: [COLUMN, { name: 'value_set', label: 'Accepted values', type: 'list' }],
    thresholds: {
      help: 'Band the count of rows outside the list (higher = worse). A fail or critical threshold is required.',
      requireFailOrCritical: true,
    },
  },
  {
    type: 'dmf:unique_count',
    engine: 'dmf',
    noThresholds: true,
    dimension: 'uniqueness',
    label: 'Unique count (DMF)',
    description:
      'Snowflake’s system UNIQUE_COUNT metric function, computed natively in the warehouse. Degrades downward, so this type carries no thresholds — read the observed value directly.',
    category: 'Snowflake DMF',
    fields: [COLUMN],
  },
  {
    type: CUSTOM_DMF_EXPECTATION_TYPE,
    engine: 'dmf',
    label: 'Custom DMF',
    description:
      'A data metric function your team created in Snowflake (CREATE DATA METRIC FUNCTION), called in the warehouse over columns of this suite’s table. Its return value is the metric, shown as-is — write DMFs that return a count or a percentage, not a data value.',
    category: 'Snowflake DMF',
    fields: [
      {
        name: 'function',
        label: 'Data metric function',
        type: 'dmf_function',
        help: 'Fully qualified: DATABASE.SCHEMA.FUNCTION. The connection’s role needs USAGE on the function and on its database and schema.',
      },
      {
        name: 'columns',
        label: 'Columns',
        type: 'list',
        help: 'The columns to pass, in the order the function’s TABLE(...) argument declares them.',
      },
    ],
    thresholds: {
      help: 'Band the function’s return value (higher = worse). A fail or critical threshold is required.',
      requireFailOrCritical: true,
    },
  },
  // Databricks DQX (ADR 0036 §6) — runs in the connection's own workspace, never in DataQ.
  {
    type: 'dqx:is_not_null',
    engine: 'dqx',
    dimension: 'completeness',
    label: 'Not null (DQX)',
    description: 'Rows where the column is NULL.',
    category: 'Databricks DQX',
    fields: [COLUMN, DQX_MODE],
    thresholds: {
      help: 'Rows failing the rule, counted by Databricks DQX in a serverless job in your own workspace (about a minute to start). Thresholds band the failing-row count; leave them blank to fail on any failing row.',
    },
  },
  {
    type: 'dqx:is_not_empty',
    engine: 'dqx',
    dimension: 'completeness',
    label: 'Not empty (DQX)',
    description: 'Rows where the column is an empty string.',
    category: 'Databricks DQX',
    fields: [COLUMN, DQX_MODE],
    thresholds: {
      help: 'Rows failing the rule, counted by Databricks DQX in a serverless job in your own workspace (about a minute to start). Thresholds band the failing-row count; leave them blank to fail on any failing row.',
    },
  },
  {
    type: 'dqx:is_not_null_and_not_empty',
    engine: 'dqx',
    dimension: 'completeness',
    label: 'Not null or empty (DQX)',
    description: 'Rows where the column is NULL or an empty string.',
    category: 'Databricks DQX',
    fields: [COLUMN, DQX_MODE],
    thresholds: {
      help: 'Rows failing the rule, counted by Databricks DQX in a serverless job in your own workspace (about a minute to start). Thresholds band the failing-row count; leave them blank to fail on any failing row.',
    },
  },
  {
    type: 'dqx:is_in_list',
    engine: 'dqx',
    dimension: 'validity',
    label: 'In list (DQX)',
    description: 'Rows whose value is not one of the allowed values.',
    category: 'Databricks DQX',
    fields: [COLUMN, { name: 'allowed', label: 'Allowed values', type: 'list' }, DQX_MODE],
    thresholds: {
      help: 'Rows failing the rule, counted by Databricks DQX in a serverless job in your own workspace (about a minute to start). Thresholds band the failing-row count; leave them blank to fail on any failing row.',
    },
  },
  {
    type: 'dqx:is_in_range',
    engine: 'dqx',
    dimension: 'validity',
    label: 'In range (DQX)',
    description: 'Rows whose value falls outside the inclusive range.',
    category: 'Databricks DQX',
    fields: [
      COLUMN,
      { name: 'min_limit', label: 'Minimum', type: 'number' },
      { name: 'max_limit', label: 'Maximum', type: 'number' },
      DQX_MODE,
    ],
    thresholds: {
      help: 'Rows failing the rule, counted by Databricks DQX in a serverless job in your own workspace (about a minute to start). Thresholds band the failing-row count; leave them blank to fail on any failing row.',
    },
  },
  {
    type: 'dqx:regex_match',
    engine: 'dqx',
    dimension: 'validity',
    label: 'Matches regex (DQX)',
    description: 'Rows whose value does not match the regular expression.',
    category: 'Databricks DQX',
    fields: [COLUMN, { name: 'regex', label: 'Regex', type: 'string' }, DQX_MODE],
    thresholds: {
      help: 'Rows failing the rule, counted by Databricks DQX in a serverless job in your own workspace (about a minute to start). Thresholds band the failing-row count; leave them blank to fail on any failing row.',
    },
  },
  {
    type: 'dqx:is_not_less_than',
    engine: 'dqx',
    dimension: 'validity',
    label: 'Not less than (DQX)',
    description: 'Rows whose value is below the limit.',
    category: 'Databricks DQX',
    fields: [COLUMN, { name: 'limit', label: 'Limit', type: 'number' }, DQX_MODE],
    thresholds: {
      help: 'Rows failing the rule, counted by Databricks DQX in a serverless job in your own workspace (about a minute to start). Thresholds band the failing-row count; leave them blank to fail on any failing row.',
    },
  },
  {
    type: 'dqx:is_not_greater_than',
    engine: 'dqx',
    dimension: 'validity',
    label: 'Not greater than (DQX)',
    description: 'Rows whose value is above the limit.',
    category: 'Databricks DQX',
    fields: [COLUMN, { name: 'limit', label: 'Limit', type: 'number' }, DQX_MODE],
    thresholds: {
      help: 'Rows failing the rule, counted by Databricks DQX in a serverless job in your own workspace (about a minute to start). Thresholds band the failing-row count; leave them blank to fail on any failing row.',
    },
  },
];

/** Lookup by expectation_type (for prefilling the editor in edit mode). */
export const EXPECTATION_BY_TYPE: Record<string, ExpectationSpec> = Object.fromEntries(
  EXPECTATION_CATALOG.map((e) => [e.type, e]),
);

/** Expectations grouped by category, in category order — drives the grouped
 *  expectation picker (antd Select optgroups / the dedicated check page). */
export const EXPECTATIONS_BY_CATEGORY: {
  category: ExpectationCategory;
  specs: ExpectationSpec[];
}[] = EXPECTATION_CATEGORIES.map((category) => ({
  category,
  specs: EXPECTATION_CATALOG.filter((e) => e.category === category),
}));

/**
 * Custom SQL (ADR 0019) is offered only on SQL-queryable connections — it runs a literal SQL
 * query.
 */
const CUSTOM_SQL_CATEGORY: ExpectationCategory = 'Custom SQL';

/**
 * Anomaly (#593) is gated the SAME as Custom SQL — `isSqlQueryable` and the backend's
 * `ANOMALY_CAPABLE_TYPES` are both exactly the SQL-queryable set.
 */
const ANOMALY_CATEGORY: ExpectationCategory = 'Anomaly';

/**
 * The freshness/volume monitor categories (ADR 0012) — offered on any monitor-capable datasource
 * (SQL datasources + Iceberg, `supportsMonitors`).
 */
const MONITOR_CATEGORY_SET = new Set<ExpectationCategory>(MONITOR_CATEGORIES);

/**
 * The monitor kinds that keep a stored baseline between runs, and so can be re-baselined. Mirrors
 * the backend's `STATEFUL_MONITOR_KINDS` (the kinds with no scalar statement), which is what the
 * re-baseline route accepts; any other kind is refused with a 422.
 */
export const STATEFUL_MONITOR_KINDS: ReadonlySet<string> = new Set([
  'schema_drift',
  'anomaly',
  'pii_drift',
]);

const DMF_CATEGORY: ExpectationCategory = 'Snowflake DMF';
const DQX_CATEGORY: ExpectationCategory = 'Databricks DQX';

/** Grouped catalog filtered for a suite's datasource. */
export function expectationsByCategoryFor(
  connectionType: ConnectionType | undefined,
  alwaysIncludeType?: string,
  /** Types this connection's server refuses because of where it points (`refused_expectation_types`). */
  refusedTypes: readonly string[] = [],
): {
  category: ExpectationCategory;
  specs: ExpectationSpec[];
}[] {
  const sqlAllowed = connectionType !== undefined && isSqlQueryable(connectionType);
  const monitorAllowed = connectionType !== undefined && supportsMonitors(connectionType);
  const dmfAllowed = offersDmfEngine(connectionType);
  const dqxAllowed = offersDqxEngine(connectionType);
  const selectedCategory = alwaysIncludeType
    ? EXPECTATION_BY_TYPE[alwaysIncludeType]?.category
    : undefined;
  const allowed = (category: ExpectationCategory): boolean => {
    if (category === selectedCategory) return true;
    if (category === CUSTOM_SQL_CATEGORY || category === ANOMALY_CATEGORY) return sqlAllowed;
    if (category === DMF_CATEGORY) return dmfAllowed;
    if (category === DQX_CATEGORY) return dqxAllowed;
    if (MONITOR_CATEGORY_SET.has(category)) return monitorAllowed;
    return true; // datasource-agnostic category
  };
  // A `dataframeOnly` spec errors on a SQL batch, so drop it per-SPEC rather than per-category —
  // it shares 'Column values' with a dozen types that run everywhere. The type being edited stays
  // visible, or the editor would silently switch the check to something else. Fails CLOSED on an
  // unknown connection type, like every gate above it: the connection load is best-effort, and
  // offering a type the backend then 422s wastes a whole filled-in form.
  const sqlBatch = connectionType === undefined || runsSqlBatch(connectionType);
  const specAllowed = (spec: ExpectationSpec): boolean =>
    spec.type === alwaysIncludeType ||
    ((!spec.dataframeOnly || !sqlBatch) &&
      !refusedTypes.includes(spec.type) &&
      !(
        spec.unsupportedOn &&
        (connectionType === undefined || spec.unsupportedOn.includes(connectionType))
      ));
  return EXPECTATIONS_BY_CATEGORY.filter((g) => allowed(g.category)).map((g) => ({
    category: g.category,
    specs: g.specs.filter(specAllowed),
  }));
}

/** A spec's config fields, adjusted for the suite's datasource (#520). */
export function configFieldsFor(
  spec: ExpectationSpec,
  connectionType: ConnectionType | undefined,
): ConfigField[] {
  if (spec.kind === 'aggregate') {
    if (connectionType === undefined || !NO_EXACT_MEDIAN.includes(connectionType))
      return spec.fields;
    return spec.fields.map((field) =>
      field.name === 'aggregate'
        ? { ...field, options: field.options?.filter((o) => o.value !== 'median') }
        : field,
    );
  }
  if (
    spec.kind !== 'freshness' ||
    connectionType === undefined ||
    !isFileDatasource(connectionType)
  )
    return spec.fields;
  return spec.fields.map((field) =>
    field.name === 'column'
      ? {
          ...field,
          optional: true,
          help: 'Leave blank to measure when the FILE last landed instead — catches a producer that stopped sending files, which a timestamp inside the data cannot.',
        }
      : field,
  );
}
