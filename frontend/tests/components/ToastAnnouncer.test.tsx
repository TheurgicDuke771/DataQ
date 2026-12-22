import { act, render, screen, waitFor } from '@testing-library/react';
import { App as AntApp } from 'antd';
import { describe, expect, it } from 'vitest';

import { pageFocusMoving } from '../../src/components/shared/pageFocus';
import { ToastAnnouncer } from '../../src/components/shared/ToastAnnouncer';

function Toasts() {
  const { message, notification } = AntApp.useApp();
  return (
    <>
      <button onClick={() => void message.success('Check saved')}>save</button>
      <button onClick={() => void message.error('Could not save: name is taken')}>fail</button>
      <button onClick={() => notification.warning({ title: 'Delivery failed' })}>warn</button>
    </>
  );
}

function setup() {
  render(
    <AntApp>
      <Toasts />
      <ToastAnnouncer />
    </AntApp>,
  );
  const region = (live: string) => {
    const el = document.querySelector<HTMLElement>(`.dq-announcer[aria-live="${live}"]`);
    if (!el) throw new Error(`no ${live} region`);
    return el;
  };
  return { polite: region('polite'), urgent: region('assertive') };
}

describe('ToastAnnouncer', () => {
  it('says a success toast through the polite region that was there from the start', async () => {
    const { polite, urgent } = setup();
    expect(polite).toHaveTextContent('');
    act(() => screen.getByText('save').click());
    await waitFor(() => expect(polite).toHaveTextContent('Check saved'));
    expect(urgent).toHaveTextContent('');
  });

  it('says an error toast through the assertive region', async () => {
    const { polite, urgent } = setup();
    act(() => screen.getByText('fail').click());
    await waitFor(() => expect(urgent).toHaveTextContent('Could not save: name is taken'));
    expect(polite).toHaveTextContent('');
  });

  it('says a warning notification through the assertive region', async () => {
    const { polite, urgent } = setup();
    act(() => screen.getByText('warn').click());
    await waitFor(() => expect(urgent).toHaveTextContent('Delivery failed'));
    expect(polite).toHaveTextContent('');
  });

  it('says a toast raised as the page changes once focus has moved to the new page', async () => {
    const { polite } = setup();
    const landed = pageFocusMoving();
    act(() => screen.getByText('save').click());
    await waitFor(() => expect(document.querySelector('.ant-message-notice')).not.toBeNull());
    await new Promise((resolve) => setTimeout(resolve, 300));
    expect(polite).toHaveTextContent('');
    landed();
    await waitFor(() => expect(polite).toHaveTextContent('Check saved'));
  });

  it('takes the alert role off the toast, so it is said once', async () => {
    setup();
    act(() => screen.getByText('save').click());
    const notice = await waitFor(() => {
      const el = document.querySelector('.ant-message-notice');
      if (!el) throw new Error('no toast yet');
      return el;
    });
    await waitFor(() => expect(notice).toHaveAttribute('role', 'none'));
    expect(
      screen.queryAllByRole('alert').filter((el) => el.textContent?.includes('Check saved')),
    ).toEqual([]);
  });

  it('says a toast once when its list and the toast arrive in the same batch', async () => {
    const { polite } = setup();
    const said: string[] = [];
    new MutationObserver(() => {
      if (polite.textContent) said.push(polite.textContent);
    }).observe(polite, { childList: true, characterData: true, subtree: true });
    act(() => {
      // antd adds its message list and then the toast inside it, before any observer runs.
      const list = document.createElement('div');
      document.body.append(list);
      const notice = document.createElement('div');
      notice.className = 'ant-message-notice';
      notice.textContent = 'Saved for this table';
      list.append(notice);
    });
    await waitFor(() => expect(polite).toHaveTextContent('Saved for this table'));
    await new Promise((resolve) => setTimeout(resolve, 120));
    expect(said).toEqual(['Saved for this table']);
  });
});
