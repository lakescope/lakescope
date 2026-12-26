import React from 'react'

/** Shown until a table is loaded: how to open one, and the tables opened before. */
export default function EmptyState({ recentTables, onSelect }) {
  return (
    <div className="animate-in" style={{
      display: 'flex', flexDirection: 'column', alignItems: 'center',
      padding: '60px 24px', gap: 10,
    }}>
      <div style={{ fontSize: 40, color: 'var(--border2)' }}>△</div>
      <div style={{ fontFamily: 'var(--font-mono)', fontSize: 13, color: 'var(--muted2)' }}>
        enter an s3:// path or browse to load a delta table
      </div>
      <div style={{ fontSize: 12, color: 'var(--muted)', opacity: 0.7, textAlign: 'center', lineHeight: 1.7 }}>
        reads directly from <span style={{ fontFamily: 'var(--font-mono)' }}>_delta_log/</span> · no spark required
        <br />credentials via <span style={{ fontFamily: 'var(--font-mono)' }}>AWS_*</span> env vars or <span style={{ fontFamily: 'var(--font-mono)' }}>~/.aws/credentials</span>
      </div>

      {recentTables.length > 0 && (
        <div style={{ marginTop: 24, width: '100%', maxWidth: 520 }}>
          <div style={{
            fontSize: 11, color: 'var(--muted)', textTransform: 'uppercase',
            letterSpacing: '0.08em', marginBottom: 10, fontFamily: 'var(--font-sans)',
          }}>
            recent tables
          </div>
          {recentTables.map(p => (
            <button
              key={p}
              onClick={() => onSelect(p)}
              onMouseEnter={e => { e.currentTarget.style.borderColor = 'rgba(45,212,191,0.35)'; e.currentTarget.style.background = 'var(--surface3)' }}
              onMouseLeave={e => { e.currentTarget.style.borderColor = 'var(--border)'; e.currentTarget.style.background = 'var(--surface2)' }}
              style={{
                display: 'block', width: '100%', textAlign: 'left',
                padding: '9px 14px', marginBottom: 6,
                background: 'var(--surface2)', border: '1px solid var(--border)',
                borderRadius: 'var(--radius)', cursor: 'pointer',
                fontFamily: 'var(--font-mono)', fontSize: 12, color: 'var(--teal)',
                transition: 'border-color 0.15s, background 0.15s',
              }}
            >
              {p}
            </button>
          ))}
        </div>
      )}
    </div>
  )
}
