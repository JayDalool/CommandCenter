// CC-135: Classic on a phone (390x844). The rail is a drawer behind "Open navigation", and the Dashboard, Needs You, a
// ticket page, its gate card and the criteria editor fit the width with no sideways scroll. Classic only: the HQ side
// is e2e/hq-phone.spec.ts. At 1280 the button is hidden and the rail is where it always was.
import type { Page } from "@playwright/test";
import { test, expect, open, problems } from "./fixture";
import { SHOWS, isBare } from "./routes";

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

// CC-141: the heading must show whole, never "Ta…", and the top bar must keep every control inside the viewport.
const heading = (page: Page) => page.evaluate(() => {
  const t = document.querySelector<HTMLElement>(".page-title")!, top = document.querySelector<HTMLElement>(".top")!;
  const controls = [...document.querySelectorAll<HTMLElement>(".top-right > *")].map((e) => e.getBoundingClientRect());
  return { text: t.textContent, clipped: t.scrollWidth > t.clientWidth, top: Math.round(top.getBoundingClientRect().height),
    controlsInside: controls.every((b) => b.left >= 0 && b.right <= innerWidth + 0.5) };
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

  test("CC-141: the Task Manager heading shows in full, with the top bar's controls still inside", async ({ page }) => {
    await open(page, "tasks");
    const h = await heading(page);
    expect(h).toMatchObject({ text: "Task Manager", clipped: false, controlsInside: true });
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

  // CC-136 review: the taller phone rows let the hidden .sr labels (position:absolute) escape the unpositioned
  // scrolling list, so the page grew to 2712px and the last task sat off screen. The list must scroll, not the page.
  for (const width of [390, 375]) {
    test(`CC-136: all 17 tasks are reachable by scrolling the list at ${width}px, and the page does not scroll`, async ({ page }) => {
      await page.setViewportSize({ width, height: 844 });
      await open(page, "tasks");
      const rows = page.locator('.tasks-list table[aria-label="Tasks"] tbody tr');
      await expect(rows).toHaveCount(17);
      const doc = await page.evaluate(() => ({ sh: document.documentElement.scrollHeight, h: window.innerHeight }));
      expect(doc.sh).toBeLessThanOrEqual(doc.h);
      const list = page.locator(".tasks-list");
      const box = await list.boundingBox();
      await page.mouse.move(box!.x + box!.width / 2, box!.y + box!.height / 2);
      for (let i = 0; i < 30; i++) await page.mouse.wheel(0, 400);
      await expect.poll(async () => list.evaluate((e) => e.scrollTop + e.clientHeight >= e.scrollHeight - 1)).toBe(true);
      const last = rows.last();
      await expect(last).toContainText("SV-014");
      const r = await last.evaluate((e) => { const b = e.getBoundingClientRect(); return { top: b.top, bottom: b.bottom }; });
      expect(r.top).toBeGreaterThanOrEqual(0);
      expect(r.bottom).toBeLessThanOrEqual(doc.h);
      expect(await page.evaluate(() => window.scrollY)).toBe(0);
    });
  }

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

// CC-142: the nine-column table was 1103px in a 1068px list at 1280. Every column and row stays; nothing is clipped.
test("CC-142: at 1280 the Task Manager table fits with every column and row in full", async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 800 });
  await open(page, "tasks");
  const table = page.locator('.tasks-list table[aria-label="Tasks"]');
  await expect(table.locator("tbody tr")).toHaveCount(17);
  await expect(table.locator("thead th")).toHaveCount(9);
  const m = await page.evaluate(() => {
    const list = document.querySelector<HTMLElement>(".tasks-list")!;
    const cells = [...list.querySelectorAll<HTMLElement>("td, td .t")];
    return { sideways: list.scrollWidth > list.clientWidth, page: document.documentElement.scrollWidth > innerWidth,
      clipped: cells.filter((e) => e.scrollWidth > e.clientWidth + 1 || e.scrollHeight > e.clientHeight + 1).length,
      hidden: [...list.querySelectorAll<HTMLElement>("th, td")].filter((e) => e.getBoundingClientRect().width === 0).length };
  });
  expect(m).toEqual({ sideways: false, page: false, clipped: 0, hidden: 0 });
});

test("CC-141: at 1280 the heading and the 48px top bar are as before", async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 800 });
  await open(page, "tasks");
  expect(await heading(page)).toMatchObject({ text: "Task Manager", clipped: false, top: 48, controlsInside: true });
});

test("CC-137: desktop Escape still closes the ticket", async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 800 });
  await open(page, "tasks/SV-056");
  await expect(page.locator(".rail")).toBeVisible();
  await expect(page.getByRole("dialog", { name: "Navigation", exact: true })).toHaveCount(0);
  await page.keyboard.press("Escape");
  await expect(page).toHaveURL(/#\/tasks$/);
});

// CC-155: a long top-bar title (a project name) ran 323px and pushed the controls off the right edge at 390 and 375.
// It must show whole, wrapped, with every control inside the screen; the short titles keep their one row; and at 1280
// the title keeps the single 48px row.
const LONG_TITLE = "Gauze Mate Customer Portal Redesign";
const MID_TITLE = "Customer Portal Redesign";
const TITLE_ROUTES = Object.keys(SHOWS).filter((r) => !isBare(r));
// Some screens (Dashboard, Workspace) draw their own header and no .page-title; those have no top-bar title to cut.
const titled = (page: Page) => page.locator(".top .page-title").count();
for (const width of [390, 375]) {
  test(`CC-155: the top-bar title is not cut off at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 844 });
    const cut: string[] = [];
    for (const r of TITLE_ROUTES) {
      await open(page, r);
      if (!(await titled(page))) continue;
      const h = await heading(page);
      if (h.clipped || !h.controlsInside || h.top > 67) cut.push(`${r}: ${h.text}`);
    }
    expect(cut).toEqual([]);
    await open(page, "tasks");
    await page.locator(".page-title").evaluate((e, t) => { e.textContent = t; }, LONG_TITLE);
    expect(await heading(page)).toMatchObject({ text: LONG_TITLE, clipped: false, controlsInside: true });
    expect((await fits(page)).page).toBe(true);
  });

  // CC-155 review 1: a 219 to 267px title left too little width, so the controls stacked four high and the Developer
  // control slid over the title. Controls must keep clear of the title's box.
  test(`CC-155: a mid-length title is not overlapped by a control at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 844 });
    await open(page, "tasks");
    await page.locator(".page-title").evaluate((e, t) => { e.textContent = t; }, MID_TITLE);
    const r = await page.evaluate(() => {
      const t = document.querySelector<HTMLElement>(".page-title")!.getBoundingClientRect();
      const overlaps = [...document.querySelectorAll<HTMLElement>(".top-right > *")].map((e) => e.getBoundingClientRect())
        .filter((b) => b.width > 0 && b.left < t.right - 0.5 && b.right > t.left + 0.5 && b.top < t.bottom - 0.5 && b.bottom > t.top + 0.5).length;
      return { overlaps, top: Math.round(document.querySelector<HTMLElement>(".top")!.getBoundingClientRect().height) };
    });
    expect(r.overlaps).toBe(0);
    // The controls may wrap to a second row but must not stack four high (the 91px bar was the failure's cap).
    expect(r.top).toBeLessThanOrEqual(91);
    expect(await heading(page)).toMatchObject({ text: MID_TITLE, clipped: false, controlsInside: true });
  });
}

test("CC-155: at 1280 the top-bar title is whole, on one 48px row, on every screen", async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 800 });
  for (const r of TITLE_ROUTES) {
    await open(page, r);
    if (!(await titled(page))) continue;
    expect(await heading(page), r).toMatchObject({ clipped: false, top: 48, controlsInside: true });
  }
});
