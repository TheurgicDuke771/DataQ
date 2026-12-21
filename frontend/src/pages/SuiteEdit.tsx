import { usePageTitle } from '../hooks/usePageTitle';
import { namedPageTitle } from '../utils/pageTitle';
import { Button, Flex, Spin } from 'antd';
import { Card } from '../components/shared/Card';
import { useNavigate, useParams } from 'react-router-dom';

import { listConnections } from '../api/connections';
import { getSuite } from '../api/suites';
import { PageError } from '../components/feedback/PageError';
import { Page } from '../components/layout/Page';
import { SuiteForm } from '../components/suites/SuiteForm';
import { useAsyncData } from '../hooks/useAsyncData';
import { PageHeading } from '../components/layout/Headings';

/** Dedicated full-page edit-suite flow (ADR 0022 — replaces the edit drawer). */
export function SuiteEdit() {
  // Key the view by the id so a param-only navigation between two edit URLs
  // remounts → refetches + reseeds, rather than keeping the previous suite.
  const { suiteId } = useParams<{ suiteId: string }>();
  return <SuiteEditView key={suiteId} suiteId={suiteId} />;
}

function SuiteEditView({ suiteId }: { suiteId?: string }) {
  const navigate = useNavigate();
  const back = () => navigate(suiteId ? `/suites/${suiteId}` : '/suites');
  const { state } = useAsyncData(async () => {
    if (!suiteId) throw new Error('no suite');
    const [suite, connections] = await Promise.all([getSuite(suiteId), listConnections()]);
    return { suite, connections };
  });
  usePageTitle(state.status === 'ok' ? namedPageTitle(state.data.suite.name, 'Edit suite') : null);

  return (
    <Page width={'form'}>
      <Flex justify="space-between" align="center" gap={12} wrap>
        <PageHeading>
          {state.status === 'ok' ? `Edit “${state.data.suite.name}”` : 'Edit suite'}
        </PageHeading>
        <Button onClick={back}>Cancel</Button>
      </Flex>

      {state.status === 'loading' && <Spin description="Loading suite…" />}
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
          <SuiteForm
            suite={state.data.suite}
            connections={state.data.connections}
            onCancel={back}
            onSaved={back}
          />
        </Card>
      )}
    </Page>
  );
}
