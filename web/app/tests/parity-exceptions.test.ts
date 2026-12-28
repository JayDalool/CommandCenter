// CC-209: the CC-142 exception is gone, so the parity harness skips no screen. A new entry must change this test too.
import { PARITY, SHOWS, PARITY_EXCEPTIONS, parityException } from "../e2e/routes";

describe("parity exceptions", () => {
  it("is empty", () => {
    expect(PARITY_EXCEPTIONS).toEqual([]);
  });

  it("matches no screen, including Classic #/tasks at 1280", () => {
    for (const route of [...Object.keys(SHOWS), ...PARITY, "tasks"]) {
      for (const ui of ["classic", "hq"]) for (const theme of ["light", "dark"]) {
        for (const width of [390, 768, 1024, 1280, 1440]) {
          expect(parityException(route, width, ui, theme), `${route} ${ui} ${theme} ${width}`).toBeUndefined();
        }
      }
    }
  });
});
