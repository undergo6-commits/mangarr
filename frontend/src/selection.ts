import { useRef, useState } from "react";
import type { MouseEvent } from "react";

/**
 * Checkbox selection with shift-click ranges, like a file manager:
 * click toggles one item, shift-click applies that same state to every
 * item between the last-clicked item and this one.
 */
export function useRangeSelection<K>() {
  const [selected, setSelected] = useState<Set<K>>(() => new Set());
  const anchor = useRef<K | null>(null);

  const click = (keys: K[], key: K, shift: boolean) => {
    const from = anchor.current === null ? -1 : keys.indexOf(anchor.current);
    const to = keys.indexOf(key);
    setSelected((prev) => {
      const next = new Set(prev);
      const select = !prev.has(key);
      if (shift && from !== -1 && to !== -1) {
        const lo = Math.min(from, to);
        const hi = Math.max(from, to);
        for (let i = lo; i <= hi; i++) {
          if (select) next.add(keys[i]);
          else next.delete(keys[i]);
        }
      } else if (select) next.add(key);
      else next.delete(key);
      return next;
    });
    anchor.current = key;
  };

  const replace = (keys: Iterable<K>) => {
    setSelected(new Set(keys));
    anchor.current = null;
  };

  return { selected, click, replace };
}

/** True when the click landed on a control that handles its own clicks. */
export function isInteractive(target: EventTarget | null) {
  return target instanceof Element && target.closest("button, a, input, select, textarea, label") !== null;
}

/** Stops the browser from highlighting text when shift-clicking rows. */
export function preventShiftTextSelect(event: MouseEvent) {
  if (event.shiftKey) event.preventDefault();
}
