import { App, applyDocumentTheme } from "@modelcontextprotocol/ext-apps";

interface TaskSummaryItem {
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

interface VerificationCheck {
  name: string;
  kind: string;
  command: string;
  executed?: boolean;
  selection_status?: string;
  selection_phase?: string;
  selection_reason?: string;
  passed: boolean | null;
  exit_code: number | null;
  duration_sec: number;
  skip_detection?: string;
  skipped_count?: number | null;
}

interface DiffFileItem {
  path: string;
  change_type: string;
  insertions: number;
  deletions: number;
  binary?: boolean;
}

interface EventItem {
  seq?: number;
  timestamp?: string;
  phase?: string;
  agent?: string;
  type?: string;
  message?: string;
}

interface ReviewItem {
  round?: number;
  verdict?: string;
  summary?: string;
  issues?: string[];
  reviewer_model?: string;
  timestamp?: string;
}

interface CheckpointItem {
  checkpoint_id?: string;
  commit_sha?: string;
  stage?: string;
  execution_mode?: string;
  plan_version?: number;
  summary?: string;
  verification_status?: string;
  review_status?: string;
  status?: string;
  created_at?: string;
}

interface DiscoveredModelItem {
  id: string;
  display_name: string;
  is_default?: boolean;
  default_reasoning_effort: string | null;
  supported_efforts: string[] | null;
  efforts_known?: boolean;
}

interface ModelConfigSnapshot {
  catalog_source: string;
  catalog_status: string;
  source_updated_at?: string | null;
  fetched_at: string | null;
  attempted_at?: string | null;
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
  auto_preview: Record<"low" | "medium" | "high", { model: string | null; effort: string | null; efforts_known?: boolean }>;
  warnings: string[];
  locked_model_missing: boolean;
}

const ALLOWED_EFFORTS = ["low", "medium", "high", "xhigh"] as const;

interface MonitorSnapshot {
  source_home?: string;
  fetched_at?: string;
  active_task_id?: string | null;
  selected_task_id?: string | null;
  tasks?: TaskSummaryItem[];
  task?: Record<string, unknown> | null;
  state?: Record<string, unknown> | null;
  events?: EventItem[];
  verification?: Record<string, unknown> | null;
  result?: Record<string, unknown> | null;
  reviews?: ReviewItem[];
  checkpoints?: CheckpointItem[];
  plan_challenge?: Record<string, unknown> | null;
  model_config?: ModelConfigSnapshot;
  revision?: string;
}

const ACTIVE_STATES = new Set(["CREATED", "PLANNED", "EXECUTING", "VERIFYING", "REVIEWING", "REVISING"]);

const contentEl = document.getElementById("content") as HTMLElement;
const modelConfigEl = document.getElementById("model-config-panel") as HTMLElement;
const selectorEl = document.getElementById("task-selector") as HTMLSelectElement;
const syncPillEl = document.getElementById("sync-indicator") as HTMLElement;
const syncLabelEl = document.getElementById("sync-label") as HTMLElement;

let currentSnapshot: MonitorSnapshot | null = null;
let userPinnedTaskId: string | null = null;
let lastRevision = "";
let lastSeenEventSeq = 0;
let lastRenderedAgent = "";
let lastPhaseStatuses: Record<string, string> = {};
let pollTimer: number | null = null;
let pollInFlight = false;
let connected = false;
let mcBusy = false;
let mcError: string | null = null;
let mcNote: string | null = null;
let lastMcKey = "";

const app = new App({ name: "Codex Dev Monitor", version: "1.0.0" });

function esc(value: unknown): string {
  return String(value ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function shortPath(fullPath: string): string {
  if (!fullPath) return "—";
  const parts = fullPath.split("/").filter(Boolean);
  if (parts.length <= 3) return fullPath;
  return `…/${parts.slice(-2).join("/")}`;
}

function formatTime(iso?: string): string {
  if (!iso) return "--:--:--";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "--:--:--";
  return d.toTimeString().slice(0, 8);
}

function formatNumber(n: unknown): string {
  const num = Number(n);
  if (!Number.isFinite(num)) return "0";
  return num.toLocaleString("en-US");
}

function formatCompact(n: unknown): string {
  const num = Number(n);
  if (!Number.isFinite(num)) return "0";
  if (num >= 1_000_000) return `${(num / 1_000_000).toFixed(2)}M`;
  if (num >= 10_000) return `${(num / 1_000).toFixed(1)}k`;
  return num.toLocaleString("en-US");
}

function changeTag(changeType: string): string {
  switch (changeType) {
    case "added":
      return "A";
    case "deleted":
      return "D";
    case "untracked":
      return "U";
    default:
      return "M";
  }
}

function stageGlyph(status: string): string {
  if (status === "completed") {
    return `<svg width="9" height="9" viewBox="0 0 10 10" fill="none" aria-hidden="true"><path d="M2 5.3L4.1 7.4L8.2 2.8" stroke="currentColor" stroke-width="1.5" stroke-linecap="square"/></svg>`;
  }
  if (status === "failed" || status === "blocked") {
    return `<svg width="8" height="8" viewBox="0 0 10 10" fill="none" aria-hidden="true"><path d="M2.5 2.5L7.5 7.5M7.5 2.5L2.5 7.5" stroke="currentColor" stroke-width="1.4" stroke-linecap="square"/></svg>`;
  }
  if (status === "changes_requested") {
    return `<span class="mono" style="font-size:9px;line-height:1">!</span>`;
  }
  return "";
}

function stageLabelText(status: string): string {
  switch (status) {
    case "completed":
      return "DONE";
    case "running":
      return "ACTIVE";
    case "failed":
      return "FAILED";
    case "blocked":
      return "BLOCKED";
    case "changes_requested":
      return "REVISE";
    default:
      return "WAIT";
  }
}

function updateSyncIndicator(stateStr: string | null): void {
  if (document.hidden) {
    syncPillEl.classList.remove("is-live");
    syncLabelEl.textContent = "PAUSED";
    return;
  }
  if (stateStr && ACTIVE_STATES.has(stateStr)) {
    syncPillEl.classList.add("is-live");
    syncLabelEl.textContent = "LIVE";
  } else if (connected) {
    syncPillEl.classList.remove("is-live");
    syncLabelEl.textContent = "IDLE";
  } else {
    syncPillEl.classList.remove("is-live");
    syncLabelEl.textContent = "SYNC";
  }
}

function updateTaskSelector(snapshot: MonitorSnapshot): void {
  const tasks = snapshot.tasks || [];
  if (tasks.length === 0) {
    selectorEl.classList.add("hidden");
    return;
  }
  selectorEl.classList.remove("hidden");
  const selected = snapshot.selected_task_id || "";
  const existingKeys = Array.from(selectorEl.options).map((o) => `${o.value}:${o.textContent}`).join("|");
  const nextKeys = [
    `:Home (Initial)`,
    ...tasks.map((t) => `${t.task_id}:${t.name} · ${t.repo_name} (${t.status})`),
  ].join("|");
  if (existingKeys !== nextKeys) {
    const opts = [
      `<option value=""${selected === "" ? " selected" : ""}>Home (Initial)</option>`,
      ...tasks.map(
        (t) =>
          `<option value="${esc(t.task_id)}"${t.task_id === selected ? " selected" : ""}>${esc(t.name)} · ${esc(t.repo_name)} (${esc(t.status)})</option>`,
      ),
    ];
    selectorEl.innerHTML = opts.join("");
  } else if (selectorEl.value !== selected) {
    selectorEl.value = selected;
  }
}

function getSelectedModelItem(mc: ModelConfigSnapshot): DiscoveredModelItem | null {
  const target = mc.policy.default_model;
  if (target) {
    const found = mc.models.find((m) => m.id === target);
    if (found) return found;
  }
  return mc.models.find((m) => m.is_default) || mc.models[0] || null;
}

function renderModelConfigPanel(
  mc: ModelConfigSnapshot | undefined,
  activeTaskPolicy: Record<string, unknown> | null,
  force = false,
): void {
  if (!mc) {
    modelConfigEl.innerHTML = "";
    return;
  }
  const activeEl = document.activeElement;
  if (!force && activeEl && modelConfigEl.contains(activeEl) && (activeEl.tagName === "SELECT" || activeEl.tagName === "INPUT")) {
    return;
  }

  const taskSig = activeTaskPolicy
    ? `${String(activeTaskPolicy.mode || "")}|${String(activeTaskPolicy.current_model || "")}|${String(activeTaskPolicy.current_reasoning_effort || activeTaskPolicy.reasoning_effort || "")}|${Boolean(activeTaskPolicy.locked)}|${Boolean(activeTaskPolicy.effort_locked)}`
    : "";
  const renderKey = JSON.stringify([mc, taskSig, mcBusy, mcError, mcNote]);
  if (!force && renderKey === lastMcKey) {
    return;
  }
  lastMcKey = renderKey;

  const pol = mc.policy;
  const isManual = pol.mode === "manual";
  const selectedItem = getSelectedModelItem(mc);
  const effectiveModelId = pol.default_model || selectedItem?.id || "";
  const modelInCatalog = Boolean(effectiveModelId && mc.models.some((m) => m.id === effectiveModelId));
  // Three-state capability handling: known supported vs known none-allowed vs unknown (never fabricate verified support)
  const effortsKnown = Boolean(
    modelInCatalog &&
      selectedItem &&
      selectedItem.efforts_known !== false &&
      Array.isArray(selectedItem.supported_efforts),
  );
  const knownSupportedEfforts: string[] = effortsKnown ? (selectedItem!.supported_efforts as string[]) : [];
  const effortOptionsSource: readonly string[] = effortsKnown ? knownSupportedEfforts : ALLOWED_EFFORTS;
  const noAllowedEfforts = effortsKnown && knownSupportedEfforts.length === 0;
  const effectiveEffort = noAllowedEfforts
    ? ""
    : effortOptionsSource.includes(pol.reasoning_effort)
      ? pol.reasoning_effort
      : selectedItem?.default_reasoning_effort && effortOptionsSource.includes(selectedItem.default_reasoning_effort)
        ? selectedItem.default_reasoning_effort
        : effortOptionsSource[0] || "medium";

  const srcBadge = mcBusy
    ? "SYNCING"
    : mc.catalog_status === "error" || mc.catalog_status === "stale_error"
      ? "DISCOVERY ERR"
      : mc.catalog_source === "app_server"
        ? mc.stale_catalog
          ? `${mc.models.length} STALE`
          : `${mc.models.length} LIVE`
        : mc.catalog_source === "local_cache"
          ? `${mc.models.length} CACHE`
          : "NO CATALOG";

  const badgeTitleParts: string[] = [];
  const sourceTs = mc.source_updated_at || mc.fetched_at;
  if (sourceTs) badgeTitleParts.push(`Source updated: ${sourceTs}`);
  if (mc.attempted_at) badgeTitleParts.push(`Last checked: ${mc.attempted_at}`);
  const badgeTitle = badgeTitleParts.length > 0 ? badgeTitleParts.join(" · ") : "Not yet refreshed";

  const activeTaskLine = activeTaskPolicy
    ? (() => {
        const tm = String(activeTaskPolicy.current_model || "—");
        const tMode = String(activeTaskPolicy.mode || "auto").toUpperCase();
        const tLocked = Boolean(activeTaskPolicy.locked);
        const tEff = String(activeTaskPolicy.current_reasoning_effort || activeTaskPolicy.reasoning_effort || "—").toUpperCase();
        const tEffLocked = Boolean(activeTaskPolicy.effort_locked);
        return `
          <div class="mc-active-task">
            <span class="mc-k">CURRENT TASK</span>
            <span class="mc-v mono">${esc(tm)} · ${esc(tEff)}${tEffLocked ? " LOCKED" : ""} · ${esc(tMode)}${tLocked ? " LOCKED" : ""}</span>
          </div>
        `;
      })()
    : "";

  const autoBody = `
    <div class="mc-auto-grid">
      ${(["low", "medium", "high"] as const)
        .map((tier) => {
          const item = mc.auto_preview[tier];
          const label = tier === "medium" ? "MED" : tier.toUpperCase();
          const effText = item.effort ? item.effort.toUpperCase() : "—";
          const unknownMark = item.model && item.efforts_known === false ? " ?" : "";
          const effTitle = item.model && item.efforts_known === false ? "Effort capability not advertised by model catalog" : "";
          return `
            <div class="mc-tier">
              <span class="mc-tier-label">${label}</span>
              <span class="mc-tier-model mono" title="${esc(item.model || "—")}">${esc(item.model || "—")}</span>
              <span class="mc-tier-effort mono"${effTitle ? ` title="${esc(effTitle)}"` : ""}>${esc(effText)}${unknownMark}</span>
            </div>
          `;
        })
        .join("")}
    </div>
    ${activeTaskLine}
    <div class="mc-foot">
      <span>Auto complexity routing &amp; escalation</span>
      <span class="mono">NEW TASKS ONLY</span>
    </div>
  `;

  const modelOptions: string[] = [];
  if (effectiveModelId && !modelInCatalog) {
    modelOptions.push(`<option value="${esc(effectiveModelId)}" selected>[UNAVAILABLE] ${esc(effectiveModelId)}</option>`);
  }
  for (const m of mc.models) {
    const label = m.display_name && m.display_name !== m.id ? `${m.id} — ${m.display_name}` : m.id;
    modelOptions.push(`<option value="${esc(m.id)}"${m.id === effectiveModelId ? " selected" : ""}>${esc(label)}</option>`);
  }
  if (modelOptions.length === 0) {
    modelOptions.push(`<option value="" disabled selected>No models discovered — click Refresh</option>`);
  }

  const effortOptions: string[] = [];
  if (noAllowedEfforts) {
    effortOptions.push(`<option value="" disabled selected>[NONE ALLOWED]</option>`);
  } else {
    for (const e of effortOptionsSource) {
      effortOptions.push(`<option value="${esc(e)}"${e === effectiveEffort ? " selected" : ""}>${esc(e.toUpperCase())}</option>`);
    }
    if (effortsKnown && pol.reasoning_effort && !effortOptionsSource.includes(pol.reasoning_effort)) {
      effortOptions.unshift(
        `<option value="${esc(pol.reasoning_effort)}" selected>[UNSUPPORTED] ${esc(pol.reasoning_effort.toUpperCase())}</option>`,
      );
    }
  }
  const effortLabel = !modelInCatalog
    ? "Effort"
    : noAllowedEfforts
      ? "Effort (none)"
      : effortsKnown
        ? "Effort"
        : "Effort (unverified)";

  const manualBody = `
    <div class="mc-controls">
      <label class="mc-field">
        <span class="mc-field-label">Model</span>
        <select id="mc-model-select" class="mc-select" ${mcBusy || mc.models.length === 0 ? "disabled" : ""}>
          ${modelOptions.join("")}
        </select>
      </label>
      <label class="mc-field mc-field-effort">
        <span class="mc-field-label">${esc(effortLabel)}</span>
        <select id="mc-effort-select" class="mc-select" ${mcBusy || !effectiveModelId || noAllowedEfforts ? "disabled" : ""}>
          ${effortOptions.join("")}
        </select>
      </label>
    </div>
    <div class="mc-locks-row">
      <label class="mc-check">
        <input id="mc-lock-model" type="checkbox" ${pol.locked ? "checked" : ""} ${mcBusy ? "disabled" : ""} />
        <span>Lock model</span>
      </label>
      <label class="mc-check">
        <input id="mc-lock-effort" type="checkbox" ${pol.effort_locked ? "checked" : ""} ${mcBusy ? "disabled" : ""} />
        <span>Lock effort</span>
      </label>
      <span class="mc-scope mono">NEW TASKS ONLY</span>
    </div>
  `;

  const notices: string[] = [...(mc.warnings || [])];
  if (mcError && !notices.includes(mcError)) notices.push(mcError);

  modelConfigEl.innerHTML = `
    <div class="mc-head">
      <div class="mc-title-group">
        <span class="section-title">Builder Model</span>
        <span class="mc-badge mono${mc.catalog_status === "error" || mc.catalog_status === "stale_error" || mc.stale_catalog ? " is-warn" : ""}" title="${esc(badgeTitle)}">${esc(srcBadge)}</span>
      </div>
      <div class="mc-actions">
        <div class="mc-mode-group" role="group" aria-label="Builder model mode">
          <button type="button" class="mc-mode-btn${!isManual ? " is-active" : ""}" data-mode="auto" ${mcBusy ? "disabled" : ""}>Auto</button>
          <button type="button" class="mc-mode-btn${isManual ? " is-active" : ""}" data-mode="manual" ${mcBusy ? "disabled" : ""}>Manual</button>
        </div>
        <button type="button" id="mc-refresh-btn" class="mc-icon-btn" title="Refresh available models from Codex" ${mcBusy ? "disabled" : ""}>↻</button>
      </div>
    </div>
    ${isManual ? manualBody : autoBody}
    ${mcNote ? `<div class="mc-note mono">${esc(mcNote)}</div>` : ""}
    ${notices.length > 0 ? `<div class="mc-warn">${notices.map((w) => `<div>${esc(w)}</div>`).join("")}</div>` : ""}
  `;
}

async function persistModelPolicy(payload: Record<string, unknown>): Promise<void> {
  if (!connected || mcBusy) return;
  mcBusy = true;
  mcError = null;
  mcNote = "Saving…";
  renderModelConfigPanel(
    currentSnapshot?.model_config,
    (currentSnapshot?.state?.model_policy as Record<string, unknown> | undefined) || null,
    true,
  );
  try {
    const res = await app.callServerTool({
      name: "update_builder_model_policy",
      arguments: payload,
    });
    const sc = (res as { isError?: boolean; structuredContent?: { ok?: boolean; error?: string; model_config?: ModelConfigSnapshot } })
      ?.structuredContent;
    if ((res as { isError?: boolean })?.isError || sc?.ok === false) {
      mcError = sc?.error || "Failed to save Builder model policy.";
      mcNote = null;
    } else {
      mcNote = "Saved · applies to new tasks";
      if (sc?.model_config && currentSnapshot) {
        currentSnapshot.model_config = sc.model_config;
      }
      lastRevision = "";
    }
  } catch (err) {
    mcError = err instanceof Error ? err.message : String(err);
    mcNote = null;
  } finally {
    mcBusy = false;
    renderModelConfigPanel(
      currentSnapshot?.model_config,
      (currentSnapshot?.state?.model_policy as Record<string, unknown> | undefined) || null,
      true,
    );
    void pollOnce();
  }
}

async function refreshModelCatalog(): Promise<void> {
  if (!connected || mcBusy) return;
  mcBusy = true;
  mcError = null;
  mcNote = "Refreshing models…";
  renderModelConfigPanel(
    currentSnapshot?.model_config,
    (currentSnapshot?.state?.model_policy as Record<string, unknown> | undefined) || null,
    true,
  );
  try {
    const res = await app.callServerTool({
      name: "refresh_model_catalog",
      arguments: {},
    });
    const sc = (res as { isError?: boolean; structuredContent?: { ok?: boolean; error?: string; model_config?: ModelConfigSnapshot } })
      ?.structuredContent;
    if (sc?.model_config && currentSnapshot) {
      currentSnapshot.model_config = sc.model_config;
    }
    if ((res as { isError?: boolean })?.isError || sc?.ok === false) {
      mcError = sc?.error || sc?.model_config?.last_error || "Model discovery failed.";
      mcNote = null;
    } else {
      mcNote = `Refreshed ${sc?.model_config?.models.length ?? 0} models`;
      lastRevision = "";
    }
  } catch (err) {
    mcError = err instanceof Error ? err.message : String(err);
    mcNote = null;
  } finally {
    mcBusy = false;
    renderModelConfigPanel(
      currentSnapshot?.model_config,
      (currentSnapshot?.state?.model_policy as Record<string, unknown> | undefined) || null,
      true,
    );
    void pollOnce();
  }
}

modelConfigEl.addEventListener("click", (ev) => {
  const target = ev.target as HTMLElement | null;
  if (!target || !currentSnapshot?.model_config) return;
  const refreshBtn = target.closest("#mc-refresh-btn");
  if (refreshBtn) {
    void refreshModelCatalog();
    return;
  }
  const modeBtn = target.closest<HTMLButtonElement>(".mc-mode-btn");
  if (modeBtn) {
    const nextMode = modeBtn.dataset.mode === "manual" ? "manual" : "auto";
    const mc = currentSnapshot.model_config;
    if (nextMode === mc.policy.mode) return;
    if (nextMode === "auto") {
      void persistModelPolicy({ mode: "auto", locked: false, effort_locked: false });
    } else {
      const picked = getSelectedModelItem(mc);
      if (!picked) {
        mcError = "No discovered models available yet. Click Refresh first.";
        renderModelConfigPanel(mc, (currentSnapshot.state?.model_policy as Record<string, unknown> | undefined) || null, true);
        return;
      }
      const pickedEfforts =
        picked.efforts_known !== false && Array.isArray(picked.supported_efforts)
          ? picked.supported_efforts
          : [...ALLOWED_EFFORTS];
      const nextEffort = pickedEfforts.includes(mc.policy.reasoning_effort)
        ? mc.policy.reasoning_effort
        : picked.default_reasoning_effort && pickedEfforts.includes(picked.default_reasoning_effort)
          ? picked.default_reasoning_effort
          : pickedEfforts[0] || "medium";
      void persistModelPolicy({
        mode: "manual",
        default_model: picked.id,
        reasoning_effort: nextEffort,
        locked: mc.policy.locked,
        effort_locked: mc.policy.effort_locked,
      });
    }
  }
});

modelConfigEl.addEventListener("change", (ev) => {
  const target = ev.target as HTMLInputElement | HTMLSelectElement | null;
  if (!target || !currentSnapshot?.model_config) return;
  const mc = currentSnapshot.model_config;
  const modelSel = modelConfigEl.querySelector<HTMLSelectElement>("#mc-model-select");
  const effortSel = modelConfigEl.querySelector<HTMLSelectElement>("#mc-effort-select");
  const lockModelCb = modelConfigEl.querySelector<HTMLInputElement>("#mc-lock-model");
  const lockEffortCb = modelConfigEl.querySelector<HTMLInputElement>("#mc-lock-effort");
  const chosenModel = modelSel?.value || mc.policy.default_model || "";
  if (!chosenModel) return;

  const modelItem = mc.models.find((m) => m.id === chosenModel);
  const itemEfforts =
    modelItem && modelItem.efforts_known !== false && Array.isArray(modelItem.supported_efforts)
      ? modelItem.supported_efforts
      : [...ALLOWED_EFFORTS];
  let chosenEffort = effortSel?.value || mc.policy.reasoning_effort || "medium";
  if (target.id === "mc-model-select" && modelItem && itemEfforts.length > 0 && !itemEfforts.includes(chosenEffort)) {
    chosenEffort =
      modelItem.default_reasoning_effort && itemEfforts.includes(modelItem.default_reasoning_effort)
        ? modelItem.default_reasoning_effort
        : itemEfforts[0] || "medium";
  }

  void persistModelPolicy({
    mode: "manual",
    default_model: chosenModel,
    reasoning_effort: chosenEffort,
    locked: Boolean(lockModelCb?.checked),
    effort_locked: Boolean(lockEffortCb?.checked),
  });
});

function renderSnapshot(snapshot: MonitorSnapshot): void {
  currentSnapshot = snapshot;
  updateTaskSelector(snapshot);

  const state = snapshot.state;
  const task = snapshot.task;
  const activeTaskPolicy =
    state && state.model_policy && typeof state.model_policy === "object"
      ? (state.model_policy as Record<string, unknown>)
      : null;
  renderModelConfigPanel(snapshot.model_config, activeTaskPolicy);

  if (!state || !task) {
    updateSyncIndicator(null);
    const taskCount = (snapshot.tasks || []).length;
    contentEl.innerHTML = `
      <div class="empty-state">
        <div class="empty-mark" aria-hidden="true"></div>
        <p class="empty-title">Ready for a new Codex Dev task</p>
        <p class="empty-sub">Configure default Builder model above, then run <span class="mono">/codex-dev</span> in chat.${
          taskCount > 0 ? ` Or select one of ${taskCount} recorded task${taskCount === 1 ? "" : "s"} in the top-right menu.` : ""
        }</p>
      </div>
    `;
    return;
  }

  const status = String(state.status || "CREATED");
  const isActive = ACTIVE_STATES.has(status);
  updateSyncIndicator(status);

  const taskName = String(task.name || state.name || snapshot.selected_task_id || "Untitled Task");
  const taskId = String(snapshot.selected_task_id || task.task_id || "");
  const branch = String(task.branch || "—");
  const baseBranch = String(task.base_branch || "");
  const worktreePath = String(task.worktree_path || "—");
  const repoPath = String(task.repo_path || "");
  const currentAgent = String(state.current_agent || "—");
  const currentPhase = String(state.current_phase || "plan").toUpperCase();

  const agentChanged = Boolean(lastRenderedAgent && lastRenderedAgent !== currentAgent);
  lastRenderedAgent = currentAgent;

  const mp = (state.model_policy || {}) as Record<string, unknown>;
  const builderModel = String(mp.current_model || "—");
  const modelMode = String(mp.mode || "auto").toUpperCase();
  const modelLocked = Boolean(mp.locked);
  const builderEffort = String(mp.current_reasoning_effort || mp.reasoning_effort || "").toUpperCase();
  const effortLocked = Boolean(mp.effort_locked);
  const reviewerModel = String(mp.reviewer_model || "inherit_session");
  const effortLabel = builderEffort ? ` · ${builderEffort}${effortLocked ? " LOCKED" : ""}` : "";
  const modelModeLabel = `${modelLocked ? `${modelMode} · LOCKED` : modelMode}${effortLabel}`;

  const modelHistory = Array.isArray(state.model_history) ? (state.model_history as Array<Record<string, unknown>>) : [];
  const latestBuilderEntry = [...modelHistory].reverse().find((m) => m.role === "builder");
  const modelRationale = String(latestBuilderEntry?.reason || mp.initial_reason || "");

  const phases = (state.phases || {}) as Record<string, string>;
  const stageOrder: Array<{ key: string; label: string }> = [
    { key: "plan", label: "Plan" },
    { key: "execute", label: "Execute" },
    { key: "verify", label: "Verify" },
    { key: "review", label: "Review" },
  ];

  const repairRound = Number(state.repair_round ?? 0);
  const maxRepairs = Math.max(1, Number(state.max_repair_rounds ?? 3));
  const envRetryCount = Number(state.env_retry_count ?? 0);
  const maxEnvRetries = Math.max(0, Number(state.max_env_retries ?? 1));
  const quotas = (state.quotas || {}) as Record<string, unknown>;
  const verifyRepCount = Number(quotas.verify_repair_count ?? 0);
  const maxVerifyRep = Number(quotas.max_verify_repairs ?? maxRepairs);
  const reviewRepCount = Number(quotas.review_repair_count ?? 0);
  const maxReviewRep = Number(quotas.max_review_repairs ?? 3);
  const replanCount = Number(quotas.replan_count ?? 0);
  const maxReplan = Number(quotas.max_replan_rounds ?? 2);
  const retryCount = Number(quotas.retry_count ?? envRetryCount);
  const executionMode = String(state.execution_mode || "build").toUpperCase();
  const sessionStrategy = String(state.session_strategy || "new").toUpperCase();
  const planVersion = Number(state.plan_version ?? 1);
  const checkpoints: CheckpointItem[] = Array.isArray(snapshot.checkpoints) ? snapshot.checkpoints : [];
  const activeCheckpoints = checkpoints.filter((c) => c.status !== "rolled_back");

  const verSummary = (state.verification_summary || null) as Record<string, unknown> | null;
  const verFull = (snapshot.verification || null) as Record<string, unknown> | null;
  const isVerifyingNow = status === "VERIFYING" && !verSummary;
  const checks: VerificationCheck[] = isVerifyingNow
    ? []
    : Array.isArray(verSummary?.checks)
      ? (verSummary?.checks as VerificationCheck[])
      : Array.isArray(verFull?.checks)
        ? (verFull?.checks as VerificationCheck[])
        : [];

  const verTotal = Number(verSummary?.commands_total ?? checks.length ?? 0);
  const verPassed = Number(verSummary?.commands_passed ?? checks.filter((c) => c.passed === true).length ?? 0);
  const verFailed = Number(
    verSummary?.commands_failed ?? checks.filter((c) => c.selection_status !== "omitted_by_scope" && c.passed === false).length ?? 0
  );
  const verOmitted = Number(
    verSummary?.commands_omitted ?? checks.filter((c) => c.selection_status === "omitted_by_scope").length ?? 0
  );
  const verSkipMode = isVerifyingNow
    ? ""
    : String(verSummary?.skip_detection ?? verFull?.skip_detection ?? "");
  const rawVerSkipped = isVerifyingNow
    ? 0
    : (verSummary?.skipped_tests_total !== undefined
        ? verSummary.skipped_tests_total
        : verFull?.skipped_tests_total);
  const verSkipsUnobservable = !isVerifyingNow && (verSkipMode === "unobservable" || rawVerSkipped === null);
  const verSkipped = verSkipsUnobservable ? 0 : Number(rawVerSkipped ?? 0);
  const verSkippedNames: string[] = isVerifyingNow
    ? []
    : Array.isArray(verSummary?.skipped_tests)
      ? (verSummary?.skipped_tests as string[])
      : Array.isArray(verFull?.skipped_tests)
        ? (verFull?.skipped_tests as string[])
        : [];
  const verOverall = isVerifyingNow ? "RUN" : verSummary ? (verSummary.passed ? "PASS" : "FAIL") : "WAIT";

  const diff = (state.diff_stats || {}) as Record<string, unknown>;
  const filesCount = Number(diff.files_changed_count ?? 0);
  const totalIns = Number(diff.total_insertions ?? 0);
  const totalDel = Number(diff.total_deletions ?? 0);
  const diffFiles: DiffFileItem[] = Array.isArray(diff.files) ? (diff.files as DiffFileItem[]) : [];

  const tok = (state.token_usage || {}) as Record<string, unknown>;
  const tokAvail = Boolean(tok.available);
  const tokTotal = formatCompact(tok.total_tokens ?? 0);
  const tokSub = tokAvail
    ? `in ${formatCompact(tok.input_tokens)} · out ${formatCompact(tok.output_tokens)}`
    : "Unavailable";

  const latestReview = (state.latest_review || null) as ReviewItem | null;
  const failureCategory = state.failure_category ? String(state.failure_category) : null;
  const lastError = state.last_error ? String(state.last_error) : null;

  const badgeClass = isActive
    ? "is-active"
    : status === "COMPLETED"
      ? "is-completed"
      : status === "FAILED"
        ? "is-failed"
        : "is-blocked";

  const events = Array.isArray(snapshot.events) ? snapshot.events : [];
  const prevMaxSeq = lastSeenEventSeq;
  let newMaxSeq = prevMaxSeq;
  for (const ev of events) {
    if (typeof ev.seq === "number" && ev.seq > newMaxSeq) {
      newMaxSeq = ev.seq;
    }
  }
  lastSeenEventSeq = newMaxSeq;

  const stageHtml = stageOrder
    .map((st) => {
      const stVal = String(phases[st.key] || "pending");
      const justCompleted = lastPhaseStatuses[st.key] !== "completed" && stVal === "completed";
      return `
        <div class="stage${justCompleted ? " just-completed" : ""}" data-status="${esc(stVal)}">
          <div class="stage-rail-row">
            <div class="stage-node" aria-label="${esc(st.label)}: ${esc(stVal)}">${stageGlyph(stVal)}</div>
            <div class="stage-line" aria-hidden="true"></div>
          </div>
          <div class="stage-label">${esc(st.label)}</div>
          <div class="stage-state-text">${esc(stageLabelText(stVal))}</div>
        </div>
      `;
    })
    .join("");

  lastPhaseStatuses = { ...phases };

  const pipsHtml = Array.from({ length: maxRepairs }, (_, idx) => {
    const used = idx < repairRound;
    return `<span class="pip${used ? " is-used" : ""}" aria-hidden="true"></span>`;
  }).join("");

  const checksHtml =
    checks.length > 0
      ? `<div class="check-list">
          ${checks
            .map((c) => {
              const isOmitted = c.selection_status === "omitted_by_scope" || c.executed === false;
              const glyphClass = isOmitted ? "is-omitted" : c.passed ? "is-pass" : "is-fail";
              const glyphChar = isOmitted ? "–" : c.passed ? "✓" : "×";
              const phaseTag =
                !isOmitted && c.selection_phase === "final_full_gate"
                  ? " · full-gate"
                  : !isOmitted && c.selection_phase === "incremental"
                    ? " · inc"
                    : "";
              const rightText = isOmitted
                ? "omitted (scope)"
                : `exit ${esc(c.exit_code)} · ${esc(c.duration_sec)}s${phaseTag}${
                    c.skip_detection === "unobservable" || c.skipped_count === null
                      ? " · skip ?"
                      : c.skipped_count && c.skipped_count > 0
                        ? ` · ${esc(c.skipped_count)} skip`
                        : ""
                  }`;
              return `
              <div class="check-row${isOmitted ? " is-omitted-row" : ""}">
                <div class="check-left">
                  <span class="glyph-box ${glyphClass}">${glyphChar}</span>
                  <div class="check-info">
                    <div class="check-name">${esc(c.name)}</div>
                    <div class="check-cmd" title="${esc(c.selection_reason ? `${c.command} (${c.selection_reason})` : c.command)}">${esc(c.command)}</div>
                  </div>
                </div>
                <div class="check-right" title="${esc(c.selection_reason || "")}">${rightText}</div>
              </div>
            `;
            })
            .join("")}
        </div>`
      : `<p class="muted-placeholder">${isVerifyingNow ? "Running independent verification…" : "No verification commands executed yet."}</p>`;

  const auditChips: Array<{ text: string; warn?: boolean; title?: string }> = [];
  if (verSummary) {
    auditChips.push({ text: `CONTRACT ${verSummary.contract_valid ? "VERIFIED" : "TAMPERED"}` });
    const verModeStr = String(verSummary.verification_mode ?? "");
    if (verModeStr === "incremental_then_full") {
      auditChips.push({ text: "INC→FULL", title: "Incremental Phase 1 passed; Phase 2 final full gate verified remaining checks on same commit." });
    } else if (verModeStr === "incremental_failed" && verOmitted > 0) {
      auditChips.push({ text: `OMITTED ${verOmitted}`, title: `${verOmitted} unaffected check(s) omitted by incremental scope (distinct from test skips).` });
    }
    const blockingCount = Number(verSummary.blocking_audit_issues ?? 0);
    const warnCount = Number(verSummary.warnings ?? 0);
    auditChips.push({ text: `AUDIT ${blockingCount === 0 ? "CLEAN" : `${blockingCount} BLOCKING`}` });
    if (verSkipsUnobservable) {
      auditChips.push({
        text: "SKIPS UNOBSERVABLE",
        warn: true,
        title: "Test command output did not emit machine-readable skip counts.",
      });
    } else if (verSkipped > 0) {
      const tip = verSkippedNames.length > 0 ? `Skipped: ${verSkippedNames.slice(0, 8).join(", ")}` : `${verSkipped} test(s) skipped`;
      auditChips.push({
        text: `${verSkipped} SKIPPED${verSkipMode === "partial" ? " (PARTIAL)" : ""}`,
        warn: true,
        title: tip,
      });
    } else if (verSkipMode === "partial") {
      auditChips.push({
        text: "SKIPS PARTIAL",
        warn: true,
        title: "Some test commands had unobservable skip counts.",
      });
    }
    if (warnCount > 0) auditChips.push({ text: `${warnCount} WARN`, warn: true });
  }

  const reviewHtml = latestReview
    ? `
      <div class="review-box">
        <div class="review-head">
          <span class="review-verdict${latestReview.verdict === "approve" ? " is-approve" : ""}">${esc(
            (latestReview.verdict || "pending").replace("_", " "),
          )}</span>
          <span class="section-meta">${esc(latestReview.reviewer_model || "Antigravity")} · ${esc(
            formatTime(latestReview.timestamp),
          )}</span>
        </div>
        <p class="review-summary">${esc(latestReview.summary || "")}</p>
        ${
          Array.isArray(latestReview.issues) && latestReview.issues.length > 0
            ? `<ul class="review-issues">${latestReview.issues.map((i) => `<li>${esc(i)}</li>`).join("")}</ul>`
            : ""
        }
      </div>
    `
    : `<p class="muted-placeholder">Awaiting Antigravity semantic Code Review.</p>`;

  const filesHtml =
    diffFiles.length > 0
      ? `<div class="file-list">
          ${diffFiles
            .slice(0, 30)
            .map(
              (f) => `
              <div class="file-row">
                <div class="file-left">
                  <span class="glyph-box">${esc(changeTag(f.change_type))}</span>
                  <span class="file-path" title="${esc(f.path)}">${esc(f.path)}</span>
                </div>
                <span class="file-stats">${f.binary ? "BIN" : `+${formatNumber(f.insertions)} / -${formatNumber(f.deletions)}`}</span>
              </div>
            `,
            )
            .join("")}
          ${
            diffFiles.length > 30
              ? `<div class="file-row"><span class="muted-placeholder">+${diffFiles.length - 30} additional files</span></div>`
              : ""
          }
        </div>`
      : `<p class="muted-placeholder">Working tree has no changes relative to base commit.</p>`;

  const checkpointsHtml =
    checkpoints.length > 0
      ? `<div class="check-list">
          ${[...checkpoints]
            .reverse()
            .slice(0, 12)
            .map((cp) => {
              const rolledBack = cp.status === "rolled_back";
              const verSt = String(cp.verification_status || "unverified").toUpperCase();
              const glyphClass = rolledBack ? "is-fail" : verSt === "PASSED" ? "is-pass" : "";
              const glyph = rolledBack ? "↩" : verSt === "PASSED" ? "✓" : "•";
              const shaShort = String(cp.commit_sha || "").slice(0, 8);
              return `
                <div class="check-row">
                  <div class="check-left">
                    <span class="glyph-box ${glyphClass}">${glyph}</span>
                    <div class="check-info">
                      <div class="check-name">${esc(cp.checkpoint_id || "cp")} · ${esc(cp.stage || "")} · v${esc(cp.plan_version ?? 1)}</div>
                      <div class="check-cmd" title="${esc(cp.summary || "")}">${esc(cp.summary || "")}</div>
                    </div>
                  </div>
                  <div class="check-right">${esc(shaShort)} · ${esc(rolledBack ? "ROLLED BACK" : verSt)}</div>
                </div>
              `;
            })
            .join("")}
        </div>`
      : `<p class="muted-placeholder">No framework checkpoints created yet.</p>`;

  const orderedEvents = [...events].reverse().slice(0, 40);
  const eventsHtml =
    orderedEvents.length > 0
      ? `<div class="event-stream">
          ${orderedEvents
            .map((ev) => {
              const isNew = prevMaxSeq > 0 && typeof ev.seq === "number" && ev.seq > prevMaxSeq;
              return `
                <div class="event-item${isNew ? " is-new" : ""}">
                  <span class="event-time">${esc(formatTime(ev.timestamp))}</span>
                  <span class="event-phase">${esc(ev.phase || "sys")}</span>
                  <div class="event-msg">
                    ${esc(ev.message || ev.type || "")}
                    ${ev.agent ? `<span class="event-agent">${esc(ev.agent)}</span>` : ""}
                  </div>
                </div>
              `;
            })
            .join("")}
        </div>`
      : `<p class="muted-placeholder">No execution events recorded yet.</p>`;

  contentEl.innerHTML = `
    <section class="section">
      <div class="task-head">
        <div class="task-title-wrap">
          <h1 class="task-name">${esc(taskName)}</h1>
          <div class="task-id-line">
            <span>${esc(taskId)}</span>
            ${repoPath ? `<span>·</span><span title="${esc(repoPath)}">${esc(shortPath(repoPath))}</span>` : ""}
          </div>
        </div>
        <div class="state-badge ${badgeClass}">
          <span class="state-badge-dot" aria-hidden="true"></span>
          <span>${esc(status)}</span>
        </div>
      </div>

      <div class="meta-grid">
        <div class="meta-cell">
          <div class="meta-label">Phase &amp; Agent</div>
          <div class="meta-value${agentChanged ? " handoff-enter" : ""}" title="${esc(currentAgent)}">${esc(currentAgent)}</div>
          <div class="meta-sub">${esc(currentPhase)} · ${esc(executionMode)} (${esc(sessionStrategy)}) · PLAN v${esc(planVersion)}</div>
        </div>
        <div class="meta-cell">
          <div class="meta-label">Builder Model</div>
          <div class="meta-value mono" title="${esc(modelRationale)}">${esc(builderModel)}</div>
          <div class="meta-sub">${esc(modelModeLabel)} · REV ${esc(reviewerModel === "inherit_session" ? "SESSION" : reviewerModel)}</div>
        </div>
        <div class="meta-cell">
          <div class="meta-label">Git Branch</div>
          <div class="meta-value mono" title="${esc(branch)}">${esc(branch)}</div>
          <div class="meta-sub">${baseBranch ? `BASE · ${esc(baseBranch)}` : "ISOLATED BRANCH"}</div>
        </div>
        <div class="meta-cell">
          <div class="meta-label">Worktree</div>
          <div class="meta-value mono" title="${esc(worktreePath)}">${esc(shortPath(worktreePath))}</div>
          <div class="meta-sub">ISOLATED GIT WORKTREE</div>
        </div>
      </div>

      ${
        lastError
          ? `<div class="notice-banner"><span class="notice-tag">${esc(failureCategory || "NOTICE")}</span>${esc(lastError)}</div>`
          : ""
      }
    </section>

    <section class="section">
      <div class="section-header">
        <span class="section-title">Pipeline</span>
        <span class="section-meta">${esc(status)}</span>
      </div>
      <div class="pipeline">${stageHtml}</div>
      <div class="repair-row">
        <span class="repair-label">VERIFY ${verifyRepCount}/${maxVerifyRep} · REVIEW ${reviewRepCount}/${maxReviewRep} · REPLAN ${replanCount}/${maxReplan}${retryCount > 0 ? ` · RETRY ${retryCount}` : ""}</span>
        <div class="repair-pips" aria-label="Repair rounds ${repairRound} of ${maxRepairs}">${pipsHtml}</div>
      </div>
    </section>

    <div class="telemetry-grid">
      <div class="telemetry-cell">
        <div class="telemetry-label">Tests</div>
        <div class="telemetry-value">${esc(verOverall)}</div>
        <div class="telemetry-sub">${
          isVerifyingNow
            ? "Running checks…"
            : verTotal > 0
              ? `${verPassed} pass · ${verFailed} fail${
                  verSkipsUnobservable
                    ? " · skip ?"
                    : verSkipped > 0
                      ? ` · ${verSkipped} skip`
                      : ""
                }`
              : "Not run"
        }</div>
      </div>
      <div class="telemetry-cell">
        <div class="telemetry-label">Git Diff</div>
        <div class="telemetry-value">${filesCount} ${filesCount === 1 ? "file" : "files"}</div>
        <div class="telemetry-sub">+${formatNumber(totalIns)} / -${formatNumber(totalDel)}</div>
      </div>
      <div class="telemetry-cell">
        <div class="telemetry-label">Tokens</div>
        <div class="telemetry-value">${tokAvail ? esc(tokTotal) : "—"}</div>
        <div class="telemetry-sub" title="${tokAvail ? `cached ${formatNumber(tok.cached_input_tokens)}` : "Not emitted"}">${esc(tokSub)}</div>
      </div>
    </div>

    <section class="section">
      <div class="section-header">
        <span class="section-title">Independent Verification</span>
        <span class="section-meta">${isVerifyingNow ? "RUNNING" : verSummary ? `${verPassed}/${verTotal} PASSED` : "PENDING"}</span>
      </div>
      ${checksHtml}
      ${
        auditChips.length > 0
          ? `<div class="audit-strip">${auditChips
              .map(
                (c) =>
                  `<span class="audit-chip${c.warn ? " is-warn" : ""}"${c.title ? ` title="${esc(c.title)}"` : ""}>${esc(c.text)}</span>`,
              )
              .join("")}</div>`
          : ""
      }
    </section>

    <section class="section">
      <div class="section-header">
        <span class="section-title">Latest Code Review</span>
        <span class="section-meta">${latestReview ? `ROUND ${esc(latestReview.round ?? 0)}` : "PENDING"}</span>
      </div>
      ${reviewHtml}
    </section>

    <section class="section">
      <div class="section-header">
        <span class="section-title">Checkpoints</span>
        <span class="section-meta">${activeCheckpoints.length} ACTIVE / ${checkpoints.length} TOTAL</span>
      </div>
      ${checkpointsHtml}
    </section>

    <section class="section">
      <div class="section-header">
        <span class="section-title">Modified Files</span>
        <span class="section-meta">${filesCount} ${filesCount === 1 ? "FILE" : "FILES"} · +${formatNumber(totalIns)} / -${formatNumber(totalDel)}</span>
      </div>
      ${filesHtml}
    </section>

    <section class="section">
      <div class="section-header">
        <span class="section-title">Execution Events</span>
        <span class="section-meta">${events.length} EVENTS</span>
      </div>
      ${eventsHtml}
    </section>
  `;
}

function applySnapshotIfChanged(snapshot: MonitorSnapshot): void {
  if (!snapshot) return;
  const rev = String(snapshot.revision || "");
  if (rev && rev === lastRevision && currentSnapshot) {
    const status = snapshot.state ? String(snapshot.state.status || "") : null;
    updateSyncIndicator(status);
    return;
  }
  lastRevision = rev;
  renderSnapshot(snapshot);
}

async function pollOnce(): Promise<void> {
  if (!connected || document.hidden || pollInFlight) return;
  pollInFlight = true;
  try {
    const args: Record<string, unknown> = { events_limit: 80 };
    if (userPinnedTaskId) {
      args.task_id = userPinnedTaskId;
    }
    const res = await app.callServerTool({
      name: "get_monitor_snapshot",
      arguments: args,
    });
    const sc = (res as { structuredContent?: MonitorSnapshot })?.structuredContent;
    if (sc && typeof sc === "object") {
      applySnapshotIfChanged(sc);
    }
  } catch {
    // Keep last valid snapshot silently on transient poll hiccup
  } finally {
    pollInFlight = false;
    scheduleNextPoll();
  }
}

function scheduleNextPoll(): void {
  if (pollTimer !== null) {
    window.clearTimeout(pollTimer);
    pollTimer = null;
  }
  if (!connected || document.hidden) return;
  const status = currentSnapshot?.state ? String(currentSnapshot.state.status || "") : "";
  const intervalMs = ACTIVE_STATES.has(status) ? 1500 : 4000;
  pollTimer = window.setTimeout(() => {
    void pollOnce();
  }, intervalMs);
}

selectorEl.addEventListener("change", () => {
  const chosen = selectorEl.value || null;
  userPinnedTaskId = chosen;
  lastRevision = "";
  lastSeenEventSeq = 0;
  lastPhaseStatuses = {};
  void pollOnce();
});

document.addEventListener("visibilitychange", () => {
  document.body.classList.toggle("is-hidden", document.hidden);
  const status = currentSnapshot?.state ? String(currentSnapshot.state.status || "") : null;
  updateSyncIndicator(status);
  if (document.hidden) {
    if (pollTimer !== null) {
      window.clearTimeout(pollTimer);
      pollTimer = null;
    }
  } else {
    void pollOnce();
  }
});

app.ontoolresult = (result) => {
  const sc = (result as { structuredContent?: MonitorSnapshot })?.structuredContent;
  if (sc && typeof sc === "object") {
    if ("selected_task_id" in sc) {
      userPinnedTaskId = sc.selected_task_id || null;
    }
    applySnapshotIfChanged(sc);
  }
};

app.onhostcontextchanged = (ctx) => {
  if (ctx?.theme) {
    applyDocumentTheme(ctx.theme);
    document.documentElement.setAttribute("data-theme", ctx.theme);
  }
};

async function bootstrap(): Promise<void> {
  try {
    await app.connect();
    connected = true;
    const hostCtx = app.getHostContext();
    if (hostCtx?.theme) {
      applyDocumentTheme(hostCtx.theme);
      document.documentElement.setAttribute("data-theme", hostCtx.theme);
    }
    await pollOnce();
  } catch (err) {
    contentEl.innerHTML = `
      <div class="empty-state">
        <div class="empty-mark" aria-hidden="true"></div>
        <p class="empty-title">Monitor host connection unavailable</p>
        <p class="empty-sub mono">${esc(err instanceof Error ? err.message : String(err))}</p>
      </div>
    `;
  }
}

void bootstrap();
