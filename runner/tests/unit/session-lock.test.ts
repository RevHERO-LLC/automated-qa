// Proves lib/session-lock.ts's withSessionLock actually serializes the
// worker-side re-login path across real OS PROCESSES — not just async tasks
// inside one process — which is what fileParallelism (vitest.config.ts)
// requires: it runs test FILES as separate processes, so an in-process
// mutex would guard nothing between them.
//
// No network, no Playwright, no staging: the "login" is a 150ms sleep plus a
// local file write, and the thing under test is the filesystem lock itself.
//
// The workers are started behind a barrier (see tests/support/lock-race-worker.ts):
// each writes ready-<pid> and waits for a `go` file, and this test writes `go`
// only when all of them are ready. Without it, the "unlocked" control needs two
// cold-started tsx processes to land inside one 150 ms window, which a loaded
// machine does not deliver (the control counted 1 login in 2 of 27 scheduled
// runs), and a broken lock could pass the "locked" test the same way: by the
// workers simply not overlapping.
import { describe, test, expect } from "vitest";
import { spawn, type ChildProcess } from "node:child_process";
import * as fs from "node:fs";
import * as path from "node:path";
import * as os from "node:os";
import { fileURLToPath } from "node:url";
import { createRequire } from "node:module";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const require = createRequire(import.meta.url);
// Resolve tsx's CLI entry point rather than shelling out to the `tsx`/`.CMD`
// bin shim, so this works identically on Windows and Linux CI (Node 20,
// per .github/workflows/ci.yml) without depending on PATH or a shell.
const tsxCli = require.resolve("tsx/cli");
const workerScript = path.resolve(__dirname, "../support/lock-race-worker.ts");
const runnerRoot = path.resolve(__dirname, "../..");

// How long every worker gets to boot and reach the barrier. A tsx cold start is about a second; this is generous
// enough for a heavily loaded machine and short enough to fail well inside the 20 s test cap.
const READY_TIMEOUT_MS = 15_000;

type Worker = { child: ChildProcess; done: Promise<void> };

function startWorker(sessionDir: string, mode: "locked" | "unlocked"): Worker {
  const child = spawn(process.execPath, [tsxCli, workerScript, sessionDir, mode], {
    cwd: runnerRoot,
    stdio: ["ignore", "ignore", "pipe"]
  });
  let stderr = "";
  child.stderr.on("data", (chunk) => {
    stderr += chunk.toString();
  });
  const done = new Promise<void>((resolve, reject) => {
    child.once("error", reject);
    child.once("exit", (code) => {
      if (code === 0) resolve();
      else reject(new Error(`lock-race-worker exited ${code}${stderr ? `: ${stderr}` : ""}`));
    });
  });
  return { child, done };
}

async function waitForWorkersReady(sessionDir: string, count: number): Promise<void> {
  const deadline = Date.now() + READY_TIMEOUT_MS;
  for (;;) {
    const ready = fs.readdirSync(sessionDir).filter((name) => /^ready-\d+$/.test(name)).length;
    if (ready >= count) return;
    if (Date.now() > deadline) {
      throw new Error(`only ${ready} of ${count} lock-race workers reached the start barrier within ${READY_TIMEOUT_MS} ms`);
    }
    await new Promise((resolve) => setTimeout(resolve, 10));
  }
}

async function raceWorkers(mode: "locked" | "unlocked", count: number): Promise<number> {
  const sessionDir = fs.mkdtempSync(path.join(os.tmpdir(), "qa-lock-race-"));
  const workers = Array.from({ length: count }, () => startWorker(sessionDir, mode));
  try {
    const exits = workers.map((w) => w.done);
    // A worker that dies while booting (a syntax error, a missing module) fails the test at once, instead of leaving the
    // others waiting at the barrier until the ready timeout.
    const anyWorkerFailed = new Promise<never>((_, reject) => exits.forEach((p) => p.catch(reject)));
    await Promise.race([waitForWorkersReady(sessionDir, count), anyWorkerFailed]);
    // All booted: release them together. From here the workers race inside the same few milliseconds.
    fs.writeFileSync(path.join(sessionDir, "go"), "");
    await Promise.all(exits);
    const loginsLog = path.join(sessionDir, "logins.log");
    if (!fs.existsSync(loginsLog)) return 0;
    return fs.readFileSync(loginsLog, "utf8").split("\n").filter(Boolean).length;
  } finally {
    for (const w of workers) w.child.kill();
    fs.rmSync(sessionDir, { recursive: true, force: true, maxRetries: 5, retryDelay: 50 });
  }
}

describe("withSessionLock — cross-process login serialization (#qa-login-429)", () => {
  test("WITHOUT the lock, concurrent processes each log in independently (>1)", async () => {
    const logins = await raceWorkers("unlocked", 6);
    expect(logins).toBeGreaterThan(1);
  }, 20_000);

  test("WITH the lock, exactly one process logs in per role", async () => {
    const logins = await raceWorkers("locked", 6);
    expect(logins).toBe(1);
  }, 20_000);
});
