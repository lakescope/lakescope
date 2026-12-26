const DAY_MS = 86_400_000

const DATA_OPERATIONS = new Set(['WRITE', 'MERGE', 'DELETE', 'CREATE TABLE', 'CREATE OR REPLACE TABLE'])
// A commit that was not read, or does not say what it did, may be the latest write. Then the freshness is unknown
const UNKNOWN_OPERATIONS = new Set(['NOT READ', 'UNKNOWN'])

/** The commits whose operation contains the filter, such as VACUUM END. The filter ALL keeps every commit. */
export function filterCommits(commits, filter) {
  return filter === 'ALL' ? commits : commits.filter(c => c.operation?.toUpperCase().includes(filter))
}

function fmtAge(ms) {
  const minutes = Math.floor(ms / 60_000)
  const hours = Math.floor(ms / 3_600_000)
  const days = Math.floor(ms / DAY_MS)
  if (minutes < 60) return `${minutes}m ago`
  if (hours < 24) return `${hours}h ago`
  if (days < 30) return `${days}d ago`
  return `${Math.floor(days / 30)}mo ago`
}

/** How long ago the data last changed, with a color for it, or null if that is unknown. */
export function freshnessInfo(commits) {
  if (!commits?.length) return null
  const last = commits.find(c => DATA_OPERATIONS.has(c.operation) || UNKNOWN_OPERATIONS.has(c.operation)) || commits[0]
  if (!last.timestamp || UNKNOWN_OPERATIONS.has(last.operation)) return null
  const age = Date.now() - last.timestamp
  return {
    label: fmtAge(age),
    accent: age < DAY_MS ? 'var(--green)' : age < 7 * DAY_MS ? undefined : 'var(--red)',
  }
}
