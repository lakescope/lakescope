#!/bin/sh
# Builds the lakescope package, with the UI inside, into backend/dist/. Needs uv and Node.js 20 or newer.
set -eu
cd "$(dirname "$0")/.."

cd frontend
npm ci
npx vite build --outDir ../backend/lakescope/static --emptyOutDir

cd ../backend
rm -rf dist
uv build
