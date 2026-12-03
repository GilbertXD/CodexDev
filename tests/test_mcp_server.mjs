#!/usr/bin/env node
/**
 * End-to-end stdio JSON-RPC test for the Codex Dev Monitor MCP App server.
 * Verifies:
 *  - initialize handshake
 *  - tools/list (exact 4 minimal-privilege tools, aux_pane + global entrypoints, zero execution/git/sandbox tools)
 *  - resources/read (`ui://codex-dev/monitor.html`, MIME `text/html;profile=mcp-app`)
 *  - Initial Page default on `open_monitor({})` + explicit task inspection on `open_monitor({ task_id })`
 *  - `refresh_model_catalog` & `update_builder_model_policy` (persistence, running-task isolation, strict validation)
 *  - A Monitor snapshot of files actually written by CLI execution and a protocol retry
 */
import assert from "node:assert/strict";
import { execFileSync, spawn } from "node:child_process";
import { chmodSync, mkdtempSync, mkdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = dirname(fileURLToPath(import.meta.url));
const repoRoot = resolve(__dirname, "..");
const serverPath = process.argv[2]
  ? resolve(process.argv[2])
  : resolve(__dirname, "../mcp-app/dist/server.mjs");

// Create temporary CODEX_DEV_HOME with mock codex config and a realistic task snapshot
const tempHome = mkdtempSync(join(tmpdir(), "codex-dev-mcp-test-"));
const taskId = "cd-20261122-mcp01";
const taskDir = join(tempHome, "tasks", taskId);
mkdirSync(taskDir, { recursive: true });

// Counting wrapper around Python CLI to verify mtime caching (zero Python spawns during unchanged UI polling)
const cliCountFile = join(tempHome, "cli_calls.log");
const cliWrapper = join(tempHome, "counted_cli.sh");
writeFileSync(
  cliWrapper,
  `#!/bin/sh\necho "$*" >> "${cliCountFile}"\nexec python3 -m codex_dev.cli "$@"\n`,
);
chmodSync(cliWrapper, 0o755);
const readCliCalls = () => {
  try {
    return readFileSync(cliCountFile, "utf-8").trim().split("\n").filter(Boolean);
  } catch {
    return [];
  }
};

writeFileSync(
  join(tempHome, "config.json"),
  JSON.stringify({
    version: 1,
    codex_binary: `python3 ${resolve(__dirname, "mock_codex.py")}`,
    sandbox_mode: "workspace-write",
    builder: { preflight_connectivity: false },
    model_policy: {
      mode: "auto",
      locked: false,
      default_model: "gpt-6-luna",
      reasoning_effort: "medium",
      effort_locked: false,
      max_auto_effort: "low",
    },
  }),
);

writeFileSync(
  join(tempHome, "active_task.json"),
  JSON.stringify({ task_id: taskId, repo_path: "/tmp/demo-repo", name: "MCP Monitor Verification" }),
);
writeFileSync(
  join(taskDir, "task.json"),
  JSON.stringify({
    task_id: taskId,
    name: "MCP Monitor Verification",
    repo_path: "/tmp/demo-repo",
    base_branch: "main",
    branch: `codex-dev/${taskId}`,
    worktree_path: join(tempHome, "worktrees", taskId),
    created_at: new Date().toISOString(),
  }),
);
writeFileSync(
  join(taskDir, "state.json"),
  JSON.stringify({
    task_id: taskId,
    name: "MCP Monitor Verification",
    status: "REVIEWING",
    current_phase: "review",
    current_agent: "Antigravity (Reviewer)",
    phases: { plan: "completed", execute: "completed", verify: "completed", review: "running" },
    model_policy: { mode: "manual", locked: true, current_model: "gpt-6-luna", reviewer_model: "inherit_session" },
    repair_round: 1,
    max_repair_rounds: 3,
    token_usage: { available: true, input_tokens: 2100, cached_input_tokens: 800, output_tokens: 450, total_tokens: 2550 },
    diff_stats: {
      files_changed_count: 2,
      total_insertions: 48,
      total_deletions: 7,
      files: [
        { path: "src/app.py", change_type: "modified", insertions: 30, deletions: 7 },
        { path: "tests/test_app.py", change_type: "added", insertions: 18, deletions: 0 },
      ],
    },
    verification_summary: {
      passed: true,
      commands_total: 1,
      commands_passed: 1,
      commands_failed: 0,
      skipped_tests_total: 2,
      skipped_tests: ["TestProjectLifecycle", "TestRepositoryLifecycle"],
      contract_valid: true,
      blocking_audit_issues: 0,
      warnings: 1,
      checks: [
        {
          name: "python:unittest",
          kind: "test",
          command: "python3 -m unittest",
          passed: true,
          exit_code: 0,
          duration_sec: 0.24,
          skipped_count: 2,
        },
      ],
    },
    latest_review: {
      round: 0,
      verdict: "request_changes",
      summary: "Add boundary check for empty input",
      issues: ["Handle empty list cleanly"],
      reviewer_model: "Antigravity (session model)",
      timestamp: new Date().toISOString(),
    },
    updated_at: new Date().toISOString(),
  }),
);
writeFileSync(
  join(taskDir, "events.jsonl"),
  `${JSON.stringify({ seq: 1, timestamp: new Date().toISOString(), phase: "execute", agent: "Codex CLI (Builder)", type: "codex_invoked", message: "Builder running" })}\n`,
);

const child = spawn(process.execPath, [serverPath], {
  env: {
    ...process.env,
    CODEX_DEV_HOME: tempHome,
    CODEX_DEV_CLI_BIN: cliWrapper,
    CODEX_DEV_DISABLE_AUTO_DISCOVERY: "1",
    PYTHONPATH: join(repoRoot, "src"),
  },
  stdio: ["pipe", "pipe", "pipe"],
});

let buffer = "";
const pending = new Map();

child.stdout.on("data", (chunk) => {
  buffer += chunk.toString("utf-8");
  let idx;
  while ((idx = buffer.indexOf("\n")) !== -1) {
    const line = buffer.slice(0, idx).trim();
    buffer = buffer.slice(idx + 1);
    if (!line) continue;
    const msg = JSON.parse(line);
    if (msg.id !== undefined && pending.has(msg.id)) {
      const { resolve: res } = pending.get(msg.id);
      pending.delete(msg.id);
      res(msg);
    }
  }
});

let stderrText = "";
child.stderr.on("data", (c) => {
  stderrText += c.toString("utf-8");
});

function rpc(id, method, params = {}) {
  return new Promise((res, rej) => {
    const timer = setTimeout(() => rej(new Error(`RPC timeout for ${method}: ${stderrText}`)), 8000);
    pending.set(id, {
      resolve: (msg) => {
        clearTimeout(timer);
        res(msg);
      },
    });
    child.stdin.write(`${JSON.stringify({ jsonrpc: "2.0", id, method, params })}\n`);
  });
}

try {
  // 1. Initialize
  const initResp = await rpc(1, "initialize", {
    protocolVersion: "2025-03-26",
    capabilities: {
      extensions: {
        "io.modelcontextprotocol/ui": { mimeTypes: ["text/html;profile=mcp-app"] },
        "com.google.antigravity/ui": { entrypoints: ["aux_pane", "global", "file"] },
      },
    },
    clientInfo: { name: "codex-dev-test-host", version: "1.0.0" },
  });
  assert.ok(initResp.result?.serverInfo?.name === "codex-dev-monitor", "Unexpected serverInfo");

  child.stdin.write(`${JSON.stringify({ jsonrpc: "2.0", method: "notifications/initialized" })}\n`);

  // 2. Verify tools/list exposes exact 4 minimal-privilege tools (no exec/git/sandbox tools)
  const toolsResp = await rpc(2, "tools/list", {});
  const tools = toolsResp.result?.tools || [];
  const toolNames = tools.map((t) => t.name).sort();
  assert.deepEqual(
    toolNames,
    ["get_monitor_snapshot", "open_monitor", "refresh_model_catalog", "update_builder_model_policy"],
    `Unexpected tools list: ${toolNames.join(", ")}`,
  );
  for (const t of tools) {
    assert.equal(t.annotations?.destructiveHint, false, `Tool ${t.name} must be destructiveHint=false`);
  }
  const openTool = tools.find((t) => t.name === "open_monitor");
  assert.equal(openTool.annotations?.readOnlyHint, true);
  assert.equal(openTool._meta?.ui?.resourceUri, "ui://codex-dev/monitor.html");
  const entrypoints = openTool._meta?.["com.google.antigravity/ui"]?.entrypoints || [];
  assert.ok(entrypoints.some((e) => e.type === "aux_pane"), "open_monitor must declare aux_pane entrypoint");

  for (const appOnly of ["get_monitor_snapshot", "refresh_model_catalog", "update_builder_model_policy"]) {
    const t = tools.find((x) => x.name === appOnly);
    assert.deepEqual(t._meta?.ui?.visibility, ["app"], `${appOnly} must be app-only`);
  }
  assert.equal(tools.find((t) => t.name === "get_monitor_snapshot").annotations?.readOnlyHint, true);

  // 3. Verify resources/read serves bundled single-file HTML with mcp-app MIME type
  const resResp = await rpc(3, "resources/read", { uri: "ui://codex-dev/monitor.html" });
  const content = resResp.result?.contents?.[0];
  assert.equal(content?.mimeType, "text/html;profile=mcp-app");
  assert.ok(content?.text?.includes("CODEX DEV"), "Monitor HTML missing expected markup");
  assert.ok(content?.text?.includes("model-config-panel"), "Monitor HTML missing Builder model config panel");

  // 4. Verify open_monitor({}) opens Initial Page by default and consumes Python's single-source-of-truth auto_preview
  const homeCall = await rpc(4, "tools/call", { name: "open_monitor", arguments: {} });
  const homeSc = homeCall.result?.structuredContent;
  assert.equal(homeSc?.selected_task_id, null, "open_monitor without task_id must default to Initial Page");
  assert.equal(homeSc?.state, null);
  assert.equal(homeSc?.tasks?.length, 1);
  assert.equal(homeSc?.model_config?.policy?.mode, "auto");
  // Proves Python (not TS) computed auto_preview respecting max_auto_effort="low"
  assert.equal(homeSc?.model_config?.auto_preview?.high?.effort, "low");
  const callsAfterOpen = readCliCalls().length;
  assert.equal(callsAfterOpen, 1, `Expected exactly 1 initial Python CLI call, got ${callsAfterOpen}`);

  // 5. Verify open_monitor({ task_id }) and repeated get_monitor_snapshot polls hit mtime cache with ZERO extra Python spawns
  const openCall = await rpc(5, "tools/call", { name: "open_monitor", arguments: { task_id: taskId } });
  const sc = openCall.result?.structuredContent;
  assert.equal(sc?.selected_task_id, taskId);
  assert.equal(sc?.state?.status, "REVIEWING");
  assert.equal(sc?.state?.model_policy?.current_model, "gpt-6-luna");
  assert.equal(sc?.state?.diff_stats?.files_changed_count, 2);
  assert.equal(sc?.state?.token_usage?.total_tokens, 2550);
  assert.equal(sc?.state?.verification_summary?.skipped_tests_total, 2);
  const summaryText = openCall.result?.content?.[0]?.text || "";
  assert.ok(summaryText.includes("2 skipped"), `Expected plain-text summary to mention skipped tests, got: ${summaryText}`);

  const pollCall = await rpc(6, "tools/call", { name: "get_monitor_snapshot", arguments: { task_id: taskId } });
  assert.equal(pollCall.result?.structuredContent?.events?.length, 1);
  assert.equal(readCliCalls().length, callsAfterOpen, "Polling unchanged config/catalog must NOT spawn Python CLI");

  // 6. Verify refresh_model_catalog directly consumes Python's returned model_config (1 CLI call, zero follow-up spawn)
  const callsBeforeRef = readCliCalls().length;
  const refCall = await rpc(7, "tools/call", { name: "refresh_model_catalog", arguments: {} });
  assert.ok(!refCall.result?.isError, `refresh_model_catalog failed: ${JSON.stringify(refCall.result)}`);
  const refMc = refCall.result?.structuredContent?.model_config;
  assert.equal(refMc?.catalog_source, "app_server");
  assert.ok(refMc?.source_updated_at, "source_updated_at must be populated by Python");
  assert.ok(refMc?.attempted_at, "attempted_at must be populated by Python");
  assert.ok(refMc?.models?.some((m) => m.id === "gpt-6.2-sol"));
  assert.equal(readCliCalls().length, callsBeforeRef + 1, "refresh_model_catalog must directly use Python's returned model_config");

  // 7. Verify update_builder_model_policy directly consumes Python's returned model_config, persists config without touching running task, and rejects invalid/privileged fields
  const callsBeforeUpd = readCliCalls().length;
  const updCall = await rpc(8, "tools/call", {
    name: "update_builder_model_policy",
    arguments: {
      mode: "manual",
      default_model: "gpt-6.2-sol",
      locked: true,
      reasoning_effort: "high",
      effort_locked: true,
    },
  });
  assert.ok(!updCall.result?.isError, `update_builder_model_policy failed: ${JSON.stringify(updCall.result)}`);
  assert.equal(readCliCalls().length, callsBeforeUpd + 1, "update_builder_model_policy must directly use Python's returned model_config");
  const persistedCfg = JSON.parse(readFileSync(join(tempHome, "config.json"), "utf-8"));
  assert.equal(persistedCfg.model_policy.mode, "manual");
  assert.equal(persistedCfg.model_policy.default_model, "gpt-6.2-sol");
  assert.equal(persistedCfg.model_policy.locked, true);
  assert.equal(persistedCfg.model_policy.reasoning_effort, "high");
  assert.equal(persistedCfg.model_policy.effort_locked, true);
  // Running task state.json must remain untouched
  const runningState = JSON.parse(readFileSync(join(taskDir, "state.json"), "utf-8"));
  assert.equal(runningState.model_policy.current_model, "gpt-6-luna");

  // Disallowed extra field (sandbox_mode) rejected by strict schema
  const badField = await rpc(9, "tools/call", {
    name: "update_builder_model_policy",
    arguments: { mode: "auto", sandbox_mode: "danger-full-access" },
  });
  assert.ok(badField.error || badField.result?.isError, "sandbox_mode injection must be rejected");
  // Disallowed effort ("max") rejected
  const badEffort = await rpc(10, "tools/call", {
    name: "update_builder_model_policy",
    arguments: { mode: "manual", default_model: "gpt-6.2-sol", reasoning_effort: "max" },
  });
  assert.ok(badEffort.error || badEffort.result?.isError, "max effort must be rejected");
  // Unknown model ID rejected
  const badModel = await rpc(11, "tools/call", {
    name: "update_builder_model_policy",
    arguments: { mode: "manual", default_model: "unknown-model-999", reasoning_effort: "medium" },
  });
  assert.ok(badModel.error || badModel.result?.isError, "unknown model ID must be rejected");

  // 8. Verify tail-only reading on large (>300KB) events.jsonl & bounded task listing (>30 tasks)
  const bigLines = [];
  for (let i = 1; i <= 1800; i++) {
    bigLines.push(
      JSON.stringify({
        seq: i,
        timestamp: new Date().toISOString(),
        phase: "execute",
        agent: "Codex CLI (Builder)",
        type: "codex_command",
        message: `Event ${i} ${"x".repeat(160)}`,
      }),
    );
  }
  writeFileSync(join(taskDir, "events.jsonl"), `${bigLines.join("\n")}\n`);
  for (let j = 1; j <= 30; j++) {
    const oldId = `cd-20261101-old${String(j).padStart(2, "0")}`;
    const oldDir = join(tempHome, "tasks", oldId);
    mkdirSync(oldDir, { recursive: true });
    writeFileSync(join(oldDir, "task.json"), JSON.stringify({ task_id: oldId, name: `Old ${j}`, repo_path: "/tmp/old" }));
    writeFileSync(
      join(oldDir, "state.json"),
      JSON.stringify({
        task_id: oldId,
        name: `Old ${j}`,
        status: "COMPLETED",
        current_phase: "deliver",
        updated_at: `2026-11-01T00:${String(j).padStart(2, "0")}:00.000Z`,
      }),
    );
  }
  const t0 = Date.now();
  const bigCall = await rpc(12, "tools/call", { name: "get_monitor_snapshot", arguments: { task_id: taskId, events_limit: 25 } });
  const elapsedMs = Date.now() - t0;
  const bigSc = bigCall.result?.structuredContent;
  assert.equal(bigSc?.events?.length, 25);
  assert.equal(bigSc?.events?.[24]?.seq, 1800);
  assert.equal(bigSc?.tasks?.length, 25);
  assert.ok(elapsedMs < 2000, `Expected fast bounded snapshot read, took ${elapsedMs}ms`);

  // 9. Poll a real task after the CLI has executed a Builder round and protocol retry.
  const cliRepo = join(tempHome, "cli-repo");
  mkdirSync(cliRepo);
  const git = (...args) => execFileSync("git", args, { cwd: cliRepo, stdio: "pipe" });
  git("init", "-b", "main");
  writeFileSync(join(cliRepo, "calc.py"), "def add(a, b):\n    return a + b\n");
  git("add", "calc.py");
  git("-c", "user.name=MCP Test", "-c", "user.email=mcp@example.com", "commit", "-m", "Fixture");
  const runCli = (...args) => JSON.parse(execFileSync("python3", ["-m", "codex_dev.cli", ...args], {
    encoding: "utf-8",
    env: {
      ...process.env,
      CODEX_DEV_HOME: tempHome,
      CODEX_DEV_DISABLE_AUTO_DISCOVERY: "1",
      PYTHONPATH: join(repoRoot, "src"),
      MOCK_CODEX_SCENARIO: "invalid_schema_once_then_valid",
      MOCK_CODEX_RECORD_FILE: join(tempHome, "cli-builder-attempts.json"),
    },
  }));
  const cliTask = runCli("init", "--name", "CLI execution snapshot", "--repo", cliRepo).task.task_id;
  const plan = "# Add multiply()\n\n## Target Files\n- `calc.py`\n";
  assert.equal(runCli("plan", "--task-id", cliTask, "--plan-text", plan).state.status, "PLANNED");
  const executed = runCli("execute", "--task-id", cliTask, "--timeout", "30");
  assert.equal(executed.ok, true);
  assert.equal(executed.state.status, "VERIFYING");
  assert.equal(executed.state.protocol_retry_count, 1);
  assert.equal(executed.state.quotas.verify_repair_count, 0);

  const actual = await rpc(13, "tools/call", { name: "get_monitor_snapshot", arguments: { task_id: cliTask } });
  const snapshot = actual.result?.structuredContent;
  assert.equal(snapshot?.task?.task_id, cliTask);
  assert.deepEqual(snapshot.state, executed.state);
  assert.equal(snapshot.checkpoints.at(-1)?.checkpoint_id, executed.checkpoint.checkpoint_id);
  assert.equal(snapshot.result?.diff_cross_check?.has_discrepancy, false);
  const expectedTypes = [
    "builder_started", "protocol_retry_started", "protocol_retry_succeeded", "checkpoint_created", "builder_completed",
  ];
  const executionTypes = snapshot.events.map((event) => event.type).filter((type) => expectedTypes.includes(type));
  assert.deepEqual(executionTypes, expectedTypes);

  console.log(`  OK: MCP App server (${serverPath}) passed protocol, read-only, UI, bounded polling, and CLI execution snapshot checks (${elapsedMs}ms tail read).`);
} finally {
  child.kill();
  rmSync(tempHome, { recursive: true, force: true });
}
