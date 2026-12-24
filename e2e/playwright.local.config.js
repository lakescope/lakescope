import { defineConfig } from '@playwright/test'
import base from './playwright.config.js'

// Tests of the installed command, without Docker or S3:
//   LAKESCOPE="uvx --from ../backend/dist/<wheel> lakescope" npx playwright test -c playwright.local.config.js
const PORT = 8411

export default defineConfig(base, {
  testDir: './local',
  use: { baseURL: `http://127.0.0.1:${PORT}` },
  webServer: {
    command: `${process.env.LAKESCOPE || 'lakescope'} demo --no-browser --port ${PORT}`,
    url: `http://127.0.0.1:${PORT}/health`,
    gracefulShutdown: { signal: 'SIGTERM', timeout: 5000 },
  },
})
