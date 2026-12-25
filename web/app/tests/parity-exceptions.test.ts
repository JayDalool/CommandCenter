// CC-142: the parity harness skips exactly Classic #/tasks at 1280, light and dark, and nothing else.
import { PARITY, SHOWS, parityException } from "../e2e/routes";

const REASON = "CC-142 intended fix, Jay approved 2026-12-23; remove after merge";

describe("parity exception for CC-142", () => {
  it("matches Classic #/tasks at 1280 in both themes, with the reason", () => {
    for (const theme of ["light", "dark"]) expect(parityException("tasks", 1280, "classic", theme)?.reason).toBe(REASON);
  });

  it("does not match other widths, the task detail, HQ, other routes or other themes", () => {
    for (const width of [390, 768, 1024, 1279, 1281, 1440]) expect(parityException("tasks", width, "classic", "light")).toBeUndefined();
    expect(parityException("tasks/SV-056", 1280, "classic", "light")).toBeUndefined();
    expect(parityException("tasks", 1280, "hq", "light")).toBeUndefined();
    expect(parityException("tasks", 1280, "hq", "dark")).toBeUndefined();
    expect(parityException("tasks", 1280, "classic", "sepia")).toBeUndefined();
    for (const route of [...Object.keys(SHOWS), ...PARITY].filter((r) => r !== "tasks")) {
      for (const ui of ["classic", "hq"]) for (const theme of ["light", "dark"]) {
        expect(parityException(route, 1280, ui, theme), `${route} ${ui} ${theme}`).toBeUndefined();
      }
    }
  });
});
