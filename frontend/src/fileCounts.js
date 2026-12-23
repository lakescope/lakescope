// Operations that change only metadata, or delete files that are no longer live
const NO_FILE_CHANGE = new Set([
  'VACUUM START', 'VACUUM END', 'CREATE TABLE', 'UPGRADE PROTOCOL', 'ADD FEATURE',
  'SET TBLPROPERTIES', 'UNSET TBLPROPERTIES', 'UPDATE TABLE METADATA', 'UPDATE FIELD METADATA',
  'ADD COLUMN', 'ADD COLUMNS', 'CHANGE COLUMN', 'RENAME COLUMN', 'REPLACE COLUMNS', 'DROP COLUMNS',
  'ADD CONSTRAINT', 'DROP CONSTRAINT',
])

/** Live files gained (or lost, if negative) in a commit; null if the commit does not say. */
function netFiles(commit) {
  const { num_added_files: added, num_removed_files: removed, operation = '', parameters } = commit
  if (added == null && removed == null) return NO_FILE_CHANGE.has(operation) ? 0 : null
  if (removed == null) {
    // Spark leaves this out for appends, and older versions also for overwrites
    const replaces = parameters?.mode === 'Overwrite' || operation.includes('REPLACE')
    return replaces ? null : added
  }
  return (added ?? 0) - removed
}

/**
 * Live file count after each commit, worked out backwards from the current count.
 * `commits` is newest first, and so is the result. Counts that cannot be known are null.
 */
export function fileCounts(commits, currentCount) {
  let count = currentCount ?? null
  return commits.map(commit => {
    const after = count
    const net = netFiles(commit)
    count = after == null || net == null || after < net ? null : after - net
    return after
  })
}
