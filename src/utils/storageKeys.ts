/**
 * All localStorage key strings used by the app.
 * Centralised here to avoid magic strings scattered across modules.
 */

export const STORAGE_KEYS = {
  /** Selected theme key */
  THEME: 'whisper_theme',
  /** Selected color palette id (Settings > Appearance) */
  PALETTE: 'whisper_palette',
  /** The selected palette's stylesheet, so index.html can apply it before
   *  the first paint. Empty for the default palette. */
  PALETTE_CSS: 'whisper_palette_css',
  /** The Mac app's last page zoom, written by the shell (macapp/shell/TitleBar.swift),
   *  so a reload keeps the title bar strip right after a zoom change */
  MAC_PAGE_ZOOM: 'whisper_mac_page_zoom',
  /** Sidebar collapsed boolean */
  SIDEBAR_COLLAPSED: 'whisper_sidebar_collapsed',
  /** Session pane width in px, from the last drag of its edge */
  SIDEBAR_WIDTH: 'whisper_sidebar_width',
  /** Git diff viewer size + position (resizable popup) */
  GIT_DIFF_GEOMETRY: 'whisper_git_diff_geometry',
  /** Settings dialog size + position (resizable popup) */
  SETTINGS_GEOMETRY: 'whisper_settings_geometry',
  /** Settings rail folded to a strip of icons: boolean */
  SETTINGS_RAIL_COLLAPSED: 'whisper_settings_rail_collapsed',
  /** Git diff viewer layout: 'split' or 'unified' */
  GIT_DIFF_LAYOUT: 'whisper_git_diff_layout',
  /** Settings > Costs: last range, granularity and split */
  COSTS_VIEW: 'whisper_costs_view',
  /** Agent reports this viewer has opened: a JSON list of the most recent
   *  keys, one per report agent (team id, report timestamp, agent id) */
  AGENT_REPORT_SEEN: 'whisper_agent_report_seen',
  /** The release version whose Update notice this viewer dismissed */
  UPDATE_DISMISSED: 'whisper_update_dismissed',
} as const;
