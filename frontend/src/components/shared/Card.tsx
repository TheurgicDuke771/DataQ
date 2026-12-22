import { Card as AntCard } from 'antd';
import type { CardProps } from 'antd';
import { isValidElement, type Ref } from 'react';

import { PanelTitle } from '../layout/PanelTitle';

/**
 * Ant Design's Card with its title as a heading (level 2 unless `headingLevel` says otherwise),
 * so a page's sections are reachable by heading. The title keeps the card's own type.
 */
export function Card({
  title,
  headingLevel = 2,
  ...props
}: CardProps & { headingLevel?: 2 | 3; ref?: Ref<HTMLDivElement> }) {
  const heading =
    title === undefined ||
    title === null ||
    title === false ||
    title === '' ||
    // A PanelTitle marks its own heading, leaving its subtitle out of it.
    (isValidElement(title) && title.type === PanelTitle) ? (
      title
    ) : (
      <div role="heading" aria-level={headingLevel} className="dq-card-heading">
        {title}
      </div>
    );
  return <AntCard title={heading} {...props} />;
}

Card.Meta = AntCard.Meta;
Card.Grid = AntCard.Grid;
