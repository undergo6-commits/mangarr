import { Icon, type IconName } from "./Icon";
import { NavLink } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { api, appVersion } from "../api/client";
import type { HealthCheck, LibraryIssue } from "../api/types";
import { paletteShortcut } from "./CommandPalette";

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
  const problems = (health ?? []).filter((c) => c.level !== "info");
  const healthError = problems.some((c) => c.level === "error");

  return (
    <div className="sidebar">
      <div className="sidebar-logo">
        <img className="logo-mark" src="/mangarr-icon.svg" alt="" />
        mangarr
      </div>
      <button type="button" className="sidebar-search" onClick={onSearch}>
        <span className="icon"><Icon name="search" /></span>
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
            <span className="icon"><Icon name={item.icon} /></span>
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
      </nav>
      <div className="sidebar-footer">v{appVersion()}</div>
    </div>
  );
}
