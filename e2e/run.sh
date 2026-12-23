#!/bin/sh
# Runs the suite, then gives the artifacts to whoever owns the mounted folder:
# the container runs as root, so on Linux they would otherwise belong to root.
npx playwright test
status=$?
if [ -d artifacts/test-results ]; then
  chown -R --reference=artifacts artifacts/test-results || true
fi
exit $status
