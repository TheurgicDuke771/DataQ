import { render, screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';

import type { AssetDetail } from '../../src/api/assets';
import { AssetOwners } from '../../src/components/assets/AssetOwners';

const ada = { id: 'u1', email: 'ada@acme.io', display_name: 'Ada' };
const bo = { id: 'u2', email: 'bo@acme.io', display_name: null };

function asset(over: Partial<AssetDetail>): AssetDetail {
  return { ...over } as AssetDetail;
}

describe('AssetOwners (ADR 0056)', () => {
  it('names an owner set on the asset', () => {
    render(<AssetOwners asset={asset({ owners: [ada], owner_source: 'asset' })} />);
    expect(screen.getByText('Ada (set on this asset)')).toBeInTheDocument();
  });

  it('names suite owners and counts the owned suites withheld', () => {
    render(
      <AssetOwners
        asset={asset({ owners: [ada, bo], owner_source: 'suite', restricted_owner_suite_count: 2 })}
      />,
    );
    expect(
      screen.getByText(
        'Ada, bo@acme.io (owners of the suites that check it), and the owners of 2 suites you cannot see',
      ),
    ).toBeInTheDocument();
  });

  it('never reads an all-withheld list as unowned', () => {
    render(
      <AssetOwners
        asset={asset({ owners: [], owner_source: 'suite', restricted_owner_suite_count: 1 })}
      />,
    );
    expect(screen.getByText('the owners of 1 suite you cannot see')).toBeInTheDocument();
    expect(screen.queryByText('No owner recorded')).toBeNull();
  });

  it('says nobody is recorded, and renders nothing for an API without owners', () => {
    const { container, rerender } = render(
      <AssetOwners asset={asset({ owners: [], owner_source: 'none' })} />,
    );
    expect(screen.getByText('No owner recorded')).toBeInTheDocument();
    rerender(<AssetOwners asset={asset({})} />);
    expect(container).toBeEmptyDOMElement();
  });
});
