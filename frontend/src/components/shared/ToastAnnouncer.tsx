import { useEffect, useRef } from 'react';

import { afterPageFocus } from './pageFocus';

const NOTICE = '.ant-message-notice, .ant-notification-notice';
const URGENT =
  '.ant-message-error, .ant-message-warning, .ant-notification-notice-error, .ant-notification-notice-warning';

/**
 * Says every toast (antd `message` and `notification`) through live regions that are in the page
 * from the first render. antd inserts each toast as a new `role="alert"`, which Orca does not
 * read; a region whose text changes, every reader does. The toast stops being an alert, so the
 * readers that do read one don't say it twice. The regions have no role of their own: they add
 * no alert or status to the page. A toast raised as the page changes is said once focus has
 * moved to the new page, so the reader says the page's name and then the toast.
 */
export function ToastAnnouncer() {
  const polite = useRef<HTMLDivElement>(null);
  const assertive = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const timers = new Set<ReturnType<typeof setTimeout>>();
    const pending = new Set<() => void>();
    // antd adds its list and then the toast inside it in one batch: both records reach the toast.
    const said = new WeakSet<Element>();
    const announce = (notice: Element) => {
      const text = notice.textContent?.trim();
      // A message marks its type inside the notice; a notification on the notice itself.
      const urgent = notice.matches(URGENT) || notice.querySelector(URGENT);
      const region = urgent ? assertive.current : polite.current;
      if (!text || !region || said.has(notice)) return;
      said.add(notice);
      if (notice.getAttribute('role') === 'alert') notice.setAttribute('role', 'none');
      // Emptied first, so the same message twice in a row is said twice.
      region.textContent = '';
      const timer = setTimeout(() => {
        timers.delete(timer);
        let said = false;
        const cancel = afterPageFocus(() => {
          said = true;
          region.textContent = text;
        });
        if (!said) pending.add(cancel);
      }, 50);
      timers.add(timer);
    };
    const observer = new MutationObserver((records) => {
      for (const record of records)
        for (const node of record.addedNodes) {
          if (!(node instanceof Element)) continue;
          if (node.matches(NOTICE)) announce(node);
          else node.querySelectorAll(NOTICE).forEach(announce);
        }
    });
    observer.observe(document.body, { childList: true, subtree: true });
    return () => {
      observer.disconnect();
      timers.forEach(clearTimeout);
      pending.forEach((cancel) => cancel());
    };
  }, []);

  return (
    <>
      <div ref={polite} className="dq-sr-only dq-announcer" aria-live="polite" aria-atomic />
      <div ref={assertive} className="dq-sr-only dq-announcer" aria-live="assertive" aria-atomic />
    </>
  );
}
