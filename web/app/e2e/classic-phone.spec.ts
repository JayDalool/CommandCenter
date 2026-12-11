// CC-135: Classic on a phone (390x844). The rail is a drawer behind "Open navigation", and the Dashboard, Needs You, a
// ticket page, its gate card and the criteria editor fit the width with no sideways scroll. Classic only: the HQ side
// is e2e/hq-phone.spec.ts. At 1280 the button is hidden and the rail is where it always was.
import type { Page } from "@playwright/test";
import { test, expect, open, problems } from "./fixture";

test.use({ ui: "classic" });

const LONG = "Make Classic usable at phone width, and Classic only, with the rail as a drawer behind a Menu button and "
  + "every screen fitting 390px without a sideways scroll, whatever the length of this one unbroken summary line runs to";
const work = () => ({ key: "SV-056", status: "BLOCKED", stage: "PLAN", stages: [], plan: { summary: LONG, approach: "x" },
  planState: "proposed", policy: { plan: "auto", planReasons: [], merge: "owner", ui: false, deploy: false },
  gate: "plan", gateReason: "Jay approves the plan before any code is written", confirmed: [], branch: null, worktree: null, prs: [],
  roles: {}, review: { verdict: null, head: null, cycles: 0 }, verification: null, merge: null,
  handoff: { done: "d", next: "A long next step that must wrap inside the phone and not run off the right edge of it" },
  blocked: { stage: "PLAN", reason: "waiting" }, findings: [], size: "standard", requirements: [],
  criteria: [{ id: "c1", text: "Classic sidebar nav", state: "open", by: null, at: null, head: null }],
  flow: { size: "standard", stage: "investigate", stages: [], route: [] } });
const routed = (page: Page) => page.route("**/api/tasks/SV-056/work", (r) => r.fulfill({ json: work() }));

const fits = (page: Page) => page.evaluate(() => {
  const w = window.innerWidth, main = document.getElementById("main")!;
  const out = [...main.querySelectorAll<HTMLElement>("*")].filter((e) => e.getBoundingClientRect().width > 0
    && e.getBoundingClientRect().right > w + 0.5 && getComputedStyle(e).position !== "fixed").map((e) => `${e.tagName}.${e.className} ${e.textContent?.slice(0, 30)} ${Math.round(e.getBoundingClientRect().right)}`);
  return { page: document.documentElement.scrollWidth <= w, main: main.scrollWidth <= main.clientWidth, x: main.getBoundingClientRect().x,
    width: main.getBoundingClientRect().width, out };
});

test.describe("390px", () => {
  test.beforeEach(async ({ page }) => { await page.setViewportSize({ width: 390, height: 844 }); });

  test("c1: the rail is a drawer; Needs You closes it, Escape closes it, focus goes back to the button", async ({ page, watch }) => {
    for (const r of ["dashboard", "needs", "tasks/SV-056"]) {
      await open(page, r);
      await expect(page.locator(".rail")).toBeHidden();
      const f = await fits(page);
      expect([f.x, f.width]).toEqual([0, 390]);
    }
    await open(page, "dashboard");
    const btn = page.getByRole("button", { name: "Open navigation" });
    await btn.click();
    const nav = page.getByRole("navigation", { name: "Screens" });
    for (const n of ["Dashboard", "Needs You", "Workspace", "Task Manager"]) await expect(nav.getByRole("link", { name: new RegExp(n) })).toBeVisible();
    await nav.getByRole("link", { name: /Needs You/ }).click();
    await expect(page).toHaveURL(/#\/needs$/);
    await expect(page.locator(".rail")).toBeHidden();
    await page.getByRole("button", { name: "Open navigation" }).click();
    await expect(page.locator(".rail")).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(page.locator(".rail")).toBeHidden();
    await expect(page.getByRole("button", { name: "Open navigation" })).toBeFocused();
    expect(await problems(page, watch)).toEqual([]);
  });

  test("c1: Escape closes a dialog first and the drawer second", async ({ page }) => {
    await open(page, "needs");
    await page.getByRole("button", { name: "Open navigation" }).click();
    await page.keyboard.press("Control+k");
    const palette = page.getByRole("dialog", { name: "Command palette" });
    await expect(palette).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(palette).toHaveCount(0);
    await expect(page.locator(".rail")).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(page.locator(".rail")).toBeHidden();
  });

  test("CC-137: modal navigation keeps focus and Escape leaves the ticket open", async ({ page }) => {
    await open(page, "tasks/SV-056");
    await page.getByRole("button", { name: "Open navigation" }).click();
    const drawer = page.getByRole("dialog", { name: "Navigation", exact: true });
    const close = drawer.getByRole("button", { name: "Close navigation" });
    const commands = drawer.getByRole("button", { name: /Commands/ });
    await expect(drawer).toHaveAttribute("aria-modal", "true");
    await expect(drawer.getByRole("link", { name: /Dashboard/ })).toBeFocused();
    await expect(page.locator(".shell > .main")).toHaveAttribute("inert", "");
    await close.focus();
    await page.keyboard.press("Shift+Tab");
    await expect(commands).toBeFocused();
    await page.keyboard.press("Tab");
    await expect(close).toBeFocused();
    const escaped = await page.locator("#main").evaluate((main) => {
      main.focus();
      return document.activeElement === main;
    });
    expect(escaped).toBe(false);

    await page.keyboard.press("Escape");
    await expect(drawer).toHaveCount(0);
    await expect(page).toHaveURL(/#\/tasks\/SV-056$/);
    await expect(page.getByRole("button", { name: "Open navigation" })).toBeFocused();
    await expect(page.locator(".shell > .main")).not.toHaveAttribute("inert", "");
  });

  test("c2: Needs You shows every item in full", async ({ page }) => {
    await open(page, "needs");
    const f = await fits(page);
    expect(f.page && f.main).toBe(true);
    const bad = await page.evaluate(() => [...document.querySelectorAll<HTMLElement>(".ny-text")]
      .filter((e) => e.scrollWidth > e.clientWidth || e.getBoundingClientRect().right > 390).length);
    expect(bad).toBe(0);
    const off = await page.evaluate(() => [...document.querySelectorAll<HTMLElement>(".ny-act")].filter((e) => e.getBoundingClientRect().right > 390).length);
    expect(off).toBe(0);
  });

  test("c3: the ticket page, with a long plan and a gate, fits", async ({ page }) => {
    await routed(page);
    await open(page, "tasks/SV-056");
    await expect(page.getByText("Classic sidebar nav")).toBeVisible();
    const f = await fits(page);
    expect(f.out).toEqual([]);
    expect(f.page && f.main).toBe(true);
    const body = await page.evaluate(() => { const b = document.querySelector<HTMLElement>(".td-body")!; return b.scrollWidth <= b.clientWidth; });
    expect(body).toBe(true);
  });

  test("c4: the criteria editor and the gate buttons are inside the viewport", async ({ page }) => {
    await routed(page);
    await open(page, "tasks/SV-056");
    await page.getByRole("region", { name: "Acceptance criteria" }).getByRole("button", { name: "Edit" }).click();
    const off = await page.evaluate(() => [...document.querySelectorAll<HTMLElement>("#main input, #main select, #main button")]
      .filter((e) => e.getBoundingClientRect().width > 0 && e.getBoundingClientRect().right > 390.5).map((e) => e.outerHTML.slice(0, 60)));
    expect(off).toEqual([]);
    const f = await fits(page);
    expect(f.page && f.main).toBe(true);
  });

  test("CC-136: Task Manager fits and shows full titles", async ({ page }) => {
    await open(page, "tasks");
    const table = page.locator('.tasks-list table[aria-label="Tasks"]');
    await expect(table.locator("tbody tr").first()).toBeVisible();
    const title = table.locator("tbody td.is-title .t").first();
    await title.evaluate((element, text) => { element.textContent = text; }, LONG + " " + "longidentifier".repeat(12));
    const overflow = await page.locator(".tasks").evaluate((tasks) =>
      [tasks, ...tasks.querySelectorAll(".tasks-bar, .filters, .tasks-list, .tbl, td, td .t")]
        .filter((el) => el.scrollWidth > el.clientWidth + 1 || (el.matches("td .t") && el.scrollHeight > el.clientHeight + 1))
        .map((el) => el.className));
    expect(overflow).toEqual([]);
    const f = await fits(page);
    expect(f.page && f.main).toBe(true);
  });

  test("the Dashboard fits, with the button in its header", async ({ page }) => {
    await open(page, "dashboard");
    const f = await fits(page);
    expect(f.page && f.main).toBe(true);
    await expect(page.locator(".dash-top").getByRole("button", { name: "Open navigation" })).toBeVisible();
  });
});

test("c5: at 1280 the button is hidden and the rail stays", async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 800 });
  for (const r of ["dashboard", "needs", "tasks", "tasks/SV-056"]) {
    await open(page, r);
    await expect(page.getByRole("button", { name: "Open navigation" })).toBeHidden();
    await expect(page.locator(".rail")).toBeVisible();
  }
});

test("CC-137: desktop Escape still closes the ticket", async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 800 });
  await open(page, "tasks/SV-056");
  await expect(page.locator(".rail")).toBeVisible();
  await expect(page.getByRole("dialog", { name: "Navigation", exact: true })).toHaveCount(0);
  await page.keyboard.press("Escape");
  await expect(page).toHaveURL(/#\/tasks$/);
});
