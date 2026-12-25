import React from 'react'
import { s, Spinner, fmtTs, fmt } from './ui.jsx'
import Findings from './Findings.jsx'

export default function HealthPanel({ health, loading, error }) {
  if (loading) return <div style={s.card}><div style={s.cardTitle}>◈ table health</div><Spinner /></div>
  if (error) return <div style={s.card}><div style={s.cardTitle}>◈ table health</div><div style={{ color: 'var(--red)', fontSize: 12 }}>⚠ {error}</div></div>
  if (!health) return null

  const { last_vacuum, last_optimize, last_checkpoint_version, current_version, versions_since_checkpoint, checkpoint_interval, checkpoint_known, last_schema_change, commits_searched, commits_skipped, commits_without_info } = health

  // The backend searches only the newest commits, so "not found" is not always "never"
  const partialSearch = commits_searched != null && current_version >= commits_searched
  // Any of these commits may be the VACUUM or OPTIMIZE that was not found
  const incomplete = commits_skipped > 0 || commits_without_info > 0
  const notFound = incomplete ? 'not found' : partialSearch ? `not in last ${commits_searched}` : 'never'

  const noCheckpoint = checkpoint_known && last_checkpoint_version == null
  const checkpointLag = checkpoint_known && versions_since_checkpoint > checkpoint_interval
  const checkpointOk = checkpoint_known && !checkpointLag
  const checkpointLabel = !checkpoint_known ? 'checkpoint unknown'
    : checkpointLag ? 'checkpoint lag'
    : noCheckpoint ? 'no checkpoint due yet'
    : 'checkpoints healthy'
  // Spark often leaves VACUUM out of the log, so a missing entry is not a problem to report
  const [vacuumMissing, vacuumMissingLabel] = incomplete ? ['not found', 'vacuum not found']
    : partialSearch ? [notFound, `no vacuum in last ${commits_searched} commits`]
    : ['not in log', 'no vacuum in log']

  return (
    <div style={s.card}>
      <div style={s.cardTitle}>◈ table health</div>

      <Findings findings={health.findings} notEvaluated={health.not_evaluated} />

      <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 8, marginBottom: 12 }}>
        <SmallMetric label="current version" value={`v${current_version}`} />
        <SmallMetric
          label="last checkpoint"
          value={!checkpoint_known ? 'unknown' : noCheckpoint ? 'none' : `v${last_checkpoint_version}`}
          sub={!checkpoint_known ? 'could not be determined'
            : `${versions_since_checkpoint} ${noCheckpoint ? 'commit' : 'version'}${versions_since_checkpoint === 1 ? '' : 's'}${noCheckpoint ? '' : ' ago'}`}
          accent={!checkpointOk ? 'var(--amber)' : noCheckpoint ? 'var(--text)' : 'var(--green)'}
        />
        <SmallMetric
          label="last vacuum"
          value={last_vacuum ? `v${last_vacuum.version}` : vacuumMissing}
          sub={last_vacuum ? fmtTs(last_vacuum.timestamp) : ''}
        />
        <SmallMetric
          label="last optimize"
          value={last_optimize ? `v${last_optimize.version}` : notFound}
          sub={last_optimize ? fmtTs(last_optimize.timestamp) : ''}
        />
      </div>

      {!last_vacuum && (
        <div data-testid="health-vacuum-note" style={{ fontSize: 11, color: 'var(--muted)', marginBottom: 8 }}>
          Spark does not log VACUUM on S3 by default, so it may have run.
        </div>
      )}

      {commits_skipped > 0 && (
        <div style={{ fontSize: 11, color: 'var(--amber)', marginBottom: 8 }}>
          ⚑ {commits_skipped} commit{commits_skipped === 1 ? '' : 's'} too large to read, so results may be out of date
        </div>
      )}

      {commits_without_info > 0 && (
        <div style={{ fontSize: 11, color: 'var(--amber)', marginBottom: 8 }}>
          ⚑ {commits_without_info} commit{commits_without_info === 1 ? ' does' : 's do'} not say what {commits_without_info === 1 ? 'it' : 'they'} did, so results may be out of date
        </div>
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
        <StatusPill ok={checkpointOk} warn={!checkpointOk} label={checkpointLabel} />
        <StatusPill ok={!!last_vacuum} label={last_vacuum ? 'vacuum has run' : vacuumMissingLabel} />
        {last_optimize && <StatusPill ok label="optimize has run" />}
        {last_schema_change &&
          <StatusPill ok={false} warn label={`schema changed v${last_schema_change.version}`} />}
      </div>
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

/** Green if ok, amber if warn, otherwise neutral. */
function StatusPill({ ok, warn, label }) {
  const color = warn ? 'var(--amber)' : ok ? 'var(--green)' : 'var(--muted2)'
  const bg = warn ? 'var(--amber-dim)' : ok ? 'var(--green-dim)' : 'var(--gray-dim)'
  const icon = warn ? '⚑' : ok ? '✓' : '–'
  const shadow = warn ? 'var(--shadow-glow-amber)' : ok ? 'var(--shadow-glow-green)' : 'none'
  const borderColor = warn ? 'rgba(251,191,36,0.4)' : ok ? 'rgba(74,222,128,0.4)' : 'var(--border)'
  return (
    <span style={{
      fontSize: 11, padding: '3px 9px', background: bg, color,
      borderRadius: 99, fontFamily: 'var(--font-sans)',
      fontWeight: 500,
      boxShadow: shadow,
      border: '1px solid ' + borderColor,
    }}>
      {icon} {label}
    </span>
  )
}
