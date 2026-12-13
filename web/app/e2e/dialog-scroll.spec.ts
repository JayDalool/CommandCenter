// CC-157: a dialog taller than the window scrolls inside itself, so Go Live can be approved on a phone with a long list.
// Before the fix .scrim (fixed) had no overflow rule and .dialog no height cap, so the Go Live confirm sat below the
// window where neither the wheel nor a swipe could reach it. Made-up data only; Classic only (HQ has no Go Live list).
import raw from "../tests/fixture.json" with { type: "json" };
import type { Page } from "@playwright/test";
import { test, expect, open } from "./fixture";

const project = raw.state.projectsConfig[0].key;
// One unbroken word: nothing in it can wrap at a space, so only overflow-wrap can keep it inside the dialog.
const WORD = "W".repeat(300);

/** A night shift with a long report and `n` tickets to approve; `word` makes one warning reason a single long word, and
 *  `longName` makes the project's name (so the dialog's title) one. */
async function nightShift(page: Page, n: number, opts: { word?: boolean; longName?: boolean } = {}) {
  const night = { active: false, startedAt: null, endedAt: null, endReason: "complete", nudges: null, goLiveAt: null,
    coordinator: { name: "c", state: "idle", status: null },
    report: { name: "morning.md", mtime: 1, status: "complete", text: Array.from({ length: 120 }, (_, i) => `Line ${i}: made-up report text`).join("\n") },
    goLive: {
      approves: Array.from({ length: n }, (_, i) => ({ key: `XX-${100 + i}`, title: `Made-up ticket ${i} with a title long enough to wrap on a phone` })),
      warnings: [{ key: "XX-1", title: "Made-up warning", reason: opts.word ? WORD : "checks failed after the merge" }],
    } };
  await page.route("**/api/night-shift", (r) => r.fulfill({ json: { projects: { [project]: night } } }));
  if (opts.longName) {
    const state = { ...raw.state, projects: raw.state.projects.map((p) => p.key === project ? { ...p, name: WORD } : p) };
    await page.route("**/api/state", (r) => r.fulfill({ json: state }));
  }
}

async function openGoLive(page: Page) {
  await open(page, "dashboard");
  await page.getByRole("button", { name: "Report" }).first().click();
  await page.getByRole("button", { name: "Go Live…" }).click();
  await expect(page.getByRole("alertdialog", { name: "Confirm Go Live" })).toBeVisible();
}

/** The two dialogs every screen can open from the shell: New task (it has a footer) and Developer Unlock. */
const SHELL_DIALOGS = [
  { name: "New task", event: "cc:new-task", foot: true },
  { name: "Developer Unlock", event: "cc:dev-unlock", foot: false },
];
async function openShellDialog(page: Page, d: (typeof SHELL_DIALOGS)[number]) {
  await open(page, "dashboard");
  await page.evaluate((ev) => window.dispatchEvent(new Event(ev)), d.event);
  const dialog = page.getByRole("dialog", { name: d.name, exact: true });
  await expect(dialog).toBeVisible();
  return dialog;
}

for (const ui of ["classic", "hq"] as const) {
  test.describe(`${ui}`, () => {
    test.use({ ui });

    // New task (~250px) and Developer Unlock (~460px) fit a normal phone, so a normal phone would pass on main too. A
    // short window (a phone on its side with the keyboard up) makes both taller than the cap: the body must then scroll
    // and the head and footer must stay in view.
    for (const [width, height] of [[375, 240], [390, 240]]) {
      test.describe(`short ${width}x${height}`, () => {
        test.beforeEach(async ({ page }) => { await page.setViewportSize({ width, height }); });
        for (const d of SHELL_DIALOGS) {
          test(`${d.name} scrolls inside a short window, head${d.foot ? " and footer" : ""} in view`, async ({ page }) => {
            const dialog = await openShellDialog(page, d);
            const body = dialog.locator(".dialog-body");
            // Prove the dialog is taller than the window first, so the checks below are about the fix and not about a fit.
            expect(await body.evaluate((e) => e.scrollHeight > e.clientHeight)).toBe(true);
            const box = (await dialog.boundingBox())!;
            expect(box.y).toBeGreaterThanOrEqual(0);
            expect(box.y + box.height).toBeLessThanOrEqual(height);
            await expect(dialog.locator(".panel-title")).toBeInViewport();
            await expect(dialog.getByRole("button", { name: "Close" })).toBeInViewport();
            // The footer must stay in view below the scrolling body. This checks that outcome, not flex:none itself.
            if (d.foot) await expect(dialog.locator(".dialog-foot")).toBeInViewport({ ratio: 1 });
          });
        }
      });
    }

    for (const [width, height] of [[375, 667], [390, 844]]) {
      test.describe(`${width}x${height}`, () => {
        test.beforeEach(async ({ page }) => { await page.setViewportSize({ width, height }); });

        // Go Live lives on Classic's Dashboard only (HQ has no Go Live list).
        if (ui !== "classic") return;

        test("Go Live: the dialog stays inside the window and its body, not the page, scrolls", async ({ page }) => {
          await nightShift(page, 42);
          await openGoLive(page);
          const dialog = page.locator(".dialog");
          const box = (await dialog.boundingBox())!;
          expect(box.y).toBeGreaterThanOrEqual(0);
          expect(box.y + box.height).toBeLessThanOrEqual(height);
          const body = page.locator(".dialog > .dialog-body");
          expect(await body.evaluate((e) => e.scrollHeight > e.clientHeight && getComputedStyle(e).overflowY === "auto")).toBe(true);
          await expect(dialog.getByRole("button", { name: "Close" }).first()).toBeInViewport();
        });

        test("the wheel reaches the approve button, even with the pointer over the report text", async ({ page }) => {
          await nightShift(page, 42);
          await openGoLive(page);
          const approve = page.getByRole("button", { name: "Yes, approve and prepare" });
          // First prove it is out of reach, so the scroll below is what brings it in.
          await expect(approve).not.toBeInViewport();
          const pre = (await page.locator(".night-report").boundingBox())!;
          await page.mouse.move(pre.x + pre.width / 2, pre.y + Math.min(pre.height, 80) / 2);
          // The report scrolls first; keep wheeling until the body takes over. Never scrollIntoView, never the keyboard.
          // Stop only when the button is inside the dialog body's own box: the dialog ends above the window's bottom edge,
          // so a window-only check could stop while the body still clips the button.
          const inBody = () => approve.evaluate((e) => {
            const r = e.getBoundingClientRect(), b = document.querySelector(".dialog > .dialog-body")!.getBoundingClientRect();
            return r.top >= b.top && r.bottom <= b.bottom;
          });
          for (let i = 0; i < 80 && !(await inBody()); i++) await page.mouse.wheel(0, 300);
          expect(await inBody()).toBe(true);
          await expect(approve).toBeInViewport({ ratio: 1 });
          await expect(page.getByRole("note", { name: "Look at these first" })).toBeInViewport();
        });

        test("long unbroken text wraps inside the dialog body", async ({ page }) => {
          await nightShift(page, 3, { word: true });
          await openGoLive(page);
          // .dialog has overflow:hidden, so its own scrollWidth never shows a widened child: measure the body.
          const body = page.locator(".dialog > .dialog-body");
          expect(await body.evaluate((e) => e.scrollWidth <= e.clientWidth)).toBe(true);
          expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
          const warn = page.getByRole("note", { name: "Look at these first" });
          const [w, b] = [(await warn.boundingBox())!, (await body.boundingBox())!];
          expect(w.x + w.width).toBeLessThanOrEqual(b.x + b.width + 0.5);
        });

        test("a dialog title that is one long word wraps inside the head", async ({ page }) => {
          await nightShift(page, 3, { longName: true });
          await openGoLive(page);
          // The title rule is .dialog-head .panel-title { white-space: normal }: without it the title is one line, wider than the head.
          const head = page.locator(".dialog > .dialog-head");
          expect(await head.evaluate((e) => e.scrollWidth <= e.clientWidth)).toBe(true);
          const [t, d] = [(await head.locator(".panel-title").boundingBox())!, (await page.locator(".dialog").boundingBox())!];
          expect(t.x + t.width).toBeLessThanOrEqual(d.x + d.width + 0.5);
          await expect(head.getByRole("button", { name: "Close" })).toBeInViewport();
        });
      });
    }

    // c4: a dialog that fits is as it was: 620 wide, 12vh from the top, nothing scrolling inside.
    test.describe("1280x800", () => {
      test.beforeEach(async ({ page }) => { await page.setViewportSize({ width: 1280, height: 800 }); });
      for (const d of SHELL_DIALOGS) {
        test(`${d.name} keeps its size and place`, async ({ page }) => {
          const dialog = await openShellDialog(page, d);
          const box = (await dialog.boundingBox())!;
          expect(box.width).toBeCloseTo(620, 0);
          expect(Math.abs(box.y - 96)).toBeLessThanOrEqual(1);
          expect(await dialog.locator(".dialog-body").evaluate((e) => e.scrollHeight <= e.clientHeight)).toBe(true);
        });
      }
    });
  });
}
