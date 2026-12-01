'use client';
import { useEffect, useState } from 'react';
import { api } from '@/lib/api';
import {
  formatTime,
  projectName,
  startFeed,
  type ApexEvent,
  type FeedStatus,
} from '@/lib/event-feed';

const STATUS_LABELS: Record<FeedStatus, { text: string; color: string }> = {
  connecting: { text: 'Connecting', color: '#F59E0B' },
  live: { text: 'Live', color: '#10B981' },
  reconnecting: { text: 'Reconnecting', color: '#F59E0B' },
};

export default function ActivityFeed({ projectNames }: { projectNames: Record<string, string> }) {
  const [events, setEvents] = useState<ApexEvent[]>([]);
  const [status, setStatus] = useState<FeedStatus>('connecting');

  useEffect(
    () =>
      startFeed({
        fetchEvents: (limit) => api.getEvents(limit),
        createSource: () => new EventSource('/api/proxy/api/events/stream', { withCredentials: true }),
        onEvents: setEvents,
        onStatus: setStatus,
      }),
    [],
  );

  const s = STATUS_LABELS[status];
  return (
    <div style={{ marginBottom: '28px' }}>
      <div style={{ display: 'flex', alignItems: 'center', gap: '10px', margin: '0 0 14px' }}>
        <h2 style={{ fontSize: '14px', fontWeight: '600', color: 'var(--text-secondary)', margin: 0, textTransform: 'uppercase', letterSpacing: '0.05em' }}>
          Activity
        </h2>
        <span style={{ fontSize: '11px', padding: '3px 8px', borderRadius: '20px', border: '1px solid ' + s.color + '40', color: s.color, background: s.color + '15', fontWeight: '500' }}>
          {s.text}
        </span>
      </div>
      <div style={{ background: 'var(--bg-surface)', border: '1px solid var(--border)', borderRadius: '10px', maxHeight: '320px', overflowY: 'auto' }}>
        {events.length === 0 ? (
          <div style={{ padding: '18px 20px', fontSize: '13px', color: 'var(--text-muted)' }}>No events yet</div>
        ) : (
          events.map((e, i) => (
            <div
              key={e.id}
              style={{
                display: 'grid',
                gridTemplateColumns: '84px minmax(120px, 1.2fr) minmax(80px, 1fr) minmax(100px, 1fr)',
                gap: '12px',
                padding: '10px 20px',
                fontSize: '12px',
                borderTop: i === 0 ? 'none' : '1px solid var(--border)',
              }}
            >
              <span style={{ fontFamily: 'var(--mono)', color: 'var(--text-muted)' }}>{formatTime(e.created_at)}</span>
              <span style={{ fontFamily: 'var(--mono)', color: 'var(--accent)' }}>{e.kind}</span>
              <span style={{ color: 'var(--text-secondary)' }}>{e.source}</span>
              <span style={{ color: 'var(--text-muted)' }}>{projectName(e.project_id, projectNames)}</span>
            </div>
          ))
        )}
      </div>
    </div>
  );
}
