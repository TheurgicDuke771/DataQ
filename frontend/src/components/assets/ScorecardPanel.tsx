import { Alert, Empty, Flex, Progress, Space, Tag, Tooltip, Typography } from 'antd';
import { Card } from '../shared/Card';

import type { Scorecard } from '../../api/assets';
import { SEVERITY_SCALE } from '../../theme';
import { DimensionTag } from '../checks/checkBadges';
import { DeltaBadge } from '../dashboard/MetricCard';
import { DIMENSION_LABEL, DQ_DIMENSION_HELP, type DqDimension } from '../checks/expectationCatalog';

/** The asset DQ scorecard (#889) — per-dimension coverage and score. */

function scoreColour(score: number): string {
  if (score >= 90) return SEVERITY_SCALE.good;
  if (score >= 60) return SEVERITY_SCALE.warning;
  return SEVERITY_SCALE.bad;
}

export function ScorecardPanel({
  scorecard,
  healthScore,
  scoreDelta,
  deltaDays = 7,
  title = 'Data quality by dimension',
  subject = 'this asset',
  note,
}: {
  scorecard?: Scorecard | null;
  /** The asset-level score; `undefined` (an older API) renders no headline. */
  healthScore?: number | null;
  /** Change in points since `deltaDays` ago; null when there is nothing to compare with. */
  scoreDelta?: number | null;
  deltaDays?: number;
  /** Card title and what the rows cover; the defaults describe one asset. */
  title?: string;
  subject?: string;
  /** A line under the title saying what population the rows are over. */
  note?: string;
}) {
  // Absent (a pre-#889 API) is not the same as empty — render nothing rather
  // than an authoritative-looking "no coverage" we can't actually vouch for.
  if (!scorecard) return null;

  const { covered, uncovered, unclassified_checks: unclassified } = scorecard;
  // "No checks at all" is narrower than "nothing covered": an asset whose only checks are
  // unclassified (custom SQL) has checks, they just aren't bucketed.
  const noChecksAtAll = covered.length === 0 && unclassified === 0;

  return (
    <Card
      title={title}
      size="small"
      styles={{ body: { paddingTop: 12 } }}
      data-testid="scorecard-panel"
    >
      {note && (
        <Typography.Paragraph type="secondary" style={{ fontSize: 12, marginBottom: 12 }}>
          {note}
        </Typography.Paragraph>
      )}
      {healthScore !== undefined && (
        <Flex align="baseline" gap={10} wrap style={{ marginBottom: 14 }}>
          <Typography.Text type="secondary">Asset health score</Typography.Text>
          {healthScore === null ? (
            // Nothing evaluated. 0 here would read as "everything failed".
            <Tag>No signal</Tag>
          ) : (
            <Typography.Text strong style={{ fontSize: 24 }} data-testid="asset-health-score">
              {healthScore}
            </Typography.Text>
          )}
          {healthScore !== null && scoreDelta != null && (
            <DeltaBadge
              delta={scoreDelta}
              unit=" pts"
              goodWhen="up"
              versus={`vs ${deltaDays} day${deltaDays === 1 ? '' : 's'} ago`}
            />
          )}
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
            Every check that evaluated in each suite&apos;s latest run, if it completed, including
            checks with no dimension.
          </Typography.Text>
        </Flex>
      )}
      {covered.length === 0 ? (
        <Empty
          image={Empty.PRESENTED_IMAGE_SIMPLE}
          description={
            noChecksAtAll
              ? `No checks on ${subject} yet — every dimension is uncovered.`
              : 'No checks here carry a dimension yet, so there is nothing to score.'
          }
        />
      ) : (
        <Space orientation="vertical" size={10} style={{ width: '100%' }}>
          {covered.map((row) => (
            <Flex key={row.dimension} align="center" gap={12}>
              <Tooltip title={DQ_DIMENSION_HELP[row.dimension as DqDimension]}>
                <Typography.Text style={{ width: 110 }}>
                  {DIMENSION_LABEL[row.dimension as DqDimension] ?? row.dimension}
                </Typography.Text>
              </Tooltip>
              {row.score === null ? (
                // Checks EXIST but none evaluated (all skip/error). Showing 0
                // here would read as "everything failed" — the opposite fact.
                <Tag>No signal</Tag>
              ) : (
                <Progress
                  aria-label={`${row.dimension} score`}
                  percent={row.score}
                  size="small"
                  strokeColor={scoreColour(row.score)}
                  format={(p) => <span style={{ color: 'var(--dq-ink)' }}>{p}%</span>}
                  style={{ flex: 1, marginBottom: 0 }}
                />
              )}
              <Tooltip
                title={
                  row.checks_evaluated < row.checks_total
                    ? `${row.checks_total - row.checks_evaluated} of ${row.checks_total} did not evaluate (not yet run, skipped, or errored) and are excluded from the score`
                    : undefined
                }
              >
                <Typography.Text type="secondary" style={{ whiteSpace: 'nowrap' }}>
                  {row.checks_passing}/{row.checks_total} passing
                </Typography.Text>
              </Tooltip>
            </Flex>
          ))}
        </Space>
      )}

      {/* Always shown when non-empty. Suppressing it when nothing is covered hid
          the list in the MAXIMALLY actionable state — and since every pre-ADR-0038
          asset has an empty `covered`, that was the default rendering. */}
      {uncovered.length > 0 && (
        <Alert
          type="info"
          showIcon
          style={{ marginTop: 14 }}
          title="Not covered"
          description={
            <Space size={[6, 6]} wrap>
              {uncovered.map((d) => (
                <DimensionTag key={d} dimension={d} />
              ))}
            </Space>
          }
        />
      )}

      {unclassified > 0 && (
        <Typography.Paragraph type="secondary" style={{ marginTop: 12, marginBottom: 0 }}>
          {unclassified} check{unclassified === 1 ? '' : 's'} {unclassified === 1 ? 'has' : 'have'}{' '}
          no dimension set, so {unclassified === 1 ? 'it is' : 'they are'} not in the rows above.
        </Typography.Paragraph>
      )}
    </Card>
  );
}
