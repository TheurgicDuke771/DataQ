import { Typography, theme } from 'antd';
import type { ComponentProps, CSSProperties, ReactNode } from 'react';

type TitleProps = Omit<ComponentProps<typeof Typography.Title>, 'level'>;

/**
 * A page's one `h1`. The outline starts here; the type stays at the size page titles have
 * always had (Ant Design's h3).
 */
export function PageHeading({ style, ...props }: TitleProps) {
  const { token } = theme.useToken();
  return (
    <Typography.Title
      level={1}
      style={{
        margin: 0,
        fontSize: token.fontSizeHeading3,
        lineHeight: token.lineHeightHeading3,
        ...style,
      }}
      {...props}
    />
  );
}

/** A section's `h2` under the page heading, drawn at Ant Design's h4 or h5 size. */
export function SectionHeading({ size = 4, style, ...props }: TitleProps & { size?: 4 | 5 }) {
  const { token } = theme.useToken();
  return (
    <Typography.Title
      level={2}
      style={{
        margin: 0,
        fontSize: size === 4 ? token.fontSizeHeading4 : token.fontSizeHeading5,
        lineHeight: size === 4 ? token.lineHeightHeading4 : token.lineHeightHeading5,
        ...style,
      }}
      {...props}
    />
  );
}

/**
 * A figure (a count, a KPI) drawn at a heading's size but not a heading: moving by heading
 * reaches the sections, not every number on the page.
 */
export function Figure({
  size,
  style,
  children,
}: {
  size: 2 | 4;
  style?: CSSProperties;
  children: ReactNode;
}) {
  const { token } = theme.useToken();
  return (
    <div
      style={{
        margin: 0,
        fontSize: size === 2 ? token.fontSizeHeading2 : token.fontSizeHeading4,
        lineHeight: size === 2 ? token.lineHeightHeading2 : token.lineHeightHeading4,
        fontWeight: token.fontWeightStrong,
        color: token.colorTextHeading,
        ...style,
      }}
    >
      {children}
    </div>
  );
}
