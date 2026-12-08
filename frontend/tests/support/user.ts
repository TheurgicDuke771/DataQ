import userEvent from '@testing-library/user-event';

export type User = ReturnType<typeof userEvent.setup>;
type SetupOptions = NonNullable<Parameters<typeof userEvent.setup>[0]>;

/**
 * The one way tests get a user-event instance. `delay: null` drops the timer user-event
 * awaits between keystrokes and pointer actions, which costs seconds per antd form test and
 * buys nothing under jsdom; with no timer it is also safe under fake timers. Lint refuses
 * importing user-event anywhere else in the tests.
 */
export function setupUser(options: Omit<SetupOptions, 'delay'> = {}): User {
  return userEvent.setup({ ...options, delay: null });
}
