import { useEffect, useRef, useState } from "react";
import { ApiError } from "../api/client";
import { Dialog } from "./Dialog";

export function useOverBudgetConfirm() {
  const [message, setMessage] = useState<string | null>(null);
  const answer = useRef<((confirmed: boolean) => void) | null>(null);
  const mounted = useRef(false);
  const generation = useRef(0);

  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
      // Leaving the action's screen cancels the pending retry.
      answer.current?.(false);
      answer.current = null;
    };
  }, []);

  // The opener turns disabled while its request is busy, and a disabled button cannot take the focus
  // the Dialog gives back on close, so focus fell to <body> (CC-086 design review). Once the dialog has
  // unmounted, hand focus to the open parent dialog's Close button, or else the page heading.
  const restoreFocus = () => {
    const usable = (el: Element | null): el is HTMLElement => !!el && el !== document.body && el.matches(":not(:disabled)") &&
      el.getClientRects().length > 0;
    if (usable(document.activeElement)) return;
    // The opener may itself be gone by now (a Developer Unlock dialog sat between), so look at what is open.
    const close = Array.from(document.querySelectorAll<HTMLElement>("[role='dialog'] button[aria-label='Close']")).pop();
    if (usable(close ?? null)) { close!.focus(); return; }
    const heading = document.querySelector<HTMLElement>("h1");
    if (heading) { heading.tabIndex = -1; heading.focus(); }
  };

  const finish = (confirmed: boolean) => {
    const resolve = answer.current;
    if (resolve) setTimeout(restoreFocus, 0);
    answer.current = null;
    setMessage(null);
    resolve?.(confirmed);
  };

  const cancel = () => {
    // The caller can switch views before a budget refusal has arrived.
    generation.current++;
    finish(false);
  };

  const run = async <T,>(send: (overBudgetOk: boolean) => Promise<T>): Promise<T | undefined> => {
    const requestGeneration = generation.current;
    try {
      return await send(false);
    } catch (e) {
      if (!(e instanceof ApiError) || e.status !== 409 ||
          (e as ApiError & { data?: { needsApproval?: boolean } }).data?.needsApproval !== true) throw e;
      if (!mounted.current || requestGeneration !== generation.current || answer.current) return;
      const confirmed = await new Promise<boolean>((resolve) => {
        answer.current = resolve;
        setMessage(e.message);
      });
      if (confirmed && mounted.current && requestGeneration === generation.current) return send(true);
    }
  };

  const dialog = message !== null && <Dialog title="Over the weekly budget, run anyway?" onClose={() => finish(false)}>
    <p className="text2">{message}</p>
    <div className="row">
      <button type="button" className="btn is-jay" onClick={() => finish(true)}>Run anyway</button>
      <button type="button" className="btn is-quiet" data-autofocus onClick={() => finish(false)}>Cancel</button>
    </div>
  </Dialog>;
  return { run, dialog, cancel };
}
