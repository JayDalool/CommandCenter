// Messages (hq/pages/Messages.tsx, server ccd/leadchat.py): conversations with the CTO and each project lead. The page
// reads and writes only through the chat API; images come in as blobs of the type the server stored; a lead that is
// not running can be started, and an over-budget start asks first.
import { act, cleanup, fireEvent, render, within } from "@testing-library/react";
import { vi } from "vitest";
import { App } from "../src/App";
import { app, initial } from "../src/store/app";
import { prefs } from "../src/lib/prefs";
import { loadHqFrame } from "../src/components/Shell";
import type { ChatConversation, ChatMessage, ChatOverview } from "../src/api/types";
import { _test, dayLabel } from "../src/hq/pages/Messages";
import { castLeads, leadKeys } from "../src/hq/persona/assign";
import { state, tasks } from "./helpers";

const lead = (o: Partial<ChatConversation["lead"]> = {}): ChatConversation["lead"] =>
  ({ name: "samvision", state: "ready", status: "idle", running: true, idle: true, paused: false, ...o });
const conv = (o: Partial<ChatConversation>): ChatConversation => ({ id: "samvision", name: "SamVision", kind: "project",
  lead: lead(), unread: 0, waiting: 0, last: null, nudges: { count: 0, lastAt: null }, ...o });
const OVERVIEW: ChatOverview = {
  canStart: true, unread: 1, limits: { text: 16000, fileBytes: 20 << 20, filesPerMessage: 10 },
  conversations: [
    conv({ id: "cto", name: "CTO", kind: "cto", lead: lead({ name: "cto", state: "none", status: null, running: false, idle: false }), waiting: 1 }),
    conv({ unread: 1, last: { id: 2, side: "lead", author: "agent:lead-samvision", at: 1793098000, via: "cli", text: "Here is the diagram", files: 1 } }),
    conv({ id: "gauzemate", name: "GauzeMate", lead: lead({ name: "gauzemate", paused: true }) }),
  ],
};
const PNG = { id: "a".repeat(32), conversation: "samvision", messageId: 2, side: "lead" as const, name: "flow.png", kind: "image" as const,
  mime: "image/png", size: 2048, sha256: "x", uploadedAt: 0, uploadedBy: "agent:lead-samvision" };
const MSGS: ChatMessage[] = [
  { id: 1, conversation: "samvision", side: "jay", author: "jay", text: "Draw the auth flow", via: "app", ref: null, replyTo: null, at: 1793097000, seenAt: 1793097100, files: [] },
  { id: 2, conversation: "samvision", side: "lead", author: "agent:lead-samvision", text: "Here is the diagram", via: "cli", ref: null, replyTo: 1, at: 1793098000, seenAt: null, files: [PNG] },
];

function load() {
  vi.useFakeTimers({ toFake: ["Date"], now: new Date("2026-10-27T15:00:00Z") });
  const t = tasks();
  app.store.set({ ...initial, auth: "ok", state: { ...state(), chat: { unread: 1 } }, stateAt: Date.now(), tickets: t.tickets,
    ticketsLoaded: true, taskProjects: t.projects, meta: t.meta });
}

async function show(hash: string) {
  location.hash = hash;
  await loadHqFrame();
  const v = render(<App />);
  for (let i = 0; i < 4; i++) await act(async () => {});
  return v.container;
}

beforeEach(() => {
  vi.stubGlobal("fetch", () => new Promise(() => {}));
  vi.spyOn(app, "boot").mockResolvedValue(undefined);
  vi.spyOn(app.api, "chat").mockResolvedValue(OVERVIEW);
  vi.spyOn(app.api, "chatHistory").mockResolvedValue({ conversation: "samvision", messages: MSGS, lead: lead() });
  vi.spyOn(app.api, "chatSeen").mockResolvedValue({ ok: true, seen: 1 });
  vi.spyOn(app.api, "chatFileBlob").mockResolvedValue(new Blob([new Uint8Array([137, 80, 78, 71])], { type: "image/png" }));
  URL.createObjectURL = vi.fn(() => "blob:img-1");
  URL.revokeObjectURL = vi.fn();
  prefs.patch({ ui: "hq", theme: "dark", style: "professional" });
});
afterEach(() => { cleanup(); vi.useRealTimers(); vi.unstubAllGlobals(); vi.restoreAllMocks(); prefs.patch({ ui: "classic", theme: "dark", style: "professional" }); });

describe("Messages", () => {
  it("lists the CTO and each lead, with unread counts and who is running", async () => {
    load();
    const c = await show("#/messages");
    const list = within(c).getByRole("navigation", { name: "Conversations" });
    const rows = within(list).getAllByRole("button");
    expect(rows.map((r) => r.querySelector("b")!.textContent)).toEqual(["CTO", "SamVision lead", "GauzeMate lead"]);
    expect(rows[0]).toHaveTextContent("Not running");
    expect(within(rows[1]).getByLabelText("1 unread")).toBeInTheDocument();
    expect(rows[2]).toHaveTextContent("Paused");
    const nav = within(c).getByRole("navigation", { name: "Screens" });
    expect(within(nav).getByRole("link", { name: /Messages/ })).toHaveTextContent("1");
  });

  it("shows the thread, an image from its blob, and marks the lead's reply read", async () => {
    load();
    const c = await show("#/messages?c=samvision");
    const thread = within(c).getByRole("region", { name: "Conversation with the SamVision lead" });
    expect(thread).toHaveTextContent("Draw the auth flow");
    expect(thread).toHaveTextContent("Read");
    const img = within(thread).getByRole("img", { name: "flow.png" });
    expect(img).toHaveAttribute("src", "blob:img-1");
    expect(app.api.chatFileBlob).toHaveBeenCalledWith(PNG);
    expect(app.api.chatSeen).toHaveBeenCalledWith("samvision", 2);
  });

  it("a budget alert from ccd is labelled CommandCenter, not the project's lead", async () => {
    load();
    vi.mocked(app.api.chatHistory).mockResolvedValue({ conversation: "samvision", lead: lead(), messages: [
      { ...MSGS[0], id: 9, side: "lead", author: "ccd", via: "cli", seenAt: null, files: [],
        text: "Estimate: SamVision used 80% of its weekly budget (about $42.50 of $50.00, week of 2026-11-23). Not your bill." }] });
    const c = await show("#/messages?c=samvision");
    const thread = within(c).getByRole("region", { name: "Conversation with the SamVision lead" });
    const msg = thread.querySelector<HTMLElement>(".hq-msg")!;
    expect(msg.getAttribute("aria-label")).toMatch(/^CommandCenter,/);
    expect(msg.querySelector(".hq-msg-from")).toHaveTextContent("CommandCenter");
    expect(msg).toHaveTextContent("Not your bill");
    expect(msg).not.toHaveTextContent("lead,");
  });

  it("a ccd question message has an Answer button that binds the reply to it; Cancel drops it; other rows have none", async () => {
    load();
    vi.mocked(app.api.chatHistory).mockResolvedValue({ conversation: "samvision", lead: lead(), messages: [
      MSGS[1],
      { ...MSGS[0], id: 8, side: "lead", author: "ccd", via: "cli", seenAt: null, files: [], ref: null, text: "Estimate: 80% of budget." },
      { ...MSGS[0], id: 9, side: "lead", author: "ccd", via: "cli", seenAt: null, files: [], ref: "questions:SV-12", text: "SV-12 has 1 open question." }] });
    const sent: ChatMessage = { ...MSGS[0], id: 10, text: "1. b", seenAt: null, replyTo: 9 };
    const send = vi.spyOn(app.api, "chatSend").mockResolvedValue({ ok: true, message: sent, delivery: "queued" });
    const c = await show("#/messages?c=samvision");
    const buttons = within(c).getAllByRole("button", { name: /^Answer / });
    expect(buttons).toHaveLength(1);
    expect(buttons[0]).toHaveAccessibleName("Answer SV-12's questions");
    const box = within(c).getByRole("textbox", { name: "Message the SamVision lead" });
    await act(async () => { fireEvent.click(buttons[0]); });
    expect(c).toHaveTextContent("Answering SV-12's questions");
    expect(box).toHaveFocus();
    await act(async () => { fireEvent.click(within(c).getByRole("button", { name: "Cancel" })); });
    expect(c).not.toHaveTextContent("Answering SV-12");
    await act(async () => { fireEvent.click(buttons[0]); });
    fireEvent.change(box, { target: { value: "1. b" } });
    await act(async () => { fireEvent.keyDown(box, { key: "Enter" }); });
    expect(send).toHaveBeenCalledWith("samvision", "1. b", [], 9);
    expect(c).not.toHaveTextContent("Answering SV-12");
  });

  it("the open conversation shows who it is with, and a line for each new day", async () => {
    load();
    // 2026-10-27 15:00 UTC is "now": one message two days before, two yesterday, two today
    const NOW = Date.now() / 1000, DAY = 86400;
    const m = (id: number, side: "jay" | "lead", at: number): ChatMessage => ({ ...MSGS[0], id, side, author: side, text: `message ${id}`, at, seenAt: at, files: [] });
    vi.mocked(app.api.chatHistory).mockResolvedValue({ conversation: "samvision", lead: lead(),
      messages: [m(1, "lead", NOW - 2 * DAY), m(2, "jay", NOW - DAY), m(3, "lead", NOW - DAY + 60), m(4, "lead", NOW - 600), m(5, "lead", NOW - 300)] });
    let c = await show("#/messages?c=samvision");
    let thread = within(c).getByRole("region", { name: "Conversation with the SamVision lead" });
    // Professional: the same two letters as the list, no face, and no gutter beside the lead's messages
    expect(thread.querySelector(".hq-chat-head .hq-chat-av")).toHaveTextContent("Sa");
    expect(thread.querySelector(".hq-chat-head .hq-chat-av")).toHaveAttribute("aria-hidden", "true");
    expect(thread.querySelectorAll(".hq-face, .hq-msg-face")).toHaveLength(0);
    const log = within(thread).getByRole("log");
    expect([...log.children].filter((x) => x.matches(".hq-chat-day, .hq-msg")).map((x) => x.matches(".hq-chat-day") ? x.textContent : x.querySelector("p")!.textContent)).toEqual([
      new Date((NOW - 2 * DAY) * 1000).toLocaleDateString(undefined, { weekday: "short", month: "short", day: "numeric" }), "message 1",
      "Yesterday", "message 2", "message 3", "Today", "message 4", "message 5"]);
    expect(dayLabel(NOW - 400 * DAY, NOW)).toMatch(/2025/);
    cleanup();

    // Childish: the lead's face at the top and beside the first message of each run of its messages
    prefs.patch({ style: "childish" });
    c = await show("#/messages?c=samvision");
    thread = within(c).getByRole("region", { name: "Conversation with the SamVision lead" });
    const face = thread.querySelector<SVGElement>(".hq-chat-head .hq-face")!.dataset.character;
    expect(face).toBe(castLeads(leadKeys(app.store.get())).get("samvision")!.id);
    const msgs = [...thread.querySelectorAll<HTMLElement>(".hq-msg")];
    expect(msgs.map((x) => [x.classList.contains("has-face"), x.querySelector<SVGElement>(".hq-msg-face .hq-face")?.dataset.character ?? null])).toEqual([
      [true, face], [false, null], [true, face], [true, face], [true, null]]);
    thread.querySelectorAll(".hq-face").forEach((f) => expect(f).toHaveAttribute("aria-hidden", "true"));
    // a face adds nothing to what a message is called
    expect(msgs[0].getAttribute("aria-label")).toMatch(/^SamVision lead, /);
  });

  it("sends with Enter and says how it was delivered", async () => {
    load();
    const sent: ChatMessage = { ...MSGS[0], id: 3, text: "Thanks", seenAt: null };
    const send = vi.spyOn(app.api, "chatSend").mockResolvedValue({ ok: true, message: sent, delivery: "queued" });
    const c = await show("#/messages?c=samvision");
    const box = within(c).getByRole("textbox", { name: "Message the SamVision lead" });
    fireEvent.change(box, { target: { value: "Thanks" } });
    await act(async () => { fireEvent.keyDown(box, { key: "Enter" }); });
    expect(send).toHaveBeenCalledWith("samvision", "Thanks", []);
    const thread = within(c).getByRole("region", { name: "Conversation with the SamVision lead" });
    expect(thread.querySelector(".hq-chat-notice")).toHaveTextContent("Not delivered yet");
    expect(thread.querySelector(".hq-chat-notice")?.textContent).not.toContain("Sent");
    expect(box).toHaveValue("");
  });

  it("never says Sent when the lead was offline or paused", async () => {
    for (const delivery of ["lead-offline", "lead-paused"] as const) {
      load();
      const sent: ChatMessage = { ...MSGS[0], id: 4, text: "Hello", seenAt: null };
      vi.spyOn(app.api, "chatSend").mockResolvedValue({ ok: true, message: sent, delivery });
      const c = await show("#/messages?c=samvision");
      const box = within(c).getByRole("textbox", { name: "Message the SamVision lead" });
      fireEvent.change(box, { target: { value: "Hello" } });
      await act(async () => { fireEvent.keyDown(box, { key: "Enter" }); });
      const notice = within(c).getByRole("region", { name: "Conversation with the SamVision lead" }).querySelector(".hq-chat-notice");
      expect(notice?.textContent).toMatch(/^Saved\./);
    }
  });

  it("starts a stopped lead, asking first when that goes over budget", async () => {
    load();
    vi.spyOn(app.api, "chatHistory").mockResolvedValue({ conversation: "cto", messages: [], lead: OVERVIEW.conversations[0].lead });
    const start = vi.spyOn(app.api, "chatStart")
      .mockResolvedValueOnce({ ok: false, needsApproval: true, overBudget: [{ scope: "company", key: "*", period: "month", limitUsd: 300, assessedUsd: 320, pct: 106.7, holdReason: "limit" }] })
      .mockResolvedValueOnce({ ok: true, started: true, delivery: "nudged" });
    const c = await show("#/messages?c=cto");
    const thread = within(c).getByRole("region", { name: "Conversation with the CTO" });
    expect(thread).toHaveTextContent("The CTO is not running. 1 message waits for it.");
    await act(async () => { fireEvent.click(within(thread).getByRole("button", { name: "Start it" })); });
    const ask = within(thread).getByRole("alertdialog", { name: "Over budget" });
    expect(ask).toHaveTextContent("Company month: 106.7% of $300");
    await act(async () => { fireEvent.click(within(ask).getByRole("button", { name: "Start anyway" })); });
    expect(start.mock.calls).toEqual([["cto", false], ["cto", true]]);
    expect(thread.querySelector(".hq-chat-notice")).toHaveTextContent("The CTO is starting");
  });

  describe("who can answer now (Jay, 2026-11-15: ready, replying, or needs a pane)", () => {
    const ALL: ChatOverview = { ...OVERVIEW, canStart: false, conversations: [
      conv({ id: "cto", name: "CTO", kind: "cto", lead: lead({ name: "cto", state: "none", status: null, running: false, idle: false }) }),
      conv({ unread: 2 }),
      conv({ id: "gyst", name: "GYST", lead: lead({ name: "gyst", status: "working", idle: false }) }),
      conv({ id: "mfe", name: "MFE", lead: lead({ name: "mfe", status: "blocked", idle: false }) }),
      conv({ id: "commandcenter", name: "CommandCenter", lead: lead({ name: "command-center", state: "found", status: null, running: false, idle: false }) }),
      conv({ id: "gauzemate", name: "GauzeMate", lead: lead({ name: "gauzemate", paused: true }) }),
    ] };
    const names = (c: HTMLElement) => within(within(c).getByRole("navigation", { name: "Conversations" })).getAllByRole("button")
      .map((r) => r.querySelector("b")!.textContent);

    it("sorts each lead into ready, working, needs a pane or paused", () => {
      const g = (o: Partial<ChatConversation["lead"]>) => _test.leadGroup(lead(o));
      expect(g({})).toBe("ready");
      expect(g({ status: "done" })).toBe("ready");
      expect(g({ status: "working", idle: false })).toBe("working");
      expect(g({ status: "blocked", idle: false })).toBe("pane");      // waiting for Jay in its pane
      expect(g({ state: "none", status: null, running: false, idle: false })).toBe("pane");
      expect(g({ state: "found", status: null, running: false, idle: false })).toBe("pane");
      expect(g({ state: "multiple", status: null, running: false, idle: false })).toBe("pane");
      expect(g({ paused: true })).toBe("paused");
      expect(g({ state: "none", running: false, idle: false, paused: true })).toBe("paused");
      expect(g({ state: "unknown", status: null, running: false, idle: false })).toBe("unknown");
    });

    it("counts them above the list, and a count shows only those conversations", async () => {
      vi.spyOn(app.api, "chat").mockResolvedValue(ALL);
      load();
      const c = await show("#/messages");
      const sum = within(c).getByRole("group", { name: "Show conversations by who can answer now" });
      expect(within(sum).getAllByRole("button").map((b) => b.textContent)).toEqual(["Ready 1", "Working 1", "Needs a pane 3", "Paused 1"]);
      expect(names(c)).toEqual(["CTO", "SamVision lead", "GYST lead", "MFE lead", "CommandCenter lead", "GauzeMate lead"]);

      const pane = within(sum).getByRole("button", { name: /Needs a pane/ });
      await act(async () => { fireEvent.click(pane); });
      expect(pane).toHaveAttribute("aria-pressed", "true");
      expect(names(c)).toEqual(["CTO", "MFE lead", "CommandCenter lead"]);
      expect(c.querySelector(".hq-chat-sum")).toHaveTextContent("Not running, not identified as the lead, or waiting for you in its pane.");

      await act(async () => { fireEvent.click(within(sum).getByRole("button", { name: /Ready/ })); });
      expect(names(c)).toEqual(["SamVision lead"]);
      await act(async () => { fireEvent.click(within(sum).getByRole("button", { name: /Ready/ })); });
      expect(names(c)).toHaveLength(6);
    });

    it("every row says its status, an unread one too", async () => {
      vi.spyOn(app.api, "chat").mockResolvedValue(ALL);
      load();
      const c = await show("#/messages");
      const rows = within(within(c).getByRole("navigation", { name: "Conversations" })).getAllByRole("button");
      expect(rows.map((r) => r.querySelector(".hq-pill")!.textContent))
        .toEqual(["Not running", "Ready", "Working", "Waiting on you", "Not identified", "Paused"]);
      expect(within(rows[1]).getByLabelText("2 unread")).toBeInTheDocument();
    });

    it("the open conversation says what to do: answer it in its pane, or open a pane and run claude -n", async () => {
      vi.spyOn(app.api, "chat").mockResolvedValue(ALL);
      vi.spyOn(app.api, "chatHistory").mockResolvedValue({ conversation: "mfe", messages: [], lead: ALL.conversations[3].lead });
      load();
      let c = await show("#/messages?c=mfe");
      const mfe = within(c).getByRole("region", { name: "Conversation with the MFE lead" });
      expect(mfe).toHaveTextContent(
        "The MFE lead is waiting for you in its pane. Answer it there (open it in Workspace); it is told about your messages when it is free.");
      expect(within(mfe).getByRole("link", { name: "open it in Workspace" })).toHaveAttribute("href", expect.stringMatching(/^#\/workspace\?.*console=mfe/));
      cleanup();

      const off = { ...ALL, conversations: ALL.conversations.map((x) => x.id === "gyst"
        ? conv({ id: "gyst", name: "GYST", lead: lead({ name: "gyst", state: "none", status: null, running: false, idle: false }) }) : x) };
      vi.spyOn(app.api, "chat").mockResolvedValue(off);
      c = await show("#/messages?c=gyst");
      const thread = within(c).getByRole("region", { name: "Conversation with the GYST lead" });
      expect(thread).toHaveTextContent(
        "To start it, open a herdr pane in its project folder (not a worktree) and run claude -n gyst. Starting leads from Messages is switched off.");
      expect(within(thread).queryByRole("button", { name: "Start it" })).toBeNull();
      cleanup();

      // The CTO has no title or adoption path: only herdr's agent name finds it, so no command that would not work.
      vi.spyOn(app.api, "chatHistory").mockResolvedValue({ conversation: "cto", messages: [], lead: ALL.conversations[0].lead });
      c = await show("#/messages?c=cto");
      const cto = within(c).getByRole("region", { name: "Conversation with the CTO" });
      expect(cto).toHaveTextContent("ccd finds the CTO only when herdr starts it as the agent cto. Starting leads from Messages is switched off.");
      expect(cto).not.toHaveTextContent("claude -n");
    });

    it("when herdr does not answer, it says so instead of calling every lead not running", async () => {
      const blind = { ...ALL, conversations: ALL.conversations.slice(0, 2).map((x) =>
        ({ ...x, lead: lead({ name: x.lead.name, state: "unknown", status: null, running: false, idle: false }) })) };
      vi.spyOn(app.api, "chat").mockResolvedValue(blind);
      load();
      const c = await show("#/messages");
      expect(c.querySelector(".hq-chat-sum")).toHaveTextContent("herdr is not answering, so ccd cannot see which leads are running.");
      const rows = within(within(c).getByRole("navigation", { name: "Conversations" })).getAllByRole("button");
      expect(rows.map((r) => r.querySelector(".hq-pill")!.textContent)).toEqual(["Unknown", "Unknown"]);
    });
  });

  it("says when Messages is not set up on the server", async () => {
    load();
    const { ApiError } = await import("../src/api/client");
    vi.spyOn(app.api, "chat").mockRejectedValue(new ApiError(503, "Messages is not configured"));
    const c = await show("#/messages");
    expect(within(c).getByRole("alert")).toHaveTextContent("Messages is not set up on this server yet.");
  });
});
