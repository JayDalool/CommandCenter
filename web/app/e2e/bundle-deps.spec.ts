// CC-229: the built bundle ships the npm DOMPurify, not monaco's vendored 3.4.15. Reads the build the other specs
// serve (E2E_DIST, default dist). Every JS file counts, workers included, and the floor is 3.5.2 (monaco 0.58
// vendors 3.4.17, which is still below the fix).
import { test, expect } from "@playwright/test";
import { env } from "./env";
import { distJs, installedDompurify } from "./dist-scan.mjs";
import { checkDompurifyFloor, dompurifyVersions } from "../vite-monaco-dompurify";

const DIST = env.E2E_DIST ?? "dist";

test("the built bundle ships the installed DOMPurify and nothing older than 3.5.2", () => {
  const files = distJs(DIST);
  expect(files.length).toBeGreaterThan(0);
  expect(checkDompurifyFloor(files)).toEqual([]);
  const versions = new Set(files.flatMap((f) => dompurifyVersions(f.code)));
  expect([...versions]).toEqual([installedDompurify()]);
});
