import { execFile } from "node:child_process";
import { readFileSync, existsSync, statSync } from "node:fs";
import { homedir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { StdioServerTransport } from "@modelcontextprotocol/sdk/server/stdio.js";
import {
  registerAppResource,
  registerAppTool,
  RESOURCE_MIME_TYPE,
} from "@modelcontextprotocol/ext-apps/server";
import { z } from "zod";
import {
  emptyModelConfigSnapshot,
  formatPlainTextSummary,
  getCodexDevHome,
  getModelConfigFilesStamp,
  type ModelConfigSnapshot,
  readMonitorSnapshot,
} from "./stateReader.js";

const __dirname = dirname(fileURLToPath(import.meta.url));
const MONITOR_URI = "ui://codex-dev/monitor.html";

let cachedHtml: { path: string; mtimeMs: number; text: string } | null = null;
let cachedModelConfig: { home: string; stamp: string; value: ModelConfigSnapshot } | null = null;
let modelConfigInFlight: Promise<ModelConfigSnapshot> | null = null;
let bgDiscovery: Promise<void> | null = null;

function runOrchestratorCli(args: string[], timeoutMs = 25000): Promise<Record<string, unknown>> {
  const home = getCodexDevHome();
  const envCli = (process.env.CODEX_DEV_CLI_BIN || "").trim();
  let cmd = "codex-dev";
  let prefix: string[] = [];
  if (envCli) {
    const parts = envCli.split(/\s+/).filter(Boolean);
    cmd = parts[0];
    prefix = parts.slice(1);
  } else if (existsSync(join(home, "runtime", "run_cli.py"))) {
    cmd = "python3";
    prefix = [join(home, "runtime", "run_cli.py")];
  } else if (existsSync(join(homedir(), ".local", "bin", "codex-dev"))) {
    cmd = join(homedir(), ".local", "bin", "codex-dev");
  }

  return new Promise((resolve, reject) => {
    execFile(
      cmd,
      [...prefix, "--home", home, ...args],
      { env: { ...process.env, CODEX_DEV_HOME: home }, timeout: timeoutMs, maxBuffer: 4 * 1024 * 1024 },
      (err, stdout, stderr) => {
        const out = String(stdout || "").trim();
        const errText = String(stderr || "").trim();
        if (err) {
          for (const raw of [errText, out]) {
            if (!raw) continue;
            try {
              const doc = JSON.parse(raw) as Record<string, unknown>;
              if (typeof doc.error === "string" && doc.error.trim()) {
                reject(new Error(doc.error.trim()));
                return;
              }
            } catch {
              // ignore non-JSON
            }
          }
          reject(new Error(errText || out || err.message));
          return;
        }
        try {
          resolve(out ? (JSON.parse(out) as Record<string, unknown>) : {});
        } catch (e) {
          reject(new Error(`Invalid JSON from orchestrator: ${e instanceof Error ? e.message : String(e)}`));
        }
      },
    );
  });
}

function extractModelConfig(cliDoc: Record<string, unknown>): ModelConfigSnapshot | null {
  const mc = cliDoc?.model_config;
  if (mc && typeof mc === "object") {
    return mc as ModelConfigSnapshot;
  }
  return null;
}

function storeModelConfigCache(mc: ModelConfigSnapshot): ModelConfigSnapshot {
  const home = getCodexDevHome();
  cachedModelConfig = { home, stamp: getModelConfigFilesStamp(home), value: mc };
  return mc;
}

async function getModelConfig(forceCli = false): Promise<ModelConfigSnapshot> {
  const home = getCodexDevHome();
  const stamp = getModelConfigFilesStamp(home);
  if (!forceCli && cachedModelConfig && cachedModelConfig.home === home && cachedModelConfig.stamp === stamp) {
    return cachedModelConfig.value;
  }
  if (!forceCli && modelConfigInFlight) {
    return modelConfigInFlight;
  }
  const job = runOrchestratorCli(["models", "--no-refresh"], 10000)
    .then((doc) => {
      const mc = extractModelConfig(doc) || emptyModelConfigSnapshot("Orchestrator returned no model_config payload.");
      return storeModelConfigCache(mc);
    })
    .catch((err) => {
      const msg = err instanceof Error ? err.message : String(err);
      return cachedModelConfig && cachedModelConfig.home === home
        ? cachedModelConfig.value
        : emptyModelConfigSnapshot(`Failed to read Builder model config: ${msg}`);
    })
    .finally(() => {
      if (modelConfigInFlight === job) {
        modelConfigInFlight = null;
      }
    });
  if (!forceCli) {
    modelConfigInFlight = job;
  }
  return job;
}

function maybeRefreshInBackground(mc: ModelConfigSnapshot): void {
  if (process.env.CODEX_DEV_DISABLE_AUTO_DISCOVERY === "1" || bgDiscovery) return;
  if (!mc.stale_catalog) return;
  // Delegate TTL + failure backoff check to Python `codex-dev models` (no --refresh)
  bgDiscovery = runOrchestratorCli(["models"], 20000)
    .then((doc) => {
      const updated = extractModelConfig(doc);
      if (updated) storeModelConfigCache(updated);
    })
    .catch(() => undefined)
    .finally(() => {
      bgDiscovery = null;
    });
}

const UpdatePolicySchema = z
  .object({
    mode: z.enum(["auto", "manual"]),
    default_model: z.string().trim().min(1).nullable().optional(),
    locked: z.boolean().optional(),
    reasoning_effort: z.enum(["low", "medium", "high", "xhigh"]).nullable().optional(),
    effort_locked: z.boolean().optional(),
  })
  .strict();

function loadMonitorHtml(): string {
  const candidates = [
    join(__dirname, "monitor.html"),
    join(__dirname, "index.html"),
    join(__dirname, "../dist/monitor.html"),
    join(__dirname, "../dist/index.html"),
  ];
  for (const p of candidates) {
    if (existsSync(p)) {
      let mtimeMs = 0;
      try {
        mtimeMs = statSync(p).mtimeMs;
      } catch {
        mtimeMs = 0;
      }
      if (cachedHtml && cachedHtml.path === p && cachedHtml.mtimeMs === mtimeMs) {
        return cachedHtml.text;
      }
      const text = readFileSync(p, "utf-8");
      cachedHtml = { path: p, mtimeMs, text };
      return text;
    }
  }
  throw new Error(`Bundled monitor HTML not found. Searched: ${candidates.join(", ")}`);
}

export function createMonitorServer(): McpServer {
  const server = new McpServer({
    name: "codex-dev-monitor",
    version: "1.0.0",
  });

  // 1. Primary read-only sidebar / global entrypoint tool
  registerAppTool(
    server,
    "open_monitor",
    {
      title: "Codex Dev Monitor",
      description:
        "Open the Codex Dev Monitor side panel on the Initial Page (or a specific task when task_id is provided), with live task telemetry and default Builder model configuration for new tasks.",
      inputSchema: z.object({
        task_id: z
          .string()
          .optional()
          .describe("Optional task ID to inspect; omit to open the Initial Page."),
      }),
      annotations: {
        readOnlyHint: true,
        destructiveHint: false,
        idempotentHint: true,
        openWorldHint: false,
      },
      _meta: {
        ui: {
          resourceUri: MONITOR_URI,
        },
        "com.google.antigravity/ui": {
          entrypoints: [
            { type: "aux_pane", title: "Codex Dev Monitor" },
            { type: "global", title: "Codex Dev Monitor" },
          ],
        },
      },
    },
    async (args: { task_id?: string }) => {
      const mc = await getModelConfig();
      maybeRefreshInBackground(mc);
      // Lightweight initial snapshot so open_monitor responds immediately; UI polls full history via get_monitor_snapshot.
      const snapshot = readMonitorSnapshot(args?.task_id, 40, mc);
      return {
        content: [
          {
            type: "text" as const,
            text: formatPlainTextSummary(snapshot),
          },
        ],
        structuredContent: snapshot as unknown as Record<string, unknown>,
      };
    },
  );

  // 2. App-only strictly read-only polling tool for live state refresh inside the iframe
  registerAppTool(
    server,
    "get_monitor_snapshot",
    {
      title: "Get Codex Dev Snapshot",
      description: "Read-only live snapshot of Codex Dev orchestrator task state for the monitor view.",
      inputSchema: z.object({
        task_id: z.string().optional(),
        events_limit: z.number().int().min(10).max(200).optional(),
      }),
      annotations: {
        readOnlyHint: true,
        destructiveHint: false,
        idempotentHint: true,
        openWorldHint: false,
      },
      _meta: {
        ui: {
          resourceUri: MONITOR_URI,
          visibility: ["app"],
        },
      },
    },
    async (args: { task_id?: string; events_limit?: number }) => {
      const mc = await getModelConfig();
      const snapshot = readMonitorSnapshot(args?.task_id, args?.events_limit ?? 80, mc);
      return {
        content: [
          {
            type: "text" as const,
            text: formatPlainTextSummary(snapshot),
          },
        ],
        structuredContent: snapshot as unknown as Record<string, unknown>,
      };
    },
  );

  // 3. App-only model catalog discovery refresh (isolated codex app-server model/list)
  registerAppTool(
    server,
    "refresh_model_catalog",
    {
      title: "Refresh Builder Model Catalog",
      description: "Refresh discovered Codex Builder models and supported reasoning efforts via isolated codex app-server.",
      inputSchema: z.object({}).strict(),
      annotations: { readOnlyHint: false, destructiveHint: false, idempotentHint: true, openWorldHint: true },
      _meta: { ui: { resourceUri: MONITOR_URI, visibility: ["app"] } },
    },
    async () => {
      try {
        const doc = await runOrchestratorCli(["models", "--refresh"], 25000);
        const mc = extractModelConfig(doc) ? storeModelConfigCache(extractModelConfig(doc)!) : await getModelConfig(true);
        return {
          content: [{ type: "text" as const, text: `Discovered ${mc.models.length} models (${mc.catalog_source}).` }],
          structuredContent: { ok: mc.catalog_status !== "error", model_config: mc } as unknown as Record<string, unknown>,
        };
      } catch (err) {
        const msg = err instanceof Error ? err.message : String(err);
        const mc = await getModelConfig();
        return {
          isError: true,
          content: [{ type: "text" as const, text: `Model refresh failed: ${msg}` }],
          structuredContent: { ok: false, error: msg, model_config: mc } as unknown as Record<string, unknown>,
        };
      }
    },
  );

  // 4. App-only minimal-privilege global Builder model policy update (new tasks only)
  registerAppTool(
    server,
    "update_builder_model_policy",
    {
      title: "Update Default Builder Model Policy",
      description: "Persist default Builder model policy in ~/.codex-dev/config.json for newly created tasks only.",
      inputSchema: UpdatePolicySchema,
      annotations: { readOnlyHint: false, destructiveHint: false, idempotentHint: true, openWorldHint: false },
      _meta: { ui: { resourceUri: MONITOR_URI, visibility: ["app"] } },
    },
    async (args: z.infer<typeof UpdatePolicySchema>) => {
      const cliArgs = ["model-policy", "--mode", args.mode];
      if (args.default_model) cliArgs.push("--model", args.default_model);
      if (args.locked === true) cliArgs.push("--lock-model");
      else if (args.locked === false) cliArgs.push("--no-lock-model");
      if (args.reasoning_effort) cliArgs.push("--reasoning-effort", args.reasoning_effort);
      if (args.effort_locked === true) cliArgs.push("--lock-effort");
      else if (args.effort_locked === false) cliArgs.push("--no-lock-effort");
      try {
        const doc = await runOrchestratorCli(cliArgs, 20000);
        const mc = extractModelConfig(doc) ? storeModelConfigCache(extractModelConfig(doc)!) : await getModelConfig(true);
        return {
          content: [{ type: "text" as const, text: `Saved Builder model policy (${mc.policy.mode}). Applies to new tasks only.` }],
          structuredContent: { ok: true, model_config: mc } as unknown as Record<string, unknown>,
        };
      } catch (err) {
        const msg = err instanceof Error ? err.message : String(err);
        const mc = await getModelConfig();
        return {
          isError: true,
          content: [{ type: "text" as const, text: `Failed to update Builder model policy: ${msg}` }],
          structuredContent: { ok: false, error: msg, model_config: mc } as unknown as Record<string, unknown>,
        };
      }
    },
  );

  // 5. Single-file HTML UI resource (`text/html;profile=mcp-app`)
  registerAppResource(
    server,
    "Codex Dev Monitor",
    MONITOR_URI,
    {},
    async () => ({
      contents: [
        {
          uri: MONITOR_URI,
          mimeType: RESOURCE_MIME_TYPE,
          text: loadMonitorHtml(),
          _meta: {
            ui: {
              prefersBorder: false,
            },
          },
        },
      ],
    }),
  );

  return server;
}

async function main(): Promise<void> {
  const server = createMonitorServer();
  const transport = new StdioServerTransport();
  await server.connect(transport);
}

main().catch((err) => {
  process.stderr.write(`[codex-dev-monitor] fatal error: ${err instanceof Error ? err.stack || err.message : String(err)}\n`);
  process.exit(1);
});
