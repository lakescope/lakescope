import React, { useEffect, useRef, useState } from 'react'

const SEVERITY = {
  warning: { icon: '⚠', color: 'var(--amber)', background: 'var(--amber-dim)' },
  info: { icon: 'ℹ', color: 'var(--blue)', background: 'var(--blue-dim)' },
}

/** Problems found in the table with their suggested fixes, and the checks that could not be done. */
export default function Findings({ findings, notEvaluated }) {
  return (
    <div data-testid="findings" style={{ display: 'flex', flexDirection: 'column', gap: 8, marginBottom: 12, fontSize: 12, lineHeight: 1.5 }}>
      {findings.map(finding => <Finding key={finding.id} {...finding} />)}

      {findings.length === 0 && notEvaluated.length === 0 && (
        <div style={{ color: 'var(--green)' }}>✓ No problems found</div>
      )}

      {notEvaluated.length > 0 && (
        <div data-testid="not-evaluated" style={{ color: 'var(--muted2)' }}>
          Some checks could not be done:
          <ul style={{ margin: '2px 0 0', paddingLeft: 18 }}>
            {notEvaluated.map(({ id, title, reason }) => <li key={id}>{title}: {reason}</li>)}
          </ul>
        </div>
      )}
    </div>
  )
}

function Finding({ id, severity, title, explanation, command }) {
  const { icon, color, background } = SEVERITY[severity] || SEVERITY.info
  return (
    <div data-testid={`finding-${id}`} style={{ background, borderRadius: 'var(--radius)', padding: '8px 12px' }}>
      <div style={{ color, fontWeight: 600 }}>{icon} {title}</div>
      <div style={{ overflowWrap: 'anywhere' }}>{explanation}</div>
      {command && <Command text={command} />}
    </div>
  )
}

function Command({ text }) {
  const codeRef = useRef(null)
  const [label, setLabel] = useState('copy')

  useEffect(() => {
    if (label === 'copy') return
    const timer = setTimeout(() => setLabel('copy'), 2000)
    return () => clearTimeout(timer)
  }, [label])

  const copy = async () => {
    try {
      await navigator.clipboard.writeText(text)
      setLabel('copied')
    } catch {
      // Browsers offer the clipboard only on localhost and HTTPS, so select the text to copy by hand
      window.getSelection().selectAllChildren(codeRef.current)
      setLabel('press ⌘/Ctrl+C')
    }
  }

  return (
    <div style={{ display: 'flex', alignItems: 'flex-start', gap: 8, marginTop: 6 }}>
      <code ref={codeRef} style={{
        flex: 1, minWidth: 0, padding: '4px 8px', overflowWrap: 'anywhere', whiteSpace: 'pre-wrap',
        background: 'var(--surface)', borderRadius: 'var(--radius)', fontFamily: 'var(--font-mono)', fontSize: 11,
      }}>{text}</code>
      <button onClick={copy} aria-label={`Copy command: ${label}`} style={{
        flexShrink: 0, padding: '4px 10px', cursor: 'pointer', fontSize: 11, fontFamily: 'var(--font-sans)',
        color: 'var(--teal)', background: 'var(--surface2)', border: '1px solid var(--border2)', borderRadius: 'var(--radius)',
      }}>{label}</button>
    </div>
  )
}
