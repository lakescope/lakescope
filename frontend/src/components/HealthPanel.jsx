import React from 'react'
import { s, Spinner, Warning, fmtTs } from './ui.jsx'
import Findings from './Findings.jsx'

const plural = (count, noun) => `${count} ${noun}${count === 1 ? '' : 's'}`

/** What to show about the last checkpoint. isOk is false if it is overdue or unknown. */
function describeCheckpoint(health) {
  const { last_checkpoint_version: version, versions_since_checkpoint: since } = health
  if (!health.checkpoint_known) {
    return {
      value: 'unknown', sub: 'could not be determined', accent: 'var(--amber)', isOk: false, status: 'checkpoint unknown',
    }
  }
  if (health.checkpoint_interval == null) {
    return {
      value: version == null ? 'none' : `v${version}`,
      sub: version == null ? plural(since, 'commit') : `${plural(since, 'version')} ago`,
      accent: 'var(--text)', isOk: false, status: 'checkpoint interval unknown',
    }
  }
  const isOk = since <= health.checkpoint_interval
  if (version == null) {
    return {
      value: 'none', sub: plural(since, 'commit'), accent: isOk ? 'var(--text)' : 'var(--amber)',
      isOk, status: isOk ? 'no checkpoint due yet' : 'checkpoint lag',
    }
  }
  return {
    value: `v${version}`, sub: `${plural(since, 'version')} ago`, accent: isOk ? 'var(--green)' : 'var(--amber)',
    isOk, status: isOk ? 'checkpoints healthy' : 'checkpoint lag',
  }
}

/**
 * What to show if a VACUUM or OPTIMIZE is not among the commits searched. The backend searches only the
 * newest commits, and cannot read all of them, so "not found" is not always "never".
 */
function describeMissing({ commits_searched, commits_skipped, commits_without_info, current_version }) {
  // Any of these commits may be the VACUUM or OPTIMIZE that was not found
  if (commits_skipped > 0 || commits_without_info > 0) {
    return { optimize: 'not found', vacuum: 'not found', vacuumStatus: 'vacuum not found' }
  }
  if (commits_searched != null && current_version >= commits_searched) {
    const notFound = `not in last ${commits_searched}`
    return { optimize: notFound, vacuum: notFound, vacuumStatus: `no vacuum in last ${commits_searched} commits` }
  }
  // Spark often leaves VACUUM out of the log, so a missing entry is not a problem to report
  return { optimize: 'never', vacuum: 'not in log', vacuumStatus: 'no vacuum in log' }
}

export default function HealthPanel({ health, loading, error }) {
  if (loading) return <Panel><Spinner /></Panel>
  if (error) return <Panel><div style={{ color: 'var(--red)', fontSize: 12 }}>⚠ {error}</div></Panel>
  if (!health) return null

  const { current_version, last_vacuum, last_optimize, last_schema_change, commits_skipped, commits_without_info } = health
  const checkpoint = describeCheckpoint(health)
  const missing = describeMissing(health)

  return (
    <Panel>
      <Findings findings={health.findings} notEvaluated={health.not_evaluated} />

      <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 8, marginBottom: 12 }}>
        <SmallMetric label="current version" value={`v${current_version}`} />
        <SmallMetric
          label="last checkpoint"
          value={checkpoint.value}
          sub={checkpoint.sub}
          accent={checkpoint.accent}
        />
        <SmallMetric
          label="last vacuum"
          value={last_vacuum ? `v${last_vacuum.version}` : missing.vacuum}
          sub={last_vacuum ? fmtTs(last_vacuum.timestamp) : ''}
        />
        <SmallMetric
          label="last optimize"
          value={last_optimize ? `v${last_optimize.version}` : missing.optimize}
          sub={last_optimize ? fmtTs(last_optimize.timestamp) : ''}
        />
      </div>

      {!last_vacuum && (
        <div data-testid="health-vacuum-note" style={{ fontSize: 11, color: 'var(--muted)', marginBottom: 8 }}>
          Spark does not log VACUUM on S3 by default, so it may have run.
        </div>
      )}

      {health.metadata_error && (
        <Warning>{health.metadata_error}. The checkpoint interval and retention period are unknown.</Warning>
      )}

      {commits_skipped > 0 && (
        <Warning>{plural(commits_skipped, 'commit')} too large to read, so results may be out of date</Warning>
      )}

      {commits_without_info > 0 && (
        <Warning>
          {plural(commits_without_info, 'commit')} {commits_without_info === 1 ? 'does not say what it' : 'do not say what they'} did, so results may be out of date
        </Warning>
      )}

      {last_vacuum?.metrics && Object.keys(last_vacuum.metrics).length > 0 && (
        <div style={{ marginBottom: 8 }}>
          <div style={{ fontSize: 11, color: 'var(--muted)', marginBottom: 4 }}>last vacuum metrics</div>
          <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
            {Object.entries(last_vacuum.metrics).map(([k, v]) => (
              <div key={k} style={{
                fontSize: 11, padding: '3px 8px', background: 'var(--surface2)',
                borderRadius: 'var(--radius)', fontFamily: 'var(--font-mono)',
              }}>
                <span style={{ color: 'var(--muted)' }}>{k.replace(/([A-Z])/g, ' $1').toLowerCase()}: </span>
                <span style={{ color: 'var(--text)' }}>{typeof v === 'number' ? v.toLocaleString() : v}</span>
              </div>
            ))}
          </div>
        </div>
      )}

      <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
        <StatusPill tone={checkpoint.isOk ? 'good' : 'warning'} label={checkpoint.status} />
        {last_vacuum
          ? <StatusPill tone="good" label="vacuum has run" />
          : <StatusPill tone="neutral" label={missing.vacuumStatus} />}
        {last_optimize && <StatusPill tone="good" label="optimize has run" />}
        {last_schema_change &&
          <StatusPill tone="warning" label={`schema changed v${last_schema_change.version}`} />}
      </div>
    </Panel>
  )
}

function Panel({ children }) {
  return (
    <div style={s.card}>
      <div style={s.cardTitle}>◈ table health</div>
      {children}
    </div>
  )
}

function SmallMetric({ label, value, sub, accent }) {
  return (
    <div data-testid={`health-${label.replace(/ /g, '-')}`} style={{
      position: 'relative',
      background: 'linear-gradient(135deg, var(--surface2) 0%, var(--surface3) 100%)',
      borderRadius: 'var(--radius)',
      padding: '10px 12px',
      border: '1px solid var(--border)',
      overflow: 'hidden',
    }}>
      <div style={{
        position: 'absolute',
        top: 0, left: 0, right: 0,
        height: 1,
        background: 'var(--teal)',
      }} />
      <div style={{ fontSize: 10, color: 'var(--muted)', marginBottom: 3 }}>{label}</div>
      <div style={{ fontFamily: 'var(--font-mono)', fontSize: 16, fontWeight: 500, color: accent || 'var(--text)' }}>{value}</div>
      {sub && <div style={{ fontSize: 10, color: 'var(--muted)', marginTop: 2 }}>{sub}</div>}
    </div>
  )
}

const TONES = {
  good: {
    icon: '✓', color: 'var(--green)', background: 'var(--green-dim)',
    boxShadow: 'var(--shadow-glow-green)', borderColor: 'rgba(74,222,128,0.4)',
  },
  warning: {
    icon: '⚑', color: 'var(--amber)', background: 'var(--amber-dim)',
    boxShadow: 'var(--shadow-glow-amber)', borderColor: 'rgba(251,191,36,0.4)',
  },
  neutral: {
    icon: '–', color: 'var(--muted2)', background: 'var(--gray-dim)', boxShadow: 'none', borderColor: 'var(--border)',
  },
}

function StatusPill({ tone, label }) {
  const { icon, color, background, boxShadow, borderColor } = TONES[tone]
  return (
    <span style={{
      fontSize: 11, padding: '3px 9px', background, color,
      borderRadius: 99, fontFamily: 'var(--font-sans)',
      fontWeight: 500,
      boxShadow,
      border: '1px solid ' + borderColor,
    }}>
      {icon} {label}
    </span>
  )
}
