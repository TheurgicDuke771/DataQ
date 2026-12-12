import { App, Alert, Button, Card, Flex, Input, Select, Spin, Switch, Tag, Typography } from 'antd';
import { useEffect, useRef, useState } from 'react';
import { Link } from 'react-router-dom';

import {
  type AlertOn,
  getNotifications,
  putNotifications,
  type SuiteNotification,
  type SuiteNotificationUpdate,
  type SuiteOwnDelivery,
} from '../../api/notifications';
import {
  type LegacyDestination,
  linkSuiteChannel,
  listChannels,
  listSuiteChannels,
  type NotificationChannel,
  promoteSuiteDestination,
  unlinkSuiteChannel,
} from '../../api/notificationChannels';
import { useIsWorkspaceAdmin } from '../../auth/useMe';
import { useAsyncAction } from '../../hooks/useAsyncAction';
import { useAsyncData } from '../../hooks/useAsyncData';
import { useFocusFallback } from '../../hooks/useFocusFallback';
import { errorMessage, fetchFailure } from '../../utils/errors';
import { DeliveryState } from '../notifications/DeliveryState';
import { Modal } from '../shared/Modal';

const ALERT_ON_OPTIONS: { value: AlertOn; label: string }[] = [
  { value: 'fail', label: 'On fail / critical' },
  { value: 'warn', label: 'On warn and worse' },
  { value: 'always', label: 'Always (every run)' },
];

/**
 * Suite-detail panel for per-suite alerting (W6, fronts `notification_service`; Slack + email per-
 * suite added in #633).
 */
export function NotificationsPanel({
  suiteId,
  canManage,
}: {
  suiteId: string;
  canManage: boolean;
}) {
  const { state, reload } = useAsyncData(() => getNotifications(suiteId));
  // Bumped when a promote links a new channel, so the picker refetches the linked set.
  const [channelsEpoch, setChannelsEpoch] = useState(0);
  const legacy =
    state.status === 'ok' &&
    (state.data.has_webhook || state.data.has_slack_webhook || !!state.data.email_recipients);
  const [promoting, setPromoting] = useState<{ destination: LegacyDestination; label: string }>();
  const [promoteOpen, setPromoteOpen] = useState(false);
  const [opens, setOpens] = useState(0);
  // A promote removes the row (often the whole card) its button sat in.
  const { ref: fallbackRef, restore: restoreFocus } = useFocusFallback();
  const refocusAfterReload = useRef(false);
  useEffect(() => {
    if (refocusAfterReload.current) {
      refocusAfterReload.current = false;
      restoreFocus();
    }
  }, [state, restoreFocus]);

  return (
    <Flex vertical gap={16} ref={fallbackRef} tabIndex={-1} role="group" aria-label="Alerting">
      <Card
        size="small"
        title={
          <Flex vertical gap={2}>
            <Typography.Text strong>Alerting</Typography.Text>
            <Typography.Text type="secondary" style={{ fontSize: 12, fontWeight: 400 }}>
              Whether this suite alerts, on what, and to which of the channels an admin configured.
            </Typography.Text>
          </Flex>
        }
      >
        {state.status === 'loading' ? (
          <Spin description="Loading notifications…" />
        ) : state.status === 'error' ? (
          <Alert
            type="error"
            showIcon
            title="Failed to load notifications"
            description={state.error}
          />
        ) : (
          <Flex vertical gap={16}>
            <NotificationsForm
              // Remount on a config change so the form re-seeds from the loaded values (render-
              // phase reset, no setState-in-effect); an unchanged reload keeps the same key.
              key={`${state.data.enabled}:${state.data.alert_on}`}
              suiteId={suiteId}
              canManage={canManage}
              initialEnabled={state.data.enabled}
              initialAlertOn={state.data.alert_on}
              onChanged={reload}
            />
            <ChannelPicker key={channelsEpoch} suiteId={suiteId} canManage={canManage} />
            <OwnDeliveryFailures deliveries={state.data.deliveries} />
          </Flex>
        )}
      </Card>
      {legacy && state.status === 'ok' && (
        <LegacyDestinations
          suiteId={suiteId}
          canManage={canManage}
          config={state.data}
          onChanged={reload}
          onPromote={(destination, label) => {
            setPromoting({ destination, label });
            setOpens((n) => n + 1);
            setPromoteOpen(true);
          }}
        />
      )}
      {promoting && (
        <PromoteModal
          key={opens}
          open={promoteOpen}
          suiteId={suiteId}
          destination={promoting.destination}
          label={promoting.label}
          onClose={() => setPromoteOpen(false)}
          afterClose={() => {
            setPromoting(undefined);
            restoreFocus();
          }}
          onChanged={() => {
            setChannelsEpoch((n) => n + 1);
            refocusAfterReload.current = true;
            reload();
          }}
        />
      )}
    </Flex>
  );
}

/**
 * Reusable-channel linking (#1761, admin-managed destinations from Settings → Notifications).
 * Coexists with the legacy per-suite webhook above rather than replacing it — both paths deliver
 * independently server-side.
 */
function ChannelPicker({ suiteId, canManage }: { suiteId: string; canManage: boolean }) {
  const linked = useAsyncData(() => listSuiteChannels(suiteId));

  return (
    <Flex vertical gap={4}>
      <Typography.Text type="secondary">Channels</Typography.Text>
      {canManage ? (
        // `ManagedChannelPicker` mounts synchronously off `canManage` (not gated on
        // `linked` resolving), so its OWN listChannels fetch starts in parallel with
        // `linked`'s — the pre-#1879 parallelism, preserved for the users who actually
        // exercise this picker.
        <ManagedChannelPicker suiteId={suiteId} linked={linked} />
      ) : (
        <>
          {linked.state.status === 'loading' && <Spin description="Loading channels…" />}
          {linked.state.status === 'error' && (
            <Alert
              type="error"
              showIcon
              title="Failed to load linked channels"
              description={linked.state.error}
            />
          )}
          {linked.state.status === 'ok' &&
            (linked.state.data.length === 0 ? (
              <Typography.Text type="secondary">No channels linked.</Typography.Text>
            ) : (
              <Flex gap={4} wrap>
                {linked.state.data.map((c) => (
                  <Tag key={c.id}>{c.name}</Tag>
                ))}
              </Flex>
            ))}
        </>
      )}
      {linked.state.status === 'ok' &&
        linked.state.data
          .filter((c) => c.delivery?.state === 'failed')
          .map((c) => (
            <Flex key={c.id} gap={4} align="start">
              <Typography.Text strong>{c.name}</Typography.Text>
              <DeliveryState delivery={c.delivery} />
            </Flex>
          ))}
      <Typography.Text type="secondary" style={{ fontSize: 12 }}>
        Channels are created once by a workspace admin under{' '}
        <Link to="/admin/settings">Settings → Notification channels</Link> and linked here. A suite
        with none linked still alerts through the workspace defaults.
      </Typography.Text>
    </Flex>
  );
}

const OWN_LABELS: Record<SuiteOwnDelivery['channel_type'], string> = {
  teams: 'Teams webhook',
  slack: 'Slack webhook',
  email: 'Email recipients',
};

/** The suite's own Teams/Slack/email destinations whose last delivery failed, named in text. A
 *  linked channel's failure shows beside the channel instead. */
function OwnDeliveryFailures({ deliveries }: { deliveries: SuiteOwnDelivery[] | undefined }) {
  const failed = (deliveries ?? []).filter((d) => d.delivery.state === 'failed');
  if (failed.length === 0) return null;
  return (
    <Flex vertical gap={8}>
      {failed.map((d) => (
        <Flex key={d.channel_type} gap={4} align="start">
          <Typography.Text strong>
            {OWN_LABELS[d.channel_type]}{' '}
            {d.source === 'suite' ? '(this suite)' : '(workspace default)'}
          </Typography.Text>
          <DeliveryState delivery={d.delivery} />
        </Flex>
      ))}
    </Flex>
  );
}

/** The editable multi-select — mounted only for a `canManage` caller (#1879), so its
 *  `listChannels` fetch (the full workspace list, needed for the option set) never
 *  runs for a viewer. Takes `linked`'s async state as a prop rather than re-fetching,
 *  so the two GETs still fire in parallel (mounting this component on `canManage`
 *  alone, not on `linked` having already resolved, is what keeps them concurrent —
 *  see the #1879-review follow-up that caught the sequential-fetch regression in an
 *  earlier version of this fix). */
function ManagedChannelPicker({
  suiteId,
  linked,
}: {
  suiteId: string;
  linked: ReturnType<typeof useAsyncData<NotificationChannel[]>>;
}) {
  const all = useAsyncData(listChannels);

  if (all.state.status === 'loading' || linked.state.status === 'loading') {
    return <Spin description="Loading channels…" />;
  }
  if (all.state.status === 'error') {
    return (
      <Alert type="error" showIcon title="Failed to load channels" description={all.state.error} />
    );
  }
  if (linked.state.status === 'error') {
    return (
      <Alert
        type="error"
        showIcon
        title="Failed to load linked channels"
        description={linked.state.error}
      />
    );
  }
  return (
    <ChannelPickerBody
      // Remount when the linked set actually changes underneath us (render-
      // phase reset, no setState-in-effect) — a same-set reload keeps the key.
      key={linked.state.data
        .map((c) => c.id)
        .sort()
        .join(',')}
      suiteId={suiteId}
      allChannels={all.state.data}
      initialLinked={linked.state.data}
      onResync={linked.reload}
    />
  );
}

function ChannelPickerBody({
  suiteId,
  allChannels,
  initialLinked,
  onResync,
}: {
  suiteId: string;
  allChannels: NotificationChannel[];
  initialLinked: NotificationChannel[];
  onResync: () => void;
}) {
  const { message } = App.useApp();
  const [selected, setSelected] = useState<string[]>(initialLinked.map((c) => c.id));
  const [saving, setSaving] = useState(false);

  const onChange = async (nextIds: string[]) => {
    const added = nextIds.filter((id) => !selected.includes(id));
    const removed = selected.filter((id) => !nextIds.includes(id));
    setSelected(nextIds); // optimistic — diffed against the prior selection, not blown away/recreated
    setSaving(true);
    try {
      await Promise.all([
        ...added.map((id) => linkSuiteChannel(suiteId, id)),
        ...removed.map((id) => unlinkSuiteChannel(suiteId, id)),
      ]);
    } catch (err) {
      message.error(`Failed to update linked channels: ${errorMessage(err)}`);
      onResync(); // resync the checked set to whatever actually landed server-side
    } finally {
      setSaving(false);
    }
  };

  return (
    <Select
      mode="multiple"
      value={selected}
      onChange={(v) => void onChange(v)}
      disabled={saving}
      loading={saving}
      style={{ width: '100%' }}
      placeholder="No channels linked"
      aria-label="Linked channels"
      options={allChannels.map((c) => ({ value: c.id, label: `${c.name} (${c.type})` }))}
    />
  );
}

/** Shown only while a suite still carries a per-suite webhook or recipient list from
 *  before channels existed. Nothing here can be SET — an editor can only clear it; an
 *  admin can also promote it to a channel, which keeps the destination (#1762). */
function LegacyDestinations({
  suiteId,
  canManage,
  config,
  onChanged,
  onPromote,
}: {
  suiteId: string;
  canManage: boolean;
  config: SuiteNotification;
  onChanged: () => void;
  onPromote: (destination: LegacyDestination, label: string) => void;
}) {
  const isAdmin = useIsWorkspaceAdmin();
  const { run, loading } = useAsyncAction('Could not clear the destination');
  // Clearing sends the loaded (server-known) enabled/alert_on so it never persists an
  // unsaved edit from the form above (#639 review).
  const clear = (extra: Partial<SuiteNotificationUpdate>) => () =>
    void run(async () => {
      await putNotifications(suiteId, {
        enabled: config.enabled,
        alert_on: config.alert_on,
        ...extra,
      });
      onChanged();
    });
  const rows: {
    destination: LegacyDestination;
    label: string;
    set: boolean;
    extra: Partial<SuiteNotificationUpdate>;
  }[] = [
    {
      destination: 'teams',
      label: 'Teams webhook',
      set: config.has_webhook,
      extra: { webhook: '' },
    },
    {
      destination: 'slack',
      label: 'Slack webhook',
      set: config.has_slack_webhook,
      extra: { slack_webhook: '' },
    },
    {
      destination: 'email',
      label: `Email recipients${config.email_recipients ? ` (${config.email_recipients})` : ''}`,
      set: !!config.email_recipients,
      extra: { email_recipients: '' },
    },
  ];
  return (
    <Card
      size="small"
      title={
        <Flex vertical gap={2}>
          <Typography.Text strong>Legacy inline destinations</Typography.Text>
          <Typography.Text type="secondary" style={{ fontSize: 12, fontWeight: 400 }}>
            Set on this suite before channels existed.{' '}
            {isAdmin
              ? 'Promote it to a channel to keep the destination and reuse it on other suites.'
              : 'A workspace admin can promote it to a channel; clearing it removes the destination.'}
          </Typography.Text>
        </Flex>
      }
    >
      <Flex vertical gap={8}>
        {rows
          .filter((r) => r.set)
          .map((r) => (
            <Flex key={r.label} align="center" gap={8} wrap>
              <Tag color="warning">{r.label}</Tag>
              {isAdmin && (
                <Button
                  size="small"
                  type="primary"
                  disabled={loading}
                  aria-label={`Promote to channel: ${r.label}`}
                  onClick={() => onPromote(r.destination, r.label)}
                >
                  Promote to channel
                </Button>
              )}
              {canManage && (
                <Button
                  size="small"
                  loading={loading}
                  aria-label={`Clear ${r.label}`}
                  onClick={clear(r.extra)}
                >
                  Clear
                </Button>
              )}
            </Flex>
          ))}
      </Flex>
    </Card>
  );
}

function PromoteModal({
  open,
  suiteId,
  destination,
  label,
  onClose,
  afterClose,
  onChanged,
}: {
  open: boolean;
  afterClose: () => void;
  suiteId: string;
  destination: LegacyDestination;
  label: string;
  onClose: () => void;
  /** Reload after a promote, or after one refused because the suite changed. */
  onChanged: () => void;
}) {
  const { message } = App.useApp();
  const [name, setName] = useState('');
  const { run, loading } = useAsyncAction('Could not promote the destination');
  const trimmed = name.trim();

  const onOk = () => {
    if (loading) return; // Enter held down, or pressed again before the first call returns
    void run(async () => {
      let result;
      try {
        result = await promoteSuiteDestination(suiteId, destination, trimmed);
      } catch (err) {
        // 409: the legacy value changed underneath (another admin promoted or cleared it), or
        // its webhook secret is gone. Close and reload, so the card shows the suite's current
        // state beside the error instead of offering an action that can no longer succeed.
        if (fetchFailure(err).status === 409) {
          onClose();
          onChanged();
        }
        throw err;
      }
      if (result.workspace_default_now_applies) {
        message.warning(
          `Promoted to "${result.channel.name}". A workspace default is configured for ` +
            'this destination, so this suite alerts it as well as the channel.',
          8,
        );
      } else {
        message.success(`Promoted to "${result.channel.name}"`);
      }
      onClose();
      onChanged();
    });
  };

  return (
    <Modal
      open={open}
      afterClose={afterClose}
      destroyOnHidden
      title="Promote to channel"
      okText="Promote"
      okButtonProps={{ disabled: !trimmed }}
      confirmLoading={loading}
      onOk={onOk}
      onCancel={onClose}
    >
      <Flex vertical gap={12}>
        <Typography.Text>
          Creates a workspace channel from this suite&apos;s {label.toLowerCase()}, links it to this
          suite and removes the inline value. Alerts keep going to the same place.
        </Typography.Text>
        <Input
          autoFocus
          aria-label="Channel name"
          placeholder="Channel name"
          maxLength={128}
          value={name}
          onChange={(e) => setName(e.target.value)}
          onPressEnter={() => trimmed && onOk()}
        />
        <Typography.Text type="secondary" style={{ fontSize: 12 }}>
          If another suite holds the same destination, link this channel there and clear that
          suite&apos;s inline value instead of promoting it again.
        </Typography.Text>
      </Flex>
    </Modal>
  );
}

function NotificationsForm({
  suiteId,
  canManage,
  initialEnabled,
  initialAlertOn,
  onChanged,
}: {
  suiteId: string;
  canManage: boolean;
  initialEnabled: boolean;
  initialAlertOn: AlertOn;
  onChanged: () => void;
}) {
  const { message } = App.useApp();
  const [enabled, setEnabled] = useState(initialEnabled);
  const [alertOn, setAlertOn] = useState<AlertOn>(initialAlertOn);
  const { run, loading: saving } = useAsyncAction('Save failed');

  const onSave = () =>
    void run(async () => {
      await putNotifications(suiteId, { enabled, alert_on: alertOn });
      message.success('Notifications saved');
      onChanged();
    });

  return (
    <Flex vertical gap={16}>
      <Flex align="center" gap={12}>
        <Switch
          checked={enabled}
          disabled={!canManage}
          onChange={setEnabled}
          aria-label="Enable notifications"
        />
        <Typography.Text>Send alerts for this suite</Typography.Text>
      </Flex>

      <Flex vertical gap={4}>
        <Typography.Text type="secondary">Alert threshold</Typography.Text>
        <Select<AlertOn>
          value={alertOn}
          onChange={setAlertOn}
          disabled={!canManage || !enabled}
          options={ALERT_ON_OPTIONS}
          style={{ maxWidth: 280 }}
          aria-label="Alert threshold"
        />
      </Flex>

      {canManage && (
        <Button
          type="primary"
          loading={saving}
          onClick={onSave}
          style={{ alignSelf: 'flex-start' }}
        >
          Save
        </Button>
      )}
    </Flex>
  );
}
