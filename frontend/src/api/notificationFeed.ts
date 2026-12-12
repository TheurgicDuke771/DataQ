import { api } from './client';
import { type ListPage, toListPage } from './listPage';
import { apiPath } from './path';

/**
 * The signed-in user's in-app notification feed: every run outcome the alerting layer
 * published for a suite they can see, and every schedule of one that stopped firing. Read state is theirs alone; nothing here can reach
 * another user's rows.
 */

/** The run's worst result tier; `error` = the run failed to execute or a schedule stopped. */
export type NotificationSeverity = 'pass' | 'warn' | 'fail' | 'critical' | 'error';

/** What an entry is about: a run's outcome, or an incident routed to an asset's owners. */
export type NotificationKind =
  'run' | 'incident_owner' | 'incident_downstream' | 'incident_assigned';

/** Mirrors the backend `NotificationRead`. */
export interface FeedNotification {
  id: string;
  kind: NotificationKind;
  /** Null on an owner entry whose suite you cannot view; `incident_id` is null then too. */
  suite_id: string | null;
  /** The asset an owner entry is about (the upstream asset for `incident_downstream`). */
  asset_id: string | null;
  /** Incidents folded into a downstream entry within six hours; 1 otherwise. */
  occurrences: number;
  last_occurred_at: string | null;
  run_id: string | null;
  incident_id: string | null;
  severity: NotificationSeverity;
  title: string;
  body: string;
  /** The run page while the run still exists, null once the entry has outlived it; the suite
   * page for a stopped schedule (no `run_id`). */
  deep_link: string | null;
  /** The incident's view on its asset page, while the incident exists. */
  incident_link: string | null;
  created_at: string;
  read_at: string | null;
}

export async function listNotifications(
  params: { unread_only?: boolean; limit?: number; offset?: number } = {},
  signal?: AbortSignal,
): Promise<ListPage<FeedNotification>> {
  const res = await api.get<FeedNotification[]>('/notifications', { params, signal });
  return toListPage(res.data, res.headers);
}

export async function getUnreadCount(signal?: AbortSignal): Promise<number> {
  const { data } = await api.get<{ unread: number }>('/notifications/unread_count', { signal });
  return data.unread;
}

export async function markNotificationRead(id: string): Promise<FeedNotification> {
  const { data } = await api.post<FeedNotification>(apiPath`/notifications/${id}/read`);
  return data;
}

/** Returns how many entries this call flipped to read. */
export async function markAllNotificationsRead(): Promise<number> {
  const { data } = await api.post<{ marked: number }>('/notifications/read_all');
  return data.marked;
}
