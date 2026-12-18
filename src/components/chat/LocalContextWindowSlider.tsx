import React, { useCallback, useMemo, useRef, useState } from 'react';
import { useSettingsStore } from '@/stores/settingsStore';
import { sessionModelView, useSessionModelSettings } from '@/stores/sessionModelSettings';
import { useUIStore } from '@/stores/uiStore';
import { useDismiss } from '@/hooks/useDismiss';
import { useTheme } from '@/providers/ThemeProvider';
import { loadLocalModel } from '@/api/localModel';
import { StardustSlider, parseColor, type RGB } from '@/components/chat/StardustSlider';

// 32K is the default and the floor: the full tool pool is always advertised and
// its prompt alone is ~12K tokens, so a smaller window leaves no room for the
// transcript and conversation. The CEILING is the model's own maximum, read
// from its weights (ModelEntry.max_ctx), so the slider follows the model instead
// of a fixed cap.
const FLOOR = 32768;
const FALLBACK_MAX = 262144; // used only until a model's real max is readable
const fmt = (n: number) => `${Math.round(n / 1024)}K`;

// Orb colours (teal to red) sampled across the marks, so the orb warms as the
// window grows. Separate light/dark ramps keep it legible on both composers.
const CTX_COLORS_LIGHT = ['#1d9e75', '#ba7517', '#d85a30', '#e24b4a'];
const CTX_COLORS_DARK = ['#5dcaa5', '#ef9f27', '#f0997b', '#f09595'];

const clamp = (value: number, lo: number, hi: number): number =>
  Math.max(lo, Math.min(value, hi));

/** Power-of-two marks from the 32K floor up to the model's maximum, with the
 *  real maximum always included as the last mark (so the slider can reach it
 *  even when it is not a power-of-two step). A model whose max is below the
 *  floor yields a single mark. */
function buildMarks(maxCtx: number): number[] {
  const floor = Math.min(FLOOR, maxCtx);
  const marks: number[] = [];
  for (let m = floor; m < maxCtx; m *= 2) marks.push(m);
  marks.push(maxCtx);
  return Array.from(new Set(marks)).sort((a, b) => a - b);
}

const nearestMarkIndex = (marks: number[], value: number): number =>
  marks.reduce(
    (best, m, i) => (Math.abs(m - value) < Math.abs(marks[best] - value) ? i : best),
    0,
  );

/**
 * Toolbar control (on-device models only) to set the local model's context
 * window: a badge that opens a slider popover. The slider's range comes from the
 * model: 32K up to its own maximum.
 *
 * GGUF (llama-server): the slider is live. Because llama.cpp fixes n_ctx at load
 * time, committing a different size RELOADS the model at that size behind the
 * shared "loading model" banner.
 *
 * MLX (mlx_lm): there is no --ctx-size flag, so the window is the model's own and
 * the slider cannot change it; the badge is shown read-only (grayed) at the
 * model's value.
 *
 * Hidden for cloud models. The chosen value is persisted (localStorage) by the
 * store.
 */
export const LocalContextWindowSlider: React.FC<{ sessionId: string | null }> = ({ sessionId }) => {
  const view = useSessionModelSettings(sessionId);
  const model = view.models.find((m) => m.key === view.selectedModel);
  const ctx = useSettingsStore((s) => s.localContextWindow);
  const setCtx = useSettingsStore((s) => s.setLocalContextWindow);
  const modelLoading = useUIStore((s) => s.modelLoading);
  const { resolvedTheme } = useTheme();
  const [open, setOpen] = useState(false);
  const ref = useRef<HTMLDivElement>(null);

  const isMlx = model?.engine === 'mlx';
  const maxCtx = model?.max_ctx ?? FALLBACK_MAX;
  const marks = useMemo(() => buildMarks(maxCtx), [maxCtx]);
  // The size the resident model was last (re)loaded at. We reload only when the
  // committed value actually differs, so opening and closing without a change
  // never reloads.
  const appliedRef = useRef(ctx);

  // Per-mark orb colours, re-read on theme change: sample the 4-stop ramp across
  // however many marks the model yields.
  const readColors = useCallback((): RGB[] => {
    const ramp = (resolvedTheme === 'dark' ? CTX_COLORS_DARK : CTX_COLORS_LIGHT).map(parseColor);
    const n = marks.length;
    if (n <= 1) return [ramp[0]];
    return marks.map((_, i) => ramp[Math.round((i / (n - 1)) * (ramp.length - 1))]);
  }, [resolvedTheme, marks]);

  // Commit on close: if the size changed, reload the model at the new size
  // (clamped to the model's range). Reads live store values so a stale closure
  // can't reload the wrong size. MLX never commits (its slider is read-only).
  const commit = async () => {
    setOpen(false);
    const st = useSettingsStore.getState();
    const own = sessionModelView(sessionId);
    const m = own.models.find((x) => x.key === own.selectedModel);
    if (!m?.is_local || m.engine === 'mlx') return;
    const cap = m.max_ctx ?? FALLBACK_MAX;
    const liveCtx = clamp(st.localContextWindow, Math.min(FLOOR, cap), cap);
    // Keep the stored value inside this model's range (switching models can
    // leave a larger value behind), so the chip and the turn agree.
    if (liveCtx !== st.localContextWindow) st.setLocalContextWindow(liveCtx);
    if (liveCtx === appliedRef.current) return;
    appliedRef.current = liveCtx;
    void loadLocalModel(m.key, m.name, liveCtx);
  };

  useDismiss(ref, () => void commit(), { enabled: open });

  if (!model?.is_local) return null;

  const busy = modelLoading !== null;
  // Nothing to choose: MLX (the model owns the window) or a model whose maximum
  // is at the floor. Show the value read-only.
  const fixed = isMlx || marks.length <= 1;

  if (fixed) {
    const shown = isMlx ? maxCtx : marks[0];
    return (
      <div className="toolbar-dropdown-wrap">
        <button
          type="button"
          className="ctx-badge"
          id="ctxBadge"
          disabled
          title={
            isMlx
              ? 'Context window is set by the MLX model and cannot be changed here'
              : 'This model supports a single context size'
          }
        >
          {fmt(shown)} ctx
        </button>
      </div>
    );
  }

  const value = clamp(ctx, Math.min(FLOOR, maxCtx), maxCtx);
  const idx = nearestMarkIndex(marks, value);

  return (
    <div className="toolbar-dropdown-wrap" ref={ref}>
      <button
        type="button"
        className="ctx-badge"
        id="ctxBadge"
        title={`Context window: ${fmt(value)} tokens (max ${fmt(maxCtx)}). Click to change (reloads the model)`}
        onClick={() => {
          if (open) {
            void commit(); // closing via the badge commits too
          } else {
            setOpen(true);
          }
        }}
      >
        {fmt(value)} ctx
      </button>
      <div className="toolbar-dropdown effort-pop ctx-pop" style={{ display: open ? 'block' : 'none' }}>
        <div className="effort-pop-row">
          <span className="effort-pop-label">Context window</span>
          <span className="effort-pop-val">{fmt(value)} tokens</span>
        </div>
        {open && (
          <StardustSlider
            count={marks.length}
            value={idx}
            onChange={(i) => setCtx(marks[i])}
            readColors={readColors}
            colorKey={resolvedTheme}
            ariaLabel="Context window size"
            valueText={(i) => `${fmt(marks[i])} tokens`}
            disabled={busy}
          />
        )}
        <div className="effort-pop-ticks">
          {marks.map((m, i) => (
            <button
              type="button"
              key={m}
              className={`effort-pop-tick${i === idx ? ' active' : ''}`}
              disabled={busy}
              onClick={() => setCtx(m)}
            >
              {fmt(m)}
            </button>
          ))}
        </div>
        <div className="effort-pop-note">
          {busy ? 'Reloading the model at the new size…' : 'Changing this reloads the model at the new size.'}
        </div>
      </div>
    </div>
  );
};
