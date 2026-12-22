import { usePageTitle } from '../hooks/usePageTitle';
import { namedPageTitle } from '../utils/pageTitle';
import { HistoryOutlined, LineChartOutlined } from '../components/shared/icons';
import { Alert, App, Button, Flex, Form, Input, Select, Spin, Switch, Typography } from 'antd';
import { Drawer } from '../components/shared/Drawer';
import { Card } from '../components/shared/Card';
import { useEffect, useState } from 'react';
import { useNavigate, useParams } from 'react-router-dom';

import { type ConnectionType, type DmfCapability, getConnection } from '../api/connections';
import {
  canManageSuite,
  canRunSuite,
  type Check,
  getCheck,
  getSuite,
  updateCheck,
  WITHHELD_VALUE,
} from '../api/suites';
import { FreshnessCadenceHint } from '../components/checks/FreshnessCadenceHint';
import { buildCheckPayload, configToForm } from '../components/checks/checkForm';
import {
  ConfigFieldItem,
  DimensionField,
  EngineField,
  SeverityThresholdFields,
} from '../components/checks/checkFormFields';
import { CheckHistoryDrawer } from '../components/checks/CheckHistoryDrawer';
import { CheckTrend } from '../components/checks/CheckTrend';
import { InheritanceNotice } from '../components/checks/InheritanceNotice';
import { ColumnProfilePanel } from '../components/checks/ColumnProfilePanel';
import { DryRunPreview } from '../components/checks/DryRunPreview';
import {
  configFieldsFor,
  effectiveEngineFor,
  EXPECTATION_BY_TYPE,
  expectationsByCategoryFor,
  fieldVisible,
  showEngineChoiceFor,
} from '../components/checks/expectationCatalog';
import { PageError } from '../components/feedback/PageError';
import { Page } from '../components/layout/Page';
import { TagPicker } from '../components/shared/TagPicker';
import { useAsyncAction } from '../hooks/useAsyncAction';
import { apiFieldError } from '../utils/fieldErrors';
import { useAsyncData } from '../hooks/useAsyncData';
import { PageHeading } from '../components/layout/Headings';

/** Dedicated full-page edit-check flow (ADR 0022 — replaces the edit drawer). */

/** Whether a config value (or the comma-separated text a list field shows) holds the marker
 *  a withheld value reads as. */
function holdsWithheld(value: unknown): boolean {
  if (Array.isArray(value)) return value.some(holdsWithheld);
  if (typeof value === 'string') {
    return (
      value === WITHHELD_VALUE || value.split(',').some((part) => part.trim() === WITHHELD_VALUE)
    );
  }
  return false;
}

export function CheckEdit() {
  const { suiteId, checkId } = useParams<{ suiteId: string; checkId: string }>();
  return <CheckEditView key={checkId} suiteId={suiteId} checkId={checkId} />;
}

function CheckEditView({ suiteId, checkId }: { suiteId?: string; checkId?: string }) {
  const navigate = useNavigate();
  const back = () => navigate(suiteId ? `/suites/${suiteId}` : '/suites');
  // Load the suite (target + datasource type) and the check together: the target drives the dry-run
  // preview, the connection type gates Custom SQL (ADR 0019), and the check seeds the form.
  const { state, reload } = useAsyncData(async () => {
    if (!suiteId || !checkId) throw new Error('no check');
    const suiteP = getSuite(suiteId);
    // Best-effort: a suite may be readable while its connection isn't (shared
    // suite). The connection only gates the Custom-SQL category.
    const connectionP = suiteP.then((s) => getConnection(s.connection_id)).catch(() => null);
    const [suite, check, connection] = await Promise.all([
      suiteP,
      getCheck(suiteId, checkId),
      connectionP,
    ]);
    return { suite, check, connection };
  });
  usePageTitle(state.status === 'ok' ? namedPageTitle(state.data.check.name, 'Edit check') : null);

  return (
    <Page width={'form'}>
      <Flex justify="space-between" align="center" gap={12} wrap>
        <PageHeading>
          {state.status === 'ok' ? `Edit “${state.data.check.name}”` : 'Edit check'}
        </PageHeading>
        <Button onClick={back}>Cancel</Button>
      </Flex>

      {state.status === 'loading' && <Spin description="Loading check…" />}
      {state.status === 'error' && (
        <PageError
          headingLevel={2}
          error={state.error}
          kind={state.kind}
          httpStatus={state.httpStatus}
          requestId={state.requestId}
        />
      )}
      {state.status === 'ok' && suiteId && (
        <Card size="small">
          <CheckEditForm
            suiteId={suiteId}
            check={state.data.check}
            target={state.data.suite.target}
            connectionType={state.data.connection?.type}
            dmfCapability={state.data.connection?.engine_capabilities?.dmf}
            refusedTypes={state.data.connection?.refused_expectation_types}
            // History's Restore action is edit-gated the same way the rest of
            // the suite's write actions are (Suites.tsx `canRun`).
            canRestore={canRunSuite(state.data.suite)}
            // Redacting a version destroys history: owner/admin only, as on the server.
            canRedact={canManageSuite(state.data.suite)}
            onRestored={reload}
            onCancel={back}
            onSaved={back}
          />
        </Card>
      )}
    </Page>
  );
}

function CheckEditForm({
  suiteId,
  check,
  target,
  connectionType,
  dmfCapability,
  refusedTypes = [],
  canRestore,
  canRedact,
  onRestored,
  onCancel,
  onSaved,
}: {
  suiteId: string;
  check: Check;
  target: Record<string, unknown> | null;
  connectionType?: ConnectionType;
  /** The connection's probed DMF capability (#1867) — `undefined` means never tested. */
  dmfCapability?: DmfCapability;
  /** Types the connection refuses because of where it points — hidden from the picker. */
  refusedTypes?: string[];
  /** Whether the caller may restore a version (#283) — passed straight through
   *  to `CheckHistoryDrawer`. */
  canRestore: boolean;
  canRedact: boolean;
  /** Refetches the suite/check/connection after a successful restore, so the
   *  form re-seeds from the restored (live) state. */
  onRestored: () => void;
  onCancel: () => void;
  onSaved: () => void;
}) {
  const { message } = App.useApp();
  const [form] = Form.useForm();
  const { run, loading: submitting } = useAsyncAction('Save failed');
  const [historyOpen, setHistoryOpen] = useState(false);
  const [trendOpen, setTrendOpen] = useState(false);
  const selectedType = Form.useWatch('expectation_type', form) as string | undefined;
  const column = Form.useWatch(['config', 'column'], form) as string | undefined;
  // Drives which conditional fields render (anomaly's `column`, #593 —
  // ConfigField.showWhen); see CheckNew's matching watch for the rationale.
  const configValues = Form.useWatch('config', form) as Record<string, unknown> | undefined;
  const engineChoice = Form.useWatch('engine', form) as string | undefined;
  const spec = selectedType ? EXPECTATION_BY_TYPE[selectedType] : undefined;
  // `kind` is immutable on update (a freshness check can't become an expectation),
  // so a monitor check locks its type — only its config + thresholds are editable.
  const isMonitor = check.kind !== 'expectation';
  // Comparison checks (ADR 0015) edit only name + thresholds here — the source/dataset config is
  // authored on the dedicated side-by-side page (recreate to re-shape; repointing stays an API
  // affair for now).
  const isComparison = check.kind === 'comparison';
  const showEngineChoice = showEngineChoiceFor(spec, connectionType);
  const effectiveEngine = effectiveEngineFor(spec, connectionType, engineChoice);

  // Seed from the loaded check once.
  useEffect(() => {
    form.setFieldsValue({
      name: check.name,
      expectation_type: check.expectation_type,
      engine: check.engine ?? 'gx',
      config: configToForm(EXPECTATION_BY_TYPE[check.expectation_type], check.config),
      // The STORED value, not the derived default (ADR 0038): an override must survive a re-open.
      dimension: check.dimension ?? undefined,
      warn_threshold: check.warn_threshold ?? undefined,
      fail_threshold: check.fail_threshold ?? undefined,
      critical_threshold: check.critical_threshold ?? undefined,
      enabled: check.enabled ?? true,
      tags: check.tags ?? [],
    });
  }, [check, form]);

  // Re-derives dimension + engine on a type switch, mirroring CheckNew's reset.
  const initialType = check.expectation_type;
  useEffect(() => {
    if (selectedType && selectedType !== initialType) {
      const nextSpec = EXPECTATION_BY_TYPE[selectedType];
      form.setFieldsValue({ dimension: nextSpec?.dimension, engine: nextSpec?.engine ?? 'gx' });
    }
  }, [selectedType, initialType, form]);

  const withheldColumns = check.redacted_columns ?? [];
  // Every config field the read withheld: a value set, a pattern, a bound of a sensitive column.
  const withheldFields = Object.keys(check.config ?? {}).filter((name) =>
    holdsWithheld(check.config?.[name]),
  );
  const onlyValueSet = withheldFields.length === 1 && withheldFields[0] === 'value_set';

  const onSubmit = async () => {
    let values: Record<string, unknown>;
    try {
      values = await form.validateFields();
    } catch {
      return; // inline validation errors
    }
    await run(async () => {
      // `kind` is immutable on update — omit it from the PATCH (don't rely on the backend silently
      // ignoring an extra field).
      const update = isComparison
        ? {
            name: values.name as string,
            dimension: (values.dimension as string | undefined) ?? null,
            warn_threshold:
              typeof values.warn_threshold === 'number' ? values.warn_threshold : null,
            fail_threshold:
              typeof values.fail_threshold === 'number' ? values.fail_threshold : null,
            critical_threshold:
              typeof values.critical_threshold === 'number' ? values.critical_threshold : null,
          }
        : (() => {
            const u: Partial<ReturnType<typeof buildCheckPayload>> = buildCheckPayload(
              values,
              values.expectation_type === check.expectation_type ? check.config : undefined,
            );
            delete u.kind;
            // Withheld values left as loaded: the config is not sent, so the stored values stay.
            // Changing anything else in the config needs the withheld values re-entered.
            if (
              withheldFields.length > 0 &&
              withheldFields.every((name) => !form.isFieldTouched(['config', name]))
            ) {
              const configTouched =
                values.expectation_type !== check.expectation_type ||
                (spec?.fields ?? []).some((f) => form.isFieldTouched(['config', f.name]));
              if (!configTouched) delete u.config;
            }
            return u;
          })();
      const stillWithheld = withheldFields.filter((name) => holdsWithheld(update.config?.[name]));
      if (stillWithheld.length > 0) {
        form.setFields(
          stillWithheld.map((name) => ({
            name: ['config', name],
            errors: [
              name === 'value_set'
                ? 'These values are withheld. Enter the full list of accepted values to change this check.'
                : 'This value is withheld. Enter the real value to change this check.',
            ],
          })),
        );
        return;
      }
      // Same rule for tags: sent only when this page changed them.
      const tags = (values.tags as string[] | undefined) ?? [];
      const tagsChanged = tags.join('\u0000') !== (check.tags ?? []).join('\u0000');
      try {
        await updateCheck(suiteId, check.id, {
          ...update,
          // Only when the switch was moved on this page. Sending the value loaded at page
          // open would undo a disable someone made elsewhere in the meantime.
          ...(typeof values.enabled === 'boolean' && values.enabled !== (check.enabled ?? true)
            ? { enabled: values.enabled }
            : {}),
          ...(tagsChanged ? { tags } : {}),
        });
      } catch (err) {
        // The backend names the field it refused on (e.g. the sampling to row-count conflict, #1333
        // F5).
        const api = apiFieldError(err);
        const field = api?.detail.field;
        if (api && typeof field === 'string') {
          if (form.getFieldInstance(field)) {
            form.setFields([{ name: field, errors: [api.message] }]);
          } else {
            // No matching input to attach to — surface it rather than silently no-op.
            message.error(api.message);
          }
          return;
        }
        throw err;
      }
      message.success(`${values.name as string}: saved`);
      onSaved();
    });
  };

  const { run: runResume, loading: resuming } = useAsyncAction('Could not change the check');
  const onResume = () => {
    // Resuming saves nothing else and leaves the page, so it must not drop edits in the form.
    if (form.isFieldsTouched()) {
      message.warning('Save or discard your changes to this check first.');
      return;
    }
    void runResume(async () => {
      // The flag is server-owned and never returned; sending it hands the check back.
      await updateCheck(suiteId, check.id, {
        config: { ...check.config, inherit_coverage_settings: true },
      });
      message.success(`${check.name}: following the coverage settings`);
      onSaved();
    });
  };

  return (
    <>
      <InheritanceNotice check={check} resuming={resuming} onResume={onResume} />
      {withheldFields.length > 0 && (
        <Alert
          type="info"
          showIcon
          style={{ marginBottom: 16 }}
          title={onlyValueSet ? 'Accepted values withheld' : 'Values withheld'}
          description={
            onlyValueSet
              ? `${withheldColumns.join(', ')} is classified as sensitive, so its values are not shown. The check still runs with them, and saving keeps them unless you replace the whole list.`
              : `${withheldColumns.join(', ') || 'This column'} is classified as sensitive, so ${withheldFields.join(', ')} ${withheldFields.length === 1 ? 'is' : 'are'} not shown. The check still runs with the real values, and saving keeps them unless you enter new ones.`
          }
        />
      )}
      <Form form={form} layout="vertical" onFinish={onSubmit}>
        <Form.Item name="name" label="Name" rules={[{ required: true }]}>
          <Input placeholder="e.g. order_id not null" />
        </Form.Item>
        <Form.Item
          name="tags"
          label="Tags (optional)"
          extra="Workspace labels — pick existing ones or type a new name."
        >
          <TagPicker />
        </Form.Item>
        <Form.Item
          name="expectation_type"
          label={isMonitor ? 'Monitor' : 'Expectation'}
          rules={[{ required: true }]}
          extra={
            isMonitor ? 'A monitor’s kind is fixed — recreate the check to change it.' : undefined
          }
        >
          <Select
            placeholder="Select an expectation"
            // A monitor's kind is immutable, so lock the type for monitor checks.
            disabled={isMonitor}
            virtual={false}
            // Grouped by category (antd optgroups).
            options={expectationsByCategoryFor(
              connectionType,
              check.expectation_type,
              refusedTypes,
            ).map((g) => ({
              label: g.category,
              options: g.specs.map((e) => ({ value: e.type, label: e.label })),
            }))}
          />
        </Form.Item>

        {spec && (
          <>
            <Typography.Paragraph type="secondary" style={{ marginTop: -8 }}>
              {spec.description}
            </Typography.Paragraph>
            {showEngineChoice && <EngineField dmfCapability={dmfCapability} />}
            {configFieldsFor(spec, connectionType)
              .filter((field) => fieldVisible(field, configValues))
              .map((field) => (
                <ConfigFieldItem
                  key={field.name}
                  field={field}
                  connectionType={connectionType}
                  configValues={configValues}
                  dmfCapability={dmfCapability}
                  columnSource={suiteId ? { suiteId, target } : undefined}
                />
              ))}
            <DimensionField spec={spec} />
          </>
        )}

        {!spec?.noThresholds && <SeverityThresholdFields monitor={spec?.thresholds} />}
        {suiteId && spec?.kind === 'freshness' && <FreshnessCadenceHint suiteId={suiteId} />}

        {!isComparison && (
          <Form.Item>
            <ColumnProfilePanel suiteId={suiteId} target={target} column={column} />
          </Form.Item>
        )}
        {!spec?.kind && effectiveEngine !== 'dqx' && (
          <Form.Item>
            <DryRunPreview
              suiteId={suiteId}
              expectationType={selectedType}
              target={target}
              form={form}
            />
          </Form.Item>
        )}

        <Form.Item
          label="Enabled"
          name="enabled"
          valuePropName="checked"
          extra="Switched off, the check is kept with its results and history but runs skip it."
        >
          <Switch aria-label="Enabled" />
        </Form.Item>

        <Flex justify="space-between" align="center" gap={8} wrap>
          <Flex gap={8}>
            <Button icon={<HistoryOutlined />} onClick={() => setHistoryOpen(true)}>
              History
            </Button>
            <Button icon={<LineChartOutlined />} onClick={() => setTrendOpen(true)}>
              Trend
            </Button>
          </Flex>
          <Flex gap={8}>
            <Button onClick={onCancel}>Cancel</Button>
            <Button type="primary" htmlType="submit" loading={submitting}>
              Save
            </Button>
          </Flex>
        </Flex>
      </Form>

      <CheckHistoryDrawer
        open={historyOpen}
        suiteId={suiteId}
        check={check}
        canRestore={canRestore}
        canRedact={canRedact}
        onRestored={onRestored}
        onClose={() => setHistoryOpen(false)}
      />

      {/* Metric trend (#594) — linked from the check editor as well as run-detail,
          so a user chasing a threshold/anomaly question doesn't have to find a
          past run first. `CheckTrend` is a static import above (same as
          RunDetail's), so recharts loads with THIS PAGE's route chunk, not on
          drawer open — the ADR 0022 lazy boundary is the route, not this
          drawer. Gating the render on `trendOpen` only defers mounting
          `CheckTrend` (and its history/baseline fetches) until the drawer is
          actually opened. */}
      <Drawer
        title={`${check.name} — trend`}
        open={trendOpen}
        onClose={() => setTrendOpen(false)}
        size={520}
      >
        {trendOpen && (
          <CheckTrend
            suiteId={suiteId}
            check={check}
            onAttached={(entryId) => {
              const current = form.getFieldValue(['config', 'seasonal_periods']) as unknown;
              const ids = Array.isArray(current) ? (current as string[]) : [];
              if (!ids.includes(entryId)) {
                form.setFieldValue(['config', 'seasonal_periods'], [...ids, entryId]);
              }
            }}
          />
        )}
      </Drawer>
    </>
  );
}
