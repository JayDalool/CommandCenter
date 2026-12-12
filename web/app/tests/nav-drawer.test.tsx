// CC-135: Classic's navigation drawer. Whether it is visible is CSS (phone.css, checked in a browser by
// e2e/classic-phone.spec.ts); this pins the state: open and close, Escape yielding to dialogs, no button under HQ.
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { vi } from "vitest";
import { App } from "../src/App";
import { app, initial } from "../src/store/app";
import { prefs } from "../src/lib/prefs";
import { loadHqFrame } from "../src/components/Shell";
import { state, tasks } from "./helpers";

function load() {
  vi.useFakeTimers({ toFake: ["Date"], now: new Date("2026-10-27T15:00:00Z") });
  const t = tasks();
  app.store.set({ ...initial, auth: "ok", state: state(), stateAt: Date.now(), tickets: t.tickets, ticketsLoaded: true,
    taskProjects: t.projects, meta: t.meta });
}
async function show(hash: string) {
  location.hash = hash;
  render(<App />);
  for (let i = 0; i < 3; i++) await act(async () => {});
}
const btn = () => screen.getAllByRole("button", { name: /^(Open|Close) navigation$/ })[0];
const shell = () => document.querySelector(".shell")!;

beforeEach(() => {
  vi.stubGlobal("fetch", () => new Promise(() => {}));
  vi.spyOn(app, "boot").mockResolvedValue(undefined);
  prefs.patch({ ui: "classic", wsFocus: false });
});
afterEach(() => { cleanup(); vi.useRealTimers(); vi.unstubAllGlobals(); vi.restoreAllMocks(); prefs.patch({ ui: "classic", wsFocus: false }); });

describe("Classic navigation drawer", () => {
  it("opens from the button, closes on Escape and on a route change, and focus returns to the button", async () => {
    load();
    await show("#/needs");
    const b = btn();
    expect(b).toHaveAttribute("aria-expanded", "false");
    expect(b).toHaveAttribute("aria-controls", "classic-rail");
    expect(document.getElementById("classic-rail")).not.toBeNull();
    fireEvent.click(b);
    expect(shell().classList.contains("is-nav-open")).toBe(true);
    expect(b).toHaveAttribute("aria-expanded", "true");
    expect(document.activeElement).toBe(document.querySelector("#classic-rail .nav a"));
    fireEvent.keyDown(window, { key: "Escape" });
    expect(shell().classList.contains("is-nav-open")).toBe(false);
    expect(document.activeElement).toBe(b);
    fireEvent.click(b);
    await act(async () => { location.hash = "#/tasks"; });
    await act(async () => {});
    expect(shell().classList.contains("is-nav-open")).toBe(false);
  });

  it("Escape leaves the drawer open while a dialog is open", async () => {
    load();
    await show("#/needs");
    fireEvent.click(btn());
    await act(async () => { window.dispatchEvent(new Event("cc:new-task")); });
    expect(screen.getByRole("dialog", { name: /new task/i })).toBeTruthy();
    fireEvent.keyDown(window, { key: "Escape" });
    expect(shell().classList.contains("is-nav-open")).toBe(true);
  });

  it("the veil closes it", async () => {
    load();
    await show("#/needs");
    fireEvent.click(btn());
    fireEvent.click(document.querySelector(".nav-veil")!);
    expect(shell().classList.contains("is-nav-open")).toBe(false);
  });

  it("renders no button under the HQ preview, including the Classic Dashboard inside its frame", async () => {
    load();
    prefs.patch({ ui: "hq" });
    await loadHqFrame();
    await show("#/dashboard");
    expect(screen.queryByRole("button", { name: /^(Open|Close) navigation$/ })).toBeNull();
    expect(document.querySelector("[data-nav-button]")).toBeNull();
  });
});
