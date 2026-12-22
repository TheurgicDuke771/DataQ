// A page change moves focus to the new page's heading (useMainNavigation). A screen reader that
// hears a live region change while focus moves can drop it (Orca does), so an announcement made
// meanwhile waits until focus has landed, and a moment more for the reader to say the heading.
// 150 ms was enough until Firefox 162.0.1, where Orca drops an update that close to the move.
export const SETTLE_MS = 500;

let moving = 0;
let settle: ReturnType<typeof setTimeout> | undefined;
const waiting = new Set<() => void>();

function flush(): void {
  settle = undefined;
  const ready = [...waiting];
  waiting.clear();
  ready.forEach((run) => run());
}

/** Marks a move of focus to a new page as started; call the returned function once it ends. */
export function pageFocusMoving(): () => void {
  moving += 1;
  clearTimeout(settle);
  settle = undefined;
  let ended = false;
  return () => {
    if (ended) return;
    ended = true;
    moving -= 1;
    if (moving === 0) settle = setTimeout(flush, SETTLE_MS);
  };
}

/** Runs `run` now, or once a move of focus to a new page has settled. Returns a cancel. */
export function afterPageFocus(run: () => void): () => void {
  if (moving === 0 && settle === undefined) {
    run();
    return () => {};
  }
  waiting.add(run);
  return () => waiting.delete(run);
}
