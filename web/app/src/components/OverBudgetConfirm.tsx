import { useEffect, useRef, useState } from "react";
import { ApiError } from "../api/client";
import { Dialog } from "./Dialog";

export function useOverBudgetConfirm() {
  const [message, setMessage] = useState<string | null>(null);
  const answer = useRef<((confirmed: boolean) => void) | null>(null);
  const mounted = useRef(false);

  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
      // Leaving the action's screen cancels the pending retry.
      answer.current?.(false);
      answer.current = null;
    };
  }, []);

  const finish = (confirmed: boolean) => {
    const resolve = answer.current;
    answer.current = null;
    setMessage(null);
    resolve?.(confirmed);
  };

  const run = async <T,>(send: (overBudgetOk: boolean) => Promise<T>): Promise<T | undefined> => {
    try {
      return await send(false);
    } catch (e) {
      if (!(e instanceof ApiError) || e.status !== 409 ||
          (e as ApiError & { data?: { needsApproval?: boolean } }).data?.needsApproval !== true) throw e;
      if (!mounted.current || answer.current) return;
      const confirmed = await new Promise<boolean>((resolve) => {
        answer.current = resolve;
        setMessage(e.message);
      });
      if (confirmed && mounted.current) return send(true);
    }
  };

  const dialog = message !== null && <Dialog title="Over the weekly budget, run anyway?" onClose={() => finish(false)}>
    <p className="text2">{message}</p>
    <div className="row">
      <button type="button" className="btn is-jay" onClick={() => finish(true)}>Run anyway</button>
      <button type="button" className="btn is-quiet" data-autofocus onClick={() => finish(false)}>Cancel</button>
    </div>
  </Dialog>;
  return { run, dialog };
}
