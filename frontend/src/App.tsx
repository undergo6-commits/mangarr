import { useState } from "react";
import { Navigate, Route, Routes } from "react-router-dom";
import CommandPalette from "./components/CommandPalette";
import Sidebar from "./components/Sidebar";
import Library from "./pages/Library";
import AddSeries from "./pages/AddSeries";
import Calendar from "./pages/Calendar";
import ImportLists from "./pages/ImportLists";
import LibraryImport from "./pages/LibraryImport";
import SeriesDetail from "./pages/SeriesDetail";
import Activity from "./pages/Activity";
import Wanted from "./pages/Wanted";
import Settings from "./pages/Settings";
import Issues from "./pages/Issues";
import Catalog from "./pages/Catalog";
import Database from "./pages/Database";
import { SystemBlocklist, SystemCleanup, SystemLogs, SystemStatus, SystemStats, SystemTasks } from "./pages/System";
import { SystemSources } from "./pages/SystemSources";
import { SystemPerformance } from "./pages/SystemPerformance";
import { SystemMatchCheck } from "./pages/SystemMatchCheck";
import { SuwayomiUpdateBanner, useSuwayomiLabels } from "./components/SuwayomiSettings";

export default function App() {
  const [paletteOpen, setPaletteOpen] = useState(false);
  useSuwayomiLabels();
  return (
    <div className="app">
      <Sidebar onSearch={() => setPaletteOpen(true)} />
      <CommandPalette open={paletteOpen} setOpen={setPaletteOpen} />
      <div className="main">
        <SuwayomiUpdateBanner />
        <Routes>
          <Route path="/" element={<Library />} />
          <Route path="/add" element={<AddSeries />} />
          <Route path="/add/import" element={<LibraryImport />} />
          <Route path="/add/lists" element={<ImportLists />} />
          <Route path="/calendar" element={<Calendar />} />
          <Route path="/series/:id" element={<SeriesDetail />} />
          <Route path="/activity" element={<Activity />} />
          <Route path="/wanted" element={<Wanted />} />
          <Route path="/catalog" element={<Catalog />} />
          <Route path="/issues" element={<Issues />} />
          <Route path="/settings" element={<Settings />} />
          <Route path="/system" element={<Navigate to="/system/status" replace />} />
          <Route path="/system/status" element={<SystemStatus />} />
          <Route path="/system/tasks" element={<SystemTasks />} />
          <Route path="/system/logs" element={<SystemLogs />} />
          <Route path="/system/blocklist" element={<SystemBlocklist />} />
          <Route path="/system/stats" element={<SystemStats />} />
          <Route path="/system/performance" element={<SystemPerformance />} />
          <Route path="/system/cleanup" element={<SystemCleanup />} />
          <Route path="/system/sources" element={<SystemSources />} />
          <Route path="/system/match-check" element={<SystemMatchCheck />} />
          <Route path="/system/database" element={<Database />} />
          <Route path="*" element={<Navigate to="/" replace />} />
        </Routes>
      </div>
    </div>
  );
}
