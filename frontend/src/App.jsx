import React, { useState, useEffect, useCallback, useRef } from 'react'
import { api } from './api.js'
import { filterCommits, freshnessInfo } from './commits.js'
import { Metric, Spinner, ErrorBox, Warning, fmtBytes, fmtRows } from './components/ui.jsx'
import PathBar from './components/PathBar.jsx'
import CommitTimeline from './components/CommitTimeline.jsx'
import { CommitDetail, SchemaPanel } from './components/DetailPanels.jsx'
import { FileCountChart, OpsChart, FileSizeChart } from './components/Charts.jsx'
import HealthPanel from './components/HealthPanel.jsx'
import FrequencyHeatmap from './components/FrequencyHeatmap.jsx'
import S3Sidebar from './components/S3Sidebar.jsx'
import EmptyState from './components/EmptyState.jsx'
import ShortcutsOverlay from './components/ShortcutsOverlay.jsx'

/** Loads data for a table. Data of another table, or from before a failed load, is never kept. */
function useAsync(fn) {
  const [data, setData] = useState(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState(null)
  const latest = useRef(null)

  const run = useCallback(async (path) => {
    const request = { path }
    if (latest.current?.path !== path) setData(null)
    latest.current = request
    setLoading(true)
    setError(null)
    let result = null
    let message = null
    try {
      result = await fn(path)
    } catch (e) {
      message = e.message
    }
    // A newer request has replaced this one, perhaps for another table
    if (latest.current !== request) return
    setData(result)
    setError(message)
    setLoading(false)
  }, [])

  return { data, loading, error, run }
}

function getRecent() {
  try { return JSON.parse(localStorage.getItem('lakescope_recent') || '[]') } catch { return [] }
}

const urlParam = (name) => new URLSearchParams(window.location.search).get(name)

/** The commit version in a link, or null if it is missing or not a version number. */
function versionFromUrl() {
  const v = urlParam('v') ?? ''
  return /^\d+$/.test(v) && Number.isSafeInteger(Number(v)) ? Number(v) : null
}

export default function App() {
  const info = useAsync(api.info)
  const history = useAsync(api.history)
  const schema = useAsync(api.schema)
  const files = useAsync(api.files)
  const health = useAsync(api.health)

  // Initialise from URL so refreshing and sharing links work
  const [path, setPath] = useState(() => urlParam('path') || '')
  const [selectedV, setSelectedV] = useState(versionFromUrl)
  const [filter, setFilter] = useState(() => urlParam('op') || 'ALL')
  const [sidebarOpen, setSidebarOpen] = useState(false)
  const [showShortcuts, setShowShortcuts] = useState(false)
  const [recentTables, setRecentTables] = useState(getRecent)
  const pathInputRef = useRef(null)

  const loadAll = useCallback(async (table = path) => {
    await Promise.all([info, history, schema, files, health].map(panel => panel.run(table)))
  }, [path])

  const handlePathChange = useCallback((newPath) => {
    setPath(newPath)
    setSelectedV(null)
    const recent = [newPath, ...getRecent().filter(x => x !== newPath)].slice(0, 5)
    localStorage.setItem('lakescope_recent', JSON.stringify(recent))
    setRecentTables(recent)
    loadAll(newPath)
  }, [loadAll])

  // Load URL path on first mount
  useEffect(() => {
    const urlPath = urlParam('path')
    if (urlPath) loadAll(urlPath)
  }, []) // eslint-disable-line react-hooks/exhaustive-deps

  // Auto-select most recent commit when history arrives (if nothing selected from URL)
  useEffect(() => {
    if (history.data && selectedV == null) {
      setSelectedV(history.data[0]?.version ?? null)
    }
  }, [history.data])

  // Keep URL in sync with UI state
  useEffect(() => {
    const url = new URL(window.location)
    const values = { path: path || null, v: selectedV, op: filter === 'ALL' ? null : filter }
    for (const [name, value] of Object.entries(values)) {
      if (value == null) url.searchParams.delete(name)
      else url.searchParams.set(name, value)
    }
    window.history.replaceState(null, '', url)
  }, [path, selectedV, filter])

  // Keyboard shortcuts
  useEffect(() => {
    /** Select the commit that many rows below the selected one, in the filtered list. */
    const selectNeighbor = (offset) => {
      const commits = filterCommits(history.data, filter)
      const index = commits.findIndex(c => c.version === selectedV)
      const neighbor = commits[index + offset]
      if (neighbor) setSelectedV(neighbor.version)
    }
    const handleKeyDown = (e) => {
      if (e.target.tagName === 'INPUT' || e.target.tagName === 'TEXTAREA') return

      if ((e.metaKey || e.ctrlKey) && e.key === 'k') {
        e.preventDefault()
        pathInputRef.current?.focus()
        return
      }
      if ((e.metaKey || e.ctrlKey) && e.key === 'b') {
        e.preventDefault()
        setSidebarOpen(o => !o)
        return
      }
      if (e.key === 'r' && !e.metaKey && !e.ctrlKey && !e.altKey) {
        e.preventDefault()
        if (path) loadAll()
        return
      }
      if (e.key === 'Escape') {
        setSidebarOpen(false)
        setShowShortcuts(false)
        return
      }
      if (e.key === '?') {
        setShowShortcuts(o => !o)
        return
      }
      if ((e.key === 'j' || e.key === 'ArrowDown') && history.data) {
        e.preventDefault()
        selectNeighbor(1)
        return
      }
      if ((e.key === 'k' || e.key === 'ArrowUp') && history.data) {
        e.preventDefault()
        selectNeighbor(-1)
      }
    }
    window.addEventListener('keydown', handleKeyDown)
    return () => window.removeEventListener('keydown', handleKeyDown)
  }, [history.data, selectedV, filter, path, loadAll])

  const anyLoading = info.loading || history.loading
  const hasData = !!info.data
  const freshness = freshnessInfo(history.data)

  return (
    <div style={{ display: 'flex', minHeight: '100vh' }}>
      {sidebarOpen && (
        <S3Sidebar
          currentPath={path}
          onSelect={handlePathChange}
          onClose={() => setSidebarOpen(false)}
        />
      )}
      <div style={{ flex: 1, minWidth: 0, overflowY: 'auto' }}>
        <div style={{ maxWidth: 1400, margin: '0 auto', padding: '20px 24px' }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: 12, marginBottom: 20 }}>
            <div style={{
              background: 'var(--gradient-accent)',
              WebkitBackgroundClip: 'text',
              WebkitTextFillColor: 'transparent',
              backgroundClip: 'text',
              fontSize: 20,
              fontWeight: 700,
              letterSpacing: '-0.02em',
              fontFamily: 'var(--font-sans)',
            }}>
              ▲ LakeScope
            </div>
            <div style={{
              fontSize: 11,
              color: 'var(--muted)',
              fontFamily: 'var(--font-sans)',
              marginTop: 2,
              letterSpacing: '0.02em',
            }}>
              delta lake inspector
            </div>
          </div>

          {info.error && <ErrorBox msg={info.error} />}

          <PathBar
            inputRef={pathInputRef}
            info={info.data}
            currentPath={path}
            onPathChange={handlePathChange}
            onRefresh={() => loadAll()}
            onToggleSidebar={() => setSidebarOpen(o => !o)}
            sidebarOpen={sidebarOpen}
            loading={anyLoading}
          />

          {!hasData && !anyLoading && (
            <EmptyState recentTables={recentTables} onSelect={handlePathChange} />
          )}

          {anyLoading && !hasData && (
            <div style={{ marginBottom: 20 }}><Spinner /></div>
          )}

          {info.data?.metadata_error && (
            <div data-testid="metadata-unknown">
              <Warning>{info.data.metadata_error}. The schema and partition columns are unknown.</Warning>
            </div>
          )}

          {/* Metrics — 4 cards; version/files/size are already in the sticky PathBar pills */}
          {hasData && (
            <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(160px, 1fr))', gap: 8, marginBottom: 20 }}>
              <Metric
                label="avg file size"
                value={fmtBytes(info.data.avg_file_size_bytes)}
                accent={info.data.avg_file_size_bytes < 10_485_760 ? 'var(--amber)' : undefined}
                tooltip="Average size per live file. The table health panel says whether OPTIMIZE would help." />
              <Metric
                label="total rows"
                value={fmtRows(info.data.total_rows)}
                tooltip="Rows in the live files, without rows removed by deletion vectors. Shows — when it is unknown: at least one file has no row count in its statistics, or the file statistics could not be read." />
              <Metric
                label="partitioned by"
                value={info.data.metadata_error ? 'unknown' : info.data.partition_columns?.join(', ') || 'none'}
                tooltip="Columns used to physically partition data into subdirectories. Queries filtering on these columns skip irrelevant partitions entirely." />
              <Metric
                label="data freshness"
                value={freshness?.label ?? '—'}
                accent={freshness?.accent}
                tooltip="Time since the last data-modifying operation (WRITE, MERGE, DELETE). Green = updated today, red = not updated in over 7 days." />
            </div>
          )}

          {hasData && (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 12, marginBottom: 12 }}>
              {/* Charts row — responsive */}
              <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(280px, 1fr))', gap: 12 }}>
                <FileCountChart commits={history.data} currentFileCount={info.data.num_files} />
                <OpsChart commits={history.data} />
                <FileSizeChart filesData={files.data} />
              </div>
              <HealthPanel
                health={health.data}
                loading={health.loading}
                error={health.error}
              />
              <FrequencyHeatmap commits={history.data} />
              {/* Timeline + sticky right-rail */}
              <div style={{ display: 'grid', gridTemplateColumns: '1fr 340px', gap: 12, alignItems: 'start' }}>
                <CommitTimeline
                  commits={history.data}
                  loading={history.loading}
                  error={history.error}
                  selectedV={selectedV}
                  onSelect={setSelectedV}
                  filter={filter}
                  onFilterChange={setFilter}
                />
                {/* Sticky: stays visible while scrolling the timeline */}
                <div style={{
                  display: 'flex', flexDirection: 'column', gap: 12,
                  position: 'sticky', top: 60,
                  maxHeight: 'calc(100vh - 72px)', overflowY: 'auto',
                }}>
                  <CommitDetail commits={history.data} selectedV={selectedV} />
                  <SchemaPanel
                    schema={schema.data}
                    partitionColumns={info.data.partition_columns}
                    loading={schema.loading}
                    error={schema.error}
                    unknown={info.data.metadata_error}
                  />
                </div>
              </div>
            </div>
          )}

          <div style={{
            marginTop: 20, textAlign: 'center', fontSize: 11,
            color: 'var(--muted)', fontFamily: 'var(--font-sans)',
          }}>
            LakeScope · reads directly from{' '}
            <span style={{ fontFamily: 'var(--font-mono)' }}>_delta_log/</span>{' '}
            via delta-rs + boto3 · no spark required
            <span style={{ marginLeft: 12, opacity: 0.5 }}>
              · press <kbd style={{ fontFamily: 'var(--font-mono)', fontSize: 10, padding: '1px 4px', background: 'var(--surface2)', border: '1px solid var(--border2)', borderRadius: 3 }}>?</kbd> for shortcuts
            </span>
          </div>
        </div>
      </div>

      {showShortcuts && <ShortcutsOverlay onClose={() => setShowShortcuts(false)} />}
    </div>
  )
}
