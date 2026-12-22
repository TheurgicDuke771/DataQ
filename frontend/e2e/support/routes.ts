import { type APIRequestContext, expect } from '@playwright/test';

/** Every route of the signed-in app, ids resolved from the seeded demo data. */
export type Route = [name: string, url: string];

export async function routes(request: APIRequestContext): Promise<Route[]> {
  const get = async <T>(path: string): Promise<T> => (await (await request.get(path)).json()) as T;
  const suites = await get<{ id: string; name: string }[]>('/api/v1/suites');
  const suite = suites.find((s) => s.name === 'Orders quality');
  expect(suite, 'the seeded "Orders quality" suite').toBeDefined();
  const id = suite?.id ?? '';
  const [checks, assets, connections, contracts, runs] = await Promise.all([
    get<{ id: string }[]>(`/api/v1/suites/${id}/checks`),
    get<{ id: string }[]>('/api/v1/assets'),
    get<{ id: string }[]>('/api/v1/connections'),
    get<{ id: string }[]>('/api/v1/contracts'),
    get<{ id: string }[]>(`/api/v1/runs?suite_id=${id}&limit=2`),
  ]);
  return [
    ['dashboard', '/dashboard'],
    ['connections', '/connections'],
    ['new connection', '/connections/new'],
    ['edit connection', `/connections/${connections[0].id}/edit`],
    ['suites', '/suites'],
    ['suite', `/suites/${id}`],
    ['new suite', '/suites/new'],
    ['edit suite', `/suites/${id}/edit`],
    ['new check', `/suites/${id}/checks/new`],
    ['edit check', `/suites/${id}/checks/${checks[0].id}/edit`],
    ['results', '/results'],
    ['run', `/results/${runs[0].id}`],
    ['run comparison', `/results/${runs[1].id}/compare/${runs[0].id}`],
    ['assets', '/assets'],
    ['asset', `/assets/${assets[0].id}`],
    ['contracts', '/contracts'],
    ['contract', `/contracts/${contracts[0].id}`],
    ...['overview', 'members', 'suites', 'integrations', 'settings', 'calendar', 'compliance'].map(
      (sub): Route => [`admin ${sub}`, `/admin/${sub}`],
    ),
    ['profile', '/profile'],
    ['not found', '/no-such-route'],
  ];
}
