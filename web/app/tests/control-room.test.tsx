/** The control room (plans/COMMAND-CENTER-CONTROL-ROOM.md): wall layout, rooms, panes, pop-out state,
 *  the dashboard, the tree, questions, gates, notifications' deep links and Developer Mode once. */
import { render, screen, within, fireEvent, waitFor, act } from "@testing-library/react";
import { vi } from "vitest";
import { app, initial } from "../src/store/app";
import { developer, devSession, restoreDevSession, setDevSession } from "../src/api/developer";
import { prefs } from "../src/lib/prefs";
import { stageOf, jayHref, jayWords, taskHref } from "../src/lib/control";
import { NeedsTable } from "../src/screens/needs";
import { TaskCheckDialog } from "../src/components/TaskCheck";
import { NightLine, reportInShift } from "../src/components/NightShift";
import { MergeDialog } from "../src/components/Merge";
import { UiTestsDialog } from "../src/components/UiTests";
import type { NightProject } from "../src/api/types";
import { jayQueue } from "../src/tickets/model";
import { Dashboard, newsText, projectPanels } from "../src/screens/Dashboard";
import { Workspace } from "../src/screens/Workspace";
import { QuestionsForm } from "../src/tickets/Questions";
import { GateCard, releaseAt } from "../src/tickets/GateCard";
import { resetRelease } from "../src/hq/release";
import { ApiError } from "../src/api/client";
import { works } from "../src/tickets/useWork";
import {
  MAX_ROOMS, addPane, popOutRoom, popOutPane, settle, closeRoom, detachPane, detachRoom, layout, openRoom, paneAreas, parseLayout, popPaneState, popRoomState,
  reattachPane, resetLayout, returnRoom, sessionName, toggleTool, wallShape,
} from "../src/workspace/rooms";
import { ev, state, tasks } from "./helpers";
import type { DeployState, Question, ReleaseState, Ticket, TicketWork } from "../src/api/types";

function work(over: Partial<TicketWork> = {}): TicketWork {
  return { key: "SV-071", status: "IN_PROGRESS", stage: "BUILD", stages: [], plan: { summary: "Rework the layout" }, planState: "accepted",
    policy: { plan: "auto", planReasons: [], merge: "owner", ui: false, deploy: false }, gate: null, gateReason: null, confirmed: [],
    branch: null, worktree: null, prs: [], roles: {}, review: { verdict: null, head: null, cycles: 0 }, verification: null, merge: null,
    handoff: null, blocked: null, findings: [], questions: [], openQuestions: 0, evidence: [], ...over } as TicketWork;
}
const q = (id: number, text: string, kind: Question["kind"] = "text", options: string[] = []): Question =>
  ({ id, batch: 1, position: id, text, kind, options, askedAt: 1, askedBy: "agent:coordinator", answer: null, answeredAt: null, answeredBy: null });

function ticket(over: Partial<Ticket>): Ticket {
  return { ...tasks().tickets[0], ...over } as Ticket;
}

beforeEach(() => {
  vi.restoreAllMocks();
  const t = tasks();
  app.store.set({ ...initial, auth: "ok", state: state(), stateAt: Date.now(), tickets: t.tickets, ticketsLoaded: true,
    taskProjects: t.projects, meta: t.meta });
  resetLayout();
  works.set({});
  location.hash = "";
  setDevSession(null);
  prefs.patch({ wsCollapsed: [], wsDetailOpen: true, wsLeft: "projects", wsTreeOpen: true });
});

describe("the wall layout (spec §12, §17)", () => {
  it("holds 4 rooms per window, reuses an open room, and refuses a fifth", () => {
    const keys = ["SV-1", "SV-2", "SV-3", "SV-4"];
    keys.forEach((k) => expect(openRoom("1", { kind: "task", project: "samvision", key: k }).ok).toBe(true));
    expect(layout.get().walls["1"]).toHaveLength(MAX_ROOMS);
    const again = openRoom("1", { kind: "task", project: "samvision", key: "SV-2" });
    expect(again.ok && again.existed).toBe(true);
    expect(Object.keys(layout.get().rooms)).toHaveLength(4);       // never a duplicate room
    expect(openRoom("1", { kind: "task", project: "samvision", key: "SV-5" })).toEqual({ ok: false, full: true });
    closeRoom("t:SV-1");
    expect(openRoom("1", { kind: "project", project: "samvision", key: null }).ok).toBe(true);
  });

  it("shapes: 1 full, 2 side by side, 3 and 4 a 2×2; panes 1 · 2 · 1 over 2 · 2×2", () => {
    expect([1, 2, 3, 4].map((n) => wallShape(n).cells)).toEqual([1, 2, 4, 4]);
    expect(wallShape(2)).toMatchObject({ cols: 2, rows: 1 });
    expect([1, 2, 3, 4].map((n) => paneAreas(n).length)).toEqual([1, 2, 3, 4]);
  });

  it("names every pane's session after its task or project, so every window attaches to the same one", () => {
    const task = { kind: "task" as const, key: "SV-071" }, cons = { kind: "project" as const, key: null };
    expect(["claude", "codex", "project", "server"].map((t) => sessionName(task, t as never, "SV")))
      .toEqual(["claude:SV-071", "codex:SV-071", "repo:SV-071", "server"]);
    expect(["claude", "codex", "project"].map((t) => sessionName(cons, t as never, "SV"))).toEqual(["claude:SV", "codex:SV", "repo:SV"]);
  });

  it("toggles 1–4 panes cleanly and never more", () => {
    openRoom("1", { kind: "task", project: "samvision", key: "SV-071" });
    const r = () => layout.get().rooms["t:SV-071"];
    expect(r().slots).toEqual(["claude"]);
    toggleTool("t:SV-071", "project");
    toggleTool("t:SV-071", "codex");
    toggleTool("t:SV-071", "server");
    expect(r().slots).toEqual(["claude", "project", "codex", "server"]);
    toggleTool("t:SV-071", "codex");
    expect(r().slots).toEqual(["claude", "project", "server"]);
    toggleTool("t:SV-071", "claude");
    toggleTool("t:SV-071", "project");
    toggleTool("t:SV-071", "server");
    expect(r().slots).toEqual([]);
  });

  it("a popped pane frees its slot (+ Add Pane), detaches on window close, and reattaches into the room", () => {
    openRoom("1", { kind: "task", project: "samvision", key: "SV-071", tools: ["claude", "project"] });
    const r = () => layout.get().rooms["t:SV-071"];
    popPaneState("t:SV-071", "claude");
    expect(r().slots).toEqual([null, "project"]);
    expect(r().out).toEqual({ claude: "popped" });
    detachPane("t:SV-071", "claude");
    expect(r().out).toEqual({ claude: "detached" });
    addPane("t:SV-071", 0, "codex");                        // the freed slot takes another tool
    expect(r().slots).toEqual(["codex", "project"]);
    reattachPane("t:SV-071", "claude");
    expect(r().slots).toEqual(["codex", "project", "claude"]);
    expect(r().out).toEqual({});
  });

  it("a popped room frees its wall slot; closing its window detaches; it can come back", () => {
    ["SV-1", "SV-2", "SV-3", "SV-4"].forEach((k) => openRoom("1", { kind: "task", project: "samvision", key: k }));
    popRoomState("t:SV-2");
    expect(layout.get().walls["1"]).toEqual(["t:SV-1", "t:SV-3", "t:SV-4"]);
    expect(openRoom("1", { kind: "task", project: "samvision", key: "SV-9" }).ok).toBe(true);   // the slot is reusable
    detachRoom("t:SV-2");
    expect(layout.get().rooms["t:SV-2"].where).toBe("detached");
    expect(returnRoom("t:SV-2", "1")).toBe(false);          // full again
    expect(returnRoom("t:SV-2", "2")).toBe(true);           // a second Workspace window
    expect(layout.get().walls["2"]).toEqual(["t:SV-2"]);
  });

  it("a blocked pop-up keeps the room and pane where they were; a stale 'popped' becomes 'detached' on start", () => {
    openRoom("1", { kind: "task", project: "samvision", key: "SV-1", tools: ["claude", "project"] });
    const open = vi.spyOn(window, "open").mockReturnValue(null);
    expect(popOutRoom("t:SV-1")).toBe(false);
    expect(layout.get().walls["1"]).toEqual(["t:SV-1"]);
    expect(popOutPane("t:SV-1", "claude")).toBe(false);
    expect(layout.get().rooms["t:SV-1"].slots).toContain("claude");
    open.mockReturnValue({} as Window);
    expect(popOutRoom("t:SV-1")).toBe(true);
    const s2 = settle(layout.get());
    expect(s2.rooms["t:SV-1"].where).toBe("detached");      // a crashed window never strands the room
    expect(returnRoom("t:SV-1", "1")).toBe(true);
  });

  it("parses stored layouts defensively", () => {
    expect(parseLayout("not json").walls).toEqual({ "1": [] });
    const l = parseLayout(JSON.stringify({ v: 1, rooms: { a: { id: "a", where: "wall" } }, walls: { "1": ["a", "ghost", "a"] } }));
    expect(l.walls["1"]).toEqual(["a"]);
  });
});

describe("Needs Jay names the ticket, not the pane", () => {
  const blocked = (pane_id: string, name: string, project = "samvision") => ({ project, pane_id, name, question: "ok?", stuck_min: 1 });
  const setup = (b: ReturnType<typeof blocked>[], tickets: Ticket[]) => {
    const st = state(); st.needs = []; st.blocked = b;
    return jayQueue(st, undefined, tickets);
  };
  it("a pane named for a ticket shows that key and links to it", () => {
    const [j] = setup([blocked("wF:p9", "sv-064")], [ticket({ key: "SV-064", status: "IN_PROGRESS", archived: false })]);
    expect(jayWords(j)).toBe("Answer SV-064: ok?");
    expect(jayHref(j)).toBe(taskHref("SV-064", null));
  });
  it("a pane assigned to a ticket shows the ticket key, whatever the pane is called", () => {
    const [j] = setup([blocked("wF:p1", "wF:p1")], [ticket({ key: "SV-070", status: "IN_PROGRESS", archived: false, agentPaneId: "wF:p1" })]);
    expect(jayWords(j)).toBe("Answer SV-070: ok?");
    expect(jayHref(j)).toBe(taskHref("SV-070", null));
  });
  it("a project's coordinator pane reads '<Project> coordinator'; an unmatched pane keeps its name", () => {
    const st = state(); st.needs = []; st.coordinators.samvision.paneId = "wE:p2";
    st.blocked = [blocked("wE:p2", "wE:p2"), blocked("wZ:p3", "sv-999")];
    const [c, u] = jayQueue(st, undefined, [ticket({ key: "SV-064", status: "IN_PROGRESS", archived: false })]);
    expect(jayWords(c)).toBe("Answer SamVision coordinator: ok?");
    expect(jayWords(u)).toBe("Answer sv-999: ok?");
    render(<NeedsTable items={[c, u]} />);
    expect(screen.getByText("SamVision coordinator")).toBeInTheDocument();
    expect(screen.getByText("sv-999")).toBeInTheDocument();
  });
  it("without tickets the queue is unchanged", () => {
    const st = state(); st.needs = []; st.blocked = [blocked("wF:p9", "sv-064")];
    expect(jayWords(jayQueue(st)[0])).toBe("Answer sv-064: ok?");
  });
});

describe("stages and deep links", () => {
  it("maps tickets to the visible stages when ccd does not send one", () => {
    expect(stageOf(ticket({ status: "IN_PROGRESS", visibleStage: undefined, openQuestions: 2 }))).toBe("Needs Jay");
    expect(stageOf(ticket({ status: "IN_REVIEW", visibleStage: undefined, gate: null, openQuestions: 0, flags: [] }))).toBe("Reviewing");
    expect(stageOf(ticket({ status: "CANCELLED", visibleStage: undefined }))).toBe("Closed");
    expect(stageOf(ticket({ status: "IN_PROGRESS", visibleStage: "Blocked" }))).toBe("Blocked");
  });

  it("every Needs Jay item goes to the task, its room and the exact action", () => {
    expect(taskHref("SV-071", "questions")).toBe("#/workspace?task=SV-071&focus=questions&open=1");
    const st = state();
    st.needs = [{ project: "samvision", ref: "SV-071", text: "Claude needs 3 answers", kind: "questions", url: null, questions: 3 } as never,
      { project: "commandcenter", ref: "CC-031", text: "Deploy approval", kind: "gate", url: null, gate: "deploy" } as never];
    st.blocked = [];
    const items = jayQueue(st);
    expect(items.map((i) => [i.verb, jayHref(i)])).toEqual([
      ["Answer", "#/workspace?task=SV-071&focus=questions&open=1"],
      ["Deploy", "#/workspace?task=CC-031&focus=deploy&open=1"]]);
  });
});

describe("dashboard (spec §4)", () => {
  it("one panel per project with latest update, Needs Jay and counts — no KPIs", () => {
    const st = state();
    st.needs = [{ project: "samvision", ref: "SV-071", text: "x", kind: "questions", url: null, questions: 3 } as never];
    st.blocked = [];
    app.store.patch({ state: st, activity: [ev(9, "task.updated", { ref: "SV-042", data: { kind: "status", to: "READY_TO_MERGE" } })] });
    render(<Dashboard />);
    const panels = screen.getAllByRole("region").filter((r) => r.classList.contains("dash-card"));
    // Every registered project with a polled repository or active tickets: SV, GZ, CC, GYST, MFE.
    expect(panels.map((p) => p.getAttribute("aria-label"))).toEqual(["SamVision", "GauzeMate", "Command Center", "GYST", "MFE"]);
    const sv = screen.getByRole("region", { name: "SamVision" });
    expect(within(sv).getByText("SV-042 ready to merge")).toBeInTheDocument();
    expect(within(sv).getByRole("link", { name: "Answer 3 questions on SV-071" })).toHaveAttribute("href",
      "#/workspace?task=SV-071&focus=questions&open=1");
    for (const word of ["commits", "files", "KPI"]) expect(screen.queryByText(new RegExp(word, "i"))).toBeNull();
  });

  it("counts by stage and shows blockers only when there are some", () => {
    const t = [ticket({ key: "SV-1", project: "samvision", status: "IN_REVIEW", archived: false, visibleStage: "Reviewing" }),
      ticket({ key: "SV-2", project: "samvision", status: "BLOCKED", archived: false, visibleStage: "Blocked", gateReason: "mobile overlap" }),
      ticket({ key: "SV-3", project: "samvision", status: "DONE", archived: false, visibleStage: "Closed" })];
    const [p] = projectPanels([{ key: "samvision", name: "SamVision", prefix: "SV" }], t, [], []);
    expect(p.active.map((x) => x.key)).toEqual(["SV-1", "SV-2"]);
    expect(p.counts).toMatchObject({ review: 1, merge: 0 });
    expect(p.blocked.map((x) => x.key)).toEqual(["SV-2"]);
    expect(newsText(ev(1, "task.updated", { ref: "SV-1", data: { kind: "status", to: "VERIFYING" } }))).toBe("SV-1 merged — verifying");
  });
});

describe("workspace (spec §5, §12)", () => {
  it("the tree lists active tasks only; double-click opens the Task Room; a fifth room offers pop-out or a new window", async () => {
    vi.spyOn(app.api, "workspaceProjects").mockResolvedValue({ projects: [] });
    vi.spyOn(app.api, "task").mockImplementation(async (k) => ({ ...tasks().tickets.find((t) => t.key === k)!, description: "", relations:
      { blocks: [], blocked_by: [], related: [], duplicates: [], duplicated_by: [] }, subtaskList: [], comments: [], timeline: [] }));
    vi.spyOn(app.api, "taskWork").mockResolvedValue(work());
    const all = app.data.tickets.map((t, i) => (i === 0 ? { ...t, status: "DONE" as const } : t));
    app.store.patch({ tickets: all });
    location.hash = "#/workspace";
    render(<Workspace />);
    const tree = screen.getByRole("navigation", { name: "Projects and tasks" });
    expect(within(tree).queryByText(all[0].key)).toBeNull();                 // closed: gone from the tree
    const open = all.filter((t) => !t.archived && !["DONE", "DENIED", "CANCELLED"].includes(t.status));
    expect(within(tree).getByText(open[0].key)).toBeInTheDocument();
    for (const t of open.slice(0, 4)) fireEvent.doubleClick(within(tree).getByText(t.key));
    expect(layout.get().walls["1"]).toHaveLength(4);
    expect(screen.getByText("Active Rooms: 4/4")).toBeInTheDocument();
    fireEvent.doubleClick(within(tree).getByText(open[4].key));
    const dlg = await screen.findByRole("dialog", { name: /Workspace is full \(4\/4\)/ });
    expect(within(dlg).getByRole("button", { name: "Open New Workspace Window" })).toBeInTheDocument();
    expect(within(dlg).getAllByRole("button", { name: /^Pop Out / })).toHaveLength(4);
  });
});

describe("questions (spec §9)", () => {
  it("one field per question; submitting sends every answer and the scope tick; never without Developer Mode", async () => {
    const w = work({ questions: [q(1, "Same layout on mobile?"), q(2, "Keep the colours?", "yesno"), q(3, "Which option?", "choice", ["A", "B"])],
      openQuestions: 3 });
    const answers = vi.spyOn(app.api, "answers").mockResolvedValue({ work: work(), complete: true, delivered: true, reason: null });
    const unlock = vi.fn();
    window.addEventListener("cc:dev-unlock", unlock);
    const done = vi.fn();
    render(<QuestionsForm ticketKey="SV-071" work={w} onDone={done} />);
    expect(screen.getByText("Claude needs 3 answers")).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText(/Same layout on mobile/), { target: { value: "Yes, same" } });
    fireEvent.click(screen.getByRole("radio", { name: "No" }));
    fireEvent.change(screen.getByLabelText(/Which option/), { target: { value: "B" } });
    fireEvent.click(screen.getByRole("button", { name: "Submit Answers" }));
    expect(unlock).toHaveBeenCalled();                       // locked: asks for Developer Mode, sends nothing
    expect(answers).not.toHaveBeenCalled();
    act(() => developer.set({ active: true, expiresAt: null, error: null }));
    fireEvent.click(screen.getByRole("checkbox", { name: /change the approved scope/ }));
    fireEvent.click(screen.getByRole("button", { name: "Submit Answers" }));
    await waitFor(() => expect(answers).toHaveBeenCalledWith("SV-071",
      [{ id: 1, answer: "Yes, same" }, { id: 2, answer: "No" }, { id: 3, answer: "B" }], true));
    expect(done).toHaveBeenCalled();
    window.removeEventListener("cc:dev-unlock", unlock);
  });
});

it("the scope tick never carries over to another ticket", () => {
  const w = (k: string) => work({ key: k, questions: [q(1, "One?"), q(2, "Two?")], openQuestions: 2 });
  const { rerender } = render(<QuestionsForm ticketKey="SV-071" work={w("SV-071")} onDone={() => {}} />);
  fireEvent.click(screen.getByRole("checkbox", { name: /change the approved scope/ }));
  expect(screen.getByRole("checkbox", { name: /change the approved scope/ })).toBeChecked();
  rerender(<QuestionsForm ticketKey="SV-072" work={w("SV-072")} onDone={() => {}} />);
  expect(screen.getByRole("checkbox", { name: /change the approved scope/ })).not.toBeChecked();
});

describe("gates in manager words (spec §11, §22)", () => {
  beforeEach(() => {
    developer.set({ active: true, expiresAt: null, error: null });
    // The deploy gate asks ccd for the release settings. By default: an older ccd, which has none.
    resetRelease();
    vi.spyOn(app.api, "release").mockRejectedValue(new ApiError(404, "not found"));
  });

  it("a live deployment waits for Jay: Approve live deploy closes the deploy gate", async () => {
    const op = vi.spyOn(app.api, "workOp").mockResolvedValue(work({ deploy: { approvedAt: 2 } as never }));
    render(<GateCard ticketKey="CC-031" work={work({ status: "VERIFYING", gate: "deploy", deploy: { env: "live", what: "The new Dashboard",
      verification: "UI tests 14/14", requestedAt: 1, requestedBy: "agent:coordinator", approvedAt: null, result: null } })} onDone={() => {}} />);
    const card = screen.getByRole("region", { name: "Ready for live deployment" });
    expect(within(card).getByText("The new Dashboard")).toBeInTheDocument();
    expect(within(card).getByText("UI tests 14/14")).toBeInTheDocument();
    fireEvent.click(within(card).getByRole("button", { name: "Approve live deploy" }));
    await waitFor(() => expect(op).toHaveBeenCalledWith("CC-031", "confirm", { gate: "deploy" }));
  });

  it("once approved, the Deploying card says Claude prepares and Jay confirms in its pane", () => {
    render(<GateCard ticketKey="CC-031" work={work({ status: "VERIFYING", deploy: { env: "live", what: "x", verification: "y", requestedAt: 1,
      requestedBy: "agent:coordinator", approvedAt: 2, result: null } as never })} onDone={() => {}} />);
    const card = screen.getByRole("region", { name: "Deploying" });
    expect(within(card).getByText("Approved — confirm the deploy in Claude's pane")).toBeInTheDocument();
    expect(card.textContent).toMatch(/Claude prepares the deploy \(steps, checks, rollback\) and waits for you there/);
    expect(card.textContent).not.toMatch(/Claude deploys/);
  });

  it("a deploy approved from Slack says the plan and the go are in Slack", () => {
    const base = { env: "live", what: "x", verification: "y", requestedAt: 1, requestedBy: "agent:coordinator", approvedAt: 2,
      approvedBy: "jay:slack", result: null };
    const { unmount } = render(<GateCard ticketKey="CC-031" work={work({ status: "VERIFYING", deploy: base as never })} onDone={() => {}} />);
    let card = screen.getByRole("region", { name: "Deploying" });
    expect(within(card).getByText("Approved from Slack — confirm the deploy in Slack")).toBeInTheDocument();
    expect(card.textContent).toMatch(/sends the plan to your Slack DM; reply deploy there to deploy it/);
    expect(card.textContent).not.toMatch(/Claude's pane/);
    unmount();
    render(<GateCard ticketKey="CC-031" work={work({ status: "VERIFYING", deploy: { ...base, plan: { summary: "s", at: 3, by: "agent:coordinator" },
      goAt: 4 } as never })} onDone={() => {}} />);
    card = screen.getByRole("region", { name: "Deploying" });
    expect(within(card).getByText("Confirmed from Slack — deploying")).toBeInTheDocument();
  });

  describe("a live project's deploy waits for the weekly release (flow contract §5)", () => {
    const HELD = Date.UTC(2026, 10, 19, 3, 0) / 1000;      // Wed 18 Nov 2026, 22:00 in Winnipeg (UTC-5 all year from 2026)
    const dep = (over: Partial<DeployState> = {}): DeployState => ({ env: "live", what: "The new Dashboard", verification: "UI tests 14/14",
      requestedAt: 1, requestedBy: "agent:coordinator", approvedAt: null, result: null, ...over });
    const REL: ReleaseState = { window: { weekday: 3, time: "22:00", tz: "America/Winnipeg", next: HELD, hours: 2 }, cutoff: HELD - 10 * 3600,
      projects: { samvision: { live: true }, gyst: { live: false } } };
    const gate = (over: Partial<TicketWork>) => render(<GateCard ticketKey="SV-071" onDone={() => {}}
      work={work({ status: "VERIFYING", gate: "deploy", project: "samvision", ...over })} />);
    const card = () => screen.getByRole("region", { name: "Ready for live deployment" });
    const urgent = () => within(card()).queryByRole("button", { name: "Approve as urgent" });

    it("says from when a held deploy can go out, in words a clock shows", () => {
      expect(releaseAt(HELD)).toMatch(/^[A-Z][a-z]{2}, Nov 1[89], \d{1,2}:\d{2} [AP]M$/);
      gate({ size: "standard", deploy: dep({ heldUntil: HELD }) });
      expect(card()).toHaveTextContent(`Release windowHeld for the weekly release. It can go out from ${releaseAt(HELD)}.`);
    });

    it("only a risky ticket's held deploy can be approved as urgent, and that sends urgent", async () => {
      const op = vi.spyOn(app.api, "workOp").mockResolvedValue(work());
      for (const size of ["small", "standard", null] as const) {
        const { unmount } = gate({ size, deploy: dep({ heldUntil: HELD }) });
        expect(urgent(), String(size)).toBeNull();
        unmount();
      }
      gate({ size: "risky", deploy: dep({ heldUntil: HELD }) });
      expect(card()).toHaveTextContent("Urgent is for a risky change that cannot wait");
      fireEvent.click(urgent()!);
      await waitFor(() => expect(op).toHaveBeenCalledWith("SV-071", "confirm", { gate: "deploy", urgent: true }));
      // The plain approval is what it was: no urgent in it.
      fireEvent.click(within(card()).getByRole("button", { name: "Approve live deploy" }));
      await waitFor(() => expect(op).toHaveBeenLastCalledWith("SV-071", "confirm", { gate: "deploy" }));
    });

    it("a risky ticket that only needs a deploy cannot be approved until ccd has said whether the project is live", async () => {
      let answer!: (r: ReleaseState) => void;
      vi.spyOn(app.api, "release").mockReturnValue(new Promise<ReleaseState>((ok) => { answer = ok; }));
      gate({ size: "risky", deploy: null });
      const approve = within(card()).getByRole("button", { name: "Approve live deploy" });
      expect(approve).toBeDisabled();
      expect(urgent()).toBeNull();
      await act(async () => answer(REL));
      expect(approve).toBeEnabled();
      expect(urgent()).toBeEnabled();
    });

    it("a missing or failing release route never holds the approval", async () => {
      // beforeEach answers 404 (an older ccd).
      const { unmount } = gate({ size: "risky", deploy: null });
      await waitFor(() => expect(within(card()).getByRole("button", { name: "Approve live deploy" })).toBeEnabled());
      unmount(); resetRelease();
      vi.spyOn(app.api, "release").mockRejectedValue(new Error("ccd is restarting"));
      gate({ size: "risky", deploy: null });
      await waitFor(() => expect(within(card()).getByRole("button", { name: "Approve live deploy" })).toBeEnabled());
      expect(urgent()).toBeNull();
    });

    it("a deploy that nothing holds has no window line and no urgent, risky or not", () => {
      gate({ size: "risky", deploy: dep({ heldUntil: null }) });
      expect(card()).not.toHaveTextContent("Release window");
      expect(urgent()).toBeNull();
    });

    it("a ticket that only needs a deploy: on a live project the card says it will wait, and a risky one can go as urgent", async () => {
      vi.spyOn(app.api, "release").mockResolvedValue(REL);
      const op = vi.spyOn(app.api, "workOp").mockResolvedValue(work());
      const { unmount } = gate({ size: "risky", deploy: null, gateReason: "Ready for live deployment" });
      await waitFor(() => expect(card()).toHaveTextContent(
        "Release windowThis project is live, so the deploy goes out in the weekly release (Wednesday 10 p.m. Central)."));
      fireEvent.click(urgent()!);
      await waitFor(() => expect(op).toHaveBeenCalledWith("SV-071", "confirm", { gate: "deploy", urgent: true }));
      unmount();

      // Not risky: it is told about the wait, with no way round it.
      const plain = gate({ size: "standard", deploy: null });
      await waitFor(() => expect(card()).toHaveTextContent("This project is live"));
      expect(urgent()).toBeNull();
      plain.unmount();

      // A project that is not live has no window, so nothing to say and nothing to skip.
      gate({ size: "risky", deploy: null, project: "gyst" });
      await act(async () => {});
      expect(card()).not.toHaveTextContent("Release window");
      expect(urgent()).toBeNull();
    });

    it("on an older ccd the card is what it was", async () => {
      gate({ size: "risky", deploy: null });
      await act(async () => {});
      expect(card()).not.toHaveTextContent("Release window");
      expect(within(card()).getAllByRole("button").map((b) => b.textContent)).toEqual(["Approve live deploy", "Not yet — fix first"]);
    });

    it("once approved, the Deploying card says from when it can go out, or that it is urgent", () => {
      const { unmount } = render(<GateCard ticketKey="SV-071" onDone={() => {}} work={work({ status: "VERIFYING", deploy: dep({ approvedAt: 2, heldUntil: HELD }) })} />);
      expect(screen.getByRole("region", { name: "Deploying" })).toHaveTextContent(
        `Held for the weekly release: it can go out from ${releaseAt(HELD)}. ccd does not record it as deployed before then.`);
      unmount();
      render(<GateCard ticketKey="SV-071" onDone={() => {}} work={work({ status: "VERIFYING", deploy: dep({ approvedAt: 2, urgent: true }) })} />);
      const done = screen.getByRole("region", { name: "Deploying" });
      expect(done).toHaveTextContent("Approved as urgent: it does not wait for the release window.");
      expect(done).not.toHaveTextContent("Held for the weekly release");
    });
  });

  it("a blocker explains first, offers Fix and continue / Re-plan, and keeps technical details folded", async () => {
    const op = vi.spyOn(app.api, "workOp").mockResolvedValue(work());
    vi.spyOn(window, "prompt").mockReturnValue("fix the mobile layout");
    render(<GateCard ticketKey="SV-079" work={work({ status: "BLOCKED", gate: "failure", blocked: { stage: "REVIEW", reason: "mobile UI test failed",
      at: 1, what: "Buttons overlap on narrow screens.", why: "A visible mobile regression.", action: "Fix the mobile layout.", impact: "Small.",
      technical: "spec.ts:42" } })} onDone={() => {}} />);
    const card = screen.getByRole("region", { name: "SV-079 is blocked" });
    expect(within(card).getByText("Buttons overlap on narrow screens.")).toBeInTheDocument();
    expect(within(card).queryByText("spec.ts:42")).toBeNull();
    fireEvent.click(within(card).getByRole("button", { name: "Show technical details" }));
    expect(within(card).getByText("spec.ts:42")).toBeInTheDocument();
    fireEvent.click(within(card).getByRole("button", { name: "Fix and continue" }));
    await waitFor(() => expect(op).toHaveBeenCalledWith("SV-079", "rework", { reason: "fix the mobile layout" }));
  });
});

describe("Developer Mode once per app session (spec §27)", () => {
  it("survives a reload of this tab from sessionStorage, and Lock clears it", async () => {
    setDevSession("s".repeat(43), 3600);
    // a reload: memory is gone, sessionStorage is not
    const saved = sessionStorage.getItem("ccd.dev");
    setDevSession(null);
    sessionStorage.setItem("ccd.dev", saved!);
    await restoreDevSession();
    expect(devSession()).toBe("s".repeat(43));
    expect(developer.get().active).toBe(true);
    setDevSession(null);
    expect(sessionStorage.getItem("ccd.dev")).toBeNull();
    expect(JSON.stringify({ ...localStorage })).not.toContain("s".repeat(43));
  });
});

describe("SSH sign-in (no pasting, no unlock prompt)", () => {
  it("trades #/?signin=<code> for the token and a Developer session, and strips the code from the address", async () => {
    const { redeemSignin } = await import("../src/api/signin");
    const { getToken, clearToken } = await import("../src/api/auth");
    clearToken();
    const code = "c".repeat(43);
    location.hash = `#/?signin=${code}`;
    const calls: unknown[] = [];
    const err = await redeemSignin((async (_u: unknown, init?: RequestInit) => {
      calls.push(JSON.parse(String(init?.body)));
      return new Response(JSON.stringify({ ok: true, token: "t".repeat(43), session: "s".repeat(43), expiresIn: 43200 }), { status: 200 });
    }) as typeof fetch);
    expect(err).toBeNull();
    expect(calls).toEqual([{ code }]);
    expect(location.hash).not.toContain(code);
    expect(getToken()).toBe("t".repeat(43));
    expect(devSession()).toBe("s".repeat(43));
    location.hash = "#/workspace";
    expect(await redeemSignin((async () => { throw new Error("must not be called"); }) as typeof fetch)).toBeNull();
  });
});

describe("focus (terminals only)", () => {
  it("Focus hides the navigation and top bar on the Workspace; the tree can be hidden too", async () => {
    vi.spyOn(app.api, "workspaceProjects").mockResolvedValue({ projects: [] });
    const { AppShell } = await import("../src/components/Shell");
    location.hash = "#/workspace";
    render(<AppShell flush><Workspace /></AppShell>);
    expect(screen.getByRole("complementary", { name: "Navigation" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /Focus/ }));
    expect(screen.queryByRole("complementary", { name: "Navigation" })).toBeNull();
    expect(screen.getByRole("button", { name: "Exit focus" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /Tree/ }));
    expect(screen.queryByRole("navigation", { name: "Projects and tasks" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Exit focus" }));
    expect(screen.getByRole("complementary", { name: "Navigation" })).toBeInTheDocument();
    prefs.patch({ wsFocus: false, wsTreeOpen: true });
  });
});

describe("the Task Manager beside the rooms", () => {
  it("replaces the tree, keeps the wall, shows a task's status and opens its room on the wall", async () => {
    vi.spyOn(app.api, "workspaceProjects").mockResolvedValue({ projects: [] });
    const t0 = app.data.tickets.find((t) => !t.archived && !["DONE", "DENIED", "CANCELLED"].includes(t.status))!;
    vi.spyOn(app.api, "task").mockImplementation(async (k) => ({ ...tasks().tickets.find((t) => t.key === k)!, description: "", relations:
      { blocks: [], blocked_by: [], related: [], duplicates: [], duplicated_by: [] }, subtaskList: [], comments: [], timeline: [] }));
    vi.spyOn(app.api, "taskWork").mockResolvedValue(work({ key: t0.key }));
    openRoom("1", { kind: "project", project: "samvision", key: null });
    location.hash = "#/workspace";
    render(<Workspace />);
    fireEvent.click(screen.getByRole("button", { name: "☰ Tasks" }));
    expect(screen.queryByRole("navigation", { name: "Projects and tasks" })).toBeNull();
    const col = screen.getByRole("region", { name: "Task Manager" });
    expect(screen.getByRole("region", { name: "Workspace 1" })).toBeInTheDocument();      // the wall stays
    expect(screen.getByText("Active Rooms: 1/4")).toBeInTheDocument();
    const row = within(col).getByText(t0.key).closest("tr")!;
    fireEvent.doubleClick(row);
    fireEvent.keyDown(row, { key: "Enter" });
    const detail = await within(col).findByRole("complementary", { name: `Ticket ${t0.key}` });
    expect(within(detail).getByLabelText("Status")).toBeInTheDocument();                   // the status dropdown
    expect(location.hash).toBe("#/workspace");                                             // the URL stays the Workspace's
    fireEvent.click(within(detail).getByRole("button", { name: "Open Task Room ▸" }));
    expect(layout.get().walls["1"]).toContain(`t:${t0.key}`);
    fireEvent.click(within(col).getByRole("tab", { name: "Projects" }));
    expect(screen.getByRole("navigation", { name: "Projects and tasks" })).toBeInTheDocument();
  });
});

describe("the task check", () => {
  it("a stale proposal is two buttons: Cancel it / Keep it, sent as that one answer", async () => {
    const stale = { ...q(7, "Task check: Claude thinks this task is no longer needed — done in SV-071", "choice", ["Cancel it", "Keep it"]),
      purpose: "stale" as const };
    const answers = vi.spyOn(app.api, "answers").mockResolvedValue({ work: work(), complete: true, delivered: false, reason: null, cancelled: true });
    act(() => developer.set({ active: true, expiresAt: null, error: null }));
    render(<QuestionsForm ticketKey="SV-012" work={work({ key: "SV-012", questions: [stale], openQuestions: 1 })} onDone={() => {}} />);
    expect(screen.getByText("Task check — is SV-012 still needed?")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Submit Answers" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Cancel it" }));
    await waitFor(() => expect(answers).toHaveBeenCalledWith("SV-012", [{ id: 7, answer: "Cancel it" }]));
  });

  it("Check all asks every project's coordinator, and says which could not be reached", async () => {
    act(() => developer.set({ active: true, expiresAt: null, error: null }));
    const check = vi.spyOn(app.api, "taskCheck").mockImplementation(async (p) => {
      if (p === "gyst") throw new Error("gyst's coordinator Claude is not identified (none)");
      return { ok: true, project: p, coordinator: p, openTasks: 3 };
    });
    render(<TaskCheckDialog onClose={() => {}} />);
    fireEvent.click(screen.getByRole("button", { name: "Check all projects" }));
    await waitFor(() => expect(check).toHaveBeenCalled());
    await screen.findAllByText(/Sent to/);
    const asked = check.mock.calls.map((c) => c[0]);
    expect(asked.length).toBeGreaterThan(1);
    if (asked.includes("gyst")) expect(await screen.findByText(/not identified/)).toBeInTheDocument();
  });

  it("Night shift starts every project's coordinator and says it never deploys", async () => {
    act(() => developer.set({ active: true, expiresAt: null, error: null }));
    const night = vi.spyOn(app.api, "nightShift").mockImplementation(async (p) => ({ ok: true, project: p, coordinator: p }));
    render(<TaskCheckDialog mode="night" onClose={() => {}} />);
    expect(screen.getByText(/never deploys or goes live/)).toBeInTheDocument();
    expect(screen.getByText(/SamVision and GauzeMate stop at Ready to Merge/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Start night shift in all projects" }));
    await waitFor(() => expect(night.mock.calls.length).toBeGreaterThan(1));
    expect((await screen.findAllByText(/is on the night shift/)).length).toBeGreaterThan(1);
  });

});

describe("night shift on the Dashboard", () => {
  const np = (over: Partial<NightProject> = {}): NightProject => ({ active: false, startedAt: 1, endedAt: 2, endReason: "complete",
    nudges: 2, goLiveAt: null, coordinator: { name: "samvision", state: "ready", status: "idle" },
    report: { name: "2026-10-09.md", mtime: 3, status: "complete", text: "Status: complete\n\n1. Ready to deploy\n- SV-080 PR #130 SAFE" },
    ...over });

  it("shows last night's report and Go Live lists the tickets, flags risky merges, and only prepares", async () => {
    act(() => developer.set({ active: true, expiresAt: null, error: null }));
    const go = vi.spyOn(app.api, "goLive").mockResolvedValue({ ok: true, project: "samvision", coordinator: "samvision", approved: ["SV-080"],
      errors: [{ key: "SV-081", error: "SV-081 has no open deploy gate" }] });
    const changed = vi.fn();
    const goLive = { approves: [{ key: "SV-080", title: "Valuation v2" }, { key: "SV-081", title: "Export" }],
      warnings: [{ key: "SV-082", title: "Mobile nav", reason: "UI review still open" }, { key: "SV-083", title: "Cache", reason: "merged, not verified" }] };
    render(<NightLine project="samvision" name="SamVision" n={np({ goLive })} onChanged={changed} />);
    expect(screen.getByText(/Last night: complete/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Report" }));
    expect(screen.getByLabelText("Morning report").textContent).toContain("SV-080 PR #130 SAFE");
    fireEvent.click(screen.getByRole("button", { name: "Go Live…" }));
    expect(go).not.toHaveBeenCalled();                                   // one more explicit step
    const confirmBox = screen.getByRole("alertdialog", { name: "Confirm Go Live" });
    expect(confirmBox.textContent).toContain("Claude only prepares");
    expect(confirmBox.textContent).toContain("until you confirm it yourself");
    expect(confirmBox.textContent).not.toMatch(/deploys main as it is now/);
    expect(screen.getByLabelText("Tickets to approve").textContent).toMatch(/SV-080.*Valuation v2.*SV-081.*Export/);
    const warn = screen.getByLabelText("Look at these first").textContent ?? "";
    expect(warn).toMatch(/SV-082.*UI review still open/);
    expect(warn).toMatch(/SV-083.*merged, not verified/);
    fireEvent.click(screen.getByRole("button", { name: "Yes, approve and prepare" }));
    await waitFor(() => expect(go).toHaveBeenCalledWith("samvision", ["SV-080", "SV-081"]));   // the keys the box listed
    await waitFor(() => expect(changed).toHaveBeenCalled());
  });

  // CC-042: the state of a shift started with /night-shift in a pane is old; the header must not borrow its end time
  describe("a report outside the recorded shift", () => {
    const T = 1_791_000_000;                                        // an arbitrary epoch second
    const shift = (mtime: number, over: Partial<NightProject> = {}) => np({ startedAt: T, endedAt: T + 3600 * 8, endReason: "morning cutoff",
      report: { name: "2026-10-10.md", mtime, status: "complete", text: "Status: complete" }, ...over });

    it("reportInShift: inside the shift, a final update 30 min after the end, not 2 days later", () => {
      expect(reportInShift(shift(T + 3600), T + 99999)).toBe(true);
      expect(reportInShift(shift(T + 3600 * 8 + 1800), T + 99999)).toBe(true);
      expect(reportInShift(shift(T + 3600 * 8 + 2 * 86400), T + 3 * 86400)).toBe(false);
      expect(reportInShift(shift(T - 60), T + 99999)).toBe(false);                      // before the start
      expect(reportInShift(shift(T + 100, { endedAt: null }), T + 3600)).toBe(true);    // still running
      expect(reportInShift(shift(T + 100, { startedAt: null }), T + 3600)).toBe(false);
      expect(reportInShift(shift(T + 100, { report: null }), T + 3600)).toBe(false);
    });

    it("the dialog header says when the report was written, not when the old shift ended", () => {
      const mtime = T + 3600 * 8 + 2 * 86400;
      render(<NightLine project="samvision" name="SamVision" n={shift(mtime, { endReason: "reminder limit" })} onChanged={() => {}} />);
      expect(screen.getByText(/Last night: complete/)).toBeInTheDocument();          // the report's status, not the old end reason
      expect(screen.queryByText(/reminder limit/)).toBeNull();
      fireEvent.click(screen.getByRole("button", { name: "Report" }));
      const head = document.querySelector("p.mono-xs")?.textContent ?? "";
      expect(head).toContain("Report 2026-10-10.md · written ");
      expect(head).toContain(new Date(mtime * 1000).toLocaleString());
      expect(head).not.toMatch(/Ended/);
    });

    it("the Dashboard line takes the status of an out-of-shift report, not the old end reason", () => {
      const out = T + 3600 * 8 + 2 * 86400;
      const rep = (status: "working" | null) => ({ name: "2026-10-10.md", mtime: out, status, text: "x" });
      const { unmount } = render(<NightLine project="samvision" name="SamVision" onChanged={() => {}}
        n={shift(out, { endReason: "reminder limit (6)", report: rep("working") })} />);
      expect(screen.getByText(/Last night: not marked complete/)).toBeInTheDocument();
      expect(screen.queryByText(/reminder limit/)).toBeNull();
      unmount();
      render(<NightLine project="samvision" name="SamVision" onChanged={() => {}}
        n={shift(out, { endReason: "reminder limit (6)", report: rep(null) })} />);
      expect(screen.getByText(/Last night: report/)).toBeInTheDocument();
      expect(screen.queryByText(/reminder limit/)).toBeNull();
    });

    it("a report of the recorded shift keeps the Ended header", () => {
      render(<NightLine project="samvision" name="SamVision" n={shift(T + 3600)} onChanged={() => {}} />);
      fireEvent.click(screen.getByRole("button", { name: "Report" }));
      expect(document.querySelector("p.mono-xs")?.textContent).toMatch(/Ended .* — morning cutoff/);
    });
  });

  it("a paused project says so and its row can't be started", async () => {
    render(<NightLine project="gauzemate" name="GauzeMate" n={np({ paused: "Jay paused GauzeMate until he adds designs and files", report: null })}
      onChanged={() => {}} />);
    expect(screen.getByText(/Paused — until he adds designs and files/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Report" })).toBeNull();
  });

  it("while it runs: no Go Live, and End night shift stops it", async () => {
    act(() => developer.set({ active: true, expiresAt: null, error: null }));
    const end = vi.spyOn(app.api, "nightShiftEnd").mockResolvedValue({ ok: true, told: true });
    render(<NightLine project="gyst" name="GYST" n={np({ active: true, endedAt: null, endReason: null,
      coordinator: { name: "gyst", state: "ready", status: "working" }, report: { name: "x.md", mtime: 3, status: "working", text: "Status: working" } })}
      onChanged={() => {}} />);
    expect(screen.getByText(/Night shift running · Claude working · 2 reminders/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Report" }));
    expect(screen.getByRole("button", { name: "Go Live…" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "End night shift" }));
    await waitFor(() => expect(end).toHaveBeenCalledWith("gyst"));
  });
});

describe("merge ready", () => {
  it("lists each project's PRs in merge order, skips paused ones, and merges only after a second Yes", async () => {
    act(() => developer.set({ active: true, expiresAt: null, error: null }));
    vi.spyOn(app.api, "mergeReady").mockResolvedValue({ projects: {
      samvision: { paused: null, skipped: [{ key: "SV-090", reason: "CI is not green" }], ready: [
        { key: "SV-079", title: "Older PR first", pr: "JayDalool/SamVisionAI#129", head: "c1".repeat(20), gate: "merge" },
        { key: "SV-081", title: "Then this", pr: "JayDalool/SamVisionAI#131", head: "b1".repeat(20), gate: "merge" }] },
      gauzemate: { paused: "Jay paused GauzeMate until he adds designs and files", skipped: [], ready: [] },
    } });
    const merge = vi.spyOn(app.api, "merge").mockResolvedValue({ ok: true, project: "samvision", coordinator: "samvision",
      merging: [{ key: "SV-079", pr: "#129", head: "c1" }, { key: "SV-081", pr: "#131", head: "b1" }], skipped: [] });
    render(<MergeDialog onClose={() => {}} />);
    expect(await screen.findByText("Older PR first")).toBeInTheDocument();
    const items = screen.getAllByRole("listitem").map((li) => li.textContent ?? "");
    expect(items.findIndex((t) => t.includes("SV-079"))).toBeLessThan(items.findIndex((t) => t.includes("SV-081")));
    expect(screen.getByText(/not mergeable: CI is not green/)).toBeInTheDocument();
    expect(screen.getByText(/Paused — Jay paused GauzeMate/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Merge all ready (2)" }));
    expect(merge).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Yes, merge" }));
    await waitFor(() => expect(merge).toHaveBeenCalledWith("samvision",               // exactly the heads shown
      [{ key: "SV-079", head: "c1".repeat(20) }, { key: "SV-081", head: "b1".repeat(20) }]));
    expect(merge).toHaveBeenCalledTimes(1);                                     // the paused project is never sent
    expect(await screen.findByText(/samvision is merging SV-079 → SV-081/)).toBeInTheDocument();
  });
});

describe("update from main", () => {
  it("lists a PR behind main and sends its head only after a second Yes", async () => {
    act(() => developer.set({ active: true, expiresAt: null, error: null }));
    const head = "d4".repeat(20);
    vi.spyOn(app.api, "mergeReady").mockResolvedValue({ projects: {
      commandcenter: { paused: null, skipped: [], ready: [], behind: [
        { key: "CC-199", pr: "JayDalool/CommandCenter#252", head, branch: "CC-199-x" }] } } });
    const update = vi.spyOn(app.api, "updateBranch").mockResolvedValue({ ok: true, key: "CC-199", pr: "JayDalool/CommandCenter#252", from: head });
    render(<MergeDialog onClose={() => {}} />);
    expect(await screen.findByText("Behind main")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Update from main" }));
    expect(update).not.toHaveBeenCalled();
    expect(screen.getByText(/Ready to Merge ticket goes back to review/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Yes, update" }));
    await waitFor(() => expect(update).toHaveBeenCalledWith("commandcenter", "CC-199", head));
    expect(await screen.findByText(/main merge requested; CI runs again once GitHub has merged it/)).toBeInTheDocument();
  });
});

describe("UI tests", () => {
  const run = { run: "2026-10-10-0930", status: "complete" as const, report: "Status: complete", summary: { features: 3, passed: 9, failed: 2 },
    findings: [
      { id: "F1", severity: "major" as const, title: "Merge list keeps merged PRs", feature: "CC-033", steps: ["Open", "Merge"],
        expected: "They leave", actual: "They stay", evidence: "tests/e2e/merge.spec.ts", decision: null },
      { id: "F2", severity: "minor" as const, title: "Night line cut at 375 px", feature: "", steps: [], expected: "", actual: "", evidence: "",
        decision: null }] };

  it("runs on request, and nothing is fixed until Jay presses Fix it", async () => {
    act(() => developer.set({ active: true, expiresAt: null, error: null }));
    vi.spyOn(app.api, "uiTests").mockResolvedValue({ projects: {
      commandcenter: { paused: null, fixMode: "ask", runs: [run.run], latest: run },
      gauzemate: { paused: "Jay paused GauzeMate until he adds designs and files", fixMode: "ask", runs: [], latest: null } } });
    const start = vi.spyOn(app.api, "uiTest").mockResolvedValue({ ok: true, project: "commandcenter", coordinator: "commandcenter" });
    const decide = vi.spyOn(app.api, "uiDecide").mockResolvedValue({ ok: true, finding: "F1", decision: "fix", ticket: "CC-040" });
    render(<UiTestsDialog onClose={() => {}} />);
    expect(await screen.findByText(/3 features · 9 passed · 2 failed · 2 findings \(2 to decide\)/)).toBeInTheDocument();
    const runs = screen.getAllByRole("button", { name: "Run UI tests" });
    expect(runs.filter((b) => (b as HTMLButtonElement).disabled)).toHaveLength(1);        // GauzeMate is paused
    fireEvent.click(runs.find((b) => !(b as HTMLButtonElement).disabled)!);
    await waitFor(() => expect(start).toHaveBeenCalledWith("commandcenter"));
    fireEvent.click(screen.getByRole("button", { name: "Report" }));
    expect(screen.getByText("Merge list keeps merged PRs")).toBeInTheDocument();
    expect(decide).not.toHaveBeenCalled();
    fireEvent.click(screen.getAllByRole("button", { name: "Fix it" })[0]);
    await waitFor(() => expect(decide).toHaveBeenCalledWith("commandcenter", "2026-10-10-0930", "F1", "fix"));
    expect(await screen.findByText("CC-040")).toBeInTheDocument();
  });
});
