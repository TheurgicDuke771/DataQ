import userEvent from '@testing-library/user-event';

export type User = ReturnType<typeof userEvent.setup>;

/**
 * The one way tests get a user-event instance. `delay: null` drops the timer user-event
 * awaits between keystrokes and pointer actions, which costs seconds per antd form test and
 * buys nothing under jsdom; with no timer it is also safe under fake timers. Lint refuses
 * importing user-event anywhere else in the tests.
 */
export function setupUser(options: Parameters<typeof userEvent.setup>[0] = {}): User {
  return userEvent.setup({ delay: null, ...options });
}
