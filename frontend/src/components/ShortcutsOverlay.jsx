import React from 'react'

const SHORTCUTS = [
  ['⌘K', 'Focus path input'],
  ['⌘B', 'Toggle table browser'],
  ['r', 'Refresh table'],
  ['j / ↓', 'Next commit'],
  ['k / ↑', 'Previous commit'],
  ['Esc', 'Close panels'],
  ['?', 'Toggle this panel'],
]

export default function ShortcutsOverlay({ onClose }) {
  return (
    <div
      role="dialog"
      aria-label="Keyboard shortcuts"
      onClick={onClose}
      style={{
        position: 'fixed', inset: 0, zIndex: 2000,
        background: 'rgba(0,0,0,0.55)', backdropFilter: 'blur(4px)',
        display: 'flex', alignItems: 'center', justifyContent: 'center',
      }}
    >
      <div onClick={e => e.stopPropagation()} style={{
        background: 'var(--surface)',
        border: '1px solid var(--border2)',
        borderRadius: 'var(--radius-lg)',
        padding: '20px 24px', minWidth: 300,
        boxShadow: '0 24px 80px rgba(0,0,0,0.6)',
      }}>
        <div style={{
          fontSize: 12, fontWeight: 500, color: 'var(--muted2)',
          textTransform: 'uppercase', letterSpacing: '0.08em',
          marginBottom: 16, fontFamily: 'var(--font-sans)',
        }}>keyboard shortcuts</div>
        {SHORTCUTS.map(([key, label]) => (
          <div key={key} style={{
            display: 'flex', justifyContent: 'space-between', alignItems: 'center',
            padding: '7px 0', borderBottom: '0.5px solid var(--border)',
          }}>
            <span style={{ fontFamily: 'var(--font-sans)', fontSize: 13, color: 'var(--muted2)' }}>{label}</span>
            <kbd style={{
              fontFamily: 'var(--font-mono)', fontSize: 11, padding: '2px 8px',
              background: 'var(--surface2)', border: '1px solid var(--border2)',
              borderRadius: 4, color: 'var(--teal)',
            }}>{key}</kbd>
          </div>
        ))}
        <div style={{ marginTop: 14, fontSize: 11, color: 'var(--muted)', fontFamily: 'var(--font-sans)', textAlign: 'center' }}>
          click anywhere to close
        </div>
      </div>
    </div>
  )
}
