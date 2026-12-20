/** CC-140: an open page re-reads liveNow/liveBuild when the window gets focus (a rollback moves web/current only). */
import { render, cleanup } from "@testing-library/react";
import { app } from "../src/store/app";
import { useWorkRefreshOnFocus } from "../src/tickets/useWork";

function Probe({ k }: { k: string }) { useWorkRefreshOnFocus(k); return null; }

afterEach(() => { cleanup(); vi.restoreAllMocks(); });

it("focus re-reads the work once and unmounting stops it", async () => {
  const spy = vi.spyOn(app.api, "taskWork").mockResolvedValue({ key: "CC-1" } as never);
  const { unmount } = render(<Probe k="CC-1" />);
  expect(spy).not.toHaveBeenCalled();
  window.dispatchEvent(new Event("focus"));
  expect(spy).toHaveBeenCalledTimes(1);
  await Promise.resolve(); await Promise.resolve(); await new Promise((r) => setTimeout(r, 0));
  unmount();
  window.dispatchEvent(new Event("focus"));
  expect(spy).toHaveBeenCalledTimes(1);
});
