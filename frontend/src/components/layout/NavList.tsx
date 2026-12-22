import type { ReactNode } from 'react';
import { Link } from 'react-router-dom';

export interface NavItem {
  key: string;
  icon: ReactNode;
  label: string;
  /** A page outside the app, opened in a new tab; never the current page. */
  href?: string;
}

/**
 * The side navigation: a list of links, the current page marked `aria-current="page"`. Not an
 * antd Menu, whose `role="menu"` promises arrow-key movement the navigation does not have.
 */
export function NavList({
  items,
  currentKeys,
  onNavigate,
  className,
  style,
}: {
  items: NavItem[];
  currentKeys: string[];
  onNavigate: () => void;
  className?: string;
  style?: React.CSSProperties;
}) {
  return (
    <ul className={className ? `dq-nav-list ${className}` : 'dq-nav-list'} style={style}>
      {items.map((item) => {
        const body = (
          <>
            <span className="dq-nav-icon" aria-hidden>
              {item.icon}
            </span>
            {item.label}
          </>
        );
        const current = !item.href && currentKeys.includes(item.key);
        return (
          <li key={item.key}>
            {item.href ? (
              <a
                className="dq-nav-link"
                href={item.href}
                target="_blank"
                rel="noreferrer"
                onClick={onNavigate}
              >
                {body}
              </a>
            ) : (
              <Link
                className={current ? 'dq-nav-link dq-nav-link--current' : 'dq-nav-link'}
                to={item.key}
                aria-current={current ? 'page' : undefined}
                onClick={onNavigate}
              >
                {body}
              </Link>
            )}
          </li>
        );
      })}
    </ul>
  );
}
