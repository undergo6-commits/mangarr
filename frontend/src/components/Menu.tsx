import { useEffect, useRef, useState, type ReactNode } from "react";
import { Icon, type IconName } from "./Icon";

export type MenuEntry =
  | { separator: true }
  | {
      label: string;
      icon?: IconName;
      title?: string;
      disabled?: boolean;
      danger?: boolean;
      onSelect: () => void;
    };

/* A button that opens a short list of actions. The list is positioned on the
   screen (not inside the toolbar) so a scrolling toolbar can't clip it. */
export function MenuButton({
  label,
  icon,
  title,
  items,
}: {
  label: ReactNode;
  icon?: IconName;
  title?: string;
  items: MenuEntry[];
}) {
  const [pos, setPos] = useState<{ top: number; left: number } | null>(null);
  const buttonRef = useRef<HTMLButtonElement>(null);
  const menuRef = useRef<HTMLDivElement>(null);
  const open = pos !== null;

  useEffect(() => {
    if (!open) return;
    const close = () => setPos(null);
    const onPointer = (event: PointerEvent) => {
      const target = event.target as Node;
      if (menuRef.current?.contains(target) || buttonRef.current?.contains(target)) return;
      close();
    };
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        close();
        buttonRef.current?.focus();
      }
    };
    document.addEventListener("pointerdown", onPointer);
    document.addEventListener("keydown", onKey);
    window.addEventListener("resize", close);
    window.addEventListener("scroll", close, true);
    menuRef.current?.querySelector<HTMLButtonElement>("button:not(:disabled)")?.focus();
    return () => {
      document.removeEventListener("pointerdown", onPointer);
      document.removeEventListener("keydown", onKey);
      window.removeEventListener("resize", close);
      window.removeEventListener("scroll", close, true);
    };
  }, [open]);

  const toggle = () => {
    if (open) return setPos(null);
    const rect = buttonRef.current?.getBoundingClientRect();
    if (!rect) return;
    const width = 220;
    setPos({ top: rect.bottom + 4, left: Math.max(8, Math.min(rect.left, window.innerWidth - width - 8)) });
  };

  return (
    <>
      <button
        ref={buttonRef}
        type="button"
        className="btn"
        title={title}
        aria-haspopup="menu"
        aria-expanded={open}
        onClick={toggle}
      >
        {icon && <Icon name={icon} />} {label} <Icon name="chevron-down" size={14} />
      </button>
      {open && (
        <div ref={menuRef} className="menu-popup" role="menu" style={{ top: pos.top, left: pos.left }}>
          {items.map((item, index) =>
            "separator" in item ? (
              <div key={`sep-${index}`} className="menu-separator" role="separator" />
            ) : (
              <button
                key={item.label}
                type="button"
                role="menuitem"
                className={`menu-item${item.danger ? " danger" : ""}`}
                title={item.title}
                disabled={item.disabled}
                onClick={() => {
                  setPos(null);
                  item.onSelect();
                }}
              >
                {item.icon && <Icon name={item.icon} />}
                {item.label}
              </button>
            ),
          )}
        </div>
      )}
    </>
  );
}
