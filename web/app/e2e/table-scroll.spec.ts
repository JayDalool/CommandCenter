// CC-230: the Projects and Pull requests tables were wider than a phone and pushed the whole page sideways. Each table
// now scrolls inside its own box (.tbl-wrap) and the page stays put. Classic only; at 1280 nothing changes (parity.spec.ts).
import { test, expect, open, problems } from "./fixture";
import { env } from "./env";

test.use({ ui: "classic" });

// Evidence PNGs for the user check; written outside the repo, only when E2E_EVIDENCE names a folder.
const EVIDENCE = env.E2E_EVIDENCE;

const SCREENS = [
  { route: "projects", title: "Projects", table: 'table[aria-label="Projects"]' },
  { route: "prs", title: "Pull requests", table: 'table[aria-label="Pull requests"]' },
];

for (const width of [375, 390]) {
  for (const s of SCREENS) {
    test(`CC-230 c1: ${s.title} scrolls inside its own box at ${width}px; the page does not`, async ({ page, watch }) => {
      await page.setViewportSize({ width, height: 844 });
      await open(page, s.route);
      const table = page.locator(s.table);
      await expect(table.locator("tbody tr").first()).toBeVisible();
      const m = await table.evaluate((t) => {
        const wrap = t.closest<HTMLElement>(".tbl-wrap")!;
        const before = wrap.scrollLeft;
        wrap.scrollLeft = 40;
        return { hasWrap: !!wrap, page: document.documentElement.scrollWidth, win: window.innerWidth,
          boxScrolls: wrap.scrollWidth > wrap.clientWidth, boxRight: Math.round(wrap.getBoundingClientRect().right),
          moved: wrap.scrollLeft > before, pageX: window.scrollX };
      });
      expect(m.hasWrap).toBe(true);
      expect(m.page).toBeLessThanOrEqual(m.win);
      expect(m.boxRight).toBeLessThanOrEqual(m.win);
      expect(m.boxScrolls).toBe(true);
      expect(m.moved).toBe(true);
      expect(m.pageX).toBe(0);
      expect(await problems(page, watch)).toEqual([]);
      if (EVIDENCE) {
        await page.evaluate(() => { document.querySelectorAll<HTMLElement>(".tbl-wrap").forEach((w) => { w.scrollLeft = 0; }); });
        await page.screenshot({ path: `${EVIDENCE}/${s.route}-phone-${width}.png` });
      }
    });
  }
}

test("CC-230 c2: at 1280 the page does not scroll sideways and both tables show", async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 800 });
  for (const s of SCREENS) {
    await open(page, s.route);
    const table = page.locator(s.table);
    await expect(table.locator("tbody tr").first()).toBeVisible();
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
    if (EVIDENCE) {
      await page.screenshot({ path: `${EVIDENCE}/${s.route}-desktop-1280.png` });
    }
  }
});
