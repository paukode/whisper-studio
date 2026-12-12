import React, { useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { get, put } from '@/api/client';
import { useSettingsStore } from '@/stores/settingsStore';
import { useSessionStore } from '@/stores/sessionStore';
import { sessionModelView } from '@/stores/sessionModelSettings';
import { useUIStore } from '@/stores/uiStore';

/** One row of GET/PUT /api/config/models-disabled: a chat-catalog model with
 *  its hide state. Disabled models stay in this list (or they could never be
 *  re-enabled) — they are only hidden from the composer's model picker. */
export interface ModelVisibilityRow {
  key: string;
  label: string;
  is_local: boolean;
  disabled: boolean;
}

export interface ModelsDisabledResponse {
  disabled: string[];
  models: ModelVisibilityRow[];
}

const fetchModelsDisabled = () =>
  get<ModelsDisabledResponse>('/api/config/models-disabled');
const saveModelsDisabled = (disabled: string[]) =>
  put<ModelsDisabledResponse & { ok: boolean }>('/api/config/models-disabled', { disabled });

/**
 * Settings > Models: per-model visibility toggles for the chat catalog.
 *
 * Lists EVERY chat model (cloud and on-device, including currently hidden
 * ones) with an on/off switch. All models are on by default; toggling one off
 * adds its key to `chat_models_disabled` in the USER config via the dedicated
 * endpoint (the raw config editor writes the same key), and the composer's
 * picker store is refreshed immediately so the model appears/disappears
 * without a reload. Hiding a model never touches its downloaded weights —
 * those stay manageable in the download list above.
 */
export const ChatModelVisibility: React.FC = () => {
  const queryClient = useQueryClient();
  const addToast = useUIStore((s) => s.addToast);
  const [busyKey, setBusyKey] = useState<string | null>(null);

  const query = useQuery({
    queryKey: ['models-disabled'],
    queryFn: fetchModelsDisabled,
  });
  const rows = query.data?.models ?? [];
  const disabled = query.data?.disabled ?? [];

  const onToggle = async (row: ModelVisibilityRow) => {
    const next = row.disabled ? disabled.filter((k) => k !== row.key) : [...disabled, row.key];
    // Read the selections BEFORE the picker store refreshes and may fall back:
    // the model of the chat in view and the latest pick (a new chat's model).
    const selected = new Set([
      sessionModelView(useSessionStore.getState().currentSessionId).selectedModel,
      useSettingsStore.getState().selectedModel,
    ]);
    setBusyKey(row.key);
    try {
      const res = await saveModelsDisabled(next);
      // The response IS the post-save list; render from it rather than refetching.
      queryClient.setQueryData(['models-disabled'], {
        disabled: res.disabled,
        models: res.models,
      });
      if (!row.disabled && selected.has(row.key)) {
        addToast({
          type: 'info',
          message: `${row.label} was a selected chat model. While it is hidden, chats that chose it use another model, and they get it back when you show it again.`,
          duration: 6000,
        });
      }
      // Update the composer picker live; loadModels keeps a still-valid
      // latest pick and falls back the same way initial selection does. A
      // chat's stored model is never rewritten: it resolves at read time.
      await useSettingsStore.getState().loadModels();
    } catch (e) {
      addToast({
        type: 'error',
        message: `Could not update ${row.label}: ${e instanceof Error ? e.message : 'request failed'}`,
        duration: 8000,
      });
    } finally {
      setBusyKey(null);
    }
  };

  return (
    <div className="models-section">
      <h4 className="models-section-title">Chat model visibility</h4>
      <p className="models-section-desc">
        Toggle any chat model off to hide it from the picker. Weights stay manageable above.
      </p>
      {query.isError && (
        <p className="settings-empty" role="alert">
          Could not load the chat model list.
        </p>
      )}
      {query.isLoading && <p className="settings-empty">Loading chat models…</p>}
      <div className="settings-list">
        {rows.map((m) => (
          <div key={m.key} className="settings-item" data-testid={`model-visibility-${m.key}`}>
            <div className="settings-item-info">
              <div
                className="settings-item-name"
                style={{ display: 'flex', alignItems: 'center', gap: 8 }}
              >
                {m.label}
                {m.is_local && <span className="model-local-badge">Local</span>}
                {m.disabled && (
                  <span
                    style={{
                      fontSize: 12,
                      fontWeight: 600,
                      padding: '2px 8px',
                      borderRadius: 999,
                      whiteSpace: 'nowrap',
                      color: 'var(--text-secondary)',
                      background: 'var(--bg-hover)',
                    }}
                  >
                    Hidden from picker
                  </span>
                )}
              </div>
            </div>
            <div className="settings-item-actions">
              <label
                className="toggle-switch"
                title={m.disabled ? 'Hidden from the model picker' : 'Visible in the model picker'}
              >
                <input
                  type="checkbox"
                  checked={!m.disabled}
                  disabled={busyKey === m.key}
                  onChange={() => void onToggle(m)}
                  aria-label={`Toggle ${m.label} in the model picker`}
                />
                <span className="toggle-slider"></span>
              </label>
            </div>
          </div>
        ))}
      </div>
    </div>
  );
};
