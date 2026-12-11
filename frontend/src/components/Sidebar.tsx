import { Icon, type IconName } from "./Icon";
import { NavLink } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { api, appVersion } from "../api/client";
import type { HealthCheck, LibraryIssue, Settings } from "../api/types";
import { suwayomiWebUrl } from "./SuwayomiSettings";
import { paletteShortcut } from "./CommandPalette";

// Small, scalable pirate-themed navigation marks; functional icons stay unchanged.
// Drawn in currentColor: .pirate-nav-icon (index.css) makes them gold and keeps
// the hover / active states visible.
function PirateNavIcon({ name }: { name: IconName }) {
  const paths: Partial<Record<IconName, string>> = {
    library: "M3 11h18v10H3z M3 11V8a5 5 0 0 1 5-5h8a5 5 0 0 1 5 5v3 M10 11v5h4v-5 M3 18h18",
    add: "M3 4h7l2 2 2-2h7v16h-7l-2 2-2-2H3z M12 6v14 M15 11h5 M17.5 8.5v5",
    calendar: "M4 5h16v16H4z M8 2v6 M16 2v6 M4 10h16 M8 14h2 M14 14h2 M8 17h2 M14 17h2",
    bookmark: "M3 4h5l4 3 4-3h5v15h-5l-4 3-4-3H3z M12 7v15 M6 9h3 M6 13h3 M15 9h3 M15 13h3",
    activity: "M6 3h15v4h-3v13H3v-4h3z M9 8h6 M9 12h6 M9 16h6",
    wanted: "M5 3h14v18H5z M8 7h8 M9 13a3 3 0 1 1 6 0 M8 18v-2l4-2 4 2v2z",
    warning: "M3 5l6-2 6 3 6-2v15l-6 2-6-3-6 2z M9 3v15 M15 6v4 M15 13v3 M15 19v2",
    settings: "M12 2v20 M2 12h20 M5 5l14 14 M19 5L5 19 M12 4a8 8 0 1 0 0 16 8 8 0 0 0 0-16 M12 9a3 3 0 1 0 0 6 3 3 0 0 0 0-6",
    database: "M12 6v15 M7 10h10 M3 14v4l4-2 M21 14v4l-4-2 M3 18q9 9 18 0 M12 2a2 2 0 1 0 0 4 2 2 0 0 0 0-4",
    external: "M14 4h6v6 M20 4l-9 9 M18 14v6H4V6h6",
    search: "M3 15l3 3 13-10-3-4z M14 5l4 5 M5 13l4 5 M3 15l-1 3 3 3 3-2",
  };
  const path = paths[name];
  return path ? <svg width="18" height="18" viewBox="0 0 24 24" fill="none" className="pirate-nav-icon" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true" focusable="false"><path d={path} /></svg> : <Icon name={name} />;
}

const items: { to: string; label: string; icon: IconName }[] = [
  { to: "/", label: "Library", icon: "library" },
  { to: "/add", label: "Add New", icon: "add" },
  { to: "/calendar", label: "Calendar", icon: "calendar" },
  { to: "/catalog", label: "Catalog", icon: "bookmark" },
  { to: "/activity", label: "Activity", icon: "activity" },
  { to: "/wanted", label: "Wanted", icon: "wanted" },
  { to: "/issues", label: "Issues", icon: "warning" },
  { to: "/settings", label: "Settings", icon: "settings" },
  { to: "/system", label: "System", icon: "database" },
];

export default function Sidebar({ onSearch }: { onSearch: () => void }) {
  // fork: counts only; the full list can be tens of thousands of rows
  const { data: queueSummary } = useQuery({
    queryKey: ["queue", "summary"],
    queryFn: () => api.get<{ total: number }>("/queue/summary"),
    refetchInterval: 5000,
  });
  const { data: issues } = useQuery({
    queryKey: ["issues", false],
    queryFn: () => api.get<LibraryIssue[]>("/issues?ignored=false"),
    refetchInterval: 30000,
  });

  const { data: health } = useQuery({
    queryKey: ["health"],
    queryFn: () => api.get<HealthCheck[]>("/system/health"),
    refetchInterval: 60000,
  });
  const { data: settings } = useQuery({
    queryKey: ["settings"],
    queryFn: () => api.get<Settings>("/settings"),
  });
  const suwayomiLink = suwayomiWebUrl(settings);

  const problems = (health ?? []).filter((c) => c.level !== "info");
  const healthError = problems.some((c) => c.level === "error");

  return (
    <div className="sidebar">
      <div className="sidebar-logo">
        <img className="logo-mark" src="/branding/icon-64.png" alt="" />
        mangarr
      </div>
      <button type="button" className="sidebar-search" onClick={onSearch}>
        <span className="icon"><PirateNavIcon name="search" /></span>
        Go to…
        <kbd>{paletteShortcut}</kbd>
      </button>
      <nav>
        {items.map((item) => (
          <NavLink
            key={item.to}
            to={item.to}
            end={item.to === "/"}
            className={({ isActive }) => `nav-item${isActive ? " active" : ""}`}
          >
            <span className="icon"><PirateNavIcon name={item.icon} /></span>
            {item.label}
            {item.to === "/activity" && queueSummary && queueSummary.total > 0 && (
              <span className="nav-badge">{queueSummary.total.toLocaleString()}</span>
            )}
            {item.to === "/issues" && issues && issues.length > 0 && (
              <span className="nav-badge warning">{issues.length}</span>
            )}
            {item.to === "/system" && problems.length > 0 && (
              <span className={`nav-badge${healthError ? " error" : " warning"}`} title="Health checks need attention">
                {problems.length}
              </span>
            )}
          </NavLink>
        ))}
        {suwayomiLink && (
          <a className="nav-item" href={suwayomiLink} target="_blank" rel="noopener noreferrer"
            title="Open Suwayomi in a new tab">
            <span className="icon"><PirateNavIcon name="external" /></span>
            Suwayomi
          </a>
        )}
      </nav>
      <div className="sidebar-footer">v{appVersion()}</div>
    </div>
  );
}
