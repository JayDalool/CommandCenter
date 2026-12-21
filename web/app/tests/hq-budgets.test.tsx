// CC-064 (a): the weekly budget on HQ's Budgets page. One estimated-dollar amount, a slider per app that always adds up to
// 100 (by keyboard too), saving needs Developer Unlock, and it all works with the onboarding groundwork off (the shadow
// budgets answer 404). Every figure says estimate. Test data is made up.
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { vi } from "vitest";
import { App } from "../src/App";
import { app, initial } from "../src/store/app";
import { prefs } from "../src/lib/prefs";
import { loadHqFrame } from "../src/components/Shell";
import { developer, setDevSession } from "../src/api/developer";
import { ApiError } from "../src/api/client";
import type { BudgetWeek, BudgetWeekLine, UsageState } from "../src/api/types";
import { changeNote, amountCents, centsText, evenShares, normalizeShares, rebalance, shareCents } from "../src/hq/pages/budgetShares";
import { state, tasks } from "./helpers";

const APPS = [{ key: "samvision", name: "SamVision" }, { key: "gyst", name: "GYST" }, { key: "mfe", name: "MFE" }];
const line = (o: Partial<BudgetWeekLine>): BudgetWeekLine => ({ scope: "app", key: "samvision", name: "SamVision", share: 50,
  limitUsd: 50, limitTokens: null, spentUsd: 42.5, spentTokens: 0, pct: 85, level: 80, reached: 80, currency: "USD", estimate: true,
  weekKey: "2026-11-23", ...o });
const WEEK = (o: Partial<BudgetWeek> = {}): BudgetWeek => ({ enabled: true, currency: "USD", estimate: true,
  note: "Estimate, not your bill", stale: false, weekStart: 1795500000, weekEnd: 1796100000, weekKey: "2026-11-23", apps: APPS,
  defaultWeek: { weekday: 1, hour: 0, tz: "America/Winnipeg" },
  settings: { weekUsd: "100.00", weekTokens: null, shares: { samvision: 50, gyst: 30, mfe: 20 }, week: { weekday: 1, hour: 0, tz: "America/Winnipeg" } },
  meter: { lastReadAt: 1795500000, stale: false, staleAfterSeconds: 900 },
  lines: [line({ scope: "account", key: "*", name: "All apps", share: null, limitUsd: 100, spentUsd: 55, pct: 55, level: 50, reached: 50 }),
    line({}), line({ key: "gyst", name: "GYST", share: 30, limitUsd: 30, spentUsd: 3, pct: 10, level: 0, reached: 0 }),
    line({ key: "mfe", name: "MFE", share: 20, limitUsd: 20, spentUsd: 0, pct: 0, level: 0, reached: 0 })],
  changedAt: 1795400000, changedBy: "jay", ...o });
const NONE = (o: Partial<BudgetWeek> = {}): BudgetWeek => ({ enabled: false, currency: "USD", estimate: true, note: "Estimate, not your bill", stale: false,
  weekStart: 1795500000, weekEnd: 1796100000, apps: APPS, defaultWeek: { weekday: 1, hour: 0, tz: "America/Winnipeg" }, lines: [],
  meter: { lastReadAt: null, stale: true, staleAfterSeconds: 900 }, ...o });
const USAGE = (budgetWeek: BudgetWeek): UsageState => ({ available: true, days: 30, pricesAsOf: "2026-10-01", note: "Estimated.",
  total: { replies: 1, input: 1, output: 1, cacheRead: 0, cacheWrite: 0, costUsd: 1, unpriced: 0 }, budgets: [], budgetWeek });

function load() {
  vi.useFakeTimers({ toFake: ["Date"], now: new Date("2026-11-25T15:00:00Z") });
  const t = tasks();
  app.store.set({ ...initial, auth: "ok", state: state(), stateAt: Date.now(), tickets: t.tickets, ticketsLoaded: true,
    taskProjects: t.projects, meta: t.meta });
}
async function show(week: BudgetWeek) {
  vi.spyOn(app.api, "usage").mockResolvedValue(USAGE(week));
  vi.spyOn(app.api, "budgets").mockRejectedValue(new ApiError(404, "not found"));      // the groundwork is off
  location.hash = "#/budgets";
  await loadHqFrame();
  const v = render(<App />);
  for (let i = 0; i < 4; i++) await act(async () => {});
  return v.container;
}
const panel = (c: HTMLElement) => within(c).getByRole("region", { name: "Weekly budget" });
const slider = (c: HTMLElement, name: string) => within(panel(c)).getByRole("slider", { name }) as HTMLInputElement;
const values = (c: HTMLElement) => APPS.map((a) => Number(slider(c, a.name).value));

beforeEach(() => {
  vi.stubGlobal("fetch", () => new Promise(() => {}));
  vi.spyOn(app, "boot").mockResolvedValue(undefined);
  developer.set({ active: false, expiresAt: null, error: null });
  prefs.patch({ ui: "hq", theme: "dark" });
});
afterEach(() => { cleanup(); setDevSession(null); vi.useRealTimers(); vi.unstubAllGlobals(); vi.restoreAllMocks(); prefs.patch({ ui: "classic", theme: "dark" }); });

describe("the weekly budget's arithmetic", () => {
  it("reads dollars and cents exactly, and refuses anything else", () => {
    expect(amountCents("250")).toBe(25000);
    expect(amountCents("250.5")).toBe(25050);
    expect(amountCents(" 0.01 ")).toBe(1);
    for (const bad of ["", "0", "0.00", "-5", "1e3", "12.345", "$5", "abc", "1,000", "1000000000"]) expect(amountCents(bad), bad).toBeNull();
    expect(centsText(25050)).toBe("250.50");
    expect(centsText(5)).toBe("0.05");
  });
  it("rounds a share of the amount to the cent, half up, as the server does", () => {
    expect(shareCents(10001, 33)).toBe(3300);       // 33.0033
    expect(shareCents(50, 1)).toBe(1);              // 0.005 -> 0.01
    expect(shareCents(10000, 0)).toBe(0);
  });
  it("starts even and keeps the total at exactly 100 whichever slider moves", () => {
    expect(evenShares(["a", "b", "c"])).toEqual({ a: 34, b: 33, c: 33 });
    let s: Record<string, number> = { a: 50, b: 30, c: 20 };
    for (const [k, v] of [["a", 90], ["b", 7], ["c", 100], ["a", 0], ["b", 33], ["c", 1], ["a", 13]] as const) {
      s = rebalance(s, k, v);
      expect(Object.values(s).reduce((n, x) => n + x, 0), `${k}=${v}`).toBe(100);
      expect(s[k]).toBe(v);
      expect(Object.values(s).every((x) => Number.isInteger(x) && x >= 0)).toBe(true);
    }
    expect(rebalance({ a: 50, b: 30, c: 20 }, "a", 100)).toEqual({ a: 100, b: 0, c: 0 });
    expect(rebalance({ a: 100, b: 0, c: 0 }, "a", 40)).toEqual({ a: 40, b: 30, c: 30 });   // nothing to share in proportion: even
    expect(rebalance({ a: 100 }, "a", 30)).toEqual({ a: 100 });
  });

  it("a paused app gets 0 and never takes points back (CC-064)", () => {
    expect(evenShares(["a", "b", "c"], ["b"])).toEqual({ a: 50, b: 0, c: 50 });
    const s = rebalance({ a: 50, b: 0, c: 50 }, "a", 70, ["b"]);
    expect(s).toEqual({ a: 70, b: 0, c: 30 });
    expect(rebalance({ a: 50, b: 0, c: 50 }, "a", 40, ["b", "c"])).toEqual({ a: 100, b: 0, c: 0 });
  });
});

// The page's status line under the sliders: its exact words matter (CC-064, Codex round 4, answer 450).
const status = (p: HTMLElement) => (p.querySelector(".hq-bud-actions [role=status]")?.textContent ?? "").trim();

describe("the status note names only roster changes and claims no share (CC-064, Codex round 6, answer 453)", () => {
  const names = { a: "Alpha", b: "Beta", c: "Gamma" };
  it("an added app", () => {
    expect(changeNote({ a: 100 }, { a: 100, b: 0 }, [], names)).toBe("Beta was added. Check the shares, then save.");
  });
  it("a removed app, by display name or as 'An app' when it has none", () => {
    expect(changeNote({ a: 60, b: 40 }, { a: 100 }, [], names)).toBe("Beta was removed. Check the shares, then save.");
    expect(changeNote({ a: 60, zz: 40 }, { a: 100 }, [], names)).toBe("An app was removed. Check the shares, then save.");
  });
  it("a paused app", () => {
    expect(changeNote({ a: 60, b: 40 }, { a: 100, b: 0 }, ["b"], names)).toBe("Beta was paused. Check the shares, then save.");
  });
  it("a paused app that held 0% is named; one already paused at the start is not", () => {
    expect(changeNote({ a: 100, c: 0 }, { a: 100, c: 0 }, ["c"], names)).toBe("Gamma was paused. Check the shares, then save.");
    expect(changeNote({ a: 100, b: 0, c: 0 }, { a: 100, b: 0, c: 0 }, ["b", "c"], names, ["b"])).toBe("Gamma was paused. Check the shares, then save.");
  });
  it("added and paused together", () => {
    expect(changeNote({ a: 100 }, { a: 0, b: 100 }, ["a"], names)).toBe("Beta was added. Alpha was paused. Check the shares, then save.");
  });
  it("every app paused: it says so and does not ask to save", () => {
    expect(changeNote({ a: 60, b: 40 }, { a: 0, b: 0 }, ["a", "b"], names)).toBe("Alpha was paused. Beta was paused. No app is active.");
  });
  it("no roster change gives no note, whatever the shares did", () => {
    expect(changeNote({ a: 50, b: 30, c: 0 }, { a: 63, b: 37, c: 0 }, ["c"], names, ["c"])).toBe("");   // c was already paused
    expect(changeNote({ a: 60, b: 40 }, { a: 10, b: 90 }, [], names)).toBe("");
    expect(changeNote({}, {}, [], names)).toBe("");
  });
});

describe("shares after the roster changed (CC-064, Codex round 1)", () => {
  it("scales what is left to exactly 100, keeps a paused app at 0 and drops an app that is gone", () => {
    expect(normalizeShares({ a: 50, b: 30, c: 0 }, ["a", "b", "c"], ["c"])).toEqual({ shares: { a: 63, b: 37, c: 0 }, changed: true });
    expect(normalizeShares({ a: 50, b: 30, c: 20 }, ["a", "b", "c"], [])).toEqual({ shares: { a: 50, b: 30, c: 20 }, changed: false });
    expect(normalizeShares({ a: 20, gone: 80 }, ["a", "b"], [])).toEqual({ shares: { a: 100, b: 0 }, changed: true });   // the removed app's 80 is gone
    expect(normalizeShares({ gone: 100 }, ["a", "b"], [])).toEqual({ shares: { a: 50, b: 50 }, changed: true });         // nothing left: even
    expect(normalizeShares({ a: 0, b: 0 }, ["a", "b"], ["b"])).toEqual({ shares: { a: 100, b: 0 }, changed: true });
  });
});

describe("Budgets: the weekly budget", () => {
  it("shows recent Jay and CTO changes and links to the CTO conversation", async () => {
    load();
    const c = await show(WEEK({ changes: [
      { at: 1795500000, actor: "agent:cto", via: "cto", jayMessageId: 48,
        moved: [{ app: "samvision", from: 50, to: 40 }, { app: "gyst", from: 30, to: 40 }] },
      { at: 1795400000, actor: "jay", via: "hq", jayMessageId: null, moved: [] },
    ] }));
    const history = within(c).getByRole("region", { name: "Recent changes" });
    expect(within(history).getByRole("link", { name: "The CTO, on your message #48" }))
      .toHaveAttribute("href", "#/messages?c=cto");
    expect(history).toHaveTextContent("SamVision 50% → 40%, GYST 30% → 40%");
    expect(history).toHaveTextContent("You, on Budgets");
  });

  it("says no budget is set and nothing is held, with the groundwork off", async () => {
    load();
    const c = await show(NONE());
    const p = panel(c);
    expect(p).toHaveTextContent("Estimate · not your bill");
    expect(p).toHaveTextContent("No weekly budget is set, so there are no alerts");
    expect(p).toHaveTextContent("Nothing is held or stopped");
    expect(within(c).getByRole("region", { name: "Company, project and agent budgets" })).toHaveTextContent("Not enabled");
    expect(values(c)).toEqual([34, 33, 33]);                                       // an even start
    expect(within(p).getByRole("button", { name: "Save budget" })).toBeDisabled();  // no amount yet
  });

  it("shows each line's spend, share and level, all as estimates", async () => {
    load();
    const c = await show(WEEK());
    const p = panel(c);
    expect(p).toHaveTextContent("Estimate · not your bill");
    const rows = [...p.querySelectorAll<HTMLElement>(".hq-bud-line")].map((r) => r.textContent!.replace(/\s+/g, " "));
    expect(rows[0]).toContain("All apps");
    // c1 (CC-064): each dollar figure carries the word Estimate itself, not only the panel heading.
    for (const r of rows.slice(0, 3)) expect(r).toContain("Estimate");
    expect(rows[0]).toContain("$55.00 of $100");
    expect(rows[0]).toContain("55%");
    expect(rows[0]).toContain("Alert 50%");
    expect(rows[1]).toContain("SamVision");
    expect(rows[1]).toContain("50% share");
    expect(rows[1]).toContain("Alert 80%");
    expect(rows[2]).toContain("Within budget");
    expect(values(c)).toEqual([50, 30, 20]);
  });

  it("names what the estimate does not count, in one line", async () => {
    load();
    const p = panel(await show(WEEK()));
    expect(p.querySelector("[data-testid=bud-blind-spots]")).toHaveTextContent(/Not counted: laptop and WSL sessions, claude\.ai chats, invoices/);
  });

  it("a paused app starts at 0 with its slider locked", async () => {
    load();
    const c = await show(NONE({ apps: [...APPS.slice(0, 2), { key: "gauzemate", name: "GauzeMate", paused: true }] }));
    expect(within(panel(c)).getAllByRole("slider").map((x) => Number((x as HTMLInputElement).value))).toEqual([50, 50, 0]);
    expect(slider(c, "GauzeMate (paused)")).toBeDisabled();
  });

  it("a stale meter says alerts wait, and no line claims a level", async () => {
    load();
    const w = WEEK({ stale: true, lines: WEEK().lines.map((l) => ({ ...l, level: 0 })) });
    const p = panel(await show(w));
    expect(p).toHaveTextContent("Meter not read in the last 15 minutes");
    expect(p.querySelectorAll(".hq-bud-line .hq-pill")[1]).toHaveTextContent("Meter not read");
  });

  it("the sliders add up to 100 with the keyboard, and the dollars follow", async () => {
    load();
    const c = await show(WEEK());
    const a = slider(c, "SamVision");
    expect(panel(c).querySelector(".hq-bud-total")).toHaveTextContent("Shares add up to 100%");
    a.focus();
    fireEvent.change(a, { target: { value: "60" } });                              // what ArrowRight x10 amounts to
    expect(values(c)).toEqual([60, 24, 16]);
    expect(values(c).reduce((n, x) => n + x, 0)).toBe(100);
    expect(panel(c)).toHaveTextContent("60% · about $60.00 (estimate)");             // 60% of the saved 100.00; c1 wording
    expect(panel(c)).toHaveTextContent("Shares add up to 100%");
    fireEvent.change(slider(c, "GYST"), { target: { value: "100" } });
    expect(values(c)).toEqual([0, 100, 0]);
    expect(a).toHaveAttribute("aria-valuetext", "0 percent");
  });

  it("saving needs Developer Unlock: locked, the dialog opens and nothing is sent", async () => {
    load();
    const save = vi.spyOn(app.api, "saveBudgetWeek").mockResolvedValue(WEEK());
    const c = await show(WEEK());
    const p = panel(c);
    expect(p).toHaveTextContent("Saving needs Developer Unlock");
    fireEvent.change(within(p).getByLabelText("Weekly amount (US dollars, estimate)"), { target: { value: "120.50" } });
    fireEvent.click(within(p).getByRole("button", { name: "Save budget" }));
    await act(async () => {});
    expect(save).not.toHaveBeenCalled();
  });

  it("unlocked, it saves exactly the amount, the shares and the reset, and shows the answer", async () => {
    load();
    developer.set({ active: true, expiresAt: Date.now() + 3600_000, error: null });
    const saved = WEEK({ settings: { weekUsd: "120.50", weekTokens: null, shares: { samvision: 60, gyst: 24, mfe: 16 },
      week: { weekday: 0, hour: 17, tz: "America/Winnipeg" } }, changedAt: 1795500001 });
    const save = vi.spyOn(app.api, "saveBudgetWeek").mockResolvedValue(saved);
    const c = await show(WEEK());
    const p = panel(c);
    expect(p).not.toHaveTextContent("Saving needs Developer Unlock");
    expect(within(p).getByRole("button", { name: "Save budget" })).toBeDisabled();   // nothing changed yet
    fireEvent.change(within(p).getByLabelText("Weekly amount (US dollars, estimate)"), { target: { value: "120.50" } });
    fireEvent.change(within(p).getByLabelText("Week starts on"), { target: { value: "0" } });
    fireEvent.change(within(p).getByLabelText("At"), { target: { value: "17" } });
    fireEvent.change(slider(c, "SamVision"), { target: { value: "60" } });
    fireEvent.click(within(p).getByRole("button", { name: "Save budget" }));
    await waitFor(() => expect(save).toHaveBeenCalledTimes(1));
    expect(save).toHaveBeenCalledWith({ weekUsd: "120.50", shares: { samvision: 60, gyst: 24, mfe: 16 },
      week: { weekday: 0, hour: 17, tz: "America/Winnipeg" } });
    await waitFor(() => expect(p).toHaveTextContent("Saved."));
    expect(values(c)).toEqual([60, 24, 16]);
  });

  it("a saved app paused afterwards opens the form at 100, Save works at once, and the page says it was rebalanced", async () => {
    load();
    developer.set({ active: true, expiresAt: Date.now() + 3600_000, error: null });
    const save = vi.spyOn(app.api, "saveBudgetWeek").mockResolvedValue(WEEK());
    // ccd zeroes the paused app's share on read, so the saved shares now add up to 80: 50 + 30 + 0.
    const w = WEEK({ apps: [APPS[0], APPS[1], { ...APPS[2], paused: true }],
      settings: { ...WEEK().settings!, shares: { samvision: 50, gyst: 30, mfe: 0 } } });
    const c = await show(w);
    const p = panel(c);
    expect(Number(slider(c, "SamVision").value) + Number(slider(c, "GYST").value) + Number(slider(c, "MFE (paused)").value)).toBe(100);
    expect([slider(c, "SamVision").value, slider(c, "GYST").value, slider(c, "MFE (paused)").value]).toEqual(["63", "37", "0"]);
    expect(p.querySelector(".hq-bud-total")).toHaveTextContent("Shares add up to 100%");
    expect(status(p)).toBe("");                                                     // the roster did not change, so no note
    const button = within(p).getByRole("button", { name: "Save budget" });
    expect(button).toBeEnabled();                                                   // no slider had to move first
    fireEvent.click(button);
    await waitFor(() => expect(save).toHaveBeenCalledTimes(1));
    expect(save.mock.calls[0][0].shares).toEqual({ samvision: 63, gyst: 37, mfe: 0 });
  });

  // CC-064, Codex round 2, finding 5: the roster changes while Jay is editing (the page re-reads every minute).
  async function editThenRefresh(next: BudgetWeek) {
    vi.useRealTimers();
    vi.useFakeTimers({ toFake: ["Date", "setInterval", "clearInterval"], now: new Date("2026-11-25T15:00:00Z") });
    const t = tasks();
    app.store.set({ ...initial, auth: "ok", state: state(), stateAt: Date.now(), tickets: t.tickets, ticketsLoaded: true,
      taskProjects: t.projects, meta: t.meta });
    developer.set({ active: true, expiresAt: Date.now() + 3600_000, error: null });
    const save = vi.spyOn(app.api, "saveBudgetWeek").mockResolvedValue(WEEK());
    const c = await show(WEEK());
    fireEvent.change(within(panel(c)).getByLabelText("Weekly amount (US dollars, estimate)"), { target: { value: "120.50" } });
    fireEvent.change(slider(c, "SamVision"), { target: { value: "60" } });
    expect(values(c)).toEqual([60, 24, 16]);
    vi.spyOn(app.api, "usage").mockResolvedValue(USAGE(next));
    await act(async () => { vi.advanceTimersByTime(60_000); });
    for (let i = 0; i < 4; i++) await act(async () => {});
    return { c, save };
  }

  it("an app paused during an edit drops to 0, the rest add up to 100 and Save sends that", async () => {
    const { c, save } = await editThenRefresh(WEEK({ apps: [APPS[0], APPS[1], { ...APPS[2], paused: true }],
      settings: { ...WEEK().settings!, shares: { samvision: 50, gyst: 30, mfe: 0 } }, changedAt: 1795400001 }));
    const p = panel(c);
    expect(slider(c, "MFE (paused)")).toBeDisabled();
    expect([slider(c, "SamVision").value, slider(c, "GYST").value, slider(c, "MFE (paused)").value]).toEqual(["71", "29", "0"]);
    expect(p.querySelector(".hq-bud-total")).toHaveTextContent("Shares add up to 100%");
    expect(status(p)).toBe("MFE was paused. Check the shares, then save.");
    expect((within(p).getByLabelText("Weekly amount (US dollars, estimate)") as HTMLInputElement).value).toBe("120.50");   // the edit stays
    fireEvent.click(within(p).getByRole("button", { name: "Save budget" }));
    await waitFor(() => expect(save).toHaveBeenCalledTimes(1));
    expect(save.mock.calls[0][0]).toMatchObject({ weekUsd: "120.50", shares: { samvision: 71, gyst: 29, mfe: 0 } });
  });

  it("an app removed during an edit loses its share and Save sends only the apps that are left", async () => {
    const { c, save } = await editThenRefresh(WEEK({ apps: [APPS[0], APPS[1]],
      settings: { ...WEEK().settings!, shares: { samvision: 62, gyst: 38 } }, changedAt: 1795400001 }));
    const p = panel(c);
    expect(within(p).queryByRole("slider", { name: "MFE" })).toBeNull();
    expect([slider(c, "SamVision").value, slider(c, "GYST").value]).toEqual(["71", "29"]);
    expect(p.querySelector(".hq-bud-total")).toHaveTextContent("Shares add up to 100%");
    expect(status(p)).toBe("An app was removed. Check the shares, then save.");
    fireEvent.change(slider(c, "SamVision"), { target: { value: "40" } });            // a move keeps no trace of the removed app
    fireEvent.click(within(p).getByRole("button", { name: "Save budget" }));
    await waitFor(() => expect(save).toHaveBeenCalledTimes(1));
    expect(save.mock.calls[0][0].shares).toEqual({ samvision: 40, gyst: 60 });
  });

  // CC-064, Codex round 3, finding 4 (answer 446): the total stays 100 when a 0% app goes or a new app arrives, so the old
  // code kept the draft's stale key set and Save was refused by ccd's exact-roster check.
  async function editAmountThenRefresh(first: BudgetWeek, next: BudgetWeek, unlocked = true) {
    vi.useRealTimers();
    vi.useFakeTimers({ toFake: ["Date", "setInterval", "clearInterval"], now: new Date("2026-11-25T15:00:00Z") });
    const t = tasks();
    app.store.set({ ...initial, auth: "ok", state: state(), stateAt: Date.now(), tickets: t.tickets, ticketsLoaded: true,
      taskProjects: t.projects, meta: t.meta });
    developer.set({ active: unlocked, expiresAt: unlocked ? Date.now() + 3600_000 : null, error: null });
    const save = vi.spyOn(app.api, "saveBudgetWeek").mockResolvedValue(WEEK());
    const c = await show(first);
    fireEvent.change(within(panel(c)).getByLabelText("Weekly amount (US dollars, estimate)"), { target: { value: "120.50" } });
    const refresh = async () => {
      vi.spyOn(app.api, "usage").mockResolvedValue(USAGE(next));
      await act(async () => { vi.advanceTimersByTime(60_000); });
      for (let i = 0; i < 4; i++) await act(async () => {});
    };
    return { c, save, refresh };
  }
  const withZero = WEEK({ settings: { ...WEEK().settings!, shares: { samvision: 60, gyst: 40, mfe: 0 } } });
  const withoutMfe = WEEK({ apps: [APPS[0], APPS[1]], settings: { ...WEEK().settings!, shares: { samvision: 60, gyst: 40 } }, changedAt: 1795400001 });

  it("a 0% app removed during an edit is gone from the saved shares, though the total stayed 100", async () => {
    const { c, save, refresh } = await editAmountThenRefresh(withZero, withoutMfe);
    await refresh();
    const p = panel(c);
    expect(within(p).queryByRole("slider", { name: "MFE" })).toBeNull();
    expect(status(p)).toBe("An app was removed. Check the shares, then save.");
    fireEvent.click(within(p).getByRole("button", { name: "Save budget" }));
    await waitFor(() => expect(save).toHaveBeenCalledTimes(1));
    expect(save.mock.calls[0][0].shares).toEqual({ samvision: 60, gyst: 40 });   // no "mfe" key left over
  });

  it("an app added during an edit is sent at 0%, so the shares name the whole roster", async () => {
    const { c, save, refresh } = await editAmountThenRefresh(withoutMfe, withZero);
    await refresh();
    const p = panel(c);
    expect(slider(c, "MFE").value).toBe("0");
    expect(status(p)).toBe("MFE was added. Check the shares, then save.");
    expect(p).not.toHaveTextContent(/paused|removed|rebalanced/i);
    fireEvent.click(within(p).getByRole("button", { name: "Save budget" }));
    await waitFor(() => expect(save).toHaveBeenCalledTimes(1));
    expect(save.mock.calls[0][0].shares).toEqual({ samvision: 60, gyst: 40, mfe: 0 });
  });

  it("the only app is paused and a new app arrives during an edit: the note names the new app at its real 100%", async () => {
    const one = WEEK({ apps: [APPS[0]], settings: { ...WEEK().settings!, shares: { samvision: 100 } } });
    const next = WEEK({ apps: [{ ...APPS[0], paused: true }, APPS[2]], settings: { ...WEEK().settings!, shares: { samvision: 0, mfe: 100 } }, changedAt: 1795400001 });
    const { c, refresh } = await editAmountThenRefresh(one, next);
    await refresh();
    expect(slider(c, "MFE").value).toBe("100");
    expect(status(panel(c))).toBe("MFE was added. SamVision was paused. Check the shares, then save.");
  });

  it("a 0% app paused during an edit is named, though no share moved", async () => {
    const { c, refresh } = await editAmountThenRefresh(withZero,
      WEEK({ apps: [APPS[0], APPS[1], { ...APPS[2], paused: true }], settings: { ...WEEK().settings!, shares: { samvision: 60, gyst: 40, mfe: 0 } }, changedAt: 1795400001 }));
    await refresh();
    expect(status(panel(c))).toBe("MFE was paused. Check the shares, then save.");
  });

  // Codex round 7 (answer 455): the note is redrawn from the current roster against the start, so an undone pause leaves
  // no "was paused" behind while the removal is still pending.
  it("remove, pause a 0% app, unpause it: only the removal is named", async () => {
    const roster = (apps: BudgetWeek["apps"], shares: Record<string, number>, changedAt: number) =>
      WEEK({ apps, settings: { ...WEEK().settings!, shares }, changedAt });
    const { c } = await editAmountThenRefresh(withZero, withZero);
    const step = async (w: BudgetWeek) => {
      vi.spyOn(app.api, "usage").mockResolvedValue(USAGE(w));
      await act(async () => { vi.advanceTimersByTime(60_000); });
      for (let i = 0; i < 4; i++) await act(async () => {});
    };
    await step(roster([APPS[1], APPS[2]], { gyst: 100, mfe: 0 }, 1795400001));
    expect(status(panel(c))).toBe("An app was removed. Check the shares, then save.");
    await step(roster([APPS[1], { ...APPS[2], paused: true }], { gyst: 100, mfe: 0 }, 1795400002));
    expect(status(panel(c))).toBe("An app was removed. MFE was paused. Check the shares, then save.");
    await step(roster([APPS[1], APPS[2]], { gyst: 100, mfe: 0 }, 1795400003));
    expect(status(panel(c))).toBe("An app was removed. Check the shares, then save.");
  });

  // Codex round 8 (answer 456): the two cases the undo test above did not pin.
  it("pause an active app, then unpause it: the note clears", async () => {
    const roster = (apps: BudgetWeek["apps"], shares: Record<string, number>, changedAt: number) =>
      WEEK({ apps, settings: { ...WEEK().settings!, shares }, changedAt });
    const { c } = await editAmountThenRefresh(withZero, withZero);
    const step = async (w: BudgetWeek) => {
      vi.spyOn(app.api, "usage").mockResolvedValue(USAGE(w));
      await act(async () => { vi.advanceTimersByTime(60_000); });
      for (let i = 0; i < 4; i++) await act(async () => {});
    };
    await step(roster([APPS[0], { ...APPS[1], paused: true }, APPS[2]], { samvision: 100, gyst: 0, mfe: 0 }, 1795400001));
    expect(status(panel(c))).toBe("GYST was paused. Check the shares, then save.");
    await step(roster([APPS[0], APPS[1], APPS[2]], { samvision: 60, gyst: 40, mfe: 0 }, 1795400002));
    expect(status(panel(c))).toBe("");
  });

  it("unpausing an app that started paused shows no note", async () => {
    const startPaused = WEEK({ apps: [APPS[0], APPS[1], { ...APPS[2], paused: true }], settings: { ...WEEK().settings!, shares: { samvision: 60, gyst: 40, mfe: 0 } } });
    const { c, refresh } = await editAmountThenRefresh(startPaused, WEEK({ ...withZero, changedAt: 1795400001 }));
    await refresh();
    expect(status(panel(c))).toBe("");
  });

  it("no roster change during an edit shows no note", async () => {
    const { c, refresh } = await editAmountThenRefresh(withZero, WEEK({ ...withZero, changedAt: 1795400001 }));
    await refresh();
    expect(status(panel(c))).toBe("");
  });

  // Codex round 6: the first draft is reused after a hand edit, so the note may only name roster changes, never a share.
  it("remove, hand edit, remove: both removals are named and no share is claimed", async () => {
    const { c, refresh } = await editAmountThenRefresh(withZero,
      WEEK({ apps: [APPS[1], APPS[2]], settings: { ...WEEK().settings!, shares: { gyst: 100, mfe: 0 } }, changedAt: 1795400001 }));
    await refresh();
    expect(status(panel(c))).toBe("An app was removed. Check the shares, then save.");
    fireEvent.change(slider(c, "MFE"), { target: { value: "100" } });
    expect(slider(c, "GYST").value).toBe("0");
    vi.spyOn(app.api, "usage").mockResolvedValue(USAGE(WEEK({ apps: [APPS[2]], settings: { ...WEEK().settings!, shares: { mfe: 100 } }, changedAt: 1795400002 })));
    await act(async () => { vi.advanceTimersByTime(60_000); });
    for (let i = 0; i < 4; i++) await act(async () => {});
    expect(status(panel(c))).toBe("An app was removed. An app was removed. Check the shares, then save.");
  });

  it("every app paused during an edit: the note says no app is active and does not ask to save", async () => {
    const one = WEEK({ apps: [APPS[0]], settings: { ...WEEK().settings!, shares: { samvision: 100 } } });
    const next = WEEK({ apps: [{ ...APPS[0], paused: true }], settings: { ...WEEK().settings!, shares: { samvision: 0 } }, changedAt: 1795400001 });
    const { c, refresh } = await editAmountThenRefresh(one, next);
    await refresh();
    expect(status(panel(c))).toBe("SamVision was paused. No app is active.");
    expect(within(panel(c)).getByRole("button", { name: "Save budget" })).toBeDisabled();   // nothing to save with no active app
  });

  it("a Save waiting for Developer Unlock sends the shares of the moment it is finally sent", async () => {
    const { c, save, refresh } = await editAmountThenRefresh(withZero, withoutMfe, false);
    const p = panel(c);
    fireEvent.click(within(p).getByRole("button", { name: "Save budget" }));          // locked: the dialog opens, nothing sent
    await act(async () => {});
    expect(save).not.toHaveBeenCalled();
    await refresh();                                                                  // the roster changes while it is open
    vi.spyOn(app.api, "unlock").mockResolvedValue({ ok: true, session: "dev-session", expiresIn: 3600 });
    fireEvent.change(screen.getByLabelText("Developer token"), { target: { value: "made-up-token" } });
    fireEvent.click(screen.getByRole("button", { name: "Unlock and continue" }));
    await waitFor(() => expect(save).toHaveBeenCalledTimes(1));
    expect(save.mock.calls[0][0].shares).toEqual({ samvision: 60, gyst: 40 });         // not the shares captured at click time
  });

  it("an edit in HQ keeps a token limit that was set through the API", async () => {
    load();
    developer.set({ active: true, expiresAt: Date.now() + 3600_000, error: null });
    const limited = WEEK({ settings: { ...WEEK().settings!, weekTokens: 5_000_000 } });     // ccd answers with the saved limit
    const save = vi.spyOn(app.api, "saveBudgetWeek").mockResolvedValue(limited);
    const c = await show(limited);
    const p = panel(c);
    fireEvent.change(within(p).getByLabelText("Weekly amount (US dollars, estimate)"), { target: { value: "120.50" } });
    fireEvent.click(within(p).getByRole("button", { name: "Save budget" }));
    await waitFor(() => expect(save).toHaveBeenCalledTimes(1));
    expect(save.mock.calls[0][0].weekTokens).toBe(5_000_000);
    fireEvent.change(slider(c, "SamVision"), { target: { value: "60" } });          // a slider edit keeps it too
    fireEvent.click(within(p).getByRole("button", { name: "Save budget" }));
    await waitFor(() => expect(save).toHaveBeenCalledTimes(2));
    expect(save.mock.calls[1][0].weekTokens).toBe(5_000_000);
  });

  it("a bad amount blocks the save, and a refusal from ccd is shown", async () => {
    load();
    developer.set({ active: true, expiresAt: Date.now() + 3600_000, error: null });
    const save = vi.spyOn(app.api, "saveBudgetWeek").mockRejectedValue(new ApiError(400, "shares must add up to 100, not 99"));
    const c = await show(WEEK());
    const p = panel(c);
    const amount = within(p).getByLabelText("Weekly amount (US dollars, estimate)");
    fireEvent.change(amount, { target: { value: "12.345" } });
    expect(p).toHaveTextContent("Enter dollars and cents");
    expect(within(p).getByRole("button", { name: "Save budget" })).toBeDisabled();
    fireEvent.change(amount, { target: { value: "99" } });
    fireEvent.click(within(p).getByRole("button", { name: "Save budget" }));
    await waitFor(() => expect(p).toHaveTextContent("shares must add up to 100, not 99"));
    expect(save).toHaveBeenCalledTimes(1);
  });

  it("an older ccd with no budgetWeek shows no weekly panel and the page still works", async () => {
    load();
    vi.spyOn(app.api, "usage").mockResolvedValue({ ...USAGE(WEEK()), budgetWeek: undefined });
    vi.spyOn(app.api, "budgets").mockRejectedValue(new ApiError(404, "not found"));
    location.hash = "#/budgets";
    await loadHqFrame();
    const v = render(<App />);
    for (let i = 0; i < 4; i++) await act(async () => {});
    expect(within(v.container).queryByRole("region", { name: "Weekly budget" })).toBeNull();
    expect(v.container.querySelector("#main .hq-budgets")).not.toBeNull();
  });
});
