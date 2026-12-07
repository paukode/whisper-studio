/**
 * Approval preview for a NEW workflow script. Shows the phases as a
 * stepper, the script (collapsible), the budget, and Approve/Deny. Approve
 * launches the run via the REST API; the run then executes detached and its
 * completion arrives as a WorkflowRunCard.
 */
import React, { useState } from 'react';
import { launchRun } from '@/api/workflows';
import { useSessionStore } from '@/stores/sessionStore';
import { useWorkflowStore } from '@/stores/workflowStore';
import { WorkflowRunCard } from '@/components/chat/WorkflowRunCard';
import { ICON } from '@/components/chat/activityIcons';

interface Preview {
  script: string;
  name?: string;
  description?: string;
  phases?: unknown[];
  budget_tokens?: number | null;
  args?: unknown;
  model_id?: string;
  /** The session's effort at the moment the model proposed this run. Replayed
   *  on approval so clicking Approve does not quietly reason shallower than an
   *  auto-approved launch would have. */
  effort_label?: string;
  /** The resolved root every agent this run spawns will be pinned to, frozen
   *  at the moment the script was proposed. Shown so the user approves the
   *  actual folder, and replayed on approval unchanged: a workspace switch
   *  during the approval delay must not silently redirect an already-shown
   *  run to a different repo. */
  workspace_path?: string;
  /** The earlier run of this chat that this card resumes. */
  resume_from_run_id?: string;
}

function phaseTitle(p: unknown): string {
  if (typeof p === 'string') return p;
  if (p && typeof p === 'object' && 'title' in p) return String((p as { title: unknown }).title);
  return String(p);
}

// A preview message persists in chat history, but the approve state is
// component-local, so a page reload would reset it to 'idle' and let the SAME
// script be launched twice. We remember launched (previewKey -> runId) in
// localStorage so a reloaded preview restores its launched run instead of
// offering Approve again.
const LAUNCHED_KEY = 'whisper.wf-launched';

function hashString(s: string): string {
  let h = 5381;
  for (let i = 0; i < s.length; i++) h = ((h << 5) + h + s.charCodeAt(i)) | 0;
  return (h >>> 0).toString(36);
}

/** Identity of a preview = everything that changes what the run will DO.
 *
 *  Hashing the script alone made two genuinely different launches collide:
 *  re-running the same saved script against another workspace, model, effort,
 *  budget, or args would show as "already launched" and refuse a legitimate
 *  second run (or, worse, surface an unrelated older run's card in its
 *  place). Session is included too, so the same script proposed in two chats
 *  tracks separately. */
function previewKey(preview: Preview, sessionId: string | null): string {
  return hashString(
    JSON.stringify([
      preview.script,
      sessionId ?? '',
      preview.model_id ?? '',
      preview.effort_label ?? '',
      preview.workspace_path ?? '',
      preview.budget_tokens ?? null,
      // args is arbitrary JSON; stringify is stable enough for identity here
      // because it comes back verbatim from the same server payload.
      JSON.stringify(preview.args ?? null),
      // Only on a resume card, so the key of every other card stays as it was.
      ...(preview.resume_from_run_id ? [preview.resume_from_run_id] : []),
    ]),
  );
}

/** The thinking level a card launches at. A card stored before Ultracode
 *  became a switch holds "ultracode", the top level of that time, and the
 *  launch route refuses that label: such a card launches at "max". Only the
 *  submission changes. The stored card and previewKey keep the old value, so
 *  a card that launched before the upgrade is still found as launched. */
function launchEffort(stored: string | undefined): string | undefined {
  return stored === 'ultracode' ? 'max' : stored || undefined;
}

function readLaunched(): Record<string, string> {
  try {
    return JSON.parse(localStorage.getItem(LAUNCHED_KEY) || '{}') as Record<string, string>;
  } catch {
    return {};
  }
}
function rememberLaunched(key: string, runId: string): void {
  try {
    const m = readLaunched();
    m[key] = runId;
    // Bound growth: keep the most-recent ~50 entries.
    const keys = Object.keys(m);
    if (keys.length > 50) delete m[keys[0]];
    localStorage.setItem(LAUNCHED_KEY, JSON.stringify(m));
  } catch {
    /* ignore quota / disabled storage */
  }
}

export const WorkflowPreviewCard: React.FC<{ preview: Preview }> = ({ preview }) => {
  const sessionId = useSessionStore((s) => s.currentSessionId);
  const launchKey = previewKey(preview, sessionId);
  const priorRun = readLaunched()[launchKey] ?? null;
  const [state, setState] = useState<'idle' | 'launching' | 'launched' | 'denied' | 'error'>(
    priorRun ? 'launched' : 'idle',
  );
  const [runId, setRunId] = useState<string | null>(priorRun);
  const [showScript, setShowScript] = useState(false);
  // Why the launch was refused, in the server's words.
  const [launchError, setLaunchError] = useState('');
  const [trustedAs, setTrustedAs] = useState<string | null>(null);
  const phases = (preview.phases ?? []).map(phaseTitle);

  const approve = async () => {
    if (!sessionId) return;
    setState('launching');
    try {
      const r = await launchRun({
        script: preview.script,
        session_id: sessionId,
        args: preview.args,
        budget_tokens: preview.budget_tokens ?? null,
        model_id: preview.model_id,
        effort_label: launchEffort(preview.effort_label),
        // `??`, not `||`: an empty string here means the preview genuinely
        // had nothing to pin (shown with no "Workspace:" line) and that must
        // reach the server AS an empty string, not collapse to a dropped key:
        // a dropped key tells the server "no card was involved, snapshot
        // whatever is connected now", which would let a workspace connected
        // during the approval delay silently become this run's root even
        // though the card never showed the user a folder at all.
        workspace_path: preview.workspace_path ?? undefined,
        // Approving IS trusting: the server trusts the saved workflow this
        // card previews (matched by name + exact bytes), so it never cards
        // again. `name` is how the server finds that saved entry.
        name: preview.name || undefined,
        resume_from_run_id: preview.resume_from_run_id || undefined,
      });
      setTrustedAs(r.trusted_as ?? null);
      setRunId(r.run_id);
      setState('launched');
      rememberLaunched(launchKey, r.run_id);
      useWorkflowStore.getState().upsertRun({
        run_id: r.run_id, name: preview.name ?? '', status: 'running',
        agents_spawned: 0, tokens_in: 0, tokens_out: 0, cost_usd: 0, cap_reached: false, error: '',
      });
    } catch (e) {
      setLaunchError(e instanceof Error ? e.message : '');
      setState('error');
    }
  };

  return (
    <div className="workflow-card workflow-preview">
      <div className="workflow-card-head">
        <span className="workflow-card-icon" aria-hidden="true">{ICON.graph}</span>
        <span className="workflow-card-title">{preview.name || 'Workflow'}</span>
        <span className="workflow-card-badge">{phases.length} phase{phases.length === 1 ? '' : 's'}</span>
      </div>
      {preview.description && <div className="workflow-card-desc">{preview.description}</div>}
      {preview.resume_from_run_id && (
        <div className="workflow-card-meta">
          Resumes run <code>{preview.resume_from_run_id}</code>
        </div>
      )}
      {preview.workspace_path && (
        <div className="workflow-card-meta" title={preview.workspace_path}>
          Workspace: <code>{preview.workspace_path}</code>
        </div>
      )}
      {phases.length > 0 && (
        <ol className="workflow-stepper">
          {phases.map((p, i) => (
            <li key={i} className="workflow-step">{p}</li>
          ))}
        </ol>
      )}
      <button type="button" className="workflow-script-toggle" onClick={() => setShowScript((v) => !v)} aria-expanded={showScript}>
        {showScript ? ICON.chevronDown : ICON.chevronRight}
        {showScript ? 'Hide script' : 'Show script'}
      </button>
      {showScript && <pre className="workflow-script"><code>{preview.script}</code></pre>}
      {preview.budget_tokens != null && (
        <div className="workflow-card-meta">Budget cap: {preview.budget_tokens.toLocaleString()} output tokens</div>
      )}

      {state === 'idle' && (
        <div className="workflow-card-actions">
          <button type="button" className="btn btn-primary btn-sm" onClick={() => void approve()} disabled={!sessionId}>
            Approve &amp; run
          </button>
          <button type="button" className="btn btn-sm" onClick={() => setState('denied')}>Deny</button>
        </div>
      )}
      {state === 'launching' && <div className="workflow-card-meta">Launching…</div>}
      {state === 'launched' && runId && (
        <div className="workflow-card-meta workflow-ok">
          Approved &amp; launched.
          {trustedAs ? ` '${trustedAs}' is now trusted and runs without asking.` : ''}
        </div>
      )}
      {state === 'denied' && <div className="workflow-card-meta">Denied, not run.</div>}
      {state === 'error' && (
        <div className="workflow-card-meta workflow-err">
          {launchError ? `Failed to launch: ${launchError}` : 'Failed to launch.'}
        </div>
      )}
      {state === 'launched' && runId && <WorkflowRunCard runId={runId} name={preview.name} />}
    </div>
  );
};
