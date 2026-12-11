import { createContext, useCallback, useContext, useState, type ReactNode } from "react";
import { Icon } from "./Icon";

/* Collapsible Settings cards. The Settings page provides the open/closed state
   and remembers it in this browser; without a provider (tests, other pages)
   a section is simply shown open. */

const STORAGE_KEY = "mangarr.settings.openSections";

type SectionState = {
  isOpen: (id: string) => boolean;
  toggle: (id: string) => void;
};

const SectionContext = createContext<SectionState | null>(null);

export function sectionId(title: string): string {
  return title.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "");
}

function loadOpen(): string[] {
  try {
    const raw = window.localStorage.getItem(STORAGE_KEY);
    const parsed: unknown = raw ? JSON.parse(raw) : [];
    return Array.isArray(parsed) ? parsed.filter((v): v is string => typeof v === "string") : [];
  } catch {
    return [];
  }
}

export function useSettingsSections() {
  const [open, setOpenState] = useState<string[]>(loadOpen);
  const setOpen = useCallback((next: string[]) => {
    setOpenState(next);
    try {
      window.localStorage.setItem(STORAGE_KEY, JSON.stringify(next));
    } catch {
      /* private mode or storage full: still works for this visit */
    }
  }, []);
  const state: SectionState = {
    isOpen: (id) => open.includes(id),
    toggle: (id) => setOpen(open.includes(id) ? open.filter((v) => v !== id) : [...open, id]),
  };
  return {
    state,
    expandAll: () => {
      const ids = Array.from(document.querySelectorAll<HTMLElement>("[data-settings-section]"))
        .map((el) => el.dataset.settingsSection ?? "")
        .filter(Boolean);
      setOpen(Array.from(new Set([...open, ...ids])));
    },
    collapseAll: () => setOpen([]),
  };
}

export function SettingsSectionsProvider({ state, children }: { state: SectionState; children: ReactNode }) {
  return <SectionContext.Provider value={state}>{children}</SectionContext.Provider>;
}

export function SettingsSection({
  title,
  id,
  className = "",
  children,
}: {
  title: string;
  id?: string;
  className?: string;
  children?: ReactNode;
}) {
  const ctx = useContext(SectionContext);
  const key = id ?? sectionId(title);
  const open = ctx ? ctx.isOpen(key) : true;
  const bodyId = `settings-body-${key}`;
  return (
    <section
      className={`settings-section${ctx ? " collapsible" : ""}${open ? "" : " collapsed"}${className ? ` ${className}` : ""}`}
      data-settings-section={key}
    >
      {ctx ? (
        <h3>
          <button
            type="button"
            className="section-toggle"
            aria-expanded={open}
            aria-controls={bodyId}
            onClick={() => ctx.toggle(key)}
          >
            <Icon name={open ? "chevron-down" : "chevron-right"} />
            {title}
          </button>
        </h3>
      ) : (
        <h3>{title}</h3>
      )}
      {/* Kept mounted while collapsed so typed values and test results survive. */}
      <div id={bodyId} className="settings-section-body" hidden={!open}>
        {children}
      </div>
    </section>
  );
}
