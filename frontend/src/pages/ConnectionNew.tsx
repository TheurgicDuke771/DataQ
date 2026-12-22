import { RightOutlined } from '../components/shared/icons';
import { Button, Flex, Typography } from 'antd';
import { Card } from '../components/shared/Card';
import { useState } from 'react';
import { useNavigate } from 'react-router-dom';

import { CONNECTION_TYPE_LABELS, type ConnectionType } from '../api/connections';
import { Page } from '../components/layout/Page';
import { PickerCard } from '../components/layout/PickerCard';
import { ConnectionForm } from '../components/connections/ConnectionForm';
import {
  CONNECTION_BLURB,
  type SourceGroup,
  sourcesByCategory,
} from '../components/connections/connectionSources';
import { ConnectionTypeAvatar } from '../components/connections/connectionVisuals';
import { useFocusFallback } from '../hooks/useFocusFallback';
import { useStepFocus } from '../hooks/useStepFocus';
import { PageHeading } from '../components/layout/Headings';

/**
 * Dedicated full-page add-connection flow (GX-Cloud style): step 1 picks a source from the
 * categorized grid (Orchestration first — ADR 0022).
 */
export function ConnectionNew() {
  const navigate = useNavigate();
  const [type, setType] = useState<ConnectionType>();
  const { ref: headingRef, restore: restoreFocus } = useFocusFallback<HTMLHeadingElement>();
  useStepFocus(type ?? '', restoreFocus);

  return (
    <Page width={type ? 'form' : 'picker'}>
      <Flex justify="space-between" align="center" gap={12} wrap>
        <Flex vertical gap={2}>
          <PageHeading ref={headingRef} tabIndex={-1}>
            {type ? `New ${CONNECTION_TYPE_LABELS[type]} connection` : 'New connection'}
          </PageHeading>
          {!type && (
            <Typography.Text type="secondary">
              Select a source or orchestration provider to connect.
            </Typography.Text>
          )}
        </Flex>
        <Button onClick={() => (type ? setType(undefined) : navigate('/connections'))}>
          {type ? 'Back' : 'Cancel'}
        </Button>
      </Flex>

      {type ? (
        <Card size="small">
          <ConnectionForm
            type={type}
            onCancel={() => setType(undefined)}
            onSaved={() => navigate('/connections')}
          />
        </Card>
      ) : (
        <Flex vertical gap={28}>
          {sourcesByCategory().map((group) => (
            <SourceSection key={group.category} group={group} onPick={setType} />
          ))}
        </Flex>
      )}
    </Page>
  );
}

function SourceSection({
  group,
  onPick,
}: {
  group: SourceGroup;
  onPick: (type: ConnectionType) => void;
}) {
  return (
    <Flex vertical gap={6}>
      <Typography.Text
        type="secondary"
        strong
        style={{ fontSize: 12, letterSpacing: '0.05em', textTransform: 'uppercase' }}
      >
        {group.category}
      </Typography.Text>
      <Typography.Text type="secondary" style={{ maxWidth: 560 }}>
        {group.note}
      </Typography.Text>
      <div
        style={{
          display: 'grid',
          gridTemplateColumns: 'repeat(auto-fill, minmax(min(300px, 100%), 1fr))',
          gap: 14,
        }}
      >
        {group.types.map((type) => (
          <SourceCard key={type} type={type} onPick={onPick} />
        ))}
      </div>
    </Flex>
  );
}

function SourceCard({
  type,
  onPick,
}: {
  type: ConnectionType;
  onPick: (t: ConnectionType) => void;
}) {
  return (
    <PickerCard styles={{ body: { padding: 20 } }} onPick={() => onPick(type)}>
      {/* Vertical layout matching the Connections / Suites cards: avatar top-left,
          chevron affordance top-right, then name + blurb. */}
      <Flex vertical gap={14}>
        <Flex justify="space-between" align="flex-start">
          <span aria-hidden>
            <ConnectionTypeAvatar type={type} size={48} />
          </span>
          <RightOutlined aria-hidden style={{ color: '#bfbfbf', marginTop: 4 }} />
        </Flex>
        <Flex vertical gap={2} style={{ minWidth: 0 }}>
          <Typography.Text strong style={{ fontSize: 15 }}>
            {CONNECTION_TYPE_LABELS[type]}
          </Typography.Text>
          <Typography.Text type="secondary" className="dq-wrap" style={{ fontSize: 13 }}>
            {CONNECTION_BLURB[type]}
          </Typography.Text>
        </Flex>
      </Flex>
    </PickerCard>
  );
}
