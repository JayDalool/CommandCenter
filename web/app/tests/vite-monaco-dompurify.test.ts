import { checkDompurifyFloor, dompurifyVersions, monacoDompurify, versionBelow } from "../vite-monaco-dompurify";

type ResolveId = (this: unknown, source: string, importer: string | undefined, options: object) => Promise<unknown>;

const MONACO = "/app/node_modules/monaco-editor/esm/vs/base/browser/domSanitize.js";
const NPM_ENTRY = { id: "/app/node_modules/dompurify/dist/purify.es.mjs" };

function run(source: string, importer: string | undefined) {
  const calls: string[] = [];
  const ctx = { resolve: async (s: string) => { calls.push(s); return NPM_ENTRY; } };
  const hook = monacoDompurify().resolveId as ResolveId;
  return hook.call(ctx, source, importer, {}).then((r) => ({ r, calls }));
}

describe("monacoDompurify resolver", () => {
  it("sends monaco's vendored import to the npm dompurify entry", async () => {
    const { r, calls } = await run("./dompurify/dompurify.js", MONACO);
    expect(r).toBe(NPM_ENTRY);
    expect(calls).toEqual(["dompurify"]);
  });

  it("accepts a Windows-style importer path", async () => {
    const { r } = await run("./dompurify/dompurify.js", MONACO.replace(/\//g, "\\"));
    expect(r).toBe(NPM_ENTRY);
  });

  it("returns null for the same specifier from any other importer", async () => {
    for (const importer of ["/app/src/workspace/Editor.tsx", "/app/node_modules/other/dompurify-user.js", undefined]) {
      const { r, calls } = await run("./dompurify/dompurify.js", importer);
      expect(r).toBeNull();
      expect(calls).toEqual([]);
    }
  });

  it("returns null for other specifiers from monaco", async () => {
    const { r } = await run("./dom.js", MONACO);
    expect(r).toBeNull();
  });
});

describe("DOMPurify floor check", () => {
  const banner = (v: string) => `/*! @license DOMPurify ${v} | (c) Cure53 */`;
  const assign = (v: string) => `t.version=\`${v}\`,t.removed=[],!e`;
  const check = (code: string) => checkDompurifyFloor([{ name: "assets/editor.api-x.js", code }]);

  it("fails 3.4.15 and 3.4.17, in the banner or the assignment", () => {
    expect(check(banner("3.4.15"))).toHaveLength(1);
    expect(check(assign("3.4.17"))).toHaveLength(1);
  });

  it("passes 3.5.2 and later", () => {
    expect(check(banner("3.5.2"))).toEqual([]);
    expect(check(assign("3.5.2"))).toEqual([]);
    expect(check(assign("3.10.0"))).toEqual([]);
  });

  it("fails when no DOMPurify is found at all", () => {
    expect(check("console.log(1)")).toHaveLength(1);
  });

  it("fails one old copy among several files, workers included", () => {
    const errors = checkDompurifyFloor([
      { name: "assets/a.js", code: assign("3.5.2") },
      { name: "assets/editor.worker-x.js", code: assign("3.4.15") },
    ]);
    expect(errors).toEqual(["assets/editor.worker-x.js: DOMPurify 3.4.15 is below the 3.5.2 floor"]);
  });

  it("compares versions numerically", () => {
    expect(versionBelow("3.4.17", "3.5.2")).toBe(true);
    expect(versionBelow("3.5.2", "3.5.2")).toBe(false);
    expect(versionBelow("3.10.0", "3.5.2")).toBe(false);
    expect(dompurifyVersions(assign("3.5.2"))).toEqual(["3.5.2"]);
  });
});
