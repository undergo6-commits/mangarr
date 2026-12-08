export interface RootFolder {
  id: number;
  path: string;
  // fork: per-folder naming ("" = global) and default series types
  naming_template: string;
  naming_template_no_volume: string;
  content_types: string;
  // fork: source the files came from ("" = automatic, "-" = none); effective = applied now
  origin_source?: string;
  origin_effective?: string;
}

export interface KavitaLibrary {
  id: number;
  name: string;
  folders: string[];
}

export interface KavitaTestResult {
  ok: boolean;
  version: string;
  libraries: KavitaLibrary[];
}

export interface SourceLink {
  id: number;
  source_name: string;
  external_id: string;
  external_title: string;
  external_url: string;
}

export interface Chapter {
  id: number;
  number: number;
  volume: number | null;
  title: string;
  title_source: string;
  volume_source: string;
  title_locked: boolean;
  volume_locked: boolean;
  excluded: boolean;
  monitored: boolean;
  downloaded: boolean;
  file_path: string;
  available_sources: string | null;
  // where mangarr got the file ("" = adopted from disk) and its scanlation group
  file_source: string;
  file_group: string;
  listed_groups?: string; // fork: newline-separated groups the sources list
}

export interface ComicInfo {
  file_path: string;
  revision: string;
  exists: boolean;
  series: string | null;
  number: string | null;
  volume: string | null;
  title: string | null;
  page_count: string | null;
  actual_page_count: number;
}

// ---- fork ----
export interface SuwayomiStatus {
  enabled: boolean;
  url: string;
  reachable: boolean;
  version: string;
  error: string;
}

export interface SuwayomiExtension {
  pkg_name: string;
  name: string;
  lang: string;
  version: string;
  installed: boolean;
  has_update: boolean;
  obsolete: boolean;
  icon_url: string;
}

export interface SuwayomiSource {
  id: string;
  name: string;
  lang: string;
  extension: string;
  selected: boolean;
  mangarr_name: string;
}

export interface SuwayomiUpdates {
  checked_at: string | null;
  count: number;
  names: string[];
  error: string;
}

export interface QueueState {
  paused: boolean;
  active_direct: number;
  parallel_limit: number;
}

export interface DatabaseBackup {
  name: string;
  kind: "scheduled" | "manual" | "pre-restore" | "uploaded";
  created_at: string;
  size: number;
}

export interface DatabaseInfo {
  database_bytes: number;
  wal_bytes: number;
  tables: Record<string, number>;
  backups: DatabaseBackup[];
}

export interface HealthCheck {
  level: "error" | "warning" | "info";
  source: string;
  message: string;
  help: string;
}

export interface DiskSpace {
  path: string;
  label: string;
  total: number;
  free: number;
  available: boolean;
  error: string;
}

export interface SystemTask {
  id: string;
  name: string;
  interval: string;
  next_run: string | null;
  last_started: string | null;
  last_finished: string | null;
  last_duration: number | null;
  last_error: string;
  running: boolean;
}

export interface LogEntry {
  id: number;
  time: string;
  level: string;
  logger: string;
  message: string;
  exception: string;
}

export interface BlockItem {
  id: number;
  series_id: number | null;
  series_title: string;
  chapter_number: number | null;
  source_name: string;
  kind: string;
  title: string;
  error: string;
  transient: boolean;
  failed_at: string;
  expires_at: string;
}

export interface Blocklist {
  items: BlockItem[];
  cooldowns: { source_name: string; minutes_left: number }[];
  total: number;
  by_source: Record<string, number>;
}

export interface SystemStats {
  series_total: number;
  series_by_status: Record<string, number>;
  series_monitored: number;
  chapters_total: number;
  chapters_downloaded: number;
  chapters_missing_monitored: number;
  imported_7d: number;
  imported_30d: number;
  roots: { id: number; path: string; series: number; chapters_downloaded: number; size_bytes: number | null; files: number | null }[];
  sources: { source_name: string; imported_30d: number; failed_30d: number; chapters_on_disk: number }[];
  sizes_calculated_at: string | null;
  sizes_running: boolean;
}

export interface LibraryIssue {
  id: string;
  revision: string;
  series_id: number;
  series_title: string;
  chapter_id: number | null;
  chapter_number: number | null;
  kind: string;
  file_path: string;
  field: string;
  current_value: string | null;
  suggested_value: string | null;
  title: string;
  detail: string;
  ignored: boolean;
  created_at: string;
  updated_at: string;
}

export interface IssueScanResult {
  active: number;
  ignored: number;
}

export interface Series {
  id: number;
  anilist_id: number | null;
  mangaupdates_id: number | null;
  title: string;
  english_title: string;
  alt_titles: string;
  description: string;
  status: string;
  year: number | null;
  cover_url: string;
  banner_url: string;
  genres: string;
  monitored: boolean;
  root_folder_id: number | null;
  folder_name: string;
  folder_pinned: boolean;
  total_chapters: number | null;
  total_volumes: number | null;
  added_at: string;
  // main (whole-numbered) chapters only — these define "fully downloaded"
  chapter_count: number;
  downloaded_count: number;
  // decimal chapters (60.5 …), tracked and searched but never blocking completion
  special_count: number;
  special_downloaded_count: number;
  monitor_mode: MonitorMode;
  monitor_from: number | null;
  provider_title: string;
  title_english: string;
  title_romaji: string;
  title_native: string;
  title_locked: boolean;
}

export type MonitorMode = "all" | "missing" | "future" | "from_chapter" | "latest_volume" | "none";

/** Result of a library mass edit; series listed in `problems` kept their
 * old root folder (the rest of the edit still applied to them). */
export interface SeriesEditorResult {
  updated: number;
  moved: number;
  problems: { series_id: number; title: string; detail: string }[];
}

export interface SeriesDetail extends Series {
  search_title: string;
  search_templates: string;
  chapters: Chapter[];
  source_links: SourceLink[];
  refreshing: boolean;
  source_priority: string[];
  blocked_sources: string[];
  preferred_groups: string[];
  blocked_groups: string[];
  upgrades_enabled: boolean;
  upgrade_cutoff: string;
  merge_volumes: boolean;
  chapter_list_mode: string; // fork: "" (global) | "main" | "all"
  // enabled download sources: global order, and the order grabs use here
  global_source_order: string[];
  effective_source_order: string[];
  match_warnings?: string[];
  identity_state?: string;
  identity_reason?: string;
  // release rhythm from MangaUpdates release dates
  cadence_days: number | null;
  cadence_label: string;
  last_released_at: string | null;
  next_expected_at: string | null;
}

export interface SeriesGroup {
  source_name: string;
  group: string;
  chapters: number;
}

export interface MetadataResult {
  provider: string;
  provider_id: string;
  title: string;
  preferred_title: string;
  english_title: string;
  matched_title: string;
  alt_titles: string[];
  description: string;
  status: string;
  year: number | null;
  cover_url: string;
  genres: string[];
  total_chapters: number | null;
  total_volumes: number | null;
  in_library: boolean;
  kind?: string;
}

export interface FolderPreview {
  folder_name: string;
  path: string;
  exists: boolean;
  matched: boolean;
  default_folder_name: string;
}

export interface Release {
  kind: "direct" | "torrent";
  source_name: string;
  title: string;
  chapter_id: number | null;
  chapter_number: number | null;
  external_id: string;
  group: string;
  url: string;
  magnet: string;
  size_bytes: number;
  seeders: number;
  leechers: number;
}

export interface QueueItem {
  id: number;
  series_id: number | null;
  chapter_id: number | null;
  kind: string;
  status: string;
  title: string;
  source_name: string;
  progress: number;
  error: string;
  created_at: string;
  series_title: string;
}

export interface HistoryItem {
  id: number;
  series_id: number | null;
  event: string;
  detail: string;
  source_name: string;
  created_at: string;
  series_title: string;
}

export interface WantedItem {
  chapter_id: number;
  series_id: number;
  series_title: string;
  cover_url: string;
  number: number;
  volume: number | null;
  title: string;
}

export interface SystemStatus {
  version: string;
  series_count: number;
  chapter_count: number;
  downloaded_count: number;
  queue_count: number;
}

export type Settings = Record<string, string>;

export interface ApiKey {
  id: number;
  name: string;
  key: string;
  created_at: string;
  last_used_at: string | null;
}

export interface ScanResult {
  folder: string;
  folder_exists: boolean;
  matched_chapters: number;
  added_chapters: number;
  volume_files: number;
  cleared: number;
  unmatched: string[];
}

export interface VolumeResyncResult {
  has_data: boolean;
  assigned: number;
  changed: number;
  repointed: number;
  cleared: number;
}

export interface VolumeDiffRow {
  number: number;
  old_volume: number | null;
  new_volume: number | null;
}

export interface VolumeMappingRow {
  number: number;
  volume: number | null;
}

export interface VolumeCandidate {
  source: string;
  map_size: number;
  assigned: number;
  changed: number;
  repointed: number;
  cleared: number;
  has_changes: boolean;
  diff: VolumeDiffRow[];
  mapping: VolumeMappingRow[];
}

export interface VolumeResyncPreview {
  candidates: VolumeCandidate[];
  /** true when volumes are turned off, so there is nothing to review */
  chapters_only?: boolean;
}

export interface RenameItem {
  chapter_ids: number[];
  current_path: string;
  current_name: string;
  new_path: string;
  new_name: string;
  conflict: boolean;
}

export interface RenameOutcome {
  current_name: string;
  new_name: string;
  status: string;
  detail: string;
}

export interface SeriesFile {
  covered_count: number;
  path: string;
  name: string;
  is_dir: boolean;
  chapter_number: number | null;
  volume_number: number | null;
  matched_chapter_id: number | null;
}

export interface CleanupFile {
  path: string;
  name: string;
  size: number;
  referenced: boolean;
  keep: boolean;
}

export interface CleanupGroup {
  label: string;
  files: CleanupFile[];
}

export interface CleanupPlan {
  groups: CleanupGroup[];
  orphans: CleanupFile[];
  overlaps: CleanupFile[];
}

export interface SourceCandidate {
  source_name: string;
  external_id: string;
  title: string;
  url: string;
  alt_titles: string[];
  cover_url: string;
  description: string;
}

export interface SourceChapterPreview {
  source_name: string;
  external_id: string;
  count: number;
  whole_count: number;
  decimal_count: number;
  split_count: number;
  first: number[];
  last: number[];
  tracked_whole: number;
  covered_whole: number;
  untracked_count: number;
  untracked_sample: number[];
  style: "whole" | "split" | "mismatch" | "empty";
  note: string;
}

export interface SeriesFolder {
  id: number | null;
  path: string;
  resolved: string;
  primary: boolean;
  exists: boolean;
  volume_offset: number | null;
  origin?: string;
}

export interface FilesystemEntry {
  name: string;
  path: string;
}

export interface FilesystemList {
  path: string;
  parent: string | null;
  entries: FilesystemEntry[];
}

export interface CalendarRelease {
  series_id: number;
  series_title: string;
  cover_url: string;
  chapter_id: number;
  number: number;
  volume: number | null;
  title: string;
  released_at: string;
  downloaded: boolean;
  monitored: boolean;
}

export interface CalendarExpected {
  series_id: number;
  series_title: string;
  cover_url: string;
  expected_at: string;
  cadence_days: number;
  cadence_label: string;
  last_released_at: string;
  last_number: number | null;
  overdue: boolean;
  monitored: boolean;
}

export interface CalendarData {
  released: CalendarRelease[];
  expected: CalendarExpected[];
}

export interface RelatedTitle {
  provider: "anilist" | "mangaupdates";
  provider_id: string;
  title: string;
  english_title: string;
  alt_titles: string[];
  cover_url: string;
  year: number | null;
  status: string;
  format: string;
  relation: string;
  in_library_series_id: number | null;
}

export interface RelatedData {
  relations: RelatedTitle[];
  recommendations: RelatedTitle[];
}

export interface ImportFolder {
  name: string;
  path: string;
  file_count: number;
  query: string;
}

export interface ImportMatch {
  candidates: MetadataResult[];
  best: number | null;
}

export interface LibraryImportResult {
  folder_name: string;
  status: "added" | "exists" | "failed";
  series_id: number | null;
  detail: string;
}

export type ImportListKind = "anilist" | "myanimelist" | "mangadex" | "mangaupdates";

export interface ImportListProvider {
  kind: ImportListKind;
  label: string;
  statuses: Record<string, string>;
  default_statuses: string[];
  needs_username: boolean;
  needs_password: boolean;
  needs_client_id: boolean;
}

export interface ImportListConfig {
  name: string;
  kind: ImportListKind;
  enabled: boolean;
  username: string;
  password: string;
  client_id: string;
  statuses: string[];
  root_folder_id: number;
  monitored: boolean;
  monitor_mode: MonitorMode;
  search_now: boolean;
}

export interface ImportList extends ImportListConfig {
  id: number;
  last_synced_at: string | null;
  last_error: string;
  entry_counts: Record<string, number>;
}

export interface ImportListEntry {
  id: number;
  key: string;
  title: string;
  anilist_id: number | null;
  mangaupdates_id: number | null;
  status: "added" | "existing" | "failed" | "skipped";
  detail: string;
  series_id: number | null;
  first_seen_at: string;
}

export interface ImportListPreviewItem {
  key: string;
  title: string;
  cover_url: string;
  year: number | null;
  action: "add" | "in_library" | "seen";
  series_id: number | null;
}

export interface ImportListSyncResult {
  fetched: number;
  added: number;
  existing: number;
  failed: number;
}
