// The page outline: one h1 per page, section headings under it, and figures that are not
// headings (WCAG 2.1 SC 1.3.1 and 2.4.6).
import { render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { describe, expect, it } from 'vitest';

import { ErrorState } from '../../src/components/feedback/ErrorState';
import { Figure, PageHeading, SectionHeading } from '../../src/components/layout/Headings';
import { PanelTitle } from '../../src/components/layout/PanelTitle';
import { Card } from '../../src/components/shared/Card';

describe('headings', () => {
  it('make the page title an h1 and a section title an h2', () => {
    render(
      <>
        <PageHeading>Suites</PageHeading>
        <SectionHeading>Orders quality</SectionHeading>
        <SectionHeading size={5}>Root-cause narrative</SectionHeading>
      </>,
    );
    expect(screen.getByRole('heading', { level: 1, name: 'Suites' })).toBeTruthy();
    expect(screen.getAllByRole('heading', { level: 2 })).toHaveLength(2);
  });

  it('make a card title a heading, at the level asked for', () => {
    render(
      <>
        <Card title="Sign-in access">body</Card>
        <Card title="Nested" headingLevel={3}>
          body
        </Card>
        <Card>untitled</Card>
      </>,
    );
    expect(screen.getByRole('heading', { level: 2, name: 'Sign-in access' })).toBeTruthy();
    expect(screen.getByRole('heading', { level: 3, name: 'Nested' })).toBeTruthy();
    expect(screen.getAllByRole('heading')).toHaveLength(2);
  });

  it("leave a panel title's subtitle out of its heading", () => {
    render(
      <Card
        title={<PanelTitle title="Triggers">Run this suite when a pipeline completes.</PanelTitle>}
      >
        body
      </Card>,
    );
    expect(screen.getAllByRole('heading')).toHaveLength(1);
    expect(screen.getByRole('heading', { level: 2 }).textContent).toBe('Triggers');
  });

  it('keep a figure out of the outline', () => {
    render(<Figure size={2}>42</Figure>);
    expect(screen.queryByRole('heading')).toBeNull();
    expect(screen.getByText('42')).toBeTruthy();
  });

  it('give an error page an h1', () => {
    render(
      <MemoryRouter>
        <ErrorState code={404} />
      </MemoryRouter>,
    );
    expect(screen.getByRole('heading', { level: 1, name: '404 — Not found' })).toBeTruthy();
  });

  it('give an error under the page heading an h2, so the page keeps one h1', () => {
    render(
      <MemoryRouter>
        <ErrorState code={500} headingLevel={2} />
      </MemoryRouter>,
    );
    expect(screen.getByRole('heading', { level: 2, name: /^500/ })).toBeTruthy();
    expect(screen.queryByRole('heading', { level: 1 })).toBeNull();
  });
});
