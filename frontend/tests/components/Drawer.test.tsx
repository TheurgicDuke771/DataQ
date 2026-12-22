// A drawer opens with focus inside its dialog, so a screen reader announces the dialog.
import { render, screen, waitFor } from '@testing-library/react';
import { useEffect, useRef } from 'react';
import { describe, expect, it, vi } from 'vitest';

import { Drawer } from '../../src/components/shared/Drawer';

describe('Drawer', () => {
  it('moves focus into its dialog once it has opened', async () => {
    const afterOpenChange = vi.fn();
    render(
      <Drawer open title="Notifications" afterOpenChange={afterOpenChange}>
        body
      </Drawer>,
    );
    const dialog = await screen.findByRole('dialog', { name: 'Notifications' });
    await waitFor(() => expect(document.activeElement).toBe(dialog));
    expect(afterOpenChange).toHaveBeenCalledWith(true);
  });

  it('leaves focus where the content put it inside the dialog', async () => {
    function Search() {
      const ref = useRef<HTMLInputElement>(null);
      useEffect(() => ref.current?.focus(), []);
      return <input ref={ref} aria-label="Search runs" />;
    }
    render(
      <Drawer open title="Compare">
        <Search />
      </Drawer>,
    );
    const input = await screen.findByRole('textbox', { name: 'Search runs' });
    await waitFor(() => expect(document.activeElement).toBe(input));
  });
});
