// Fork: an in-app confirmation dialog. window.confirm can be silenced by the
// browser ("don't let this page create more dialogs"), after which it always
// answers no and the button silently does nothing.
import { useRef, useState, type ReactNode } from "react";
import { Modal } from "./common";

export function useConfirm(): [(message: string, action?: string) => Promise<boolean>, ReactNode] {
  const [pending, setPending] = useState<{ message: string; action: string } | null>(null);
  const resolver = useRef<(value: boolean) => void>(() => {});

  const confirm = (message: string, action = "Delete") =>
    new Promise<boolean>((resolve) => {
      resolver.current = resolve;
      setPending({ message, action });
    });

  const close = (answer: boolean) => {
    setPending(null);
    resolver.current(answer);
  };

  const dialog = pending ? (
    <Modal title="Are you sure?" onClose={() => close(false)}>
      <p style={{ whiteSpace: "pre-wrap" }}>{pending.message}</p>
      <div className="modal-actions">
        <button className="btn" onClick={() => close(false)}>Cancel</button>
        <button className="btn danger" onClick={() => close(true)}>{pending.action}</button>
      </div>
    </Modal>
  ) : null;

  return [confirm, dialog];
}
