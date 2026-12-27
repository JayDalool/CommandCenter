import type { QcState, ReleaseState, WorkModeState, OnbAgent, OnbAgentBody, OnbAgentRow, OnbDraft, OnbRole, OnbState,
  OnbValidation } from "./types";
import { getToken } from "./auth";
import { askReenter, devExpired, devSession } from "./developer";
import type { AnswersResult, CoordinatorState, GoLiveResult, MergeReady, MergeResult, UpdateBranchResult, NightShiftState, UiTestsState, TaskCheckResult, TaskRecord, TicketWork,
  Attachment, DevCommits, PtySession, ScmDiff, ScmStatus, SearchResult, FileList, FileRead, LauncherInfo, SaveResult, UploadResult, WorkspaceProject,
  Development, ImportPreview, State, Tail, TaskList, Ticket, TicketDetail, CcdEvent, PolicyState, AutonomyState, LedgerState, InboxState, WorkersState, WorkerNode, AuditState, ActorsState, ActorToken, UsageState, BudgetsState, BudgetWeek, BudgetWeekSave, NotifyState, NotifySettings,
  ChatOverview, ChatMessage, ChatLead, ChatSendResult, ChatStartResult, ChatFile,
  Briefing, MilestoneResult, MilestoneState, MilestoneTrack, MilestonesView, ProjectLogo, DevDevice } from "./types";

export class ApiError extends Error {
  constructor(public status: number, message: string) { super(message); }
}

export type Fetch = typeof fetch;

/** ccd's 403 for a remembered device whose token is more than 8 h old: `{error, reenter: true}`. */
const reenter = (data: unknown) => !!data && typeof data === "object" && (data as { reenter?: unknown }).reenter === true;

/** How long a read waits for ccd before it is reported as not answered. Only reads: a write that outlives a timeout
 *  may still land, and calling it failed would invite a second press of the same button. */
export const READ_TIMEOUT_MS = 30_000;

/** The one place the UI talks HTTP to ccd. Same origin; the token goes in a header. */
export class Api {
  constructor(private fetchImpl: Fetch = (...a) => fetch(...a), private base = "") {}

  private async req<T>(method: string, path: string, body?: unknown, again = false): Promise<T> {
    const headers: Record<string, string> = {};
    const token = getToken();
    if (token) headers["X-CCD-Token"] = token;
    const dev = devSession();
    if (dev) headers["X-CCD-Developer"] = dev;
    if (body !== undefined) headers["Content-Type"] = "application/json";
    // A read that hangs (a dropped network on the way to jay-server, a stuck ccd) would otherwise leave whatever waits
    // on it waiting for good. It gets the same status as an unreachable ccd, so callers treat it the same way.
    const read = method === "GET" ? new AbortController() : null;
    const timer = read ? setTimeout(() => read.abort(), READ_TIMEOUT_MS) : undefined;
    const late = () => new ApiError(0, `ccd did not answer within ${READ_TIMEOUT_MS / 1000} s`);
    let res: Response;
    let data: unknown = null;
    try {
      try {
        res = await this.fetchImpl(this.base + path, {
          method, headers, body: body === undefined ? undefined : JSON.stringify(body),
          cache: "no-store", credentials: "omit", ...(read ? { signal: read.signal } : {}),
        });
      } catch (e) {
        throw read?.signal.aborted ? late() : new ApiError(0, "ccd unreachable");
      }
      try { data = await res.json(); } catch { /* empty body */ }
      // A body cut off by the timeout reads as empty: that is not an answer.
      if (read?.signal.aborted) throw late();
    } finally {
      clearTimeout(timer);
    }
    if (!res.ok) {
      if (res.status === 403 && data && typeof data === "object" && "error" in data &&
        String((data as { error: unknown }).error).startsWith("Developer Unlock")) devExpired();
      // A remembered device, more than 8 h after the token was typed: ccd wants it again before this write. Ask once,
      // then send the same request again, so the save Jay asked for still happens.
      if (res.status === 403 && !again && reenter(data) && await askReenter()) return this.req<T>(method, path, body, true);
      if (res.status === 409 && data && typeof data === "object") {
        throw Object.assign(new ApiError(409, String((data as { error?: unknown }).error ?? "conflict")), { data });
      }
      const msg = (data && typeof data === "object" && "error" in data) ? String((data as { error: unknown }).error)
        : `HTTP ${res.status}`;
      throw new ApiError(res.status, msg);
    }
    return data as T;
  }

  state() { return this.req<State>("GET", "/api/state"); }
  activity(q: { limit?: number; before?: number; kind?: string; project?: string } = {}) {
    const p = new URLSearchParams();
    Object.entries(q).forEach(([k, v]) => v !== undefined && v !== "" && p.set(k, String(v)));
    return this.req<{ seq: number; events: CcdEvent[] }>("GET", `/api/activity?${p}`);
  }
  tail(agentId: string, lines = 40) {
    return this.req<Tail>("GET", `/api/agents/${encodeURIComponent(agentId)}/tail?lines=${lines}`);
  }
  focusAgent(agentId: string) { return this.req<{ ok: true }>("POST", "/api/action/focus", { agentId }); }
  focusWorkspace(workspaceId: string) { return this.req<{ ok: true }>("POST", "/api/action/focus", { workspaceId }); }
  focusTab(tabId: string) { return this.req<{ ok: true }>("POST", "/api/action/focus", { tabId }); }
  answer(agentId: string, text: string) { return this.req<{ ok: true }>("POST", "/api/action/answer", { agentId, text }); }
  ack(alertId: string) { return this.req<{ ok: true }>("POST", "/api/action/ack", { alertId }); }
  dispatch(project: string, taskId: string, verb: string, note = "", overBudgetOk = false) {
    return this.req<{ ok: true; coordinator: string }>("POST", "/api/action/dispatch", {
      project, taskId, verb, note, ...(overBudgetOk ? { overBudgetOk: true } : {}),
    });
  }

  development(project?: string) {
    return this.req<Development>("GET", `/api/development${project ? `?project=${encodeURIComponent(project)}` : ""}`);
  }
  tasks(archived = false) { return this.req<TaskList>("GET", `/api/tasks${archived ? "?archived=1" : ""}`); }
  task(key: string) { return this.req<TicketDetail>("GET", `/api/tasks/${encodeURIComponent(key)}`); }
  createTask(body: { project: string; title: string } & Partial<Record<string, unknown>>) {
    return this.req<TicketDetail>("POST", "/api/tasks", body);
  }
  taskWork(key: string) { return this.req<TicketWork>("GET", `/api/tasks/${encodeURIComponent(key)}/work`); }
  /** Owner step from the UI: close a gate (needs Developer Unlock; ccd also checks it is Jay). */
  confirmGate(key: string, gate: string) {
    return this.req<TicketWork>("POST", `/api/tasks/${encodeURIComponent(key)}/work/confirm`, { gate });
  }
  /** One pipeline step from the UI (rework, replan, confirm …), recorded as Jay. */
  workOp(key: string, op: string, body: Record<string, unknown>) {
    return this.req<TicketWork>("POST", `/api/tasks/${encodeURIComponent(key)}/work/${encodeURIComponent(op)}`, body);
  }
  /** The task check (Developer Unlock): the project's idle coordinator Claude proposes stale tasks and adds missing ones. */
  taskCheck(project: string, copy = false, overBudgetOk = false) {
    return this.req<TaskCheckResult>("POST", "/api/tasks/check", {
      project, ...(copy ? { copy: true } : overBudgetOk ? { overBudgetOk: true } : {}),
    });
  }
  /** Night shift (Developer Unlock): the project's idle coordinator works its open tasks until morning; never deploys. */
  nightShift(project: string, copy = false, overBudgetOk = false) {
    return this.req<TaskCheckResult>("POST", "/api/tasks/night-shift", {
      project, ...(copy ? { copy: true } : overBudgetOk ? { overBudgetOk: true } : {}),
    });
  }
  /** Every project's night shift: running?, coordinator, the newest morning report. */
  nightShiftState() {
    return this.req<NightShiftState>("GET", "/api/night-shift");
  }
  /** End a night shift (Developer Unlock): no more reminders; the coordinator is told to stop safely. */
  nightShiftEnd(project: string) {
    return this.req<{ ok: boolean; told: boolean }>("POST", "/api/night-shift/end", { project });
  }
  /** A UI test run, when Jay asks (Developer Unlock): the coordinator tests the UI merged since its last run. */
  uiTest(project: string, copy = false, overBudgetOk = false) {
    return this.req<TaskCheckResult>("POST", "/api/tasks/ui-test", {
      project, ...(copy ? { copy: true } : overBudgetOk ? { overBudgetOk: true } : {}),
    });
  }
  /** Every project's latest UI test run and Jay's decisions. */
  uiTests() {
    return this.req<UiTestsState>("GET", "/api/ui-tests");
  }
  /** HQ QC cards (CC-122): what shipped to live, newest release first, with Jay's latest pass or fail. */
  qcCards() {
    return this.req<QcState>("GET", "/api/qc/cards");
  }
  /** Jay's pass or fail on one QC card (Developer Unlock). A fail (with a note) goes to the project's lead once. */
  qcDecide(key: string, result: "pass" | "fail", note: string) {
    return this.req<{ ok: boolean; key: string; result: string; lead?: string; sent?: boolean }>("POST", "/api/qc/decide", { key, result, note });
  }
  /** Project Operating Profiles and Jay's decisions (policy/): read-only. */
  profiles() {
    return this.req<PolicyState>("GET", "/api/profiles");
  }

  autonomy() {
    return this.req<AutonomyState>("GET", "/api/autonomy");
  }

  decisions() {
    return this.req<LedgerState>("GET", "/api/decisions");
  }

  /** Needs You v2 details per queue item (approval, engine verdict, precedents). Read-only. */
  inbox() {
    return this.req<InboxState>("GET", "/api/inbox");
  }
  audit(q = "") {
    return this.req<AuditState>("GET", `/api/audit${q}`);
  }
  usage(days = 14) {
    return this.req<UsageState>("GET", `/api/usage?days=${days}`);
  }
  notify() { return this.req<NotifyState>("GET", "/api/notify"); }
  /** Jay with Developer Unlock. Only the keys given change. */
  setNotify(patch: Partial<NotifySettings>) { return this.req<NotifyState>("PUT", "/api/notify", patch); }
  /** One test DM and one test push. slack and ntfy are this test's own results (false for a channel that is off). */
  notifyTest() { return this.req<{ ok: true; slack: boolean; ntfy: boolean; mail?: boolean; status: NotifyState["status"] }>("POST", "/api/notify/test", {}); }
  /** Jay with Developer Unlock: save the weekly estimated-dollar budget and each app's share. Answers the budgetWeek body. */
  saveBudgetWeek(body: BudgetWeekSave) { return this.req<BudgetWeek>("POST", "/api/budgets/week", body); }
  /** Shadow budgets (D-033). Read-only; 404 while the onboarding groundwork is off. */
  budgets() {
    return this.req<BudgetsState>("GET", "/api/onboarding/budgets");
  }
  // Agent registry (CC-205). All answer 404 while the onboarding groundwork is off. The writes need Developer Unlock
  // (the developer header req() adds); no actor header is sent, so ccd's own check (Jay + Unlock) is the guard.
  onboardingState() { return this.req<OnbState>("GET", "/api/onboarding"); }
  onboardingAgents() { return this.req<{ agents: OnbAgentRow[] }>("GET", "/api/onboarding/agents"); }
  onboardingAgent(id: string) { return this.req<OnbAgent>("GET", `/api/onboarding/agents/${encodeURIComponent(id)}`); }
  onboardingRoles() { return this.req<{ roles: OnbRole[] }>("GET", "/api/onboarding/roles"); }
  onboardingDrafts() { return this.req<{ drafts: OnbDraft[] }>("GET", "/api/onboarding/drafts"); }
  onboardingDraft(id: string) { return this.req<OnbDraft>("GET", `/api/onboarding/drafts/${encodeURIComponent(id)}`); }
  validateOnboarding(body: OnbAgentBody) { return this.req<OnbValidation>("POST", "/api/onboarding/validate", { kind: "agent", body }); }
  createOnboardingDraft(body: OnbAgentBody) { return this.req<OnbDraft>("POST", "/api/onboarding/drafts", { kind: "agent", body }); }
  updateOnboardingDraft(id: string, body: OnbAgentBody, revision: number) {
    return this.req<OnbDraft>("PUT", `/api/onboarding/drafts/${encodeURIComponent(id)}`, { body, revision });
  }
  registerOnboardingDraft(id: string, revision: number, acknowledge: string[]) {
    return this.req<OnbAgent>("POST", `/api/onboarding/drafts/${encodeURIComponent(id)}/register`, { revision, acknowledge });
  }
  retireOnboardingAgent(id: string) { return this.req<OnbAgent>("POST", `/api/onboarding/agents/${encodeURIComponent(id)}/retire`, {}); }
  actors() {
    return this.req<ActorsState>("GET", "/api/actors");
  }
  /** Jay + Developer Unlock. The token comes back once. */
  actorIssue(actor: string, ttlDays: number, note: string) {
    return this.req<ActorToken & { token: string }>("POST", "/api/actors/issue", { actor, ttlDays, note });
  }
  actorRevoke(id: number) {
    return this.req<ActorToken>("POST", "/api/actors/revoke", { id });
  }

  workers() {
    return this.req<WorkersState>("GET", "/api/workers");
  }
  /** Jay + Developer Unlock: approve a pending worker node, or revoke one for good. */
  workerAct(op: "approve" | "revoke", id: string, reason = "") {
    return this.req<WorkerNode>("POST", `/api/workers/${op}`, op === "revoke" ? { id, reason } : { id });
  }
  /** Jay decides one finding: fix (a ui-finding task enters the pipeline) or skip. */
  uiDecide(project: string, run: string, finding: string, decision: "fix" | "skip") {
    return this.req<{ ok: boolean; finding: string; decision: string; ticket: string | null }>("POST", "/api/ui-tests/decide",
      { project, run, finding, decision });
  }
  /** What each project can merge now (reviewed head, PR open and green), in merge order. */
  mergeReady() {
    return this.req<MergeReady>("GET", "/api/jay/merge");
  }
  /** Update from main (Developer Unlock, CC-204): GitHub merges main into the PR branch; ccd writes no status. */
  updateBranch(project: string, key: string, head: string) {
    return this.req<UpdateBranchResult>("POST", "/api/jay/update-branch", { project, key, head });
  }
  /** Merge (Developer Unlock): approve exactly those heads; the coordinator merges them one at a time. */
  merge(project: string, items: { key: string; head: string }[]) {
    return this.req<MergeResult>("POST", "/api/jay/merge", { project, items });
  }
  /** Go Live (Developer Unlock): approves the open live-deploy gates and asks the coordinator to PREPARE the deploy; Jay confirms it in its pane. */
  goLive(project: string, keys: string[]) {
    return this.req<GoLiveResult>("POST", "/api/jay/go-live", { project, keys });
  }
  /** Jay answers Claude's questions (Developer Unlock). The last answer resumes the same task session. */
  answers(key: string, answers: { id: number; answer: string }[], scopeChange = false) {
    return this.req<AnswersResult>("POST", `/api/tasks/${encodeURIComponent(key)}/answers`, { answers, scopeChange });
  }
  record(key: string) { return this.req<TaskRecord>("GET", `/api/tasks/${encodeURIComponent(key)}/record`); }
  updateTask(key: string, fields: Partial<Record<string, unknown>>) {
    return this.req<TicketDetail>("PATCH", `/api/tasks/${encodeURIComponent(key)}`, fields);
  }
  comment(key: string, body: string) {
    return this.req<TicketDetail>("POST", `/api/tasks/${encodeURIComponent(key)}/comments`, { body });
  }
  relate(key: string, kind: string, target: string, remove = false) {
    return this.req<TicketDetail>("POST", `/api/tasks/${encodeURIComponent(key)}/relations`, { kind, target, remove });
  }
  link(key: string, body: { provider: string; kind: string; ref: string; url?: string; remove?: boolean }) {
    return this.req<TicketDetail>("POST", `/api/tasks/${encodeURIComponent(key)}/links`, body);
  }
  context(key: string) {
    return this.req<{ brief: string; dispatchable: boolean; ticket: TicketDetail }>(
      "GET", `/api/tasks/${encodeURIComponent(key)}/context`);
  }
  importPreview() { return this.req<ImportPreview>("GET", "/api/tasks/import-preview"); }

  devCommits(key: string) { return this.req<DevCommits>("GET", `/api/development/${encodeURIComponent(key)}/commits`); }

  // ---------- workspace ----------
  workspaceProjects() { return this.req<{ projects: WorkspaceProject[] }>("GET", "/api/workspace/projects"); }
  listDir(project: string, path: string, git = false) {
    return this.req<FileList>("GET", `/api/files/list?${new URLSearchParams({ project, path, ...(git ? { git: "1" } : {}) })}`);
  }
  readFile(project: string, path: string) {
    return this.req<FileRead>("GET", `/api/files/read?${new URLSearchParams({ project, path })}`);
  }
  saveFile(project: string, path: string, text: string, baseSha: string | null) {
    return this.req<SaveResult>("POST", "/api/files/save", { project, path, text, baseSha });
  }
  attachments(owner: "ticket" | "project", key: string) {
    return this.req<{ attachments: Attachment[] }>("GET", `/api/attachments?${new URLSearchParams({ owner, key })}`);
  }
  removeAttachment(id: string) { return this.req<{ ok: true }>("DELETE", `/api/attachments/${encodeURIComponent(id)}`, {}); }
  /** `remembered` and `reenterIn` come from a ccd that can remember a device; an older one leaves them out. */
  developerStatus() {
    return this.req<{ active: boolean; expiresIn: number | null; tokenFile?: string | null; remembered?: boolean; reenterIn?: number | null }>(
      "GET", "/api/developer");
  }
  /** `remember`: keep this device unlocked for 30 days. `reprove`: the token typed again on a remembered device.
   *  ccd then only re-proves the remembered session this request carries (same id back); it never creates a session
   *  or changes its kind, and answers 409 `{ended: true}` when that session is gone or is not a remembered one. */
  unlock(token: string, remember = false, reprove = false) {
    return this.req<{ ok: true; session: string; expiresIn: number; remembered?: boolean }>("POST", "/api/developer/unlock",
      reprove ? { token, reprove: true } : remember ? { token, remember: true } : { token });
  }
  lock() { return this.req<{ ok: true }>("POST", "/api/developer/lock", {}); }
  /** Lock all devices (Developer Unlock): every Developer session on every device ends, this one included. */
  lockAll() { return this.req<{ ok: true; ended: number }>("POST", "/api/developer/lock-all", {}); }
  /** The devices holding a Developer session (Developer Unlock). Never a session id. */
  devices() { return this.req<{ devices: DevDevice[] }>("GET", "/api/developer/devices"); }
  launcher() { return this.req<LauncherInfo>("GET", "/api/desktop/launcher"); }

  // ---------- explorer operations (Developer Mode) ----------
  mkdir(project: string, dir: string, name: string) { return this.req<{ path: string }>("POST", "/api/files/mkdir", { project, dir, name }); }
  renamePath(project: string, path: string, name: string) { return this.req<{ path: string }>("POST", "/api/files/rename", { project, path, name }); }
  duplicate(project: string, path: string) { return this.req<{ path: string; name: string }>("POST", "/api/files/duplicate", { project, path }); }
  removePath(project: string, path: string) { return this.req<{ path: string; deleted: string }>("POST", "/api/files/remove", { project, path }); }

  // ---------- search ----------
  searchFiles(project: string, signal?: AbortSignal) {
    return this.reqAbortable<{ files: string[]; truncated: boolean }>(`/api/search/files?${new URLSearchParams({ project })}`, signal);
  }
  searchText(project: string, q: string, opts: { regex?: boolean; caseSensitive?: boolean; glob?: string }, signal?: AbortSignal) {
    const p = new URLSearchParams({ project, q });
    if (opts.regex) p.set("regex", "1");
    if (opts.caseSensitive) p.set("case", "1");
    if (opts.glob) p.set("glob", opts.glob);
    return this.reqAbortable<SearchResult>(`/api/search/text?${p}`, signal);
  }

  // ---------- source control ----------
  scmStatus(project: string) { return this.req<ScmStatus>("GET", `/api/scm/status?${new URLSearchParams({ project })}`); }
  scmDiff(project: string, path: string, staged: boolean) {
    return this.req<ScmDiff>("GET", `/api/scm/diff?${new URLSearchParams({ project, path, ...(staged ? { staged: "1" } : {}) })}`);
  }
  scmTicketBranch(ticket: string) { return this.req<{ ticket: string; existing: string | null; suggested: string }>("GET", `/api/scm/ticket-branch?${new URLSearchParams({ ticket })}`); }
  scm(op: "stage" | "unstage" | "stage-all" | "discard" | "commit" | "branch", body: Record<string, unknown>) {
    return this.req<Record<string, unknown>>("POST", `/api/scm/${op}`, body);
  }

  // ---------- Claude input (Developer Mode) and terminals ----------
  prompt(agentId: string, text: string) { return this.req<{ ok: true }>("POST", "/api/action/prompt", { agentId, text }); }
  askTaskRoom(project: string, ticket: string) { return this.req<{ ok: true }>("POST", "/api/task-room/ask", { project, ticket }); }
  key(agentId: string, key: "esc" | "enter") { return this.req<{ ok: true }>("POST", "/api/action/key", { agentId, key }); }
  ptyList() { return this.req<{ sessions: PtySession[]; enabled: boolean }>("GET", "/api/pty"); }
  adoptCoordinator(project: string, sessionId: string) {
    return this.req<{ ok: true; coordinator: CoordinatorState & { paneId: string | null } }>("POST", "/api/coordinators/adopt", { project, sessionId });
  }
  ptyClose(name: string) { return this.req<{ ok: true }>("POST", "/api/pty/close", { name }); }

  private async reqAbortable<T>(path: string, signal?: AbortSignal): Promise<T> {
    const headers: Record<string, string> = {};
    const token = getToken();
    if (token) headers["X-CCD-Token"] = token;
    const res = await this.fetchImpl(this.base + path, { headers, cache: "no-store", credentials: "omit", signal });
    let data: unknown = null;
    try { data = await res.json(); } catch { /* empty */ }
    if (!res.ok) throw new ApiError(res.status, data && typeof data === "object" && "error" in data ? String((data as { error: unknown }).error) : `HTTP ${res.status}`);
    return data as T;
  }

  // ---------- Messages (ccd/leadchat.py) ----------
  chat() { return this.req<ChatOverview>("GET", "/api/chat"); }
  chatHistory(conv: string, before?: number) {
    return this.req<{ conversation: string; messages: ChatMessage[]; lead: ChatLead }>("GET",
      `/api/chat/${encodeURIComponent(conv)}${before ? `?before=${before}` : ""}`);
  }
  /** `replyTo`: the id of ccd's question message when Jay answers a ticket's questions (CC-092); the server decides
   *  whether it binds, so the button only offers the reply. */
  chatSend(conv: string, text: string, files: string[] = [], replyTo?: number) {
    return this.req<ChatSendResult>("POST", `/api/chat/${encodeURIComponent(conv)}/messages`, replyTo ? { text, files, replyTo } : { text, files });
  }
  chatSeen(conv: string, upTo?: number) {
    return this.req<{ ok: true; seen: number }>("POST", `/api/chat/${encodeURIComponent(conv)}/seen`, upTo ? { upTo } : {});
  }
  /** Start the stopped lead. Over budget answers 409 with needsApproval until overBudgetOk is sent. */
  async chatStart(conv: string, overBudgetOk = false): Promise<ChatStartResult> {
    try {
      return await this.req<ChatStartResult>("POST", `/api/chat/${encodeURIComponent(conv)}/start`, overBudgetOk ? { overBudgetOk: true } : {});
    } catch (e) {
      const data = (e as { data?: ChatStartResult }).data;
      if (e instanceof ApiError && e.status === 409 && data?.needsApproval) return data;
      throw e;
    }
  }
  /** A file's bytes, fetched with the token header. The server always sends octet-stream; the caller types the blob. */
  async chatFileBlob(file: ChatFile): Promise<Blob> {
    const headers: Record<string, string> = {};
    const token = getToken();
    if (token) headers["X-CCD-Token"] = token;
    const res = await this.fetchImpl(this.base + `/api/chat/files/${encodeURIComponent(file.id)}`,
      { headers, cache: "no-store", credentials: "omit" });
    if (!res.ok) throw new ApiError(res.status, `HTTP ${res.status}`);
    return new Blob([await res.arrayBuffer()], { type: file.mime });
  }

  // ---------- Milestones and the briefing (ccd/hq.py) ----------
  milestones() { return this.req<MilestonesView>("GET", "/api/milestones"); }
  milestoneAdd(project: string, m: { track: MilestoneTrack; title: string; due?: string | null; note?: string | null }) {
    return this.req<MilestoneResult>("POST", `/api/milestones/${encodeURIComponent(project)}`, m);
  }
  /** due and note: null clears. */
  milestoneChange(project: string, id: string, m: { title?: string; state?: MilestoneState; due?: string | null; note?: string | null }) {
    return this.req<MilestoneResult>("PATCH", `/api/milestones/${encodeURIComponent(project)}/${encodeURIComponent(id)}`, m);
  }
  /** The empty body is on purpose: ccd wants a JSON content type on every write, a DELETE included. */
  milestoneRemove(project: string, id: string) {
    return this.req<{ ok: true; revision: number }>("DELETE", `/api/milestones/${encodeURIComponent(project)}/${encodeURIComponent(id)}`, {});
  }
  /** Every id of the track, in the new order. 409 when the project changed since `revision` was read. */
  milestoneOrder(project: string, track: MilestoneTrack, ids: string[], revision: number) {
    return this.req<{ revision: number }>("PUT", `/api/milestones/${encodeURIComponent(project)}/order`, { track, ids, revision });
  }
  briefing(since?: number) { return this.req<Briefing>("GET", `/api/briefing${since ? `?since=${Math.floor(since)}` : ""}`); }

  // ---------- Project logos (ccd/hq.py) ----------
  logos() { return this.req<Record<string, ProjectLogo>>("GET", "/api/projects/logos"); }
  /** The logo's bytes. ccd always sends octet-stream; `mime` is the type it stored (from the list), for the blob. */
  async logoBlob(project: string, mime: string): Promise<Blob> {
    const headers: Record<string, string> = {};
    const token = getToken();
    if (token) headers["X-CCD-Token"] = token;
    const res = await this.fetchImpl(this.base + `/api/projects/${encodeURIComponent(project)}/logo`,
      { headers, cache: "no-store", credentials: "omit" });
    if (!res.ok) throw new ApiError(res.status, `HTTP ${res.status}`);
    return new Blob([await res.arrayBuffer()], { type: mime });
  }
  /** Replace a project's logo with these bytes (Developer Unlock). ccd reads the type from the bytes themselves. */
  async logoPut(project: string, file: Blob): Promise<{ ok: true } & ProjectLogo> {
    const headers: Record<string, string> = { "Content-Type": "application/octet-stream" };
    const token = getToken();
    if (token) headers["X-CCD-Token"] = token;
    const dev = devSession();
    if (dev) headers["X-CCD-Developer"] = dev;
    let res: Response;
    try {
      res = await this.fetchImpl(this.base + `/api/projects/${encodeURIComponent(project)}/logo`,
        { method: "PUT", headers, body: file, cache: "no-store", credentials: "omit" });
    } catch { throw new ApiError(0, "ccd unreachable"); }
    let data: unknown = null;
    try { data = await res.json(); } catch { /* empty body */ }
    if (!res.ok) {
      const msg = data && typeof data === "object" && "error" in data ? String((data as { error: unknown }).error) : `HTTP ${res.status}`;
      if (res.status === 403 && msg.startsWith("Developer Unlock")) devExpired();
      throw new ApiError(res.status, msg);
    }
    return data as { ok: true } & ProjectLogo;
  }
  logoRemove(project: string) { return this.req<{ ok: true }>("DELETE", `/api/projects/${encodeURIComponent(project)}/logo`, {}); }

  // ---------- Live projects and the release window (ccd release store, flow contract §5) ----------
  release() { return this.req<ReleaseState>("GET", "/api/release"); }
  /** Jay with Developer Unlock. ccd answers with the whole state, as GET does. */
  setLive(project: string, live: boolean) { return this.req<ReleaseState>("PUT", `/api/release/projects/${encodeURIComponent(project)}`, { live }); }
  /** CC-128. Jay with Developer Unlock; commandcenter only. ccd answers only after its own signed audit row is saved. */
  setAutoDeploy(project: string, on: boolean) { return this.req<ReleaseState>("PUT", `/api/release/projects/${encodeURIComponent(project)}/policy`, { on }); }
  /** Jay with Developer Unlock. `weekday` 0 = Sunday … 6 = Saturday, `time` "HH:MM" (24-hour, Winnipeg time). */
  setReleaseWindow(weekday: number, time: string) { return this.req<ReleaseState>("PUT", "/api/release/window", { weekday, time }); }

  // ---------- Work mode: ccd reminds a project's idle lead of tickets it can move (ccd/workmode.py) ----------
  workMode() { return this.req<WorkModeState>("GET", "/api/work-mode"); }
  /** Jay with Developer Unlock. ccd answers with the whole state, as GET does. */
  setWorkMode(project: string, on: boolean) { return this.req<WorkModeState>("PUT", `/api/work-mode/projects/${encodeURIComponent(project)}`, { on }); }

  /** GET a file with the token header and hand it to the browser as a download. */
  async download(path: string, fallbackName: string) {
    const headers: Record<string, string> = {};
    const token = getToken();
    if (token) headers["X-CCD-Token"] = token;
    const res = await this.fetchImpl(this.base + path, { headers, cache: "no-store", credentials: "omit" });
    if (!res.ok) {
      let msg = `HTTP ${res.status}`;
      try { msg = String((await res.json()).error ?? msg); } catch { /* not json */ }
      throw new ApiError(res.status, msg);
    }
    const cd = res.headers.get("content-disposition") ?? "";
    const m = /filename\*=UTF-8''([^;]+)/.exec(cd);
    const name = m ? decodeURIComponent(m[1]) : fallbackName;
    const url = URL.createObjectURL(await res.blob());
    const a = document.createElement("a");
    a.href = url; a.download = name; a.rel = "noopener";
    document.body.appendChild(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 30_000);
  }
}

/** A raw-bytes upload with progress (fetch has no upload progress). */
export function uploadBytes(path: string, file: Blob, onProgress: (fraction: number) => void, again = false): Promise<UploadResult & Attachment> {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("POST", path);
    const token = getToken();
    if (token) xhr.setRequestHeader("X-CCD-Token", token);
    const dev = devSession();
    if (dev) xhr.setRequestHeader("X-CCD-Developer", dev);
    xhr.setRequestHeader("Content-Type", "application/octet-stream");
    xhr.upload.onprogress = (e) => { if (e.lengthComputable) onProgress(e.loaded / e.total); };
    xhr.onerror = () => reject(new ApiError(0, "ccd unreachable"));
    xhr.onload = () => {
      let data: Record<string, unknown> = {};
      try { data = JSON.parse(xhr.responseText); } catch { /* empty */ }
      if (xhr.status >= 200 && xhr.status < 300) return resolve(data as unknown as UploadResult & Attachment);
      if (xhr.status === 403 && String(data.error ?? "").startsWith("Developer Unlock")) devExpired();
      const fail = () => reject(Object.assign(new ApiError(xhr.status, String(data.error ?? `HTTP ${xhr.status}`)), { data }));
      // as Api.req: the token is asked for again, then the same upload is sent once more
      if (xhr.status === 403 && !again && reenter(data)) {
        void askReenter().then((ok) => { if (ok) uploadBytes(path, file, onProgress, true).then(resolve, reject); else fail(); });
        return;
      }
      fail();
    };
    xhr.send(file);
  });
}

export type { Ticket };
export const api = new Api();
