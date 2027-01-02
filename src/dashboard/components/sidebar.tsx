'use client';
import { useEffect, useRef, useState } from 'react';
import { useRouter, usePathname } from 'next/navigation';
import { api } from '@/lib/api';

const NAV = [
  { href: '/dashboard', label: 'Portfolio', icon: '◈' },
  { href: '/dashboard/map', label: 'Map', icon: '✶' },
  { href: '/dashboard/projects', label: 'Projects', icon: '⬡' },
  { href: '/dashboard/tasks', label: 'Tasks', icon: '◻' },
  { href: '/dashboard/workflow', label: 'Workflow', icon: '⇉' },
  { href: '/dashboard/ideas', label: 'Ideas', icon: '◇' },
  { href: '/dashboard/decisions', label: 'Decisions', icon: '◆' },
  { href: '/dashboard/costs', label: 'Costs', icon: '◎' },
  { href: '/dashboard/findings', label: 'Findings', icon: '◉' },
  { href: '/dashboard/reuse', label: 'Reuse', icon: '♻' },
  { href: '/dashboard/reports', label: 'Reports', icon: '▤' },
  { href: '/dashboard/forge', label: 'Forge', icon: '⚒' },
  { href: '/dashboard/scout', label: 'Scout', icon: '⌕' },
  { href: '/dashboard/images', label: 'Images', icon: '▨' },
  { href: '/dashboard/ventures', label: 'Ventures', icon: '◐' },
  { href: '/dashboard/approvals', label: 'Approvals', icon: '✓' },
  { href: '/dashboard/machine', label: 'Machine', icon: '▣' },
  { href: '/dashboard/integrations', label: 'Integrations', icon: '⇄' },
];

// As wide as the menu beside the page needs: app/globals.css has the same width
const WIDE = '(min-width: 768px)';

const barButton = {
  width: '44px', height: '44px', flexShrink: 0, display: 'flex', alignItems: 'center', justifyContent: 'center',
  background: 'transparent', border: 'none', color: 'var(--text-primary)', fontSize: '20px', cursor: 'pointer',
} as const;

// The logo, the pages and Sign out. stillIn: the last sign-out failed. onClose: only in the phone's
// menu, which a picked page closes
function Menu({ onSignOut, stillIn, onClose }: { onSignOut: () => void; stillIn: boolean; onClose?: () => void }) {
  const router = useRouter();
  const pathname = usePathname();

  return (
    <>
      {/* Logo */}
      <div style={{
        padding: '20px 20px 16px',
        borderBottom: '1px solid var(--border)',
      }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: '10px' }}>
          <div style={{
            width: '28px', height: '28px',
            background: 'var(--accent)',
            borderRadius: '6px',
            display: 'flex', alignItems: 'center', justifyContent: 'center',
            fontSize: '13px', fontWeight: '700', color: '#fff',
          }}>A</div>
          <div>
            <div style={{ fontSize: '14px', fontWeight: '700', lineHeight: 1 }}>APEX</div>
            <div style={{ fontSize: '10px', color: 'var(--text-muted)', fontFamily: 'var(--mono)', lineHeight: 1.4 }}>v0.1.0</div>
          </div>
          {onClose && (
            <button onClick={onClose} aria-label="Close menu" style={{ ...barButton, margin: '-8px -8px -8px auto' }}>
              <span aria-hidden>✕</span>
            </button>
          )}
        </div>
      </div>

      {/* Nav */}
      <nav style={{ flex: 1, padding: '12px 8px' }}>
        {NAV.map(item => {
          const active = pathname === item.href;
          return (
            <button
              key={item.href}
              onClick={() => { onClose?.(); router.push(item.href); }}
              aria-current={active ? 'page' : undefined}
              style={{
                width: '100%',
                display: 'flex',
                alignItems: 'center',
                gap: '10px',
                padding: '9px 12px',
                borderRadius: '7px',
                border: 'none',
                background: active ? 'var(--bg-elevated)' : 'transparent',
                color: active ? 'var(--text-primary)' : 'var(--text-secondary)',
                fontSize: '13px',
                fontWeight: active ? '600' : '400',
                cursor: 'pointer',
                textAlign: 'left',
                marginBottom: '2px',
                borderLeft: active ? '2px solid var(--accent)' : '2px solid transparent',
              }}
            >
              <span aria-hidden style={{ fontSize: '14px', opacity: active ? 1 : 0.6 }}>{item.icon}</span>
              {item.label}
            </button>
          );
        })}
      </nav>

      {/* Bottom */}
      <div style={{ padding: '12px 8px', borderTop: '1px solid var(--border)' }}>
        <button
          onClick={onSignOut}
          style={{
            width: '100%',
            padding: '9px 12px',
            background: 'transparent',
            border: 'none',
            borderRadius: '7px',
            color: 'var(--text-muted)',
            fontSize: '13px',
            cursor: 'pointer',
            textAlign: 'left',
            display: 'flex',
            alignItems: 'center',
            gap: '10px',
          }}
        >
          <span aria-hidden>⬡</span> Sign out
        </button>
        {stillIn && (
          <p role="alert" style={{ margin: '4px 12px 0', fontSize: '12px', color: 'var(--danger)' }}>
            Could not sign you out. Try again in a moment.
          </p>
        )}
      </div>
    </>
  );
}

// Beside the page on a computer. On a phone a bar with a button that opens it over the page: a modal
// dialog, so the browser closes it on Escape, keeps the keyboard and screen readers in it while it is
// open, and gives the focus back to the button
export default function Sidebar() {
  const router = useRouter();
  const pathname = usePathname();
  const [stillIn, setStillIn] = useState(false);
  const phoneMenu = useRef<HTMLDialogElement>(null);
  const close = () => phoneMenu.current?.close();

  // While it is open nothing else on the page can be pressed. So it also closes when the page changes
  // some other way (Back), and when the screen gets wide (a turned phone), where it isn't shown
  useEffect(() => { phoneMenu.current?.close(); }, [pathname]);
  useEffect(() => {
    const wide = window.matchMedia(WIDE);
    const onChange = () => { if (wide.matches) phoneMenu.current?.close(); };
    wide.addEventListener('change', onChange);
    return () => wide.removeEventListener('change', onChange);
  }, []);

  const signOut = async () => {
    setStillIn(false);
    try {
      await api.logout();
    } catch (e) {
      // The browser still holds the login cookie, which only the API can take back
      console.error(e);
      setStillIn(true);
      return;
    }
    localStorage.removeItem('apex_token');
    router.replace('/login');
  };

  return (
    <>
      <aside className="side-menu"><Menu onSignOut={signOut} stillIn={stillIn} /></aside>
      <header className="phone-bar">
        <button onClick={() => phoneMenu.current?.showModal()} aria-label="Open menu" aria-haspopup="dialog" style={barButton}>
          <span aria-hidden>☰</span>
        </button>
        <span style={{ fontSize: '14px', fontWeight: '700' }}>APEX</span>
      </header>
      {/* The menu fills the dialog, so a press on the dialog itself is one outside it */}
      <dialog ref={phoneMenu} className="phone-menu" aria-label="Menu" onClick={e => { if (e.target === e.currentTarget) close(); }}>
        <Menu onSignOut={signOut} stillIn={stillIn} onClose={close} />
      </dialog>
    </>
  );
}
