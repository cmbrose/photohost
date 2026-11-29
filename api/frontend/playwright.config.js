import { defineConfig } from '@playwright/test';
import { fileURLToPath } from 'node:url';
import path from 'node:path';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..', '..');

export default defineConfig({
  testDir: './tests',
  fullyParallel: false,
  workers: 1,
  reporter: 'list',
  use: {
    baseURL: 'http://127.0.0.1:18080',
    headless: true,
    // Only the maintenance spec exercises the worker; elsewhere it would sit between page.route and the app.
    serviceWorkers: 'block',
    // Stands in for the plain-HTTP LAN address, which is not a secure context.
    launchOptions: { args: ['--host-resolver-rules=MAP lan.test 127.0.0.1'] },
  },
  webServer: {
    command: `"${process.env.PHOTOHOST_TEST_PYTHON || 'python'}" -m api.tests.browser_server`,
    cwd: root,
    url: 'http://127.0.0.1:18080/photos/api/health',
    reuseExistingServer: false,
    timeout: 30000,
  },
});
