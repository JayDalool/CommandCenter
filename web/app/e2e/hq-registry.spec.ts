// Agent registry (CC-205) in a real browser: #/registry in the HQ preview. ccd's /api/onboarding routes are mocked per
// test with page.route, which runs before the fixture's own route, so the fixture's write watch never sees these calls: each
// handler records every non-GET itself and the specs assert the list. With the groundwork off (the fixture's default) the page
// says Not enabled and nothing at all is written. Made-up data throughout.
import type { Page } from "@playwright/test";
import { test, expect, open, problems } from "./fixture";

test.use({ ui: "hq" });

const SESSION = "e2e_dev_session_not_a_secret_0000000000000";
const DEV_TOKEN = "e2e_developer_token_not_a_secret_000000000";
const ROLES = [
  { id: "lead", title: "Project Lead", scope: "project", seat: "lead", model: { provider: "anthropic", model: "claude-opus-5-5", reasoning: "high" },
    requested: { "repo.read": "allow", "run.tests": "allow" }, reportsTo: "jay" },
];
const STATE = { enabled: true, mode: "groundwork", agents: { registered: 1, retired: 0 }, drafts: {},
  permissions: [{ id: "repo.read", ceiling: "allow" }, { id: "run.tests", ceiling: "allow" }, { id: "repo.merge", ceiling: "deny" },
    { id: "data.prod", ceiling: "deny" }, { id: "infra.dns", ceiling: "deny" }], note: "Records only." };
const ADA: Record<string, unknown> & { id: string; name: string } = { id: "agent:ada", name: "Ada", status: "registered", createdAt: 1_795_000_000, retiredAt: null, fromDraft: null, version: 1, active: false, credentials: null };
const detail = (a = ADA) => ({ ...a, versions: [{ version: 1, config: { title: "Project Lead", template: "lead", projects: ["commandcenter"], reportsTo: "jay" },
  configSha: "x", createdAt: 1_795_000_000, createdBy: "jay", note: "registered" }], events: [{ id: 1, subject: a.id, at: 1_795_000_000, kind: "registered", actor: "jay", data: {} }] });
const WARNINGS = { ok: true, errors: [], warnings: [{ field: "name", code: "confusable_name", message: "\"Adda\" is easy to confuse with Ada." },
  { field: "id", code: "draft_id", message: "Another open draft uses this ID." }] };

/** ccd with the groundwork on. `writes` is every non-GET it was sent; `unlockAt` the write count when Developer Unlock was used. */
async function serveOn(page: Page, opts: { retireFirst?: "409" } = {}) {
  const writes: string[] = [];
  const bodies: Record<string, unknown> = {};
  let agents: (typeof ADA)[] = [ADA];
  await page.route("**/api/developer/unlock", (r) => r.fulfill({ json: { ok: true, session: SESSION, expiresIn: 7200 } }));
  await page.route(/\/api\/onboarding(\/|$)/, (route) => {
    const req = route.request();
    const path = new URL(req.url()).pathname;
    const key = `${req.method()} ${path}`;
    const json = (j: unknown, status = 200) => route.fulfill({ status, json: j });
    if (req.method() !== "GET") { writes.push(key); bodies[key] = req.postDataJSON(); }
    switch (key) {
      case "GET /api/onboarding": return json(STATE);
      case "GET /api/onboarding/roles": return json({ roles: ROLES });
      case "GET /api/onboarding/agents": return json({ agents });
      case "GET /api/onboarding/agents/agent%3Aada": return json(detail(agents[0]));
      case "GET /api/onboarding/agents/agent%3Aadda": return json(detail(agents[1]));
      case "POST /api/onboarding/validate": return json(WARNINGS);
      case "POST /api/onboarding/drafts": return json({ id: "d-bbbbbbbbbbbb", kind: "agent", state: "open", body: {}, bodySha: "s", revision: 1,
        createdAt: 1, updatedAt: 1, closedAt: null, result: null, validation: WARNINGS });
      case "POST /api/onboarding/drafts/d-bbbbbbbbbbbb/register":
        agents = [ADA, { ...ADA, id: "agent:adda", name: "Adda" }];
        return json(detail(agents[1]));
      case "POST /api/onboarding/agents/agent%3Aada/retire":
        if (opts.retireFirst === "409") return json({ error: "agent:adda reports to agent:ada; point them at someone else first" }, 409);
        agents = [{ ...ADA, status: "retired", retiredAt: 1_795_100_000 }];
        return json(detail(agents[0]));
      default: return json({ error: `unmocked ${key}` }, 404);
    }
  });
  return { writes, bodies };
}

async function unlock(page: Page) {
  const dlg = page.getByRole("dialog", { name: "Developer Unlock", exact: true });
  await expect(dlg).toBeVisible();
  await dlg.getByLabel("Developer token").fill(DEV_TOKEN);
  await dlg.getByRole("button", { name: "Unlock and continue", exact: true }).click();
  await expect(dlg).toBeHidden();
}
const noSideways = (page: Page) => page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth);

for (const [width, height] of [[1440, 900], [390, 844]] as const) {
  test(`draft, validate and register an agent end to end at ${width}px`, async ({ page, watch }) => {
    await page.setViewportSize({ width, height });
    const s = await serveOn(page);
    await open(page, "registry");
    await expect(page.getByRole("button", { name: /^Ada/ })).toContainText("Registered");
    await page.getByLabel("Role").selectOption("lead");
    await page.getByLabel("ID", { exact: true }).fill("adda");
    await page.getByLabel("Display name").fill("Adda");
    await page.getByLabel("Projects", { exact: true }).fill("commandcenter");
    await page.getByRole("button", { name: "Validate", exact: true }).click();
    const boxes = page.getByRole("checkbox");
    await expect(boxes).toHaveCount(2);
    await expect(page.locator("#reg-why")).toHaveText("Save the draft first.");
    // Save asks for Developer Unlock first and sends nothing until it is given.
    await page.getByRole("button", { name: "Save draft", exact: true }).click();
    expect(s.writes).toEqual(["POST /api/onboarding/validate"]);
    await unlock(page);
    await expect(page.getByText("Draft saved (revision 1).")).toBeVisible();
    await expect(page.locator("#reg-why")).toHaveText("2 warnings not ticked.");
    await expect(page.getByRole("button", { name: "Register", exact: true })).toBeDisabled();
    await boxes.nth(0).check();
    await boxes.nth(1).check();
    await page.getByRole("button", { name: "Register", exact: true }).click();
    await expect(page.getByText(/Adda is registered: a record only/)).toBeVisible();
    expect(s.writes).toEqual(["POST /api/onboarding/validate", "POST /api/onboarding/drafts", "POST /api/onboarding/drafts/d-bbbbbbbbbbbb/register"]);
    expect(s.bodies["POST /api/onboarding/drafts/d-bbbbbbbbbbbb/register"]).toEqual({ revision: 1, acknowledge: ["confusable_name", "draft_id"] });
    // Nothing but the onboarding records: no actor, session or pane was touched.
    expect(s.writes.every((w) => w.split(" ")[1].startsWith("/api/onboarding/"))).toBe(true);
    expect(await noSideways(page)).toBe(true);
    expect(await problems(page, watch)).toEqual([]);
  });

  test(`with the groundwork off the page says Not enabled and writes nothing at ${width}px`, async ({ page, watch }) => {
    await page.setViewportSize({ width, height });
    await open(page, "registry");     // the fixture answers 404 for /api/onboarding, as a ccd with the switch off does
    await expect(page.getByRole("heading", { name: "Not enabled" })).toBeVisible();
    await expect(page.locator("ol.reg-steps li")).toHaveCount(3);
    await expect(page.getByLabel("Role")).toHaveCount(0);
    expect(watch.writes).toEqual([]);
    expect(await noSideways(page)).toBe(true);
    expect(await problems(page, watch)).toEqual([]);
  });
}

test("retire: the confirmation starts on Cancel, Escape cancels, and confirming says final", async ({ page, watch }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  const s = await serveOn(page);
  await open(page, "registry");
  await page.getByRole("button", { name: /^Ada/ }).click();
  await page.getByRole("button", { name: "Retire Ada…" }).click();
  await unlock(page);
  const dlg = page.getByRole("dialog", { name: /Retire Ada\? This is final/ });
  await expect(dlg).toBeVisible();
  await expect(dlg.getByRole("button", { name: "Cancel" })).toBeFocused();
  await page.keyboard.press("Tab"); await page.keyboard.press("Tab"); await page.keyboard.press("Tab");
  expect(await dlg.evaluate((d) => d.contains(document.activeElement))).toBe(true);     // focus is trapped
  await page.keyboard.press("Escape");
  await expect(dlg).toBeHidden();
  expect(s.writes).toEqual([]);
  await page.getByRole("button", { name: "Retire Ada…" }).click();
  await page.getByRole("dialog").getByRole("button", { name: "Retire Ada", exact: true }).click();
  await expect(page.getByText("Ada is retired. This is final.")).toBeVisible();
  await expect(page.locator(".reg-detail").locator(".hq-pill", { hasText: "Retired (final)" })).toBeVisible();
  await expect(page.locator(".reg-detail").getByRole("button")).toHaveCount(0);
  expect(s.writes).toEqual(["POST /api/onboarding/agents/agent%3Aada/retire"]);
  expect(await problems(page, watch)).toEqual([]);
});

test("a refused retire is read out in an alert", async ({ page }) => {
  const s = await serveOn(page, { retireFirst: "409" });
  await open(page, "registry");
  await page.getByRole("button", { name: /^Ada/ }).click();
  await page.getByRole("button", { name: "Retire Ada…" }).click();
  await unlock(page);
  await page.getByRole("dialog").getByRole("button", { name: "Retire Ada", exact: true }).click();
  await expect(page.getByRole("alert")).toContainText("reports to agent:ada");
  expect(s.writes).toHaveLength(1);
});

// Design checks (CC-205): 44px targets, visible focus, no sideways scroll at 375, a labelled control everywhere.
test("targets are 44px, focus is drawn and nothing scrolls sideways at 375px", async ({ page }) => {
  await page.setViewportSize({ width: 375, height: 812 });
  await serveOn(page);
  await open(page, "registry");
  await page.getByRole("button", { name: /^Ada/ }).click();
  await page.getByLabel("Role").selectOption("lead");
  await page.getByRole("button", { name: "Validate", exact: true }).click();
  await expect(page.getByRole("checkbox")).toHaveCount(2);
  expect(await noSideways(page)).toBe(true);
  const small = await page.locator(".reg-page").evaluate((root) => Array.from(root.querySelectorAll<HTMLElement>("button, select, input:not([type=checkbox]), summary, .reg-warns label"))
    .map((e) => ({ name: e.textContent?.trim().slice(0, 30) || e.id, h: e.getBoundingClientRect().height })).filter((x) => x.h > 0 && x.h < 43.5));
  expect(small).toEqual([]);
  const unlabelled = await page.locator(".reg-page").evaluate((root) => Array.from(root.querySelectorAll<HTMLInputElement>("input, select"))
    .filter((e) => !(e.labels && e.labels.length)).map((e) => e.id));
  expect(unlabelled).toEqual([]);
  await page.getByLabel("ID", { exact: true }).focus();
  await page.keyboard.press("Tab");
  const ring = await page.evaluate(() => { const s = getComputedStyle(document.activeElement!); return `${s.outlineStyle} ${s.outlineWidth}`; });
  expect(ring).toMatch(/^solid 2px/);
});
