import { usePageTitle } from '../hooks/usePageTitle';
import { namedPageTitle } from '../utils/pageTitle';
import { HistoryOutlined } from '../components/shared/icons';
import { Button, Flex, Spin } from 'antd';
import { Card } from '../components/shared/Card';
import { useState } from 'react';
import { useNavigate, useParams } from 'react-router-dom';

import { CONNECTION_TYPE_LABELS, getConnection } from '../api/connections';
import { PageError } from '../components/feedback/PageError';
import { Page } from '../components/layout/Page';
import { ConnectionForm } from '../components/connections/ConnectionForm';
import { ConnectionHistoryDrawer } from '../components/connections/ConnectionHistoryDrawer';
import { useAsyncData } from '../hooks/useAsyncData';
import { PageHeading } from '../components/layout/Headings';

/** Dedicated full-page edit-connection flow (ADR 0022 — replaces the edit drawer). */
export function ConnectionEdit() {
  // Key the view by the id so a param-only navigation between two edit URLs (no unmount under
  // react-router) remounts → refetches + reseeds.
  const { connectionId } = useParams<{ connectionId: string }>();
  return <ConnectionEditView key={connectionId} connectionId={connectionId} />;
}

function ConnectionEditView({ connectionId }: { connectionId?: string }) {
  const navigate = useNavigate();
  const [historyOpen, setHistoryOpen] = useState(false);
  const { state } = useAsyncData(() => {
    if (!connectionId) throw new Error('no connection');
    return getConnection(connectionId);
  });
  usePageTitle(state.status === 'ok' ? namedPageTitle(state.data.name, 'Edit connection') : null);

  return (
    <Page width={'form'}>
      <Flex justify="space-between" align="center" gap={12} wrap>
        <PageHeading>
          {state.status === 'ok'
            ? `Edit ${CONNECTION_TYPE_LABELS[state.data.type]} connection`
            : 'Edit connection'}
        </PageHeading>
        <Flex gap={8}>
          {state.status === 'ok' && (
            <Button icon={<HistoryOutlined />} onClick={() => setHistoryOpen(true)}>
              History
            </Button>
          )}
          <Button onClick={() => navigate('/connections')}>Cancel</Button>
        </Flex>
      </Flex>

      {state.status === 'loading' && <Spin description="Loading connection…" />}
      {state.status === 'error' && (
        <PageError
          headingLevel={2}
          error={state.error}
          kind={state.kind}
          httpStatus={state.httpStatus}
          requestId={state.requestId}
        />
      )}
      {state.status === 'ok' && (
        <Card size="small">
          <ConnectionForm
            type={state.data.type}
            connection={state.data}
            onCancel={() => navigate('/connections')}
            onSaved={() => navigate('/connections')}
          />
        </Card>
      )}

      <ConnectionHistoryDrawer
        open={historyOpen}
        connection={state.status === 'ok' ? state.data : null}
        onClose={() => setHistoryOpen(false)}
      />
    </Page>
  );
}
