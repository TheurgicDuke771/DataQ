import { api } from './client';
import type { CoverageLevel } from './coverage';
import { apiPath } from './path';
import type { RedactionReason } from './runs';

/** Suites API — a suite is a named bundle of DQ checks bound to one connection. */

/** Mirrors the backend `SuiteRead` schema. */
export interface Suite {
  id: string;
  name: string;
  description: string | null;
  connection_id: string;
  /** Datasource-shaped run target (#215); null = not yet runnable. */
  target: Record<string, unknown> | null;
  /** The asset this suite's target resolves to (ADR 0034, #760); null for a
   *  targetless/unresolvable suite. Links the suite back to its asset (#773). */
  asset_id?: string | null;
  /**
   * `null` once the creating user is erased — the row outlives its author (`ondelete=SET NULL`,
   * #1319).
   */
  created_by: string | null;
  /** `auto` = created and maintained by automatic coverage (ADR 0047); absent on older payloads. */
  origin?: 'user' | 'auto';
  /** The caller's effective level — gates per-suite actions (share, delete).
   *  `owner`/`admin`/`edit`/`view`; absent on older payloads. */
  my_permission?: 'owner' | 'admin' | 'edit' | 'view' | null;
  /** Workspace labels, sorted by name; absent on older payloads. */
  tags?: string[];
  /** The data contract this suite enforces and its ODCS schema object (ADR 0052). */
  contract_id?: string | null;
  contract_object?: string | null;
}

/** Owner/admin — may manage shares + delete the suite. */
export function canManageSuite(suite: Suite): boolean {
  return suite.my_permission === 'owner' || suite.my_permission === 'admin';
}

/**
 * The `edit` capability ladder (owner/admin/edit) — may trigger/cancel runs and manage
 * triggers/schedules, mirroring the backend `POST /suites/{id}/run` gate.
 */
export function canRunSuite(suite: Suite): boolean {
  return canManageSuite(suite) || suite.my_permission === 'edit';
}

/**
 * The datasource-shaped identity carried in `Suite.target` (#215): SQL targets fill
 * `table`/`schema`/`catalog`, Iceberg fills `namespace`/`table`, flat-file targets fill
 */
/** Flat-file formats a run target can name (#1677 added `json`). */
export type FileFormat = 'csv' | 'parquet' | 'json';

export interface RunTarget {
  table?: string;
  schema?: string;
  catalog?: string;
  /** Iceberg namespace (folded to `namespace.table` by the backend resolver). */
  namespace?: string;
  path?: string;
  file_format?: FileFormat;
  /**
   * Flat-file *batch* selector (a literal `path` and `pattern` are mutually exclusive): `pattern`
   * is a regex whose first capture group is the batch key.
   */
  pattern?: string;
  strategy?: 'latest' | 'specific';
  batch?: string;
  prefix?: string;
  /** Scale-aware execution (#595) — bound what a run materialises. */
  sampling?: {
    strategy: SampleStrategy;
    rows: number;
    /** `random` only — the backend refuses a seed on `head`. */
    seed?: number;
  };
}

/** The sampling strategies the backend accepts (`sampling.SAMPLING_STRATEGIES`). */
export const SAMPLE_STRATEGIES = ['head', 'random'] as const;
export type SampleStrategy = (typeof SAMPLE_STRATEGIES)[number];

/** Read one string field out of the untyped run-target bag, or `undefined`. */
export function targetString(
  target: Record<string, unknown> | null,
  key: keyof RunTarget,
): string | undefined {
  const value = target?.[key];
  return typeof value === 'string' ? value : undefined;
}

/** Mirrors `SuiteCreate` — connection_id is required and immutable. `target` is
 *  optional (a suite may be created targetless = not-yet-runnable). */
export interface SuiteCreate {
  name: string;
  description?: string | null;
  connection_id: string;
  target?: RunTarget | null;
  /** Tag names; the server normalizes (lower-case, trimmed) and creates new ones. */
  tags?: string[];
}

/** Mirrors `SuiteUpdate` — name/description/target/tags are mutable (connection isn't). */
export interface SuiteUpdate {
  name?: string;
  description?: string | null;
  target?: RunTarget | null;
  /** Replaces the suite's tags; `[]` clears them, omit to leave them. */
  tags?: string[];
}

/** `tag` repeats (`tag=a&tag=b`) and means every named tag — AND, not OR. */
export async function listSuites(
  params?: { connection_id?: string; tag?: string[] },
  signal?: AbortSignal,
): Promise<Suite[]> {
  const { data } = await api.get<Suite[]>('/suites', { params, signal });
  return data;
}

export async function getSuite(id: string): Promise<Suite> {
  const { data } = await api.get<Suite>(apiPath`/suites/${id}`);
  return data;
}

export async function createSuite(payload: SuiteCreate): Promise<Suite> {
  const { data } = await api.post<Suite>('/suites', payload);
  return data;
}

export async function updateSuite(id: string, payload: SuiteUpdate): Promise<Suite> {
  const { data } = await api.patch<Suite>(apiPath`/suites/${id}`, payload);
  return data;
}

export async function deleteSuite(id: string): Promise<void> {
  await api.delete(apiPath`/suites/${id}`);
}

/** Mirrors `SuiteDeletionImpactRead` — exact, never-estimated counts (#1320). */
export interface SuiteDeletionImpact {
  checks: number;
  runs: number;
  results: number;
  trigger_bindings: number;
  schedules: number;
}

export async function getSuiteDeletionImpact(id: string): Promise<SuiteDeletionImpact> {
  const { data } = await api.get<SuiteDeletionImpact>(apiPath`/suites/${id}/deletion_impact`);
  return data;
}

/** Mirrors the backend `CheckRead` schema (read-only here — editor is a later slice). */
export interface Check {
  id: string;
  suite_id: string;
  name: string;
  kind: string;
  /** `auto` = added by automatic coverage; `suggestion` = an accepted suggestion (ADR 0047). */
  origin?: 'user' | 'auto' | 'suggestion';
  /** Set on an automatic baseline that takes its thresholds and window from the coverage
   *  settings: the values shown are the ones in effect, and editing one gives the check its own. */
  inherited?: { sensitivity: CoverageLevel; baseline: CoverageLevel } | null;
  /** Check engine (ADR 0036) — `gx` (default) or `dmf` on a Snowflake connection.
   *  Optional so pre-0036 fixtures need no change. */
  engine?: string;
  expectation_type: string;
  /** DQ dimension (ADR 0038). `null` = unclassified — render it as a coverage
   *  gap, never bucket it silently. Optional so pre-0038 fixtures need no change. */
  dimension?: string | null;
  config: Record<string, unknown>;
  /** Comparison source ref (ADR 0015) — set exactly for kind='comparison'.
   *  Optional in the type so pre-0015 fixtures/readers need no change. */
  source_connection_id?: string | null;
  warn_threshold: number | null;
  fail_threshold: number | null;
  critical_threshold: number | null;
  /** Alert suppression (#370): in the future = alerts muted until then; null /
   *  past = active. Set via the snooze endpoints, never PATCH. */
  alert_snoozed_until: string | null;
  /** `false` = switched off: kept with its history, left out of every run. Optional so
   *  older fixtures need no change; absent means switched on. */
  enabled?: boolean;
  /** Workspace labels, sorted by name; absent on older payloads. */
  tags?: string[];
  /** Columns whose values in `config` are withheld (each reads `<redacted>`) because the column
   *  is classified as sensitive now: a value set, pairs, a pattern, or a bound that is a value
   *  of the column. A config still holding `<redacted>` is refused on save; leaving `config` out
   *  keeps the stored values. */
  redacted_columns?: string[];
}

/** What a withheld value reads as (`config.value_set` of a check on a sensitive column). */
export const WITHHELD_VALUE = '<redacted>';

export async function listChecks(suiteId: string): Promise<Check[]> {
  const { data } = await api.get<Check[]>(apiPath`/suites/${suiteId}/checks`);
  return data;
}

/** Fetch one check by id — backs the deep-linkable `/checks/:id/edit` page. */
export async function getCheck(suiteId: string, checkId: string): Promise<Check> {
  const { data } = await api.get<Check>(apiPath`/suites/${suiteId}/checks/${checkId}`);
  return data;
}

/** Mirrors `CheckCreate` — `kind` is `expectation` (incl. custom-SQL) or a monitor
 *  kind (`freshness`/`volume`, ADR 0012); omitted defaults to `expectation`. */
export interface CheckCreate {
  name: string;
  kind?: string;
  /** Check engine (ADR 0036) — omit for `gx`; `dmf` is offered only on a
   *  Snowflake connection (validated server-side, ADR 0036 §5). */
  engine?: string;
  expectation_type: string;
  /** DQ dimension (ADR 0038). Omit to take the backend's derived default. */
  dimension?: string | null;
  config: Record<string, unknown>;
  /** Comparison source ref (ADR 0015) — required for kind='comparison'. */
  source_connection_id?: string | null;
  warn_threshold?: number | null;
  fail_threshold?: number | null;
  critical_threshold?: number | null;
}

/** Mirrors `CheckUpdate` — all fields optional; kind is immutable. */
export interface CheckUpdate {
  name?: string;
  /** Check engine (ADR 0036) — switch an existing check between `gx`/`dmf`
   *  (e.g. a freshness check, the one type both engines evaluate). */
  engine?: string;
  expectation_type?: string;
  /** Re-classifiable at any time (ADR 0038 §2). */
  dimension?: string | null;
  config?: Record<string, unknown>;
  /** Repoint a comparison check's source (never clearable). */
  source_connection_id?: string | null;
  warn_threshold?: number | null;
  fail_threshold?: number | null;
  critical_threshold?: number | null;
  /** Switch the check off (`false`) or back on (`true`); omit to leave it. */
  enabled?: boolean;
  /** Replaces the check's tags; `[]` clears them, omit to leave them. */
  tags?: string[];
}

export async function createCheck(suiteId: string, payload: CheckCreate): Promise<Check> {
  const { data } = await api.post<Check>(apiPath`/suites/${suiteId}/checks`, payload);
  return data;
}

export async function updateCheck(
  suiteId: string,
  checkId: string,
  payload: CheckUpdate,
): Promise<Check> {
  const { data } = await api.patch<Check>(apiPath`/suites/${suiteId}/checks/${checkId}`, payload);
  return data;
}

export async function deleteCheck(suiteId: string, checkId: string): Promise<void> {
  await api.delete(apiPath`/suites/${suiteId}/checks/${checkId}`);
}

/** Mute a noisy check's alerts for N hours (edit-gated; backend caps at 720h). */
export async function snoozeCheck(suiteId: string, checkId: string, hours: number): Promise<Check> {
  const { data } = await api.post<Check>(apiPath`/suites/${suiteId}/checks/${checkId}/snooze`, {
    hours,
  });
  return data;
}

/** Clear a check's alert snooze — alerts fire again immediately (edit-gated). */
export async function clearCheckSnooze(suiteId: string, checkId: string): Promise<Check> {
  const { data } = await api.delete<Check>(apiPath`/suites/${suiteId}/checks/${checkId}/snooze`);
  return data;
}

/** Result of a bulk check action — all-or-nothing, so `affected` is every check named
 *  (for enable/disable: every check whose state actually changed). */
export interface BulkChecksResult {
  affected: number;
  checks: Check[];
}

/** Snooze many checks at once (edit-gated; refused whole if any id is not in the suite). */
export async function bulkSnoozeChecks(
  suiteId: string,
  checkIds: string[],
  hours: number,
): Promise<BulkChecksResult> {
  const { data } = await api.post<BulkChecksResult>(
    apiPath`/suites/${suiteId}/checks-bulk/snooze`,
    {
      check_ids: checkIds,
      hours,
    },
  );
  return data;
}

export async function bulkUnsnoozeChecks(
  suiteId: string,
  checkIds: string[],
): Promise<BulkChecksResult> {
  const { data } = await api.post<BulkChecksResult>(
    apiPath`/suites/${suiteId}/checks-bulk/unsnooze`,
    {
      check_ids: checkIds,
    },
  );
  return data;
}

/** Delete many checks at once — each check's results and history go with it. */
export async function bulkDeleteChecks(
  suiteId: string,
  checkIds: string[],
): Promise<BulkChecksResult> {
  const { data } = await api.post<BulkChecksResult>(
    apiPath`/suites/${suiteId}/checks-bulk/delete`,
    {
      check_ids: checkIds,
    },
  );
  return data;
}

/** Switch many checks off or on at once. A disabled check keeps its history. */
export async function bulkSetChecksEnabled(
  suiteId: string,
  checkIds: string[],
  enabled: boolean,
): Promise<BulkChecksResult> {
  const { data } = await api.post<BulkChecksResult>(
    apiPath`/suites/${suiteId}/checks-bulk/enabled`,
    {
      check_ids: checkIds,
      enabled,
    },
  );
  return data;
}

/** Per tier: a number sets it, `null` clears it, an absent key keeps each check's own value. */
export interface BulkThresholds {
  warn_threshold?: number | null;
  fail_threshold?: number | null;
  critical_threshold?: number | null;
}

/** Set the same thresholds on many checks (edit-gated; refused whole if any check can't take them). */
export async function bulkSetThresholds(
  suiteId: string,
  checkIds: string[],
  thresholds: BulkThresholds,
): Promise<BulkChecksResult> {
  const { data } = await api.post<BulkChecksResult>(
    apiPath`/suites/${suiteId}/checks-bulk/thresholds`,
    {
      check_ids: checkIds,
      ...thresholds,
    },
  );
  return data;
}

/** Drop a stateful monitor check's stored baseline (schema_drift, pii_drift, anomaly). The NEXT
 *  run recaptures a drift baseline from the live target; an anomaly check rebuilds its history
 *  over the following runs. Edit-gated; 422 for non-stateful kinds. */
export async function rebaselineCheck(suiteId: string, checkId: string): Promise<void> {
  await api.post(apiPath`/suites/${suiteId}/checks/${checkId}/rebaseline`);
}

/** Mirrors the backend `CheckVersionRead` — one immutable snapshot in a check's history (#280). */
export interface CheckVersion {
  version_no: number;
  name: string;
  kind: string;
  /** ADR 0036 — a restore reinstates this unconditionally, so history must
   *  show which evaluator it would bring back. Optional so pre-0036 fixtures
   *  need no change. */
  engine?: string;
  expectation_type: string;
  config: Record<string, unknown>;
  warn_threshold: number | null;
  fail_threshold: number | null;
  critical_threshold: number | null;
  /** Whether the check was switched on at this version. History only: a restore
   *  never changes it. Optional so older fixtures need no change. */
  enabled?: boolean;
  changed_by: string | null;
  changed_by_name: string | null;
  created_at: string;
  /** True once the suite's owner or an admin redacted this snapshot: `config` then keeps only its
   *  tested `column`, every other value it held is gone and the version cannot be restored. Optional so older fixtures need
   *  no change. */
  redacted?: boolean;
  redacted_at?: string | null;
  redacted_by_name?: string | null;
}

/** A check's version history, newest first. Requires `view` on the suite. */
export async function listCheckVersions(suiteId: string, checkId: string): Promise<CheckVersion[]> {
  const { data } = await api.get<CheckVersion[]>(
    apiPath`/suites/${suiteId}/checks/${checkId}/versions`,
  );
  return data;
}

/** Restore a check to a previous version (#283; edit-gated). */
export async function restoreCheckVersion(
  suiteId: string,
  checkId: string,
  versionNo: number,
): Promise<Check> {
  const { data } = await api.post<Check>(
    apiPath`/suites/${suiteId}/checks/${checkId}/versions/${versionNo}/restore`,
  );
  return data;
}

/** Empty one version's config (suite owner/admin; the current version is refused). */
export async function redactCheckVersion(
  suiteId: string,
  checkId: string,
  versionNo: number,
): Promise<CheckVersion> {
  const { data } = await api.delete<CheckVersion>(
    apiPath`/suites/${suiteId}/checks/${checkId}/versions/${versionNo}`,
  );
  return data;
}

/**
 * Mirrors the backend `CheckResultPointRead` — one past result of a check (status + `metric_value`
 * + run time), the datum behind the per-check trend chart (ADR 0022).
 */
export interface CheckResultPoint {
  run_id: string;
  status: string;
  metric_value: number | null;
  /** Set when the API withheld `metric_value` (sent as null): an `aggregate` min/max is one
   *  cell of a sensitive column. Absent on a response from an older API. */
  metric_value_redaction?: RedactionReason | null;
  created_at: string;
  /** A per-period anomaly result's period and what it was scored against. */
  seasonal?: SeasonalPoint | null;
}

/** Mirrors `SeasonalPointRead`: `mean` ± `stddev` is the band a judged period (or a whole-table
 *  yearly run) was scored against, `expected` the level × seasonal index where the yearly
 *  comparison applied. A per-period result sets `period_start`; a whole-table one, `day`. */
export interface SeasonalPoint {
  period_start: string | null;
  /** The day, in the check's time zone, a whole-table yearly run was judged on. */
  day?: string | null;
  /** What the run measured. */
  value?: number | null;
  mean: number | null;
  stddev: number | null;
  yearly_applied: boolean | null;
  yearly_reason: string | null;
  expected: number | null;
  declared_name: string | null;
  banded: boolean;
  verdict_changed: boolean | null;
}

/** A check's recent results in chronological order (oldest→newest) for the trend chart. */
export async function listCheckHistory(
  suiteId: string,
  checkId: string,
  limit?: number,
): Promise<CheckResultPoint[]> {
  const { data } = await api.get<CheckResultPoint[]>(
    apiPath`/suites/${suiteId}/checks/${checkId}/history`,
    { params: limit ? { limit } : undefined },
  );
  return data;
}

/**
 * Mirrors the backend `CheckBaselineRead` — a *stateful* monitor check's current stored baseline
 * (`schema_drift`'s column snapshot, or `anomaly`'s rolling observation window.
 */
export interface CheckBaseline {
  kind: string;
  baseline: Record<string, unknown>;
  captured_at: string;
}

/**
 * A check's current baseline, or `null` when none exists yet (fresh check, a non-stateful kind, or
 * a just-cleared re-baseline — #594).
 */
export async function getCheckBaseline(
  suiteId: string,
  checkId: string,
): Promise<CheckBaseline | null> {
  const { data } = await api.get<CheckBaseline | null>(
    apiPath`/suites/${suiteId}/checks/${checkId}/baseline`,
  );
  return data;
}

// ───────────────────────── export / import (portable documents) ─────

/** Mirrors the backend `CheckDocument` — a check's authoring fields only, no DB identity. */
export interface CheckDocument {
  name: string;
  kind: string;
  expectation_type: string;
  config: Record<string, unknown>;
  warn_threshold: number | string | null;
  fail_threshold: number | string | null;
  critical_threshold: number | string | null;
}

/** Mirrors the backend `SuiteDocument` — a portable, connection-agnostic suite
 *  (the export response and the import payload are the same shape). */
export interface SuiteDocument {
  version: number;
  name: string;
  description: string | null;
  checks: CheckDocument[];
}

export async function exportSuite(suiteId: string): Promise<SuiteDocument> {
  const { data } = await api.get<SuiteDocument>(apiPath`/suites/${suiteId}/export`);
  return data;
}

/** Mirrors `SuiteImportRequest` — import a document onto a target connection
 *  (the new suite is owned by the importing user, like create). */
export interface SuiteImportRequest {
  connection_id: string;
  document: SuiteDocument;
}

export async function importSuite(payload: SuiteImportRequest): Promise<Suite> {
  const { data } = await api.post<Suite>('/suites/import', payload);
  return data;
}

/** Mirrors `CheckDryRunRequest` — preview one check against live data, no persist. */
export interface CheckDryRunRequest {
  expectation_type: string;
  /** Evaluating engine (ADR 0036); omitted = `gx`. A `dmf` preview runs in Snowflake. */
  engine?: string;
  config: Record<string, unknown>;
  warn_threshold?: number | null;
  fail_threshold?: number | null;
  critical_threshold?: number | null;
}

/** Mirrors `CheckDryRunResult` — the preview outcome (severity tier + metric). */
export interface CheckDryRunResult {
  status: string; // pass | warn | fail | critical
  metric_value: number | null;
  /** Set when the API withheld `metric_value` (sent as null): an `aggregate` min/max is one
   *  cell of a sensitive column. Absent on a response from an older API. */
  metric_value_redaction?: RedactionReason | null;
  observed_value: Record<string, unknown> | null;
  expected_value: Record<string, unknown> | null;
}

export async function dryRunCheck(
  suiteId: string,
  payload: CheckDryRunRequest,
): Promise<CheckDryRunResult> {
  const { data } = await api.post<CheckDryRunResult>(
    apiPath`/suites/${suiteId}/checks/dryrun`,
    payload,
  );
  return data;
}

/**
 * Mirrors the backend `ColumnProfileRequest` — profile columns of the suite's table/file (no
 * persistence).
 */
export interface ColumnProfileRequest {
  columns: string[];
  top_n?: number;
  table?: string | null;
  schema?: string | null;
  catalog?: string | null;
  /** Iceberg: the table's optional namespace (addressed as `namespace.table`). */
  namespace?: string | null;
  path?: string | null;
  file_format?: FileFormat | null;
}

/** Mirrors the backend `TopValue` — a value and how often it occurs. */
export interface TopValue {
  value: unknown;
  count: number;
}

/** Mirrors the backend `ColumnProfileRead` — per-column stats. */
export interface ColumnProfile {
  column: string;
  null_count: number;
  null_fraction: number;
  distinct_count: number | null;
  min_value: unknown;
  max_value: unknown;
  top_values: TopValue[];
}

/** Mirrors the backend `ProfileRead` — row count + per-column stats. */
export interface ProfileResult {
  row_count: number;
  columns: ColumnProfile[];
  table?: string | null;
  schema?: string | null;
  catalog?: string | null;
  path?: string | null;
  file_format?: string | null;
}

export async function profileColumns(
  suiteId: string,
  payload: ColumnProfileRequest,
): Promise<ProfileResult> {
  const { data } = await api.post<ProfileResult>(apiPath`/suites/${suiteId}/profile`, payload);
  return data;
}

/** The target-identity subset that names a table/file (no `columns`/`top_n`). */
export type ColumnTarget = Pick<
  ColumnProfileRequest,
  'table' | 'schema' | 'catalog' | 'namespace' | 'path' | 'file_format'
>;

/**
 * Mirrors the backend `GET /suites/{id}/columns` — the column names of the suite's table/file
 * target, so the check editor can offer a dropdown instead of free-text (#474).
 */
export async function listColumns(suiteId: string, target: ColumnTarget): Promise<string[]> {
  const params: Record<string, string> = {};
  if (target.table) params.table = target.table;
  if (target.schema) params.schema = target.schema;
  if (target.catalog) params.catalog = target.catalog;
  if (target.namespace) params.namespace = target.namespace;
  if (target.path) params.path = target.path;
  if (target.file_format) params.file_format = target.file_format;
  const { data } = await api.get<{ columns: string[] }>(apiPath`/suites/${suiteId}/columns`, {
    params,
  });
  return data.columns;
}

/** Mirrors `SuiteCadenceRead`: how often the suite's bound pipeline lands, as a freshness
 *  threshold hint. `bound` is false when no enabled trigger binds the suite to a pipeline. */
export interface SuiteCadence {
  bound: boolean;
  provider: string | null;
  pipeline_or_dag_id: string | null;
  env: string | null;
  sample_count: number;
  insufficient_history: boolean;
  median_gap_hours: number | null;
  max_gap_hours: number | null;
  suggested_fail_threshold_hours: number | null;
}

export async function getSuiteCadence(
  suiteId: string,
  signal?: AbortSignal,
): Promise<SuiteCadence> {
  const { data } = await api.get<SuiteCadence>(apiPath`/suites/${suiteId}/cadence`, { signal });
  return data;
}

/** The batch-spec inputs `previewBatchTarget` resolves — the same fields
 *  `RunTarget`'s batch selector carries (`pattern`/`strategy`/`batch`/`prefix`). */
export interface BatchPreviewRequest {
  pattern: string;
  strategy?: 'latest' | 'specific';
  batch?: string;
  prefix?: string;
}

/**
 * Mirrors the backend `BatchPreviewRead` (#1243): the preview listing is budget-bounded, so
 * `path` may be the best match seen so far rather than a guaranteed answer whenever `truncated`
 * is true — a caller must render that distinction, not treat every response as final.
 */
export interface BatchPreviewResponse {
  path: string | null;
  scanned: number;
  truncated: boolean;
}

/**
 * Mirrors the backend `GET /suites/{id}/batch-preview` (#1193): resolves a flat-file batch spec
 * against the connection's LIVE object listing right now, without saving anything. `signal`
 * aborts an in-flight request — the caller supersedes it (#1243), rather than merely ignoring
 * whatever answer eventually comes back.
 */
export async function previewBatchTarget(
  suiteId: string,
  params: BatchPreviewRequest,
  signal?: AbortSignal,
): Promise<BatchPreviewResponse> {
  const { data } = await api.get<BatchPreviewResponse>(apiPath`/suites/${suiteId}/batch-preview`, {
    params,
    signal,
  });
  return data;
}
