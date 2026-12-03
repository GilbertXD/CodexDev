import { closeSync, existsSync, fstatSync, openSync, readdirSync, readFileSync, readSync, statSync } from "node:fs";
import { homedir } from "node:os";
import { basename, join, resolve } from "node:path";

const MAX_TASKS_LISTED = 25;
const MAX_EVENTS_TAIL_BYTES = 256 * 1024;
const MAX_SUMMARY_CACHE_ENTRIES = 200;

interface CachedTaskSummary {
  stateMtimeMs: number;
  metaMtimeMs: number;
  item: TaskSummaryItem;
}

const taskSummaryCache = new Map<string, CachedTaskSummary>();

export interface TaskSummaryItem {
  task_id: string;
  name: string;
  repo_name: string;
  repo_path: string;
  branch: string;
  status: string;
  current_phase: string;
  current_model: string | null;
  repair_round: number;
  max_repair_rounds: number;
  updated_at: string;
}

export interface DiscoveredModelItem {
  id: string;
  display_name: string;
  is_default?: boolean;
  default_reasoning_effort: string;
  supported_efforts: string[];
}

export interface ModelConfigSnapshot {
  catalog_source: string;
  catalog_status: string;
  fetched_at: string | null;
  stale_catalog: boolean;
  last_error: string | null;
  models: DiscoveredModelItem[];
  policy: {
    mode: "auto" | "manual";
    default_model: string | null;
    locked: boolean;
    reasoning_effort: string;
    effort_locked: boolean;
  };
  auto_preview: Record<"low" | "medium" | "high", { model: string | null; effort: string }>;
  warnings: string[];
  locked_model_missing: boolean;
}

export interface MonitorSnapshot {
  source_home: string;
  fetched_at: string;
  active_task_id: string | null;
  selected_task_id: string | null;
  tasks: TaskSummaryItem[];
  task: Record<string, unknown> | null;
  state: Record<string, unknown> | null;
  events: Array<Record<string, unknown>>;
  verification: Record<string, unknown> | null;
  result: Record<string, unknown> | null;
  environment_report: Record<string, unknown> | null;
  reviews: Array<Record<string, unknown>>;
  checkpoints: Array<Record<string, unknown>>;
  plan_challenge: Record<string, unknown> | null;
  model_config: ModelConfigSnapshot;
  revision: string;
}

export function getCodexDevHome(): string {
  const envHome = process.env.CODEX_DEV_HOME;
  if (envHome && envHome.trim()) {
    return resolve(envHome.trim());
  }
  return join(homedir(), ".codex-dev");
}

function safeReadJson<T>(filePath: string, fallback: T): T {
  try {
    if (!existsSync(filePath)) return fallback;
    const raw = readFileSync(filePath, "utf-8");
    return JSON.parse(raw) as T;
  } catch {
    return fallback;
  }
}

function safeReadEvents(filePath: string, limit = 80): Array<Record<string, unknown>> {
  let fd: number | null = null;
  try {
    if (!existsSync(filePath)) return [];
    fd = openSync(filePath, "r");
    const size = fstatSync(fd).size;
    if (size <= 0) return [];

    let raw: string;
    if (size <= MAX_EVENTS_TAIL_BYTES) {
      const buf = Buffer.allocUnsafe(size);
      const read = readSync(fd, buf, 0, size, 0);
      raw = buf.subarray(0, read).toString("utf-8");
    } else {
      const offset = size - MAX_EVENTS_TAIL_BYTES;
      const buf = Buffer.allocUnsafe(MAX_EVENTS_TAIL_BYTES);
      const read = readSync(fd, buf, 0, MAX_EVENTS_TAIL_BYTES, offset);
      raw = buf.subarray(0, read).toString("utf-8");
      // Drop potentially truncated leading partial line when slicing from mid-file
      const nl = raw.indexOf("\n");
      raw = nl >= 0 ? raw.slice(nl + 1) : "";
    }

    const lines = raw.split(/\r?\n/).filter((l) => l.trim().length > 0);
    const out: Array<Record<string, unknown>> = [];
    for (const line of lines.slice(-limit)) {
      const s = line.trim();
      try {
        const parsed = JSON.parse(s);
        if (parsed && typeof parsed === "object") {
          out.push(parsed as Record<string, unknown>);
        }
      } catch {
        // Ignore partial line while writer appends
      }
    }
    return out;
  } catch {
    return [];
  } finally {
    if (fd !== null) {
      try {
        closeSync(fd);
      } catch {
        // Ignore close error
      }
    }
  }
}

function readCachedTaskSummary(tdir: string, dirName: string, stateMtimeMs: number): TaskSummaryItem | null {
  const statePath = join(tdir, "state.json");
  const metaPath = join(tdir, "task.json");
  const metaMtimeMs = safeMtime(metaPath);
  const cacheKey = `${tdir}`;
  const cached = taskSummaryCache.get(cacheKey);
  if (cached && cached.stateMtimeMs === stateMtimeMs && cached.metaMtimeMs === metaMtimeMs) {
    return cached.item;
  }

  const state = safeReadJson<Record<string, unknown> | null>(statePath, null);
  const meta = safeReadJson<Record<string, unknown> | null>(metaPath, null);
  if (!state) return null;

  const repoPath = typeof meta?.repo_path === "string" ? meta.repo_path : "";
  const modelPolicy =
    state.model_policy && typeof state.model_policy === "object"
      ? (state.model_policy as Record<string, unknown>)
      : {};
  const item: TaskSummaryItem = {
    task_id: dirName,
    name: String(meta?.name || state.name || dirName),
    repo_name: repoPath ? basename(repoPath) : "repository",
    repo_path: repoPath,
    branch: String(meta?.branch || ""),
    status: String(state.status || "CREATED"),
    current_phase: String(state.current_phase || "plan"),
    current_model: typeof modelPolicy.current_model === "string" ? modelPolicy.current_model : null,
    repair_round: Number(state.repair_round ?? 0),
    max_repair_rounds: Number(state.max_repair_rounds ?? 3),
    updated_at: String(state.updated_at || meta?.created_at || ""),
  };
  if (taskSummaryCache.size >= MAX_SUMMARY_CACHE_ENTRIES) {
    taskSummaryCache.clear();
  }
  taskSummaryCache.set(cacheKey, { stateMtimeMs, metaMtimeMs, item });
  return item;
}

function safeMtime(filePath: string): number {
  try {
    return statSync(filePath).mtimeMs;
  } catch {
    return 0;
  }
}

function isSafeTaskId(id: string): boolean {
  return Boolean(id) && !id.includes("/") && !id.includes("\\") && !id.includes("..");
}

export function readModelConfigSnapshot(homeOverride?: string): ModelConfigSnapshot {
  const home = homeOverride || getCodexDevHome();
  const cat = safeReadJson<Record<string, unknown> | null>(join(home, "model_catalog.json"), null);
  const cfg = safeReadJson<Record<string, unknown> | null>(join(home, "config.json"), null);
  const rawPol = (cfg?.model_policy && typeof cfg.model_policy === "object" ? cfg.model_policy : {}) as Record<string, unknown>;

  const models: DiscoveredModelItem[] = Array.isArray(cat?.models)
    ? (cat.models as Array<Record<string, unknown>>)
        .filter((m) => m && typeof m === "object" && typeof (m.id || m.slug) === "string")
        .map((m) => ({
          id: String(m.id || m.slug),
          display_name: String(m.display_name || m.id || m.slug),
          is_default: Boolean(m.is_default),
          default_reasoning_effort: String(m.default_reasoning_effort || "medium"),
          supported_efforts: Array.isArray(m.supported_efforts) && m.supported_efforts.length > 0
            ? (m.supported_efforts as string[])
            : ["low", "medium", "high", "xhigh"],
        }))
    : [];

  const fetchedAt = typeof cat?.fetched_at === "string" ? cat.fetched_at : null;
  const ttlSec = Math.max(60, Number(cat?.ttl_sec ?? 21600) || 21600);
  const staleCatalog = !fetchedAt || models.length === 0 || Number.isNaN(Date.parse(fetchedAt)) || Date.now() - Date.parse(fetchedAt) > ttlSec * 1000;

  const mode: "auto" | "manual" = String(rawPol.mode || "auto").toLowerCase() === "manual" ? "manual" : "auto";
  const defaultModel = typeof rawPol.default_model === "string" && rawPol.default_model.trim() ? rawPol.default_model.trim() : null;
  const locked = Boolean(rawPol.locked);
  const effortLocked = Boolean(rawPol.effort_locked);
  const reasoningEffort = String(rawPol.reasoning_effort || "medium").toLowerCase();

  const routing = (rawPol.complexity_routing && typeof rawPol.complexity_routing === "object" ? rawPol.complexity_routing : {}) as Record<string, unknown>;
  const effMap = (rawPol.effort_by_complexity && typeof rawPol.effort_by_complexity === "object" ? rawPol.effort_by_complexity : {}) as Record<string, unknown>;
  const fallbackDef = models.find((m) => m.is_default)?.id ?? defaultModel ?? models[0]?.id ?? null;
  const fallbackHi = models.length > 1 && models[0].id === fallbackDef ? models[1].id : fallbackDef;
  const ids = new Set(models.map((m) => m.id));
  const pickTier = (t: "low" | "medium" | "high") => {
    const r = typeof routing[t] === "string" && String(routing[t]).trim() ? String(routing[t]).trim() : null;
    const model = r && (ids.size === 0 || ids.has(r)) ? r : t === "high" ? fallbackHi : fallbackDef;
    const effort = typeof effMap[t] === "string" && String(effMap[t]).trim() ? String(effMap[t]).trim().toLowerCase() : t;
    return { model, effort };
  };

  const catalogStatus = typeof cat?.status === "string" ? cat.status : models.length > 0 ? "ok" : "empty";
  const lastError = typeof cat?.last_error === "string" && cat.last_error.trim() ? cat.last_error : null;
  const lockedModelMissing = Boolean((locked || mode === "manual") && defaultModel && (ids.size === 0 || !ids.has(defaultModel)));
  const warnings: string[] = [];
  if (lastError && ["error", "stale_error", "fallback"].includes(catalogStatus)) warnings.push(lastError);
  if (lockedModelMissing) {
    warnings.push(`Locked/selected model '${defaultModel}' is unavailable in the discovered catalog (will not be silently replaced).`);
  }

  return {
    catalog_source: typeof cat?.source === "string" ? cat.source : "none",
    catalog_status: catalogStatus,
    fetched_at: fetchedAt,
    stale_catalog: staleCatalog,
    last_error: lastError,
    models,
    policy: { mode, default_model: defaultModel, locked, reasoning_effort: reasoningEffort, effort_locked: effortLocked },
    auto_preview: { low: pickTier("low"), medium: pickTier("medium"), high: pickTier("high") },
    warnings,
    locked_model_missing: lockedModelMissing,
  };
}

export function readMonitorSnapshot(requestedTaskId?: string, eventsLimit = 80): MonitorSnapshot {
  const home = getCodexDevHome();
  const tasksDir = join(home, "tasks");
  const activeFile = join(home, "active_task.json");
  const activeDoc = safeReadJson<Record<string, unknown> | null>(activeFile, null);
  const activeTaskId =
    activeDoc && typeof activeDoc.task_id === "string" && isSafeTaskId(activeDoc.task_id)
      ? activeDoc.task_id
      : null;

  const tasks: TaskSummaryItem[] = [];
  if (existsSync(tasksDir)) {
    let entries: string[] = [];
    try {
      entries = readdirSync(tasksDir);
    } catch {
      entries = [];
    }
    const candidates: Array<{ dirName: string; tdir: string; stateMtimeMs: number }> = [];
    for (const dirName of entries) {
      if (!isSafeTaskId(dirName)) continue;
      const tdir = join(tasksDir, dirName);
      const stateMtimeMs = safeMtime(join(tdir, "state.json"));
      if (stateMtimeMs <= 0) continue;
      candidates.push({ dirName, tdir, stateMtimeMs });
    }
    // Stat-sort newest first and only parse top MAX_TASKS_LISTED (+ requested/active) to keep open_monitor sub-10ms.
    candidates.sort((a, b) => b.stateMtimeMs - a.stateMtimeMs);
    const toParse = candidates.slice(0, MAX_TASKS_LISTED);
    const included = new Set(toParse.map((c) => c.dirName));
    for (const pinned of [requestedTaskId, activeTaskId]) {
      if (pinned && !included.has(pinned)) {
        const match = candidates.find((c) => c.dirName === pinned);
        if (match) {
          toParse.push(match);
          included.add(pinned);
        }
      }
    }
    for (const cand of toParse) {
      const summary = readCachedTaskSummary(cand.tdir, cand.dirName, cand.stateMtimeMs);
      if (summary) tasks.push(summary);
    }
  }

  tasks.sort((a, b) => b.updated_at.localeCompare(a.updated_at));

  // Open to Initial Page by default when no explicit task_id is requested
  let selectedTaskId: string | null = null;
  if (requestedTaskId && isSafeTaskId(requestedTaskId) && existsSync(join(tasksDir, requestedTaskId, "state.json"))) {
    selectedTaskId = requestedTaskId;
  }

  let task: Record<string, unknown> | null = null;
  let state: Record<string, unknown> | null = null;
  let events: Array<Record<string, unknown>> = [];
  let verification: Record<string, unknown> | null = null;
  let result: Record<string, unknown> | null = null;
  let environmentReport: Record<string, unknown> | null = null;
  let reviews: Array<Record<string, unknown>> = [];
  let checkpoints: Array<Record<string, unknown>> = [];
  let planChallenge: Record<string, unknown> | null = null;
  let revision = `empty:${tasks.length}`;

  if (selectedTaskId) {
    const tdir = join(tasksDir, selectedTaskId);
    task = safeReadJson<Record<string, unknown> | null>(join(tdir, "task.json"), null);
    state = safeReadJson<Record<string, unknown> | null>(join(tdir, "state.json"), null);
    events = safeReadEvents(join(tdir, "events.jsonl"), Math.min(Math.max(eventsLimit, 10), 200));
    verification = safeReadJson<Record<string, unknown> | null>(join(tdir, "verification.json"), null);
    result = safeReadJson<Record<string, unknown> | null>(join(tdir, "RESULT.json"), null);
    environmentReport = safeReadJson<Record<string, unknown> | null>(join(tdir, "ENVIRONMENT_REPORT.json"), null);
    reviews = safeReadJson<Array<Record<string, unknown>>>(join(tdir, "reviews.json"), []);
    checkpoints = safeReadJson<Array<Record<string, unknown>>>(join(tdir, "checkpoints.json"), []);
    planChallenge = safeReadJson<Record<string, unknown> | null>(join(tdir, "PLAN_CHALLENGE.json"), null);
    revision = [
      selectedTaskId,
      String(state?.updated_at || ""),
      String(events.length),
      String(events.length > 0 ? events[events.length - 1]?.seq ?? "" : ""),
      String(Math.floor(safeMtime(join(tdir, "events.jsonl")))),
      String(checkpoints.length),
      String(tasks.length),
    ].join("|");
  }

  const modelConfig = readModelConfigSnapshot(home);
  revision = `${revision}|cfg:${Math.floor(safeMtime(join(home, "config.json")))}:${Math.floor(safeMtime(join(home, "model_catalog.json")))}`;

  return {
    source_home: home,
    fetched_at: new Date().toISOString(),
    active_task_id: activeTaskId,
    selected_task_id: selectedTaskId,
    tasks: tasks.slice(0, 25),
    task,
    state,
    events,
    verification,
    result,
    environment_report: environmentReport,
    reviews,
    checkpoints,
    plan_challenge: planChallenge,
    model_config: modelConfig,
    revision,
  };
}

export function formatPlainTextSummary(snapshot: MonitorSnapshot): string {
  const mc = snapshot.model_config;
  const policyLine =
    mc.policy.mode === "manual"
      ? `Default Builder Policy: manual (${mc.policy.default_model || "-"}, effort=${mc.policy.reasoning_effort}${mc.policy.locked ? ", locked" : ""})`
      : `Default Builder Policy: auto (low=${mc.auto_preview.low.model || "-"}/${mc.auto_preview.low.effort}, high=${mc.auto_preview.high.model || "-"}/${mc.auto_preview.high.effort})`;
  if (!snapshot.state || !snapshot.task) {
    return (
      `Codex Dev Monitor\n` +
      `State home: ${snapshot.source_home}\n` +
      `${policyLine}\n` +
      (snapshot.tasks.length > 0
        ? `Recorded tasks: ${snapshot.tasks.length} (pick one in Monitor or pass task_id).`
        : `No Codex Dev tasks recorded yet. Start a task via /codex-dev in chat.`)
    );
  }
  const s = snapshot.state;
  const t = snapshot.task;
  const mp = (s.model_policy || {}) as Record<string, unknown>;
  const diff = (s.diff_stats || {}) as Record<string, unknown>;
  const ver = (s.verification_summary || {}) as Record<string, unknown>;
  const rev = (s.latest_review || null) as Record<string, unknown> | null;
  const tok = (s.token_usage || {}) as Record<string, unknown>;

  const quotas = (s.quotas || {}) as Record<string, unknown>;
  const cpSum = (s.checkpoints_summary || {}) as Record<string, unknown>;
  const execMode = String(s.execution_mode || "build");
  const sessStrategy = String(s.session_strategy || "new");
  const planVer = Number(s.plan_version ?? 1);

  const lines = [
    `Codex Dev Monitor — ${String(t.name || snapshot.selected_task_id)}`,
    `Task ID: ${snapshot.selected_task_id}`,
    `Status: ${String(s.status)} | Phase: ${String(s.current_phase)} | Mode: ${execMode} (${sessStrategy}) | Plan: v${planVer}`,
    `Agent: ${String(s.current_agent)} | Branch: ${String(t.branch || "-")} | Worktree: ${String(t.worktree_path || "-")}`,
    `Builder Model: ${String(mp.current_model || "-")} (${String(mp.mode || "auto")}${mp.locked ? ", locked" : ""}${mp.current_reasoning_effort || mp.reasoning_effort ? `, effort=${String(mp.current_reasoning_effort || mp.reasoning_effort)}${mp.effort_locked ? " locked" : ""}` : ""})`,
    `Quotas: verify_repair=${String(quotas.verify_repair_count ?? s.repair_round ?? 0)}/${String(quotas.max_verify_repairs ?? s.max_repair_rounds ?? 4)}, review_repair=${String(quotas.review_repair_count ?? 0)}/${String(quotas.max_review_repairs ?? 3)}, replan=${String(quotas.replan_count ?? 0)}/${String(quotas.max_replan_rounds ?? 2)}, retry=${String(quotas.retry_count ?? s.env_retry_count ?? 0)}`,
    `Checkpoints: active=${String(cpSum.active_count ?? snapshot.checkpoints.length)} (latest=${String(cpSum.latest_checkpoint_id || "-")}, verified=${String(cpSum.verified_count ?? 0)})`,
    `Diff: ${String(diff.files_changed_count ?? 0)} files (+${String(diff.total_insertions ?? 0)} / -${String(diff.total_deletions ?? 0)})`,
  ];

  if (ver && typeof ver.commands_total === "number") {
    const skipMode = typeof ver.skip_detection === "string" ? ver.skip_detection : "";
    const rawSkipped = ver.skipped_tests_total;
    let skipSuffix = "";
    if (skipMode === "unobservable" || rawSkipped === null) {
      skipSuffix = ", skips unobservable";
    } else {
      const skipped = Number(rawSkipped ?? 0);
      if (skipped > 0) {
        skipSuffix = `, ${skipped} skipped${skipMode === "partial" ? " (partial)" : ""}`;
      } else if (skipMode === "partial") {
        skipSuffix = ", skips partially observable";
      }
    }
    lines.push(
      `Verification: ${ver.passed ? "PASSED" : "FAILED"} (${ver.commands_passed}/${ver.commands_total} checks${skipSuffix})`,
    );
  }
  if (tok && tok.available) {
    lines.push(
      `Tokens: total=${String(tok.total_tokens)} (in=${String(tok.input_tokens)}, cached=${String(tok.cached_input_tokens)}, out=${String(tok.output_tokens)})`,
    );
  }
  if (rev) {
    lines.push(`Latest Review: ${String(rev.verdict).toUpperCase()} — ${String(rev.summary || "")}`);
  }
  return lines.join("\n");
}
