import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { afterPageFocus, pageFocusMoving } from '../../src/components/shared/pageFocus';

beforeEach(() => {
  vi.useFakeTimers();
});

afterEach(() => {
  vi.runAllTimers();
  vi.useRealTimers();
});

describe('pageFocus', () => {
  it('runs at once when no page change is moving focus', () => {
    const run = vi.fn();
    afterPageFocus(run);
    expect(run).toHaveBeenCalledOnce();
  });

  it('waits for the move to end, and a moment more for the reader', () => {
    const landed = pageFocusMoving();
    const run = vi.fn();
    afterPageFocus(run);
    vi.advanceTimersByTime(1000);
    expect(run).not.toHaveBeenCalled();
    landed();
    vi.advanceTimersByTime(100);
    expect(run).not.toHaveBeenCalled();
    vi.advanceTimersByTime(100);
    expect(run).toHaveBeenCalledOnce();
  });

  it('keeps waiting when another page change starts before the first settles', () => {
    const first = pageFocusMoving();
    const run = vi.fn();
    afterPageFocus(run);
    first();
    vi.advanceTimersByTime(100);
    const second = pageFocusMoving();
    vi.advanceTimersByTime(1000);
    expect(run).not.toHaveBeenCalled();
    second();
    second();
    vi.advanceTimersByTime(200);
    expect(run).toHaveBeenCalledOnce();
  });

  it('drops a cancelled announcement', () => {
    const landed = pageFocusMoving();
    const run = vi.fn();
    const cancel = afterPageFocus(run);
    cancel();
    landed();
    vi.advanceTimersByTime(200);
    expect(run).not.toHaveBeenCalled();
  });
});
