import { expect, test } from "@playwright/test";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { createWriteStream } from "node:fs";
import { mkdir, readFile, writeFile } from "node:fs/promises";
import net from "node:net";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { createServer } from "vite";

const frontend = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const repository = path.resolve(frontend, "../..");

async function availablePort() {
  const server = net.createServer();
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  const port = server.address().port;
  await new Promise((resolve, reject) => server.close((error) => error ? reject(error) : resolve()));
  return port;
}

test("事件流在优雅停机、异常断流和服务恢复后自动恢复，取消后停止重连", async ({ page }, info) => {
  const port = await availablePort();
  const backendUrl = `http://127.0.0.1:${port}`;
  const state = info.outputPath("backend-state");
  const logPath = info.outputPath("backend.log");
  await mkdir(state, { recursive: true });
  const log = createWriteStream(logPath, { flags: "a" });
  const shutdowns = [];
  const requests = [];
  let backend;
  let vite;

  async function startBackend() {
    backend = spawn(process.env.ADAPTIVE_CONNECTIONS_TEST_PYTHON || path.join(repository, ".venv/bin/python"), [
      path.join(repository, "service/tests/fixtures/connections_server.py"), state, String(port),
    ], {
      env: { ...process.env, PYTHONPATH: path.join(repository, "service") },
      stdio: ["ignore", "pipe", "pipe"],
    });
    backend.stdout.pipe(log, { end: false });
    backend.stderr.pipe(log, { end: false });
    await expect.poll(async () => {
      if (backend.exitCode !== null || backend.signalCode !== null) throw new Error(await readFile(logPath, "utf8"));
      try {
        return (await fetch(`${backendUrl}/healthz`)).status;
      } catch {
        return 0;
      }
    }, { timeout: 10000 }).toBe(200);
  }

  async function stopBackend(signal = "SIGTERM") {
    const process = backend;
    if (!process) return;
    backend = undefined;
    if (process.exitCode !== null || process.signalCode !== null) return;
    const stopped = once(process, "exit");
    const started = Date.now();
    let timer;
    process.kill(signal);
    let result;
    try {
      result = await Promise.race([
        stopped,
        new Promise((_, reject) => { timer = setTimeout(() => reject(new Error("服务未及时结束")), 10000); }),
      ]);
    } catch (error) {
      process.kill("SIGKILL");
      await stopped;
      throw error;
    } finally {
      clearTimeout(timer);
    }
    const [code, receivedSignal] = result;
    const elapsed = Date.now() - started;
    if (signal === "SIGTERM") {
      expect(code === 0 || receivedSignal === "SIGTERM").toBe(true);
      expect(elapsed).toBeLessThan(10000);
    }
    shutdowns.push({ signal, code, receivedSignal, elapsed_ms: elapsed });
  }

  try {
    await startBackend();
    vite = await createServer({
      configFile: path.join(frontend, "vite.config.ts"),
      root: frontend,
      logLevel: "silent",
      server: { host: "127.0.0.1", port: 0, proxy: { "/api": backendUrl, "/healthz": backendUrl } },
    });
    await vite.listen();
    const base = `http://127.0.0.1:${vite.httpServer.address().port}`;
    page.on("request", (request) => {
      if (new URL(request.url()).pathname === "/api/v1/events") requests.push(request.url());
    });
    await page.goto(`${base}/test/stream.html`);
    await expect.poll(() => page.evaluate(() => window.snapshotStream.state.snapshots.length)).toBeGreaterThan(0);
    expect(await page.evaluate(() => window.snapshotStream.state.snapshots[0])).toBeNull();

    let delivered = await page.evaluate(() => window.snapshotStream.state.snapshots.length);
    await stopBackend();
    await expect.poll(() => page.evaluate(() => window.snapshotStream.state.status)).toBe("reconnecting");
    await startBackend();
    await expect.poll(() => page.evaluate(() => window.snapshotStream.state.snapshots.length)).toBeGreaterThan(delivered);
    await expect.poll(() => page.evaluate(() => window.snapshotStream.state.status)).toBe("connected");
    expect(await page.evaluate(() => window.snapshotStream.state.error)).toBe("");

    delivered = await page.evaluate(() => window.snapshotStream.state.snapshots.length);
    await stopBackend("SIGKILL");
    vite.httpServer.closeAllConnections();
    await expect.poll(() => page.evaluate(() => window.snapshotStream.state.status)).toBe("reconnecting");
    await startBackend();
    await expect.poll(() => page.evaluate(() => window.snapshotStream.state.snapshots.length)).toBeGreaterThan(delivered);
    await expect.poll(() => page.evaluate(() => window.snapshotStream.state.status)).toBe("connected");
    expect(await page.evaluate(() => window.snapshotStream.state.error)).toBe("");

    await page.evaluate(() => window.snapshotStream.stop());
    const stoppedRequests = requests.length;
    delivered = await page.evaluate(() => window.snapshotStream.state.snapshots.length);
    await stopBackend();
    await startBackend();
    await page.waitForTimeout(1500);
    expect(requests.length).toBe(stoppedRequests);
    expect(await page.evaluate(() => window.snapshotStream.state.snapshots.length)).toBe(delivered);
    await writeFile(info.outputPath("verification.json"), JSON.stringify({
      shutdowns, requests: requests.length,
      client: await page.evaluate(() => window.snapshotStream.state),
      cancelled_without_reconnect: true,
    }, null, 2) + "\n");
  } finally {
    await page.close();
    await vite?.close();
    await stopBackend();
    log.end();
  }
});
