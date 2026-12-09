import { defineConfig } from "@playwright/test";

export default defineConfig({
  testDir: "./test",
  testMatch: "connections.spec.mjs",
  workers: 1,
  reporter: "list",
  outputDir: "../../.work/web-recovery-fix/browser-artifacts",
  use: { browserName: "chromium", headless: true },
});
