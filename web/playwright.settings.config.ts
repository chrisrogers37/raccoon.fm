import { defineConfig } from "@playwright/test";
import { delimiter, dirname } from "node:path";
const fixtures = process.env.SETTINGS_FIXTURE_BUILD === "1";
const port = Number(process.env.SETTINGS_TEST_PORT ?? 4175);
if (!Number.isInteger(port) || port < 1 || port > 65535) {
  throw new Error("SETTINGS_TEST_PORT must be a valid TCP port.");
}
const baseURL = `http://127.0.0.1:${port}`;
export default defineConfig({
  testDir: "./tests/settings-browser",
  testMatch: fixtures ? ["**/fixture.spec.ts", "**/raccoon.spec.ts"] : "**/settings.spec.ts",
  fullyParallel: false,
  workers: 1,
  timeout: 30000,
  expect: { timeout: 5000 },
  retries: 0,
  reporter: "list",
  outputDir: `./test-results/settings-${fixtures ? "fixtures" : "build"}`,
  use: {
    baseURL,
    browserName: "chromium",
    launchOptions: { chromiumSandbox: true, ...(process.env.GITHUB_ACTIONS ? { channel: "chrome" } : {}) },
    colorScheme: "dark",
    locale: "en-US",
    timezoneId: "America/New_York",
    trace: "retain-on-failure",
    screenshot: "only-on-failure",
  },
  projects: [
    { name: "settings-360", use: { viewport: { width: 360, height: 800 } } },
    {
      name: "settings-desktop",
      use: { viewport: { width: 1440, height: 1000 } },
    },
  ],
  webServer: {
    command: `npm run ${fixtures ? "build:fixtures" : "build"} && npm run preview -- --port ${port}`,
    url: `${baseURL}/settings`,
    reuseExistingServer: false,
    timeout: 120000,
    env: {
      CONTACT_ADDRESS: "support@example.invalid",
      PATH: `${dirname(process.execPath)}${delimiter}${process.env.PATH ?? ""}`,
    },
  },
});
