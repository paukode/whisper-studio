import React, { useState } from 'react';
import { useSettingsStore } from '@/stores/settingsStore';
import type { ModelEntry, ModelMode } from '@/types/settings';

/** The one-shot writer's value when nothing is stored: the cloud backend,
 *  which is also the server's fallback for an unset capability. */
const WRITER_DEFAULT = 'haiku';

/** The one-shot writer choices the server accepts
 *  (server/infrastructure/oneshot.py resolve_map_engine): Haiku, an installed
 *  on-device model, the active local model, or Off. A stored key that is no
 *  longer installed stays listed, so the select shows what is saved; the
 *  server refuses to run it until the user picks another. */
function writerOptions(models: ModelEntry[], stored: string): [string, string][] {
  const local: [string, string][] = models.filter((m) => m.is_local).map((m) => [m.key, m.name]);
  const options: [string, string][] = [
    ['haiku', 'Claude Haiku (Bedrock)'],
    ...local,
    ['local', 'On-device (follows the active local model)'],
    ['none', 'Off'],
  ];
  if (!options.some(([value]) => value === stored)) {
    options.push([stored, `${stored} (not installed)`]);
  }
  return options;
}

const MODE_BLURB: Record<ModelMode, string> = {
  cloud: 'Everything runs on Amazon Bedrock. Nothing is downloaded or loaded on your machine.',
  hybrid: 'Chat offers every model. Pick where the one-shot writer runs below.',
  local: 'Everything runs on-device. Models load lazily when you start a session; nothing calls Bedrock.',
};

export const ModelModePanel: React.FC = () => {
  const mode = useSettingsStore((s) => s.config.modelMode);
  const backends = useSettingsStore((s) => s.config.backends);
  const models = useSettingsStore((s) => s.models);
  const setModelMode = useSettingsStore((s) => s.setModelMode);
  const setBackend = useSettingsStore((s) => s.setBackend);

  // Changes persist immediately and the composer's model picker follows the
  // mode live (setModelMode re-reads /api/models once the mode is saved). A
  // loaded on-device model is set up at startup, so it only fully switches on
  // a reload. Rather than interrupt with a modal, surface a non-blocking
  // banner that stays until they reload.
  const [pendingReload, setPendingReload] = useState(false);

  const changeMode = (next: ModelMode) => {
    if (next === mode) return;
    setModelMode(next);
    setPendingReload(true);
  };

  const writer = backends.summary_llm ?? WRITER_DEFAULT;
  const changeWriter = (backend: string) => {
    if (writer === backend) return;
    setBackend('summary_llm', backend);
  };

  return (
    <div className="settings-form" style={{ maxWidth: 560 }}>
      <p className="settings-hint">
        Where models run. The mode also decides which chat models the toolbar picker
        offers: Local offers only on-device models.
      </p>

      {pendingReload && (
        <div
          role="status"
          style={{
            display: 'flex', alignItems: 'center', justifyContent: 'space-between',
            gap: 12, padding: '10px 12px', marginBottom: 12, borderRadius: 8,
            background: 'var(--accent-dim)', border: '1px solid var(--accent)',
          }}
        >
          <span style={{ fontSize: 13, color: 'var(--text-primary)' }}>
            Saved. The model picker already follows the new mode; reload the app to switch
            a loaded on-device model too.
          </span>
          <button
            type="button"
            className="btn btn-primary btn-sm"
            style={{ flexShrink: 0 }}
            onClick={() => window.location.reload()}
          >
            Reload now
          </button>
        </div>
      )}

      <label htmlFor="modelModeSelect">Mode</label>
      <select
        id="modelModeSelect"
        className="settings-input"
        value={mode}
        onChange={(e) => changeMode(e.target.value as ModelMode)}
      >
        <option value="cloud">Cloud (all Bedrock)</option>
        <option value="hybrid">Hybrid (pick per capability)</option>
        <option value="local">Local (all on-device)</option>
      </select>
      <p className="settings-hint">{MODE_BLURB[mode]}</p>

      {mode === 'hybrid' && (
        <div className="settings-list" style={{ marginTop: 8 }}>
          <div className="settings-form" style={{ marginBottom: 10 }}>
            <label htmlFor="backend-summary_llm">One-shot writer (long summaries)</label>
            <select
              id="backend-summary_llm"
              className="settings-input"
              value={writer}
              onChange={(e) => changeWriter(e.target.value)}
            >
              {writerOptions(models, writer).map(([value, text]) => (
                <option key={value} value={value}>{text}</option>
              ))}
            </select>
            <p className="settings-hint">
              When a transcript is too long for the chat model, this model condenses it part by
              part before the chat model writes the summary. Off cuts the transcript to fit instead.
            </p>
          </div>
        </div>
      )}

      <p className="settings-hint" style={{ marginTop: 12 }}>
        Install on-device chat models from Settings &gt; Models &gt; Discover.
      </p>
    </div>
  );
};
