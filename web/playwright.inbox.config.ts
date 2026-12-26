import { defineConfig } from "@playwright/test";
import { delimiter, dirname } from "node:path";

const baseURL = "http://127.0.0.1:4203";
const output = "test-results/inbox-site";

export default defineConfig({
  testDir: "./tests/inbox-browser",
  outputDir: "test-results/inbox-browser",
  workers: 2,
  reporter: "list",
  use: {
    baseURL,
    browserName: "chromium",
    launchOptions: { chromiumSandbox: true, ...(process.env.GITHUB_ACTIONS ? { channel: "chrome" } : {}) },
    trace: "retain-on-failure",
    screenshot: "only-on-failure",
  },
  projects: [
    { name: "inbox-desktop", use: { viewport: { width: 1440, height: 1000 } } },
    { name: "inbox-360", use: { viewport: { width: 360, height: 800 } } },
  ],
  webServer: {
    command: `vite build --outDir ${output} && vite preview --host 127.0.0.1 --port 4203 --outDir ${output}`,
    url: baseURL,
    reuseExistingServer: false,
    env: {
      PATH: `${dirname(process.execPath)}${delimiter}${process.env.PATH ?? ""}`,
    },
  },
});
