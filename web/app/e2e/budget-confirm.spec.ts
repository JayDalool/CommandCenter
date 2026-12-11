import raw from "../tests/fixture.json" with { type: "json" };
import { test, expect, open, settle } from "./fixture";

const SESSION = "e2e_dev_session_not_a_secret_0000000000000";
const DEV_TOKEN = "e2e_developer_token_not_a_secret_000000000";
const project = "samvision";
const actions = [
  { menu: "Check tasks", dialog: "Check tasks", press: "Check", path: "/api/tasks/check",
    body: { project }, success: "Sent to samvision · 3 open tasks to check" },
  { menu: /Night shift/, dialog: "Night shift", press: "Start", path: "/api/tasks/night-shift",
    body: { project }, success: "samvision is on the night shift" },
  { menu: "UI tests", dialog: "UI tests", press: "Run UI tests", path: "/api/tasks/ui-test",
    body: { project }, success: "samvision is testing" },
  { menu: "Dispatch SV-056…", press: "Send", path: "/api/action/dispatch",
    body: { project, taskId: "SV-056", verb: "plan", note: "" }, success: "plan SV-056 → samvision" },
];

for (const width of [1280, 390]) {
  for (const action of actions) {
    test(`${action.path} at ${width}px asks before retrying a budget hold`, async ({ page }) => {
      await page.setViewportSize({ width, height: 900 });
      const calls: unknown[] = [];
      let nativeDialogs = 0;
      page.on("dialog", async (dialog) => { nativeDialogs++; await dialog.dismiss(); });
      await page.route("**/api/state", (route) => route.fulfill({ json: { ...raw.state,
        coordinators: { ...raw.state.coordinators, samvision: { name: "samvision", paneId: "wE:p2", status: "idle", canonical: true } },
      } }));
      await page.route("**/api/ui-tests", (route) => route.fulfill({ json: {
        projects: { samvision: { paused: null, fixMode: "ask", runs: [], latest: null } },
      } }));
      await page.route("**/api/developer/unlock", (route) => {
        expect(route.request().postDataJSON()).toEqual({ token: DEV_TOKEN });
        return route.fulfill({ json: { ok: true, session: SESSION, expiresIn: 7200 } });
      });
      await page.route(`**${action.path}`, (route) => {
        if (action.dialog) expect(route.request().headers()["x-ccd-developer"]).toBe(SESSION);
        const body = route.request().postDataJSON();
        calls.push(body);
        if (body.overBudgetOk === true) return route.fulfill({ json: { ok: true, coordinator: "samvision", openTasks: 3 } });
        return route.fulfill({ status: 409, json: { ok: false, needsApproval: true,
          error: "Estimate: this press is over the weekly budget. Agents remain held on LOW and MEDIUM work and night-shift reminders stay off. See Release on Budgets.",
          overBudget: [{ scope: "app", key: project, name: "SamVision", holdLevel: 80, pct: 80, limitUsd: 50 }],
          releasePath: "#/budgets",
        } });
      });
      await open(page, action.dialog ? "dashboard" : "tasks/SV-056");
      const launch = page.getByRole("button", { name: action.menu, exact: true });
      await launch.click();
      const press = action.dialog
        ? page.getByRole("dialog", { name: action.dialog, exact: true }).locator(".tc-row", { hasText: "SamVision" })
            .getByRole("button", { name: action.press, exact: true })
        : page.getByRole("button", { name: action.press, exact: true });
      await press.click();
      if (action.dialog) {
        const unlock = page.getByRole("dialog", { name: "Developer Unlock", exact: true });
        await expect(unlock).toBeVisible();
        expect(calls).toEqual([]);
        await unlock.getByLabel("Developer token").fill(DEV_TOKEN);
        await unlock.getByRole("button", { name: "Unlock and continue", exact: true }).click();
      }

      const confirm = page.getByRole("dialog", { name: "Over the weekly budget, run anyway?", exact: true });
      await expect(confirm).toBeVisible({ timeout: 3000 });
      expect(calls).toEqual([action.body]);
      await confirm.getByRole("button", { name: "Cancel", exact: true }).click();
      await expect(confirm).toBeHidden();
      expect(calls).toEqual([action.body]);

      await press.click();
      await expect(confirm).toBeVisible();
      expect(calls).toEqual([action.body, action.body]);
      await confirm.getByRole("button", { name: "Run anyway", exact: true }).click();
      await expect(confirm).toBeHidden();
      await expect(page.getByText(action.success, { exact: true })).toBeVisible();
      expect(calls).toEqual([action.body, action.body, { ...action.body, overBudgetOk: true }]);
      expect(nativeDialogs).toBe(0);
    });
  }
}

for (const width of [1280, 390]) {
  test(`UI tests at ${width}px discards a pending budget confirmation when opening a report`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 });
    const calls: unknown[] = [];
    let returnHold = () => {};
    const delayed = new Promise<void>((resolve) => { returnHold = resolve; });
    await page.route("**/api/ui-tests", (route) => route.fulfill({ json: { projects: { samvision: {
      paused: null, fixMode: "ask", runs: ["2026-12-10-1200"],
      latest: { run: "2026-12-10-1200", status: "complete", report: "Previous UI test", summary: {}, findings: [] },
    } } } }));
    await page.route("**/api/developer/unlock", (route) =>
      route.fulfill({ json: { ok: true, session: SESSION, expiresIn: 7200 } }));
    await page.route("**/api/tasks/ui-test", async (route) => {
      calls.push(route.request().postDataJSON());
      await delayed;
      await route.fulfill({ status: 409, json: { ok: false, needsApproval: true,
        error: "Estimate: this press is over the weekly budget.", overBudget: [{ scope: "app", key: project, holdLevel: 80 }],
      } });
    });

    await open(page, "dashboard");
    await page.getByRole("button", { name: "UI tests", exact: true }).click();
    const list = page.getByRole("dialog", { name: "UI tests", exact: true });
    const run = list.getByRole("button", { name: "Run UI tests", exact: true });
    const confirm = page.getByRole("dialog", { name: "Over the weekly budget, run anyway?", exact: true });
    try {
      await run.click();
      const unlock = page.getByRole("dialog", { name: "Developer Unlock", exact: true });
      await unlock.getByLabel("Developer token").fill(DEV_TOKEN);
      await unlock.getByRole("button", { name: "Unlock and continue", exact: true }).click();
      await expect.poll(() => calls).toEqual([{ project }]);
      await list.getByRole("button", { name: "Report", exact: true }).click();
      const report = page.getByRole("dialog", { name: /SamVision · UI tests/ });
      await expect(report).toBeVisible();
      returnHold();
      await page.waitForLoadState("networkidle");
      await report.getByRole("button", { name: "← All projects", exact: true }).click();
      await settle(page);
      await expect(confirm).toHaveCount(0, { timeout: 3000 });
      await expect(run).toBeEnabled();
      expect(calls).toEqual([{ project }]);
    } finally {
      returnHold();
    }
  });
}

for (const width of [1280, 390]) {
  for (const action of actions) {
    test(`${action.path} at ${width}px restores focus while the approved retry is busy`, async ({ page }) => {
      await page.setViewportSize({ width, height: 900 });
      let finishRetry = () => {};
      const retryPending = new Promise<void>((resolve) => { finishRetry = resolve; });
      const calls: unknown[] = [];
      await page.route("**/api/ui-tests", (route) => route.fulfill({ json: {
        projects: { samvision: { paused: null, fixMode: "ask", runs: [], latest: null } },
      } }));
      await page.route("**/api/developer/unlock", (route) =>
        route.fulfill({ json: { ok: true, session: SESSION, expiresIn: 7200 } }));
      await page.route(`**${action.path}`, async (route) => {
        const body = route.request().postDataJSON();
        calls.push(body);
        if (body.overBudgetOk === true) {
          await retryPending;
          return route.fulfill({ json: { ok: true, coordinator: project, openTasks: 3 } });
        }
        return route.fulfill({ status: 409, json: { ok: false, needsApproval: true,
          error: "Estimate: this press is over the weekly budget.", overBudget: [{ scope: "app", key: project, holdLevel: 80 }],
        } });
      });
      await open(page, action.dialog ? "dashboard" : "tasks/SV-056");
      await page.getByRole("button", { name: action.menu, exact: true }).click();
      const press = action.dialog
        ? page.getByRole("dialog", { name: action.dialog, exact: true }).locator(".tc-row", { hasText: "SamVision" })
            .getByRole("button", { name: new RegExp(`^(${action.press}|Sending…)$`) })
        : page.getByRole("button", { name: action.press, exact: true });
      try {
        await press.click();
        if (action.dialog) {
          const unlock = page.getByRole("dialog", { name: "Developer Unlock", exact: true });
          await unlock.getByLabel("Developer token").fill(DEV_TOKEN);
          await unlock.getByRole("button", { name: "Unlock and continue", exact: true }).click();
        }
        const confirm = page.getByRole("dialog", { name: "Over the weekly budget, run anyway?", exact: true });
        await expect(confirm).toBeVisible();
        await expect(press).toBeDisabled();
        await confirm.getByRole("button", { name: "Run anyway", exact: true }).click();
        await expect(confirm).toBeHidden();
        await expect.poll(() => calls).toEqual([action.body, { ...action.body, overBudgetOk: true }]);
        await expect(press).toBeDisabled();
        await expect.poll(() => page.evaluate(() => {
          const active = document.activeElement;
          return !!active?.matches("button, a[href], input, select, textarea, h1, h2, h3") &&
            !active.matches(":disabled, [aria-disabled='true']") && active.getClientRects().length > 0
            && getComputedStyle(active).visibility === "visible";
        }), { timeout: 3000 }).toBe(true);
        finishRetry();
        await expect(page.getByText(action.success, { exact: true })).toBeVisible();
      } finally {
        finishRetry();
      }
    });
  }
}
