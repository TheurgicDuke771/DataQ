import { api } from './client';
import type { RcaNarrative } from './llm';
import { apiPath } from './path';
import type { RedactionReason } from './runs';

/**
 * Incidents API — the stateful, deduped, evidence-carrying roll-up of the per-result alert signal
 * (ADR 0034 #761).
 */

export type IncidentStatus = 'open' | 'acknowledged' | 'resolved';
export type IncidentResolvedBy = 'user' | 'auto';

/** List-row / summary view — mirrors the backend `IncidentRead`. */
export interface Incident {
  id: string;
  asset_id: string;
  check_id: string;
  suite_id: string;
  status: IncidentStatus;
  resolved_by: IncidentResolvedBy | null;
  occurrence_count: number;
  created_at: string;
  last_seen_at: string;
  acknowledged_at: string | null;
  resolved_at: string | null;
  /** What the resolver said it was. Null when unresolved, auto-resolved, or not stated. */
  resolution?: IncidentResolution | null;
  /** Lifted from the snapshotted evidence card (may be null on legacy rows). */
  check_name: string | null;
  asset_namespace: string | null;
  asset_name: string | null;
  /** Breaching tier of the most recent occurrence (warn|fail|critical). */
  latest_status: string | null;
  /** Who owns it. Null means nobody is assigned, never "unknown". Absent on an older API. */
  assignee?: IncidentAssignee | null;
  /** Whether the assignee still holds edit on the suite. False: show the incident as
   *  unowned, since they can no longer act on it. Null exactly when `assignee` is null. */
  assignee_has_access?: boolean | null;
  assigned_at?: string | null;
}

/** A person an incident is, or can be, assigned to. */
export interface IncidentAssignee {
  id: string;
  email: string;
  display_name: string | null;
}

/** What to call an assignee in the UI. */
export function assigneeName(assignee: IncidentAssignee): string {
  return assignee.display_name || assignee.email;
}

/** Whether an incident is effectively owned: assigned to someone who can still act on it. */
export function isOwned(incident: Incident): boolean {
  return incident.assignee != null && incident.assignee_has_access !== false;
}

/**
 * Layer-1 evidence card (`services/incident_evidence.py`, ADR 0034 decision 4). Every layer is
 * best-effort on the backend — an exception degrades it to `null` rather than poisoning the whole
 * card — so a `null` layer must render as "not available", never as an absent/omitted field.
 * `profile_diff` is `null` unconditionally today (not yet implemented).
 */
export interface EvidenceCheckLayer {
  id: string;
  name: string | null;
  expectation_type: string | null;
  kind: string;
}

/** An asset reference as the evidence card carries it — the `asset` layer and each entry in
 *  `downstream_blast_radius` share this exact shape. */
export interface EvidenceAssetLayer {
  id: string;
  namespace: string;
  name: string;
  env: string;
}

export interface EvidenceFailingResultLayer {
  status: string;
  metric_value: number | null;
  /** Set when the API withheld `metric_value` (sent as null): an `aggregate` min/max is one
   *  cell of a sensitive column. Absent on a response from an older API. */
  metric_value_redaction?: RedactionReason | null;
  observed_value: Record<string, unknown> | null;
  expected_value: Record<string, unknown> | null;
}

export interface EvidenceTrendPoint {
  status: string;
  metric_value: number | null;
  /** Set when the API withheld `metric_value` (sent as null): an `aggregate` min/max is one
   *  cell of a sensitive column. Absent on a response from an older API. */
  metric_value_redaction?: RedactionReason | null;
  created_at: string | null;
  run_id: string;
}

export interface EvidenceSiblingCheck {
  check_name: string | null;
  status: string;
}

export interface EvidenceUpstreamPipelineRun {
  provider: string;
  pipeline_or_dag_id: string;
  provider_run_id: string;
  status: string;
  started_at: string | null;
  finished_at: string | null;
  duration_seconds: number | null;
  /** Positive = slower than this pipeline's own recent-history average. */
  delay_seconds_vs_history: number | null;
}

/** Whether an orchestration pipeline triggered the run, from the run's own marker. */
export type EvidencePipelineTrigger =
  | { triggered: false }
  | {
      triggered: true;
      provider: string;
      marker: string;
      pipeline_run: 'recorded' | 'not_recorded' | 'ambiguous';
    };

/**
 * The `downstream_blast_radius` layer since #1990. An incident synced BEFORE that fix stored a
 * bare `EvidenceAssetLayer[]` (assets only, forever — evidence is a write-time snapshot, never
 * rewritten in place); one synced after carries the same assets plus `qualified_by` — the SAME
 * lineage-source-health wording `get_asset`'s `lineage.qualified_by` carries, non-empty whenever a
 * source feeding this workspace's lineage is failing, stale, coarse, or has a suspended prune. A
 * prune-suspension qualifier names the OPPOSITE risk from the others: the graph can only grow, so
 * a listed asset may be a dependency already removed from the warehouse.
 */
export interface EvidenceBlastRadius {
  assets: EvidenceAssetLayer[];
  qualified_by: string[];
}

export interface IncidentEvidence {
  generated_at: string;
  check: EvidenceCheckLayer | null;
  asset: EvidenceAssetLayer | null;
  failing_result: EvidenceFailingResultLayer | null;
  metric_trend: EvidenceTrendPoint[] | null;
  sibling_checks: EvidenceSiblingCheck[] | null;
  upstream_pipeline_run: EvidenceUpstreamPipelineRun | null;
  /** Absent on incidents captured before it existed; null = the layer couldn't be built. */
  pipeline_trigger?: EvidencePipelineTrigger | null;
  /** `EvidenceAssetLayer[]` is the legacy (pre-#1990) shape — see `EvidenceBlastRadius`. */
  downstream_blast_radius: EvidenceBlastRadius | EvidenceAssetLayer[] | null;
  /** Always `null` today — a live datasource profile diff of both batches is
   *  not yet implemented (see the backend module docstring). */
  profile_diff: unknown | null;
}

/** Normalizes `downstream_blast_radius` across the #1990 shape change — mirrors the backend's own
 *  `incident_evidence.blast_radius_assets_and_qualifiers`. `null` (the layer failed to build)
 *  stays distinct from `{ assets: [], qualified_by: [] }` (built, nothing to show). */
export function blastRadiusAssetsAndQualifiers(
  blast: IncidentEvidence['downstream_blast_radius'],
): { assets: EvidenceAssetLayer[] | null; qualified_by: string[] } {
  if (blast === null) return { assets: null, qualified_by: [] };
  if (Array.isArray(blast)) return { assets: blast, qualified_by: [] };
  return { assets: blast.assets, qualified_by: blast.qualified_by };
}

/** Incident detail — mirrors `IncidentDetailRead` (summary + evidence + actors). */
export interface IncidentDetail extends Incident {
  acknowledged_by: string | null;
  resolved_by_user_id: string | null;
  prior_incident_id: string | null;
  acknowledge_note: string | null;
  resolution_note: string | null;
  evidence: IncidentEvidence | null;
  assigned_by?: string | null;
  /** Owner routing when it opened: people told in the app, and people the caps left out.
   *  Both null when it was not routed. */
  owner_notifications_sent?: number | null;
  owner_notifications_capped?: number | null;
}

export async function listIncidents(params?: {
  asset_id?: string;
  suite_id?: string;
  state?: IncidentStatus;
  /** `me`, `none` (nobody assigned) or a user id. */
  assignee?: string;
  limit?: number;
}): Promise<Incident[]> {
  const { data } = await api.get<Incident[]>('/incidents', { params });
  return data;
}

export async function getIncident(incidentId: string): Promise<IncidentDetail> {
  const { data } = await api.get<IncidentDetail>(apiPath`/incidents/${incidentId}`);
  return data;
}

/** Assign an incident, or clear its assignee with `null`. Needs edit on its suite, and the
 *  assignee needs it too. */
export async function assignIncident(
  incidentId: string,
  userId: string | null,
): Promise<IncidentDetail> {
  const { data } = await api.patch<IncidentDetail>(apiPath`/incidents/${incidentId}/assignee`, {
    user_id: userId,
  });
  return data;
}

/** The people an incident can be assigned to: everyone with edit on its suite. */
export async function listAssignableUsers(incidentId: string): Promise<IncidentAssignee[]> {
  const { data } = await api.get<IncidentAssignee[]>(apiPath`/incidents/${incidentId}/assignable`);
  return data;
}

/** Acknowledge an incident (open → acknowledged). Needs edit on its suite. */
export async function acknowledgeIncident(
  incidentId: string,
  note?: string,
): Promise<IncidentDetail> {
  const { data } = await api.post<IncidentDetail>(apiPath`/incidents/${incidentId}/ack`, {
    note: note ?? null,
  });
  return data;
}

/** What a resolved incident turned out to be. `false_positive` feeds the false-positive rate. */
export type IncidentResolution = 'fixed' | 'expected_change' | 'false_positive';

export const INCIDENT_RESOLUTION_LABELS: Record<IncidentResolution, string> = {
  fixed: 'Fixed — a real problem, now corrected',
  expected_change: 'Expected change — the data changed on purpose',
  false_positive: 'False positive — nothing was wrong',
};

/** Resolve an incident (→ resolved, resolved_by=user). Needs edit on its suite. `resolution`
 *  is optional: left out, the incident is recorded with no stated resolution. */
export async function resolveIncident(
  incidentId: string,
  note?: string,
  resolution?: IncidentResolution | null,
): Promise<IncidentDetail> {
  const { data } = await api.post<IncidentDetail>(apiPath`/incidents/${incidentId}/resolve`, {
    note: note ?? null,
    resolution: resolution ?? null,
  });
  return data;
}

/** `GET /incidents/{id}/narrative` — the latest root-cause narrative (#1845). `narrative` is
 *  null both when none exists and when one is withheld from this caller; `withheld_reason`
 *  tells the two apart, so the UI never renders "none" over one it may not read. */
export interface IncidentNarrativeRead {
  narrative: RcaNarrative | null;
  invocation_id: string | null;
  generated_at: string | null;
  withheld_reason: string | null;
  /** One was generated, but the retention sweep has since cleared its text. */
  content_cleared: boolean;
}

export async function getIncidentNarrative(incidentId: string): Promise<IncidentNarrativeRead> {
  const { data } = await api.get<IncidentNarrativeRead>(
    apiPath`/incidents/${incidentId}/narrative`,
  );
  return data;
}
