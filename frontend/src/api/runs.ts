import { api } from './client';
import { toListPage, type ListPage } from './listPage';
import type { SampleStrategy } from './suites';
import type { OrchestrationProvider } from './triggerBindings';
import { apiPath } from './path';

/**
 * Runs / results / pipeline-runs API — the read surface behind the Results page (backend
 * `runs.py`, PR-C0b).
 */

/** Run execution lifecycle — `status` is execution, not data quality. */
export const RUN_STATUSES = ['queued', 'running', 'succeeded', 'failed', 'cancelled'] as const;
export type RunStatus = (typeof RUN_STATUSES)[number];

/** Result severity tier (ADR 0005) + the two operational statuses (#122). */
export type ResultStatus = 'pass' | 'warn' | 'fail' | 'critical' | 'skip' | 'error';

/** Mirrors the backend `RunRead`. */
export interface Run {
  id: string;
  suite_id: string;
  /**
   * The asset resolved from the suite's target, stamped at dispatch (ADR 0034, #760); null for
   * older rows / a targetless suite.
   */
  asset_id?: string | null;
  status: RunStatus;
  triggered_by: string | null;
  /** `triggered_by` for display: who or what started the run. Null when the marker has no
   *  known shape — show `triggered_by` as stored. */
  triggered_by_label?: string | null;
  started_at: string | null;
  finished_at: string | null;
  created_at: string;
  /** Data-quality outcome — distinct from `status` (execution): a run is
   *  `succeeded` even when checks fail. `worst_severity` is null when all passed. */
  checks_total: number;
  checks_passed: number;
  worst_severity: 'warn' | 'fail' | 'critical' | null;
  /** Result rows deleted with their checks since the run finished. The outcome above is the one
   *  recorded at completion, so it still counts them; `results` no longer lists them. */
  results_removed?: number;
  /** Redaction-safe reason for a `failed` run (#605) — a fixed classified
   *  message, never raw adapter text. Null for non-failed runs and older rows. */
  failure_reason: string | null;
}

/** What the "Triggered by" cell shows: the label, else the stored marker. */
export function triggeredByText(run: Pick<Run, 'triggered_by' | 'triggered_by_label'>): string {
  return run.triggered_by_label ?? run.triggered_by ?? '—';
}

/** Mirrors `ResultRead`. */
export interface Result {
  id: string;
  check_id: string;
  status: ResultStatus;
  metric_value: number | null;
  /** Set when the API withheld `metric_value` (sent as null): an `aggregate` min/max is one
   *  cell of a sensitive column. Absent on a response from an older API. */
  metric_value_redaction?: RedactionReason | null;
  duration_ms: number | null;
  observed_value: Record<string, unknown> | null;
  expected_value: Record<string, unknown> | null;
  /** Set when values in `expected_value` read `<redacted>`: they are values of a sensitive
   *  column, not what the check was configured with. Absent on a response from an older API. */
  expected_value_redaction?: RedactionReason | null;
  sample_failures: Record<string, unknown> | null;
  /** `zero_sample` (#1873) means the deployment's zero-sample privacy mode never
   *  persisted a sample for this result at all — distinct from a `null` sample
   *  that genuinely had nothing to redact. */
  redaction: 'full' | 'partial' | 'none' | 'zero_sample' | null;
  redacted_columns: string[];
  /** Why each entry of `redacted_columns` was masked — the same key set. Absent on a
   *  response from an older API. */
  redaction_reasons?: Record<string, RedactionReason>;
  /** How much of the dataset this check saw (#595); null = a complete read. */
  sampling?: ResultSampling | null;
  /** The check as it WAS when this result was written (#1613) — engine, dimension, type from
   *  `check_versions` as of the result, never the check's current row. Absent on a payload that
   *  predates the field; `null` when the check is unknown. */
  check?: ResultCheck | null;
}

/** Which rung of the redaction ladder masked a column — mirrors `run_service.RedactionReason`. */
export type RedactionReason =
  | 'own_tag'
  | 'inherited_tag'
  | 'policy'
  | 'unclassified'
  | 'detected'
  | 'classifier'
  | 'default_mask';

/** Human wording per reason; `default_mask` means "nobody classified it", not "it is PII". */
export const REDACTION_REASON_LABELS: Record<RedactionReason, string> = {
  own_tag: 'warehouse tag on this column',
  inherited_tag: 'tag inherited through lineage',
  policy: 'suite policy (PII columns)',
  unclassified: 'unclassified under fail-closed mode',
  detected: 'profiler detected personal data',
  classifier: 'name/value classifier',
  default_mask: 'never classified — masked as a precaution',
};

/** `ResultRead.check` — the same as-of identity the comparison sides carry. */
export type ResultCheck = ComparisonCheck;

/** Mirrors the `results.sampling` record (backend `sampling.sampling_record`). */
export interface ResultSampling {
  /** `head` (first N rows in storage order) or `random`. */
  strategy: SampleStrategy;
  /** The row cap the suite's target asked for. */
  requested_rows?: number | null;
  /** What the check engine actually saw. */
  rows?: number | null;
  /** The population it was drawn from — null when learning it would have cost
   *  the very scan the sample exists to avoid. */
  total_rows?: number | null;
  /** The honest headline: false means the read covered everything. */
  sampled: boolean;
  /** `random` only — present when the draw was made reproducible. */
  seed?: number | null;
}

/** Mirrors `RunDetailRead` — a run plus its result rows. */
export interface RunDetail extends Run {
  results: Result[];
}

/** Mirrors `CheckProgressRead` — `status` is null while the check is pending. */
export interface CheckProgress {
  check_id: string;
  name: string;
  status: ResultStatus | null;
}

/**
 * Mirrors `RunProgressRead` — the compact live-progress shape the run-progress UI polls: run
 * lifecycle + per-check resolution + a status histogram.
 */
export interface RunProgress {
  run_id: string;
  suite_id: string;
  status: RunStatus;
  total_checks: number;
  completed_checks: number;
  counts: Record<string, number>;
  checks: CheckProgress[];
  started_at: string | null;
  finished_at: string | null;
  /**
   * How long the run has been going, measured on the **server** clock (#318) — never recompute it
   * from `started_at` against the browser's.
   */
  elapsed_ms?: number | null;
  /**
   * True when at least one **unresolved** check belongs to a kind that resolves as a group rather
   * than one at a time — every kind but `comparison` (#318).
   */
  batched_pending?: boolean;
}

/**
 * Mirrors `TestResultsImportRead`: what importing a dbt build's own test results did (ADR 0057).
 * `status` is `queued`, `pending` (retried for up to 24 hours), or a final `imported`, `partial`,
 * `unavailable` or `failed`; the counts are the last attempt's.
 */
export interface TestResultsImport {
  status: string;
  reason?: string | null;
  last_reason?: string | null;
  detail?: string | null;
  at?: string | null;
  imported?: number | null;
  already_imported?: number | null;
  not_recorded_disabled?: number | null;
  failed?: number | null;
  duplicates?: number | null;
  over_cap?: number | null;
  unmapped?: Record<string, number>;
}

/** Mirrors `PipelineRunRead` — a monitored orchestrator run (`pipeline_runs` ≠ `runs`). */
export interface PipelineRun {
  id: string;
  provider: OrchestrationProvider;
  connection_id: string;
  provider_run_id: string;
  pipeline_or_dag_id: string;
  env: string;
  status: string;
  started_at: string | null;
  finished_at: string | null;
  failure_reason: string | null;
  created_at: string;
  /**
   * DQ runs this pipeline run triggered, correlated server-side (a colliding marker yields `[]`).
   * Optional only for the rolling-deploy window where a draining api revision predates the field.
   */
  triggered_run_ids?: string[];
  /** Set when the connection imports the build's own test results; null otherwise. */
  test_results_import?: TestResultsImport | null;
  /** The runs that import wrote (one per asset suite), visibility-scoped; not triggered runs. */
  imported_run_ids?: string[];
}

/**
 * One page of `GET /pipeline_runs` — the body (`items`) plus the `provider`/`status`-filtered
 * population `total`, read off the `X-Total-Count` header (#1108.
 */
export type PipelineRunListPage = ListPage<PipelineRun>;

/**
 * One page of `GET /runs` — the body (`items`) plus the caller-accessible population `total` from
 * `X-Total-Count` (#1108).
 */
export type RunListPage = ListPage<Run>;

export async function listRuns(params?: {
  suite_id?: string;
  /** Closed vocabulary — the backend 422s anything outside `RUN_STATUSES`
   *  rather than answering a confidently-empty page (#828). */
  status?: RunStatus;
  /** What started the run — the kind prefix of `triggered_by` (`manual`, `schedule`, `adf` …). */
  trigger?: string;
  /** ISO instants: `created_from` inclusive, `created_until` exclusive. */
  created_from?: string;
  created_until?: string;
  /** Leave this run out of the page and of the total. */
  exclude_run_id?: string;
  limit?: number;
  offset?: number;
}): Promise<RunListPage> {
  const { data, headers } = await api.get<Run[]>('/runs', { params });
  return toListPage(data, headers);
}

export async function getRun(runId: string): Promise<RunDetail> {
  const { data } = await api.get<RunDetail>(apiPath`/runs/${runId}`);
  return data;
}

/** Trigger a run of a suite (`POST /suites/{id}/run`). */
export async function runSuite(suiteId: string): Promise<Run> {
  const { data } = await api.post<Run>(apiPath`/suites/${suiteId}/run`);
  return data;
}

/** Poll a run's live progress (`GET /runs/{id}/progress`). */
export async function getRunProgress(runId: string): Promise<RunProgress> {
  const { data } = await api.get<RunProgress>(apiPath`/runs/${runId}/progress`);
  return data;
}

/** Cancel a non-terminal run (`POST /runs/{id}/cancel`). */
export async function cancelRun(runId: string): Promise<Run> {
  const { data } = await api.post<Run>(apiPath`/runs/${runId}/cancel`);
  return data;
}

export async function listPipelineRuns(params?: {
  provider?: OrchestrationProvider;
  status?: string;
  limit?: number;
  offset?: number;
}): Promise<PipelineRunListPage> {
  const { data, headers } = await api.get<PipelineRun[]>('/pipeline_runs', { params });
  return toListPage(data, headers);
}

/** `GET /orchestration/pipelines`: one row per pipeline DataQ has seen run (provider, id, env),
 *  carrying its latest run, most recently active first. */
export async function listPipelines(
  filters: { provider?: string; env?: string },
  signal?: AbortSignal,
): Promise<PipelineRun[]> {
  const { data } = await api.get<PipelineRun[]>('/orchestration/pipelines', {
    params: { ...filters, limit: 200 },
    signal,
  });
  return data;
}

/**
 * Download a comparison result's derived report (ADR 0015 §4) — fetched with the authenticated
 * client (a plain anchor carries no bearer), then saved via a transient object URL.
 */
export async function downloadComparisonReport(
  runId: string,
  resultId: string,
  fmt: 'csv' | 'xlsx',
): Promise<void> {
  const { data } = await api.get<Blob>(
    apiPath`/runs/${runId}/results/${resultId}/comparison_report`,
    {
      params: { fmt },
      responseType: 'blob',
    },
  );
  const url = URL.createObjectURL(data);
  const link = document.createElement('a');
  link.href = url;
  link.download = `comparison-${resultId}.${fmt}`;
  link.click();
  // Deferred: a same-tick revoke can abort the download (Safari) — the browser
  // dereferences the blob URL asynchronously after click().
  setTimeout(() => URL.revokeObjectURL(url), 10_000);
}

// ───────────────────────────── run comparison ─────────────────────────────

/** How a check's status moved from the base run to the target run. `changed` is a transition
 *  through `skip`/`error`, which carry no rank, so it is neither an improvement nor a regression. */
export type StatusChange = 'improved' | 'regressed' | 'changed' | 'same' | 'added' | 'removed';

/** A check's identity as it WAS when one side's result was written — the two sides may differ. */
export interface ComparisonCheck {
  name: string | null;
  kind: string | null;
  engine: string;
  expectation_type: string | null;
  dimension: string | null;
  column: string | null;
  /** `version`: a `check_versions` snapshot in effect at the result. `later_version`: every
   *  snapshot postdates the result (clock skew), so the earliest stands in. `live`: the check has
   *  no version history, so its CURRENT state stands in and may postdate the result (#1613). */
  resolved_from: 'version' | 'later_version' | 'live' | null;
}

/** One run's result for a check; `observed_value` is redacted exactly as on the run detail. */
export interface ComparisonSide {
  result_id: string;
  status: ResultStatus;
  metric_value: number | null;
  /** Set when the API withheld `metric_value` (sent as null): an `aggregate` min/max is one
   *  cell of a sensitive column. Absent on a response from an older API. */
  metric_value_redaction?: RedactionReason | null;
  observed_value: Record<string, unknown> | null;
  check: ComparisonCheck;
}

export interface ComparisonDelta {
  status_change: StatusChange;
  /** Target minus base; null when either side has no metric or withholds it. */
  metric_delta: number | null;
  /** Relative to a non-zero base; null otherwise. */
  metric_delta_pct: number | null;
  /** True whenever the two metrics differ — including when only ONE side has one, in which case
   *  both deltas above are null because no difference can be stated. */
  metric_changed: boolean;
}

export interface ComparisonRow {
  check_id: string;
  /** The target side's check name, else the base side's (a removed check). */
  label: string;
  base: ComparisonSide | null;
  target: ComparisonSide | null;
  delta: ComparisonDelta;
}

/** A compared run: `results_final` is false while it is queued or running, so its side is partial. */
export interface ComparisonRun extends Run {
  results_final: boolean;
}

export interface ComparisonSummary {
  changed: number;
  unchanged: number;
  improved: number;
  regressed: number;
  added: number;
  removed: number;
  metric_changed: number;
}

/** Mirrors `RunComparisonRead`: `base` is the run in the path, `target` the other. */
export interface RunComparison {
  base: ComparisonRun;
  target: ComparisonRun;
  summary: ComparisonSummary;
  rows: ComparisonRow[];
}

export async function compareRuns(runId: string, otherRunId: string): Promise<RunComparison> {
  const { data } = await api.get<RunComparison>(apiPath`/runs/${runId}/compare/${otherRunId}`);
  return data;
}

/** The compare URL with the EARLIER run as the base, so deltas read as "what changed since". */
export function compareRunsPath(
  a: Pick<Run, 'id' | 'created_at'>,
  b: Pick<Run, 'id' | 'created_at'>,
): string {
  // Parsed, not compared as strings: `…:00Z` sorts after `…:00.250000Z` lexically.
  const [base, target] = Date.parse(a.created_at) <= Date.parse(b.created_at) ? [a, b] : [b, a];
  return `/results/${base.id}/compare/${target.id}`;
}
