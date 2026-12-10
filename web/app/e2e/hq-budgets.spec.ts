// CC-064 (a): the weekly budget on Budgets at a desktop and a phone width. Its sliders always add up to 100, by keyboard
// too, and the page never scrolls sideways. ccd is the fixture; /api/usage is answered with made-up weekly lines.
import { test, expect, open, problems } from "./fixture";

test.use({ ui: "hq" });

const APPS = [{ key: "samvision", name: "SamVision" }, { key: "gyst", name: "GYST" }, { key: "mfe", name: "MFE" }];
const line = (key: string, name: string, share: number | null, limit: number, spent: number, level: number) =>
  ({ scope: key === "*" ? "account" : "app", key, name, share, limitUsd: limit, limitTokens: null, spentUsd: spent, spentTokens: 0,
    pct: Math.round(100 * spent / limit), level, reached: level, currency: "USD", estimate: true, weekKey: "2026-11-23" });
const BUDGET_WEEK = {
  enabled: true, currency: "USD", estimate: true, note: "Estimate, not your bill", stale: false, weekStart: 1795500000,
  weekEnd: 1796100000, weekKey: "2026-11-23", apps: APPS, defaultWeek: { weekday: 1, hour: 0, tz: "America/Winnipeg" },
  settings: { weekUsd: "100.00", weekTokens: null, shares: { samvision: 50, gyst: 30, mfe: 20 }, week: { weekday: 1, hour: 0, tz: "America/Winnipeg" } },
  meter: { lastReadAt: 1795500000, stale: false, staleAfterSeconds: 900 },
  lines: [line("*", "All apps", null, 100, 55, 50), line("samvision", "SamVision", 50, 50, 42.5, 80), line("gyst", "GYST", 30, 30, 3, 0),
    line("mfe", "MFE", 20, 20, 0, 0)],
  changedAt: 1795400000, changedBy: "jay",
  changes: [{ at: 1795500000, actor: "agent:cto", via: "cto", jayMessageId: 48,
    moved: [{ app: "samvision", from: 40, to: 50 }, { app: "gyst", from: 40, to: 30 }] }],
};

for (const [name, width, height] of [["desktop", 1440, 900], ["phone", 390, 844]] as const) {
  test(`the weekly budget at ${width} px: sliders add up to 100 by keyboard, no sideways scroll`, async ({ page, watch }) => {
    await page.setViewportSize({ width, height });
    await page.route("**/api/usage*", (r) => r.fulfill({ json: { available: false, budgetWeek: BUDGET_WEEK } }));
    await open(page, "budgets");
    const panel = page.getByRole("region", { name: "Weekly budget" });
    await expect(panel).toBeVisible();
    await expect(panel).toContainText("Estimate · not your bill");
    await expect(panel.getByRole("slider")).toHaveCount(3);
    const sum = async () => (await panel.getByRole("slider").evaluateAll((els) => els.map((e) => Number((e as HTMLInputElement).value)))).reduce((a, b) => a + b, 0);
    expect(await sum()).toBe(100);
    const first = panel.getByRole("slider", { name: "SamVision" });
    await first.focus();
    for (let i = 0; i < 7; i++) await page.keyboard.press("ArrowRight");
    await expect(first).toHaveValue("57");
    expect(await sum()).toBe(100);
    await page.keyboard.press("End");
    await expect(first).toHaveValue("100");
    expect(await sum()).toBe(100);
    await expect(panel.locator(".hq-bud-total")).toContainText("Shares add up to 100%");
    // Saving is behind Developer Unlock and nothing is written by this test.
    await expect(panel).toContainText("Saving needs Developer Unlock");
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth), name).toBe(true);
    expect(await problems(page, watch)).toEqual([]);
  });
}

for (const [width, height] of [[1280, 800], [375, 812]] as const) {
  test(`CC-087 c3: Recent changes shows the CTO share change and its cited message at ${width} px`, async ({ page, watch }) => {
    await page.setViewportSize({ width, height });
    await page.route("**/api/usage*", (route) => route.fulfill({ json: { available: false, budgetWeek: BUDGET_WEEK } }));
    await open(page, "budgets");
    const history = page.getByRole("region", { name: "Recent changes" });
    await expect(history).toBeVisible();
    const cite = history.getByRole("link", { name: "The CTO, on your message #48" });
    await expect(cite).toBeVisible();
    await expect(cite).toHaveAttribute("href", "#/messages?c=cto");
    await expect(history).toContainText("SamVision 40% → 50%, GYST 40% → 30%");
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
    expect(await problems(page, watch)).toEqual([]);
  });
}

// CC-064 user check: at 375 px "Command Center" was cut off with an ellipsis. Every app name must be fully readable.
for (const [width, height] of [[375, 812], [1280, 800]] as const) {
  test(`every app name on the weekly budget is readable at ${width} px`, async ({ page, watch }) => {
    await page.setViewportSize({ width, height });
    const apps = [...APPS, { key: "commandcenter", name: "Command Center" }, { key: "gauzemate", name: "GauzeMate", paused: true }];
    const week = { ...BUDGET_WEEK, apps, lines: [...BUDGET_WEEK.lines, line("commandcenter", "Command Center", 20, 20, 21, 100)] };
    await page.route("**/api/usage*", (r) => r.fulfill({ json: { available: false, budgetWeek: week } }));
    await open(page, "budgets");
    const panel = page.getByRole("region", { name: "Weekly budget" });
    await expect(panel.getByTestId("bud-blind-spots")).toContainText("Not counted");
    const names = panel.locator(".hq-bud-line .hq-bud-name b");
    await expect(names).toHaveCount(5);
    const cut = await names.evaluateAll((els) => els.filter((e) => e.scrollWidth > e.clientWidth + 1).map((e) => e.textContent));
    expect(cut).toEqual([]);
    await expect(names.filter({ hasText: "Command Center" })).toBeVisible();
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
    expect(await problems(page, watch)).toEqual([]);
  });
}

// CC-064 design check: bars and their 50/80/95 ticks line up from row to row at 1280; the slider is a 44 px target at 375.
test("weekly bars share one start and end x at 1280 px", async ({ page, watch }) => {
  await page.setViewportSize({ width: 1280, height: 800 });
  const week = { ...BUDGET_WEEK, lines: [...BUDGET_WEEK.lines, line("commandcenter", "Command Center", 20, 20, 21, 100)] };
  await page.route("**/api/usage*", (r) => r.fulfill({ json: { available: false, budgetWeek: week } }));
  await open(page, "budgets");
  const bars = page.getByRole("region", { name: "Weekly budget" }).locator(".hq-bud-line .hq-bud-bar");
  await expect(bars).toHaveCount(5);
  const edges = await bars.evaluateAll((els) => els.map((e) => { const r = e.getBoundingClientRect(); return [Math.round(r.left), Math.round(r.right)]; }));
  expect(new Set(edges.map((x) => x[0])).size, `starts ${JSON.stringify(edges)}`).toBe(1);
  expect(new Set(edges.map((x) => x[1])).size, `ends ${JSON.stringify(edges)}`).toBe(1);
  expect(await problems(page, watch)).toEqual([]);
});

for (const [width, height, min] of [[375, 812, 44], [1280, 800, 24]] as const) {
  test(`share sliders are at least ${min} px high at ${width} px`, async ({ page, watch }) => {
    await page.setViewportSize({ width, height });
    await page.route("**/api/usage*", (r) => r.fulfill({ json: { available: false, budgetWeek: BUDGET_WEEK } }));
    await open(page, "budgets");
    const heights = await page.getByRole("region", { name: "Weekly budget" }).getByRole("slider")
      .evaluateAll((els) => els.map((e) => e.getBoundingClientRect().height));
    expect(heights).toHaveLength(3);
    for (const h of heights) expect(h).toBeGreaterThanOrEqual(min);
    expect(await problems(page, watch)).toEqual([]);
  });
}
