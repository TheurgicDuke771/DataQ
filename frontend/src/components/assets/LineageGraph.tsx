import { ApartmentOutlined } from '@ant-design/icons';
import { Alert, Flex, Tag, Typography } from 'antd';
import { Card } from '../shared/Card';
import { useId, useMemo } from 'react';

import type {
  LineageEdge,
  LineageNode,
  LineageSourceHealth,
  WarehouseLineageStatus,
} from '../../api/assets';
import { nameSegments } from './assetTree';
import { namespaceLabel } from './namespaceLabel';
import { type CenterAsset, NODE_H, NODE_W, buildLineageLayout } from './lineageLayout';

/** #1236: "this source stopped removing edges" — the opposite failure from staleness, so it is
 *  worded as accretion. `prune_suspended_since === null` means it has NEVER pruned; `undefined`
 *  means an API predating #1236 did not report, which must not render as either. */
function pruneSuspensionNote(s: WarehouseLineageStatus): string | null {
  if (!s.prune_suspended) return null;
  const since = s.prune_suspended_since;
  const when =
    since === null || since === undefined
      ? 'has never removed stale edges'
      : `has not removed stale edges since ${new Date(since).toLocaleString()}`;
  return `${when} — edges shown may include dependencies that no longer exist`;
}

/**
 * Lineage graph (#805) — one left-to-right DAG replacing the two separate upstream/downstream list
 * boxes: provenance on the left, the asset under view in the middle, blast radius on the right.
 */
export function LineageGraph({
  center,
  upstream,
  downstream,
  edges,
  failingSources = [],
  warehouseStatus = [],
  onOpenAsset,
}: {
  center: CenterAsset;
  upstream: LineageNode[];
  downstream: LineageNode[];
  edges: LineageEdge[];
  /** Lineage-feeding connections whose poll is failing (#828). Non-empty ⇒ what's
   *  below may be stale or missing for reasons unrelated to this asset. */
  failingSources?: LineageSourceHealth[];
  /** Warehouse-native lineage sources that are degraded (coarser tier) or failing (#858). */
  warehouseStatus?: WarehouseLineageStatus[];
  onOpenAsset: (assetId: string) => void;
}) {
  const layout = useMemo(
    () => buildLineageLayout(center, upstream, downstream, edges),
    [center, upstream, downstream, edges],
  );
  const isolated = upstream.length === 0 && downstream.length === 0;
  // Counted from what is drawn: the layout drops a node listed on both sides (a cycle).
  const drawn = useMemo(() => {
    const up = layout.nodes.filter((n) => n.side === 'upstream').length;
    const down = layout.nodes.filter((n) => n.side === 'downstream').length;
    const names = new Map(layout.nodes.map((n) => [n.id, n.name]));
    // What the curves show, in words: which asset feeds which (#1672).
    const links = edges
      .map((e) => [names.get(e.source), names.get(e.target)])
      .filter((pair): pair is [string, string] => pair.every((n) => n !== undefined));
    return { up, down, links };
  }, [layout, edges]);
  // #915: one Alert covering both states let "last refresh FAILED" render at the same INFO weight
  // as "answers at a coarser tier".
  const warehouseFailing = useMemo(
    () => warehouseStatus.filter((s) => s.last_error),
    [warehouseStatus],
  );
  const warehouseDegraded = useMemo(
    () => warehouseStatus.filter((s) => !s.last_error),
    [warehouseStatus],
  );

  return (
    <Card
      size="small"
      title={
        <Flex gap={8} align="center">
          <ApartmentOutlined />
          Lineage
        </Flex>
      }
      extra={
        !isolated && (
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
            {upstream.length} upstream · {downstream.length} downstream
          </Typography.Text>
        )
      }
    >
      {/* Never show a clean empty state over a broken integration (#828). Prod lineage
          was dark for six days behind an expired credential and this card cheerfully
          said "No lineage recorded" — indistinguishable from an asset that genuinely
          has no upstreams. If a lineage source is failing, say so FIRST, and say it
          whether the graph is empty or not (a partial graph is just as misleading). */}
      {failingSources.length > 0 && (
        <Alert
          type="warning"
          showIcon
          style={{ marginBottom: 12 }}
          title="Lineage may be incomplete — a source is failing"
          description={
            <>
              {failingSources.map((s) => (
                <div key={s.connection_id}>
                  <Typography.Text strong>{s.name}</Typography.Text> ({s.type}) has failed{' '}
                  {s.consecutive_failures}{' '}
                  {s.consecutive_failures === 1 ? 'poll' : 'consecutive polls'}
                  {s.last_error ? `: ${s.last_error}` : '.'}
                </div>
              ))}
              <div style={{ marginTop: 4 }}>
                Until it recovers, lineage here may be stale or missing — this is not necessarily
                the whole picture.
              </div>
            </>
          }
        />
      )}
      {/* A warehouse source whose last refresh FAILED. Warning, not info (#915): this
          is an operational failure with the same consequence as a failing poll above —
          lineage is going stale right now — and rendering it at INFO weight next to
          tier qualifiers made a real breakage read as a footnote. */}
      {warehouseFailing.length > 0 && (
        <Alert
          type="warning"
          showIcon
          style={{ marginBottom: 12 }}
          title="Warehouse lineage refresh is failing"
          description={
            <>
              {warehouseFailing.map((s) => (
                <div key={s.connection_id}>
                  <Typography.Text strong>{s.name}</Typography.Text> ({s.type}): last refresh failed
                  — {s.last_error}
                  {/* A failing source can ALSO carry a tier note (#987): the success
                      path records `degraded_reason`, and the error path never clears
                      it. Showing only the error hid the reason the graph was already
                      thin before it went stale.

                      Deliberately worded as history, not current truth. The note is
                      sometimes a durable capability fact (an edition/grant ceiling)
                      but NOT always — the Snowflake ladder also writes it when
                      ACCESS_HISTORY simply had no table-to-table DML in the rolling
                      90-day window, and the UC column-pair path writes it on a bare
                      exception that may be a transient blip. So it is reported as
                      what the last successful refresh said, which is true regardless
                      of which kind it is, rather than as a claim about now. */}
                  {s.degraded_reason ? (
                    <div style={{ marginLeft: 12 }}>
                      <Typography.Text type="secondary">
                        Last successful refresh also reported: {s.degraded_reason}
                      </Typography.Text>
                    </div>
                  ) : null}
                  {/* Staleness composes here too (#1091 review): the error path bumps
                      `lineage_last_refresh_at` on every ATTEMPT, so error + stale can
                      only co-occur when the refresh loop itself stopped running after
                      a failing attempt — the worker-died case this signal exists for.
                      Prod's dead-PAT connections are exactly this shape. Dropping the
                      stale note in the failing branch would repeat #987: one field
                      silently suppressing another. */}
                  {s.stale ? (
                    <div style={{ marginLeft: 12 }}>
                      <Typography.Text type="secondary">
                        No refresh attempt since{' '}
                        {s.last_refreshed_at
                          ? new Date(s.last_refreshed_at).toLocaleString()
                          : 'unknown'}{' '}
                        — this error is old and the source has stopped refreshing entirely.
                      </Typography.Text>
                    </div>
                  ) : null}
                  {/* #1236: composes here for the same reason staleness does — a failing
                      source is also a non-pruning one, and suppressing either note behind
                      the other is the #987 shape. */}
                  {pruneSuspensionNote(s) ? (
                    <div style={{ marginLeft: 12 }}>
                      <Typography.Text type="secondary">
                        Stale-edge pruning is suspended: this source {pruneSuspensionNote(s)}.
                      </Typography.Text>
                    </div>
                  ) : null}
                </div>
              ))}
              <div style={{ marginTop: 4 }}>
                Lineage from this source stops updating until it recovers, so what is drawn here may
                already be out of date.
              </div>
            </>
          }
        />
      )}
      {/* Warehouse-native lineage that is working but COARSE (a degraded tier — e.g.
          Snowflake view-level-only because the account isn't Enterprise) or stale. Info,
          not warning: the graph is real, just not the richest possible. Never let a
          view-level graph read as a confident complete one (#828, #858).

          Framed as WORKSPACE-level (#916): a warehouse's lineage tier is a property of
          the source, not of this asset (see `asset_view_service.warehouse_lineage_status`),
          so a pure-UC asset page legitimately lists Snowflake connections here. Saying so
          up front stops that reading as a bug. */}
      {warehouseDegraded.length > 0 && (
        <Alert
          type="info"
          showIcon
          style={{ marginBottom: 12 }}
          title="Workspace lineage sources: some are coarse, stale, or no longer pruning"
          description={
            <>
              <div style={{ marginBottom: 4 }}>
                These are workspace-wide source qualifiers, not findings about this asset:
              </div>
              {warehouseDegraded.map((s) => (
                <div key={s.connection_id}>
                  <Typography.Text strong>{s.name}</Typography.Text> ({s.type}):{' '}
                  {/* #1091: staleness is its own message, never folded into "degraded" —
                      a source with NO error and NO tier note can still have silently
                      stopped refreshing (the prod incident: 9 days old, zero errors),
                      and "lineage is degraded" would misname what is wrong. A source
                      that is both coarse and stale shows both. */}
                  {/* #1236: each qualifier is an independent note. The old single
                      expression fell through to "lineage is degraded" for anything that
                      was neither stale nor tier-degraded, which would MISNAME a suspended
                      prune — the same mistake #1091 fixed for staleness. */}
                  {[
                    s.stale
                      ? `no refresh since ${
                          s.last_refreshed_at
                            ? new Date(s.last_refreshed_at).toLocaleString()
                            : 'unknown'
                        } — lineage from this source is stale`
                      : null,
                    s.degraded_reason
                      ? s.stale
                        ? `last refresh also reported: ${s.degraded_reason}`
                        : s.degraded_reason
                      : null,
                    pruneSuspensionNote(s)
                      ? `stale-edge pruning is suspended: this source ${pruneSuspensionNote(s)}`
                      : null,
                  ]
                    .filter((note): note is string => note !== null)
                    .join('; ') || 'lineage is degraded'}
                </div>
              ))}
            </>
          }
        />
      )}
      {/* An asset with no neighbours still renders AS A GRAPH — just its own box, alone.
          The old `<Empty>` placeholder replaced the asset with a grey icon, which reads as
          "there is nothing here" when the truth is "here is the asset, and nothing is
          attached to it yet". The caption below still says so in words; what changes is
          that the asset itself stays on screen, so the panel keeps its shape whether or
          not lineage exists.

          This div is also the ONLY scroll container: a wide graph scrolls inside the card,
          so the page itself never overflows horizontally on a phone (#805). */}
      <div style={{ overflowX: 'auto', overflowY: 'hidden' }}>
        {/* A named group, not role="img": an image's children are presentational, so its
            node buttons were invisible to a screen reader and only the summary was read
            (#1672). Each node says which side it is on and how far, and the list after the
            graph says which asset feeds which. */}
        <svg
          width={layout.width}
          height={layout.height}
          role="group"
          aria-label={`Lineage graph: ${drawn.up} upstream and ${drawn.down} downstream assets around ${center.name}`}
          style={{ display: 'block' }}
        >
          <defs>
            <marker
              id="dq-lineage-arrow"
              markerWidth="8"
              markerHeight="8"
              refX="7"
              refY="4"
              orient="auto"
            >
              <path d="M0,0 L8,4 L0,8 z" fill="var(--dq-graph-line)" />
            </marker>
          </defs>

          {/* Edges first so the node cards sit on top of the curves. */}
          {layout.edges.map((e) => (
            <path
              key={e.id}
              d={e.path}
              fill="none"
              stroke="var(--dq-graph-line)"
              strokeWidth={1.5}
              markerEnd="url(#dq-lineage-arrow)"
            />
          ))}

          {layout.nodes.map((n) => (
            <GraphNode
              key={n.id}
              node={n}
              onOpen={n.isCenter ? undefined : () => onOpenAsset(n.id)}
            />
          ))}
        </svg>
      </div>
      {drawn.links.length > 0 && (
        <ul className="dq-sr-only" aria-label="Lineage links">
          {drawn.links.map(([from, to]) => (
            <li key={`${from}→${to}`}>
              {from} feeds {to}
            </li>
          ))}
        </ul>
      )}

      {/* Isolated: the asset's own box is on screen above; say in words why nothing is
          attached to it. The failing-source variant matters — an empty graph and a broken
          lineage pipeline look identical, and that ambiguity is what #828 was about. */}
      {isolated && (
        <Typography.Text type="secondary" style={{ fontSize: 12, marginTop: 8 }}>
          {failingSources.length > 0
            ? 'No lineage recorded — but a lineage source is currently failing (above), so this may not be the truth.'
            : 'No lineage recorded for this asset.'}
        </Typography.Text>
      )}

      {/* The monitored/unmonitored distinction the old list boxes carried as tags
          — kept as a legend so the graph's border styling stays readable. */}
      {!isolated && (
        <Flex gap={16} align="center" style={{ marginTop: 8 }} wrap>
          <Flex gap={6} align="center">
            <Tag color="blue" style={{ marginInlineEnd: 0 }}>
              Monitored
            </Tag>
            <Typography.Text type="secondary" style={{ fontSize: 12 }}>
              has a suite targeting it
            </Typography.Text>
          </Flex>
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
            Click any node to open that asset.
          </Typography.Text>
        </Flex>
      )}
    </Card>
  );
}

/** One node card, drawn in SVG. Clickable (and keyboard-operable) unless it's the
 *  centre — you are already looking at that asset. */
function GraphNode({
  node,
  onOpen,
}: {
  node: ReturnType<typeof buildLineageLayout>['nodes'][number];
  onOpen?: () => void;
}) {
  const interactive = onOpen !== undefined;
  const descId = useId();
  const where = node.isCenter
    ? null
    : `${node.side}, ${node.hops} ${node.hops === 1 ? 'hop' : 'hops'}`;
  const facts = [where, !node.isCenter && node.isMonitored ? 'monitored' : null].filter(Boolean);
  return (
    <g
      transform={`translate(${node.x}, ${node.y})`}
      onClick={onOpen}
      onKeyDown={
        interactive
          ? (e) => {
              if (e.key === 'Enter' || e.key === ' ') {
                e.preventDefault();
                onOpen();
              }
            }
          : undefined
      }
      // The centre is an image with a name, so its label is exposed too: a bare <g> with
      // aria-label is not reliably announced.
      role={interactive ? 'button' : 'img'}
      tabIndex={interactive ? 0 : undefined}
      // The centre is labelled too (it just isn't actionable), so a screen reader
      // announces which asset the graph is centred on.
      aria-label={
        interactive
          ? `Open asset ${node.name}${facts.length ? ` (${facts.join(', ')})` : ''}`
          : `${node.name} (this asset)`
      }
      // Described by its namespace, not by the <title>, which repeats the name.
      aria-describedby={descId}
      style={{ cursor: interactive ? 'pointer' : 'default' }}
    >
      <title>{`${node.name}\n${node.namespace}`}</title>
      <desc id={descId}>{node.env ? `${node.env} · ${node.namespace}` : node.namespace}</desc>
      <rect
        width={NODE_W}
        height={NODE_H}
        rx={8}
        fill={node.isCenter ? 'var(--dq-selected-bg)' : 'var(--dq-surface)'}
        stroke={
          node.isCenter
            ? 'var(--dq-primary)'
            : node.isMonitored
              ? 'var(--dq-monitored)'
              : 'var(--dq-border)'
        }
        strokeWidth={node.isCenter ? 2 : 1}
      />
      <text
        x={10}
        y={21}
        fontSize={12}
        fontWeight={600}
        fill={'var(--dq-ink)'}
        style={{ pointerEvents: 'none' }}
      >
        {truncate(leafName(node.name), 24)}
      </text>
      <text x={10} y={38} fontSize={10} fill="var(--dq-muted)" style={{ pointerEvents: 'none' }}>
        {/* The label, not the raw namespace: a node subtitle has ~28 characters, and
            an Iceberg namespace is a DSN — it truncated to `dev · postgresql+psy…`,
            which told the reader nothing. The full namespace stays in the <title>
            tooltip above (#830). */}
        {truncate(
          node.env
            ? `${node.env} · ${namespaceLabel(node.namespace)}`
            : namespaceLabel(node.namespace),
          28,
        )}
      </text>
      {/* Monitored must not be colour-only (WCAG 1.4.1): a filled dot marks it, so
          the state survives a colour-blind viewer and a greyscale print. */}
      {!node.isCenter && node.isMonitored && (
        <circle cx={NODE_W - 12} cy={12} r={3.5} fill={'var(--dq-primary)'} />
      )}
    </g>
  );
}

/** The last dotted/slashed segment — the table/file, not the whole path. */
function leafName(name: string): string {
  return nameSegments(name).at(-1) ?? name;
}

function truncate(text: string, max: number): string {
  return text.length > max ? `${text.slice(0, max - 1)}…` : text;
}
