#!/bin/sh
# Runs the suite, then gives the artifacts to whoever owns the mounted folder:
# the container runs as root, so on Linux they would otherwise belong to root.
npx playwright test
status=$?
if [ -d artifacts/test-results ]; then
  chown -R --reference=artifacts artifacts/test-results || true
fi
# The folder in the repository holds a .gitkeep. Without it, Docker has mounted an empty folder of its own.
if [ "$status" -ne 0 ] && [ ! -e artifacts/.gitkeep ]; then
  echo "Warning: this clone is not shared with the Docker VM, so screenshots and traces are not saved to e2e/artifacts/. See Troubleshooting in docs/docker.md." >&2
fi
exit $status
