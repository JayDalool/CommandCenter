// CC-229: Monaco's hover renders the language service's markdown through its DOMPurify sanitizer, the code this
// ticket moved from the vendored 3.4.15 to the npm 3.5.2. The tech review asked for the mouse path, not only the
// keyboard one (Ctrl+K Ctrl+I): open a file in Files on the built dist, rest the mouse on a symbol and read the
// rendered hover. The fixture has no checkout, so this spec answers the three file routes Files reads (a project that
// exists, a one-file listing, the file's text); everything else is the shared fixture, and nothing here writes.
import type { Page } from "@playwright/test";
import { test, expect, open, problems } from "./fixture";

const SOURCE = [
  "/** Says **hello** to a person. */",
  "export function greet(name: string): string {",
  "  return `hello ${name}`;",
  "}",
  "",
  "greet(\"Ada\");",
  "",
].join("\n");

async function serve(page: Page) {
  const reads: string[] = [];
  await page.route("**/api/workspace/projects", (r) => r.fulfill({ json: { projects: [{ key: "samvision", name: "SamVision",
    prefix: "SV", root: null, exists: true, branch: "main", github: null, coordinator: null }] } }));
  await page.route("**/api/files/list?*", (r) => {
    const q = new URL(r.request().url()).searchParams;
    if (q.get("project") !== "samvision" || q.get("path") !== "") return r.fulfill({ status: 404, json: { ok: false, error: "no fixture" } });
    return r.fulfill({ json: { project: "samvision", path: "", crumbs: [], truncated: false, git: true,
      entries: [{ name: "hover.ts", kind: "file", size: SOURCE.length, mtime: 1_700_000_000, protected: false, link: false, git: null }] } });
  });
  await page.route("**/api/files/read?*", (r) => {
    const q = new URL(r.request().url()).searchParams;
    reads.push(`${q.get("project")}:${q.get("path")}`);
    return r.fulfill({ json: { project: "samvision", path: "hover.ts", size: SOURCE.length, mtime: 1_700_000_000, mode: "0644",
      kind: "text", text: SOURCE, sha: "0".repeat(40) } });
  });
  return reads;
}

test("hovering a symbol with the mouse renders the language service's hover", async ({ page, watch }) => {
  const reads = await serve(page);
  await open(page, "files?project=samvision");
  await page.getByRole("treeitem", { name: /hover\.ts/ }).click();
  await expect.poll(() => reads).toEqual(["samvision:hover.ts"]);

  const editor = page.locator(".monaco-editor").first();
  await expect(editor).toBeVisible();
  // The call on line 6, so the hover comes from the TypeScript worker resolving the symbol, not the declaration text.
  const symbol = editor.locator(".view-line span span", { hasText: /^greet$/ }).last();
  await expect(symbol).toBeVisible();
  await symbol.hover();

  // The signature and the JSDoc are two sibling .hover-contents rows inside one hover widget.
  const hover = page.locator(".monaco-hover:not(.hidden)").filter({ hasText: "function greet" }).first();
  await expect(hover).toBeVisible({ timeout: 15_000 });
  await expect(hover).toContainText("function greet(name: string): string");
  await expect(hover).toContainText("Says hello to a person.");
  // The JSDoc's **hello** is rendered markdown that went through the sanitizer, not raw asterisks.
  await expect(hover.locator("strong", { hasText: "hello" })).toBeVisible();
  await expect(hover).not.toContainText("**hello**");

  expect(await problems(page, watch)).toEqual([]);
});
