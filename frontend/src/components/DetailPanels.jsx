import React from 'react'
import { s, OpBadge, Metric, Spinner, Warning, fmtBytes, fmtDuration, fmtRows, fmtTs } from './ui.jsx'

export function CommitDetail({ commits, selectedV }) {
  const c = commits?.find(x => x.version === selectedV)

  const writeAmp = c?.num_added_files && c.num_removed_files > 0
    ? (c.num_added_files / c.num_removed_files).toFixed(2)
    : null

  return (
    <div data-testid="commit-detail" style={s.card}>
      <div style={s.cardTitle}>
        ◈ commit detail
        {c && <span style={{ fontFamily: 'var(--font-mono)', color: 'var(--teal)', marginLeft: 4 }}>v{c.version}</span>}
      </div>

      {!c ? (
        <div style={{ color: 'var(--muted)', fontSize: 13 }}>
          {selectedV != null && commits?.length
            ? `v${selectedV} is not in the loaded history (v${commits.at(-1).version} to v${commits[0].version})`
            : 'select a commit to view details'}
        </div>
      ) : (
        <>
          {/* Operation + timestamp header */}
          <div style={{ display: 'flex', alignItems: 'center', gap: 10, marginBottom: 14, flexWrap: 'wrap' }}>
            <OpBadge op={c.operation} />
            <span style={{ fontFamily: 'var(--font-mono)', fontSize: 13, color: 'var(--text)' }}>
              {fmtTs(c.timestamp)}
            </span>
          </div>

          {/* User + duration meta row */}
          <div style={{ display: 'flex', gap: 20, marginBottom: 16, fontSize: 13, fontFamily: 'var(--font-mono)' }}>
            <MetaItem label="user" value={(c.user || '—').slice(0, 40)} />
            <MetaItem label="duration" value={fmtDuration(c.execution_time_ms)} />
          </div>

          {/* Stats grid */}
          <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr 1fr', gap: 8, marginBottom: 14 }}>
            <Metric label="files added" value={c.num_added_files ?? '—'} accent="var(--green)" />
            <Metric label="files removed" value={c.num_removed_files ?? '—'} accent={c.num_removed_files ? 'var(--red)' : undefined} />
            <Metric label="write amp" value={writeAmp ?? '—'} />
            <Metric label="rows out" value={fmtRows(c.num_output_rows)} />
            <Metric label="size" value={c.size_bytes ? fmtBytes(c.size_bytes) : '—'} />
          </div>

          {/* Parameters */}
          {Object.keys(c.parameters || {}).length > 0 && (
            <>
              <div style={{
                fontSize: 11, color: 'var(--muted)', fontFamily: 'var(--font-sans)',
                textTransform: 'uppercase', letterSpacing: '0.07em', marginBottom: 6,
              }}>parameters</div>
              <div style={{
                background: 'var(--surface2)', borderRadius: 'var(--radius)',
                padding: '10px 14px', fontFamily: 'var(--font-mono)', fontSize: 12,
                color: 'var(--muted2)', maxHeight: 140, overflowY: 'auto', lineHeight: 1.8,
              }}>
                {Object.entries(c.parameters).map(([k, v]) => (
                  <div key={k} style={{ marginBottom: 4 }}>
                    <span style={{ color: 'var(--muted)' }}>{k}:</span>{' '}
                    <span style={{ color: 'var(--text)', wordBreak: 'break-all', whiteSpace: 'pre-wrap' }}>{String(v)}</span>
                  </div>
                ))}
              </div>
            </>
          )}
        </>
      )}
    </div>
  )
}

function MetaItem({ label, value }) {
  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 2 }}>
      <div style={{ fontSize: 11, color: 'var(--muted)', fontFamily: 'var(--font-sans)', textTransform: 'uppercase', letterSpacing: '0.06em' }}>{label}</div>
      <div style={{ fontSize: 13, color: 'var(--text)', fontFamily: 'var(--font-mono)' }}>{value}</div>
    </div>
  )
}

function ColumnBadge({ color, children }) {
  return (
    <span data-testid="column-badge" style={{
      fontSize: 10, padding: '1px 6px', borderRadius: 4, whiteSpace: 'nowrap',
      background: `var(--${color}-dim)`, color: `var(--${color})`,
    }}>
      {children}
    </span>
  )
}

/** A type as text that prefers to wrap between nested fields. */
function ColumnType({ type }) {
  return type.split(/(?<=[<,])/).map((part, i) => <React.Fragment key={i}>{i > 0 && <wbr />}{part}</React.Fragment>)
}

/** unknown says why the columns cannot be determined, if so. The schema API then returns an error with the same text. */
export function SchemaPanel({ schema, partitionColumns, loading, error, unknown }) {
  const generatedCount = schema?.filter(f => f.generated_expression).length ?? 0
  const partitions = new Set(partitionColumns)
  return (
    <div data-testid="schema" style={s.card}>
      <div style={{ ...s.cardTitle, justifyContent: 'space-between' }}>
        <span>◈ schema</span>
        {generatedCount > 0 && (
          <span style={{ fontSize: 11, color: 'var(--purple)', fontWeight: 400, textTransform: 'none', letterSpacing: 0 }}>
            {generatedCount} generated
          </span>
        )}
      </div>
      {loading && <Spinner />}
      {unknown && !loading && <Warning>The columns are unknown. {unknown}.</Warning>}
      {error && !unknown && <div style={{ color: 'var(--red)', fontSize: 12 }}>⚠ {error}</div>}
      {schema?.map(f => (
        <div key={f.name} data-testid="schema-column" style={{
          padding: '6px 0', borderBottom: '0.5px solid var(--border)', overflowWrap: 'anywhere',
        }}>
          {/* A type that does not fit next to the name and badges moves to its own line */}
          <div style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: '3px 8px', fontSize: 12 }}>
            <span style={{ fontFamily: 'var(--font-mono)', color: 'var(--text)', flexGrow: 1 }}>{f.name}</span>
            {partitions.has(f.name) && <ColumnBadge color="teal">PARTITION</ColumnBadge>}
            {f.generated_expression && <ColumnBadge color="purple">GENERATED</ColumnBadge>}
            {!f.nullable && <ColumnBadge color="amber">NOT NULL</ColumnBadge>}
            <span data-testid="column-type" style={{ fontFamily: 'var(--font-mono)', color: 'var(--muted2)', fontSize: 11 }}>
              <ColumnType type={f.type} />
            </span>
          </div>
          {f.generated_expression && (
            <div style={{ fontFamily: 'var(--font-mono)', fontSize: 10, color: 'var(--purple)', opacity: 0.85, marginTop: 3 }}>
              AS ({f.generated_expression})
            </div>
          )}
          {f.metadata?.comment && (
            <div data-testid="column-comment" style={{ fontSize: 11, color: 'var(--muted)', marginTop: 3 }}>
              {String(f.metadata.comment)}
            </div>
          )}
        </div>
      ))}
    </div>
  )
}
