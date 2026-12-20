// Live or not live, and the weekly release window (hq/release.tsx, Settings › Operating profiles; ccd's release
// store, flow contract §5). ccd says which projects are live and when live projects release; the page shows a
// label beside each project and lets Jay change either with Developer Unlock. An older ccd has no such route, and
// then nothing about it is shown.
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { vi } from "vitest";
import { App } from "../src/App";
import { app, initial } from "../src/store/app";
import { prefs } from "../src/lib/prefs";
import { loadHqFrame } from "../src/components/Shell";
import { developer, setDevSession } from "../src/api/developer";
import { ApiError } from "../src/api/client";
import { clock, cutText, dayText, refreshRelease, release, resetRelease, windowText } from "../src/hq/release";
import type { AutoDeployState, ReleaseState } from "../src/api/types";
import { ev, state, tasks } from "./helpers";

const TZ = "America/Winnipeg";
// The unix time at which a clock in `tz` reads this wall time. It is read from the machine's own time-zone data and
// never from a fixed offset: machines disagree about Winnipeg's offset in November 2026 (UTC-6 on one set of zone
// data, UTC-5 on another), and the page formats with the same data this reads.
function at(tz: string, year: number, month: number, day: number, hour: number, minute = 0): number {
  const want = Date.UTC(year, month - 1, day, hour, minute);
  const parts = new Intl.DateTimeFormat("en-US", { timeZone: tz, hourCycle: "h23", year: "numeric", month: "numeric",
    day: "numeric", hour: "numeric", minute: "numeric" }).formatToParts(new Date(want));
  const n = (type: string) => Number(parts.find((x) => x.type === type)?.value);
  return (2 * want - Date.UTC(n("year"), n("month") - 1, n("day"), n("hour"), n("minute"))) / 1000;
}
// Wednesday 18 November 2026 in Winnipeg: the window opens at 22:00 and the cut-off is noon.
const NEXT = at(TZ, 2026, 11, 18, 22);
const CUTOFF = at(TZ, 2026, 11, 18, 12);
const rel = (live: string[] = ["samvision"], window: Partial<ReleaseState["window"]> = {}, cutoff = CUTOFF): ReleaseState => ({
  window: { weekday: 3, time: "22:00", tz: TZ, next: NEXT, hours: 2, ...window }, cutoff,
  projects: Object.fromEntries(["samvision", "gyst", "mfe", "gauzemate", "commandcenter"].map((k) => [k, { live: live.includes(k) }])),
});

function load() {
  vi.useFakeTimers({ toFake: ["Date"], now: new Date("2026-11-14T09:30:00") });
  const t = tasks();
  app.store.set({ ...initial, auth: "ok", state: state(), stateAt: Date.now(), tickets: t.tickets, ticketsLoaded: true,
    taskProjects: t.projects, meta: t.meta });
}
const settle = async () => { for (let i = 0; i < 5; i++) await act(async () => {}); };
async function show(hash: string) {
  location.hash = hash;
  await loadHqFrame();
  render(<App />);
  await settle();
  return document.querySelector<HTMLElement>("#main")!;
}
const tags = (el: ParentNode) => [...el.querySelectorAll<HTMLElement>(".hq-live")].map((t) => t.textContent);
const card = (main: HTMLElement, name: string) => [...main.querySelectorAll<HTMLElement>("a.hq-proj")].find((a) => a.textContent!.includes(name))!;

beforeEach(() => {
  resetRelease();
  vi.stubGlobal("fetch", () => new Promise(() => {}));
  vi.spyOn(app, "boot").mockResolvedValue(undefined);
  developer.set({ active: false, expiresAt: null, error: null });
  prefs.patch({ ui: "hq", style: "professional" });
});
afterEach(() => { cleanup(); resetRelease(); vi.useRealTimers(); vi.unstubAllGlobals(); vi.restoreAllMocks(); prefs.patch({ ui: "classic", style: "professional" }); });

describe("the words", () => {
  it("reads a 24-hour time as Jay says it", () => {
    expect(clock("22:00")).toBe("10 p.m.");
    expect(clock("09:30")).toBe("9:30 a.m.");
    expect(clock("00:00")).toBe("12 a.m.");
    expect(clock("12:05")).toBe("12:05 p.m.");
    expect(clock("25:00")).toBe("25:00");          // not a time: shown as ccd sent it
    expect(clock("soon")).toBe("soon");
  });

  it("names the window and the day in the window's own zone", () => {
    expect(windowText(rel().window)).toBe("Wednesday 10 p.m. Central");
    expect(windowText({ weekday: 5, time: "06:15", tz: "Europe/Paris", next: 0 })).toBe("Friday 6:15 a.m. Europe/Paris");
    expect(dayText(NEXT, TZ)).toBe("Wed, Nov 18");   // the 19th in UTC, still Wednesday in Winnipeg
    expect(dayText(NEXT, "Not/AZone")).toMatch(/2026/);              // an unknown zone still gives a date
  });

  it("says a cut-off's hour in the window's own zone: noon, or when a morning window opens", () => {
    expect(cutText(CUTOFF, TZ)).toBe("noon");
    expect(cutText(CUTOFF - 3 * 3600, TZ)).toBe("9 a.m.");
    expect(cutText(CUTOFF - 3.5 * 3600, TZ)).toBe("8:30 a.m.");
    expect(cutText(CUTOFF, "Not/AZone")).toBe("the cut-off");
  });
});

describe("reading ccd's release state", () => {
  it("an older ccd (404) is not asked again, and shows nothing", async () => {
    const get = vi.spyOn(app.api, "release").mockRejectedValue(new ApiError(404, "not found"));
    load();
    const main = await show("#/dashboard");
    expect(release.get().state).toBe("none");
    expect(tags(main)).toEqual([]);
    act(() => app.store.set((d) => ({ ...d, activity: [ev(900, "release.live"), ...d.activity] })));
    await settle();
    expect(get).toHaveBeenCalledTimes(1);
  });

  it("a failed first read is tried again by the next screen; a failed refresh keeps what is showing", async () => {
    const get = vi.spyOn(app.api, "release").mockRejectedValueOnce(new ApiError(0, "ccd unreachable")).mockResolvedValue(rel());
    await refreshRelease();
    expect(release.get()).toMatchObject({ state: "error", error: "ccd unreachable", data: null });
    load();
    const main = await show("#/dashboard");
    expect(release.get().state).toBe("ok");
    expect(tags(card(main, "SamVision"))).toEqual(["Live"]);

    get.mockRejectedValueOnce(new ApiError(500, "boom"));
    await act(async () => { await refreshRelease(); });
    expect(release.get().state).toBe("ok");
    expect(tags(card(main, "SamVision"))).toEqual(["Live"]);
  });

  it("reads again when ccd says the switch or the window changed", async () => {
    const get = vi.spyOn(app.api, "release").mockResolvedValue(rel([]));
    load();
    const main = await show("#/dashboard");
    expect(tags(card(main, "GYST"))).toEqual(["Not live"]);
    get.mockResolvedValue(rel(["gyst"]));
    act(() => app.store.set((d) => ({ ...d, activity: [ev(901, "release.live", { project: "gyst" }), ...d.activity] })));
    await settle();
    expect(get).toHaveBeenCalledTimes(2);
    expect(tags(card(main, "GYST"))).toEqual(["Live"]);
    act(() => app.store.set((d) => ({ ...d, activity: [ev(902, "task.updated"), ...d.activity] })));   // any other event: no read
    await settle();
    expect(get).toHaveBeenCalledTimes(2);
  });
});

describe("My Office", () => {
  it("labels each project Live or Not live, and says when a live one releases", async () => {
    vi.spyOn(app.api, "release").mockResolvedValue(rel(["samvision"]));
    load();
    const main = await show("#/dashboard");
    expect(tags(card(main, "SamVision"))).toEqual(["Live"]);
    expect(tags(card(main, "GauzeMate"))).toEqual(["Not live"]);
    const live = card(main, "SamVision").querySelector<HTMLElement>(".hq-live")!;
    expect(live.title).toBe("Live. Changes go out together in the weekly release: Wednesday 10 p.m. Central. Next: Wed, Nov 18.");
    expect(card(main, "GauzeMate").querySelector<HTMLElement>(".hq-live")!.title).toMatch(/^Not live\. No release window/);
  });

  it("shows no label for a project ccd does not list", async () => {
    const r = rel(["samvision"]);
    delete r.projects.mfe;
    vi.spyOn(app.api, "release").mockResolvedValue(r);
    load();
    const main = await show("#/dashboard");
    expect(tags(card(main, "MFE"))).toEqual([]);
    expect(tags(card(main, "SamVision"))).toEqual(["Live"]);
  });
});

describe("Teams", () => {
  it("says Live or Not live after each project's name, in Seats and in List", async () => {
    vi.spyOn(app.api, "release").mockResolvedValue(rel(["samvision"]));
    load();
    const main = await show("#/agents");
    const panel = (name: string) => within(main).getByRole("region", { name: new RegExp(`^${name}`) });
    for (const view of ["Seats", "List"]) {
      fireEvent.click(within(main).getByRole("button", { name: view }));
      await settle();
      expect(tags(panel("SamVision")), view).toEqual(["Live"]);
      expect(tags(panel("GYST")), view).toEqual(["Not live"]);
      // In the heading, straight after the name, so the panel is still found by its project's name.
      expect(panel("SamVision").querySelector("h3")!.textContent, view).toMatch(/^\s*SamVision\s*Live/);
    }
  });

  it("shows no label on an older ccd", async () => {
    vi.spyOn(app.api, "release").mockRejectedValue(new ApiError(404, "not found"));
    load();
    const main = await show("#/agents");
    expect(tags(main)).toEqual([]);
  });
});

describe("Settings › Operating profiles", () => {
  const group = (main: HTMLElement) => main.querySelector<HTMLElement>("#set-release");
  const row = (main: HTMLElement, name: string) => [...group(main)!.querySelectorAll<HTMLElement>(".hq-set-row")].find((r) => r.textContent!.startsWith(name))!;
  const unlock = () => act(() => developer.set({ active: true, expiresAt: Date.now() / 1000 + 3600, error: null }));

  it("is not there on an older ccd", async () => {
    vi.spyOn(app.api, "release").mockRejectedValue(new ApiError(404, "not found"));
    load();
    const main = await show("#/settings?tab=profiles");
    expect(group(main)).toBeNull();
  });

  it("lists every project with its switch, and the window in words", async () => {
    vi.spyOn(app.api, "release").mockResolvedValue(rel(["samvision"]));
    load();
    const main = await show("#/settings?tab=profiles");
    expect(within(group(main)!).getByRole("heading", { name: "Live projects and release day" })).toBeInTheDocument();
    expect(within(row(main, "SamVision")).getByRole("button", { name: "Live" })).toHaveAttribute("aria-pressed", "true");
    expect(within(row(main, "GYST")).getByRole("button", { name: "Not live" })).toHaveAttribute("aria-pressed", "true");
    expect(row(main, "SamVision")).toHaveTextContent("Changes wait for the weekly release.");
    // A project with tickets and no entry in ccd's projects config still shows its name, not its key.
    expect(row(main, "Command Center")).toHaveTextContent("Changes can go out as soon as they are merged.");
    const day = row(main, "Release day");
    expect(day).toHaveTextContent("Wednesday 10 p.m. Central.");
    expect(within(day).getByRole("button", { name: "Wed" })).toHaveAttribute("aria-pressed", "true");
    const time = row(main, "Release time");
    expect(time).toHaveTextContent("Next release: 10 p.m. on Wed, Nov 18. A change merged by noon on Wed, Nov 18 is in it.");
    expect(within(time).getByLabelText("Release time")).toHaveValue("22:00");
  });

  it("after noon on release day, says the cut-off has passed and when a change merged now goes out", async () => {
    // ccd sends the cut-off still ahead: past noon on release day that is next week's, while tonight's window is
    // still the next one.
    vi.spyOn(app.api, "release").mockResolvedValue(rel(["samvision"], {}, CUTOFF + 7 * 86400));
    load();
    vi.setSystemTime(new Date((CUTOFF + 3600) * 1000));
    const main = await show("#/settings?tab=profiles");
    expect(row(main, "Release time")).toHaveTextContent(
      "Next release: 10 p.m. on Wed, Nov 18. Its cut-off has passed: a change merged now goes out on Wed, Nov 25.");
    expect(group(main)).toHaveTextContent("A change merged before noon on release day goes out in that day's release; a later one waits a week.");
  });

  it("a release that opens before noon cuts off when it opens, and the page says that hour", async () => {
    // ccd: the cut-off is noon, or the window's start when that is earlier (9 a.m. here).
    const OPENS = CUTOFF - 3 * 3600;
    const api = vi.spyOn(app.api, "release").mockResolvedValue(rel(["samvision"], { time: "09:00", next: OPENS }, OPENS));
    load();
    let main = await show("#/settings?tab=profiles");
    expect(row(main, "Release time")).toHaveTextContent("Next release: 9 a.m. on Wed, Nov 18. A change merged by 9 a.m. on Wed, Nov 18 is in it.");
    expect(group(main)).toHaveTextContent("A change merged before the release opens on release day goes out in that day's release; a later one waits a week.");
    expect(group(main)).not.toHaveTextContent("noon");

    // While that release is open, the cut-off ahead is next week's.
    cleanup(); resetRelease();
    api.mockResolvedValue(rel(["samvision"], { time: "09:00", next: OPENS }, OPENS + 7 * 86400));
    main = await show("#/settings?tab=profiles");
    expect(row(main, "Release time")).toHaveTextContent("Next release: 9 a.m. on Wed, Nov 18. Its cut-off has passed: a change merged now goes out on Wed, Nov 25.");
  });

  it("locked: a press asks for Developer Unlock and sends nothing", async () => {
    vi.spyOn(app.api, "release").mockResolvedValue(rel([]));
    const setLive = vi.spyOn(app.api, "setLive");
    const asked = vi.fn();
    window.addEventListener("cc:dev-unlock", asked);
    try {
      load();
      const main = await show("#/settings?tab=profiles");
      expect(group(main)).toHaveTextContent("Changing these needs Developer Unlock.");
      fireEvent.click(within(row(main, "GYST")).getByRole("button", { name: "Live" }));
      await settle();
      expect(setLive).not.toHaveBeenCalled();
      expect(asked).toHaveBeenCalledTimes(1);
      expect(within(row(main, "GYST")).getByRole("button", { name: "Not live" })).toHaveAttribute("aria-pressed", "true");
    } finally { window.removeEventListener("cc:dev-unlock", asked); }
  });

  it("locked: what Jay pressed goes out once he has unlocked, without a second press; Cancel drops it", async () => {
    vi.spyOn(app.api, "release").mockResolvedValue(rel([]));
    vi.spyOn(app.api, "developerStatus").mockResolvedValue({ active: false, expiresIn: null, tokenFile: null });
    vi.spyOn(app.api, "unlock").mockResolvedValue({ ok: true, session: "s".repeat(43), expiresIn: 3600 });
    const setLive = vi.spyOn(app.api, "setLive").mockResolvedValue(rel(["gyst"]));
    const setWindow = vi.spyOn(app.api, "setReleaseWindow").mockResolvedValue(rel(["gyst"], { time: "21:30" }));
    try {
      load();
      const main = await show("#/settings?tab=profiles");
      const live = () => within(row(main, "GYST")).getByRole("button", { name: "Live" });

      fireEvent.click(live());
      await settle();
      fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
      await settle();

      fireEvent.click(live());
      await settle();
      expect(setLive).not.toHaveBeenCalled();
      fireEvent.change(screen.getByLabelText("Developer token"), { target: { value: "k".repeat(43) } });
      fireEvent.click(screen.getByRole("button", { name: "Unlock and continue" }));
      await waitFor(() => expect(setLive).toHaveBeenCalled());
      await settle();
      expect(setLive.mock.calls).toEqual([["gyst", true]]);     // once: the cancelled press is not sent with it
      expect(live()).toHaveAttribute("aria-pressed", "true");

      // The time box: locked, it goes back to ccd's time at once, and the typed time is sent after the unlock.
      act(() => setDevSession(null));
      const time = within(row(main, "Release time")).getByLabelText("Release time");
      fireEvent.change(time, { target: { value: "21:30" } });
      await act(async () => { fireEvent.blur(time); });
      expect(time).toHaveValue("22:00");
      expect(setWindow).not.toHaveBeenCalled();
      fireEvent.change(screen.getByLabelText("Developer token"), { target: { value: "k".repeat(43) } });
      fireEvent.click(screen.getByRole("button", { name: "Unlock and continue" }));
      await waitFor(() => expect(setWindow).toHaveBeenCalled());
      await settle();
      expect(setWindow.mock.calls).toEqual([[3, "21:30"]]);
      expect(time).toHaveValue("21:30");
    } finally { setDevSession(null); }
  });

  it("unlocked: makes a project live with one press, and shows ccd's answer everywhere", async () => {
    vi.spyOn(app.api, "release").mockResolvedValue(rel([]));
    const setLive = vi.spyOn(app.api, "setLive").mockResolvedValue(rel(["gyst"]));
    load();
    const main = await show("#/settings?tab=profiles");
    unlock();
    fireEvent.click(within(row(main, "GYST")).getByRole("button", { name: "Not live" }));   // already so: nothing sent
    fireEvent.click(within(row(main, "GYST")).getByRole("button", { name: "Live" }));
    await settle();
    expect(setLive).toHaveBeenCalledTimes(1);
    expect(setLive).toHaveBeenCalledWith("gyst", true);
    expect(within(row(main, "GYST")).getByRole("button", { name: "Live" })).toHaveAttribute("aria-pressed", "true");
    expect(release.get().data!.projects.gyst.live).toBe(true);
  });

  it("CC-128: the automatic deploy switch is on Command Center only, starts off, and sends one narrow change", async () => {
    const withAuto = (on: boolean, extra: Partial<AutoDeployState> = {}): ReleaseState => {
      const r = rel([]);
      r.projects.commandcenter = { live: false, autoDeploy: { on, auditId: on ? 7 : null, invalid: null, available: true, ...extra } };
      return r;
    };
    vi.spyOn(app.api, "release").mockResolvedValue(withAuto(false));
    const set = vi.spyOn(app.api, "setAutoDeploy").mockResolvedValue(withAuto(true));
    load();
    const main = await show("#/settings?tab=profiles");
    const r = row(main, "Automatic deploy records");
    expect(r).toHaveTextContent("Off.");
    expect(r).toHaveTextContent("deploys nothing");
    expect([...group(main)!.querySelectorAll(".hq-set-row")].filter((x) => x.textContent!.startsWith("Automatic deploy"))).toHaveLength(1);
    unlock();
    fireEvent.click(within(r).getByRole("button", { name: "Off" }));                 // already so: nothing sent
    expect(set).not.toHaveBeenCalled();
    fireEvent.click(within(r).getByRole("button", { name: "On" }));
    await settle();
    expect(set.mock.calls).toEqual([["commandcenter", true]]);
    expect(within(row(main, "Automatic deploy records")).getByRole("button", { name: "On" })).toHaveAttribute("aria-pressed", "true");
  });

  it("CC-128: a record that is not valid shows as off and cannot be pressed on blindly; no developer gate disables it", async () => {
    const r = rel([]);
    r.projects.commandcenter = { live: false, autoDeploy: { on: false, auditId: null, invalid: "the audit chain is broken", available: true } };
    vi.spyOn(app.api, "release").mockResolvedValue(r);
    load();
    const main = await show("#/settings?tab=profiles");
    expect(row(main, "Automatic deploy records")).toHaveTextContent("the stored record is not valid (the audit chain is broken)");
    cleanup(); resetRelease();
    r.projects.commandcenter.autoDeploy = { on: false, auditId: null, invalid: null, available: false };
    const main2 = await show("#/settings?tab=profiles");
    expect(within(row(main2, "Automatic deploy records")).getByRole("button", { name: "On" })).toBeDisabled();
  });

  it("CC-139: a signature-mismatch record says it may be a rotation or forged, never safe, and On still presses once", async () => {
    const mk = (on: boolean, extra: Partial<AutoDeployState>): ReleaseState => {
      const r = rel([]);
      r.projects.commandcenter = { live: false, autoDeploy: { on, auditId: on ? 9 : null, invalid: null, available: true, ...extra } };
      return r;
    };
    vi.spyOn(app.api, "release").mockResolvedValue(mk(false, { invalid: "audit row 3 has a wrong signature and link", reason: "signature-mismatch" }));
    const set = vi.spyOn(app.api, "setAutoDeploy").mockResolvedValue(mk(true, { reason: null }));
    load();
    const main = await show("#/settings?tab=profiles");
    const r = row(main, "Automatic deploy records");
    expect(r).toHaveTextContent("wrong signature and link");
    expect(r).toHaveTextContent("or forged");
    expect(r).toHaveTextContent("If you did not rotate");
    expect(r.textContent).not.toMatch(/safe/i);
    unlock();
    const on = within(r).getByRole("button", { name: "On" });
    expect(on).toBeEnabled();
    fireEvent.click(on);
    await settle();
    expect(set.mock.calls).toEqual([["commandcenter", true]]);
    const after = row(main, "Automatic deploy records");
    expect(within(after).getByRole("button", { name: "On" })).toHaveAttribute("aria-pressed", "true");
    expect(after.textContent).not.toContain("cannot be verified");
  });

  it("CC-139: an invalid record with no reason keeps the old hint, and a body without reason is treated as none", async () => {
    const r = rel([]);
    r.projects.commandcenter = { live: false, autoDeploy: { on: false, auditId: null, invalid: "audit row 2 is out of order", available: true } };
    vi.spyOn(app.api, "release").mockResolvedValue(r);
    load();
    const main = await show("#/settings?tab=profiles");
    expect(row(main, "Automatic deploy records")).toHaveTextContent("the stored record is not valid (audit row 2 is out of order)");
    expect(row(main, "Automatic deploy records").textContent).not.toContain("cannot be verified");
  });

  it("CC-128: an older ccd or another project shows no automatic deploy row", async () => {
    vi.spyOn(app.api, "release").mockResolvedValue(rel(["gyst"]));
    load();
    const main = await show("#/settings?tab=profiles");
    expect(group(main)!.textContent).not.toContain("Automatic deploy");
  });

  it("a refusal is shown in ccd's words and nothing changes", async () => {
    vi.spyOn(app.api, "release").mockResolvedValue(rel([]));
    vi.spyOn(app.api, "setLive").mockRejectedValue(new ApiError(403, "only Jay can change the release settings"));
    load();
    const main = await show("#/settings?tab=profiles");
    unlock();
    fireEvent.click(within(row(main, "MFE")).getByRole("button", { name: "Live" }));
    await settle();
    expect(within(group(main)!).getByRole("alert")).toHaveTextContent("only Jay can change the release settings");
    expect(within(row(main, "MFE")).getByRole("button", { name: "Not live" })).toHaveAttribute("aria-pressed", "true");
  });

  it("changes the release day and time, each keeping the other", async () => {
    vi.spyOn(app.api, "release").mockResolvedValue(rel());
    const setWindow = vi.spyOn(app.api, "setReleaseWindow")
      .mockResolvedValueOnce(rel(["samvision"], { weekday: 4 }))
      .mockResolvedValueOnce(rel(["samvision"], { weekday: 4, time: "21:30" }));
    load();
    const main = await show("#/settings?tab=profiles");
    unlock();
    fireEvent.click(within(row(main, "Release day")).getByRole("button", { name: "Thu" }));
    await settle();
    expect(setWindow).toHaveBeenLastCalledWith(4, "22:00");
    expect(row(main, "Release day")).toHaveTextContent("Thursday 10 p.m. Central");
    const time = within(row(main, "Release time")).getByLabelText("Release time");
    fireEvent.change(time, { target: { value: "21:30" } });
    fireEvent.blur(time);
    await settle();
    expect(setWindow).toHaveBeenLastCalledWith(4, "21:30");
    expect(row(main, "Release day")).toHaveTextContent("Thursday 9:30 p.m. Central");
  });
});
