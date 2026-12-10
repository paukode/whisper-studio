import type { ReactNode } from 'react';
import type { PendingApproval } from '@/stores/chatStore';
import { DiffPreview } from './previews/DiffPreview';
import { CommandPreview } from './previews/CommandPreview';
import { TextPreview } from './previews/TextPreview';
import { ICON } from './activityIcons';

/** What a card shows: a chat turn's approval, or a background agent's. */
export type ApprovalCardData = Omit<PendingApproval, 'turnSettings'>;

interface ApprovalCardProps {
  approval: ApprovalCardData;
  /** The label at the top: "Approval needed", or which agent asks. */
  title: ReactNode;
  /** Cards still waiting behind this one. */
  more: number;
  processing: boolean;
  /** The note shown in place of the "Yes, all" / "Block" buttons when the
   *  card offers only Yes and No. */
  onlyYesNoNote: string;
  onAnswer: (accepted: boolean, forSession: boolean) => void;
}

/**
 * The body of an approval card. Renders one of three preview components
 * based on `approval.preview`, with no per-action conditionals. Adding a new
 * approval-required tool on the backend requires zero changes here.
 */
export function ApprovalCard({ approval, title, more, processing, onlyYesNoNote, onAnswer }: ApprovalCardProps) {
  const payload = approval.payload ?? {};
  const explanationParts = extractExplanation(approval.explanation);
  const riskLabel = approval.riskHint ?? null;

  // Pick the preview renderer by kind. New preview kinds = one new branch
  // here; new tool actions = zero changes (they pick an existing renderer).
  const PreviewBody = (() => {
    switch (approval.preview) {
      case 'diff':
        return (
          <DiffPreview
            original={payload.original as string | undefined}
            content={payload.content as string | undefined}
            path={payload.path as string | undefined}
          />
        );
      case 'command':
        return (
          <CommandPreview
            command={payload.command as string | undefined}
            cwd={payload.cwd as string | undefined}
            previewError={payload.command_preview_error as string | undefined}
          />
        );
      case 'text':
      default:
        return <TextPreview text={approval.summary} />;
    }
  })();

  const allowAllLabel = `Yes, all ${approval.category}`;
  const blockLabel = `Block ${approval.category}`;
  // A hard floor (rm, a destructive GitHub call, a sandbox escalation, an MCP
  // server marked approve) is asked every time: the server checks it before
  // the session's remembered choice, so "Yes, all" and "Block" would do
  // nothing for it. The card offers only Yes and No and says why. A
  // background agent's card is always one of these.
  const offerSessionChoice = !approval.alwaysAsks;

  return (
    <div className="chat-msg-wrap assistant-wrap">
      <div className="ws-approval-card ws-callout-warning" style={{ padding: '12px 16px' }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginBottom: 8 }}>
          <span className="ws-callout-label">
            {ICON.lock}{title}
          </span>
          {riskLabel && (
            <span className={`risk-badge risk-${riskLabel}`} style={{ fontSize: '0.75em', padding: '2px 6px' }}>{riskLabel}</span>
          )}
          {more > 0 && (
            <span style={{ fontSize: '0.75em', color: 'var(--text-muted)', marginLeft: 'auto' }}>
              {more} more pending
            </span>
          )}
        </div>

        <div style={{ marginBottom: 8, fontFamily: 'var(--font-mono)', fontSize: '0.85em', wordBreak: 'break-all' }}>
          {approval.summary}
        </div>

        {payload.matched_via_normalization === true && (
          <div style={{ fontSize: '0.78em', color: 'var(--text-muted)', marginBottom: 8, fontStyle: 'italic' }}>
            Matched via quote normalization: the file uses typographic quotes that differ from the requested text.
          </div>
        )}

        {explanationParts.length > 0 && (
          <div className="exp-body" style={{ fontSize: '0.8em', color: 'var(--text-muted)', marginBottom: 8, lineHeight: 1.4 }}>
            {explanationParts.map((part, i) => (
              <p key={i} style={{ margin: i === 0 ? 0 : '6px 0 0' }}>{part}</p>
            ))}
          </div>
        )}

        <div style={{ marginBottom: 12 }}>{PreviewBody}</div>

        <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', alignItems: 'center' }}>
          <button onClick={() => onAnswer(true, false)} disabled={processing} type="button"
            style={btnStyle('var(--success)', 'var(--success)', 'var(--on-success)', processing)}>
            {processing ? 'Running…' : <>{ICON.check}Yes</>}
          </button>
          {offerSessionChoice && (
            <button onClick={() => onAnswer(true, true)} disabled={processing} type="button"
              title={`Allow all ${approval.category} this session`}
              style={btnStyle('var(--success)', 'transparent', 'var(--success)', processing)}>
              {ICON.check}{allowAllLabel}
            </button>
          )}
          <button onClick={() => onAnswer(false, false)} disabled={processing} type="button"
            style={btnStyle('var(--danger)', 'transparent', 'var(--danger)', processing)}>
            {ICON.x}No
          </button>
          {offerSessionChoice ? (
            <button onClick={() => onAnswer(false, true)} disabled={processing} type="button"
              title={`Block all ${approval.category} this session`}
              style={btnStyle('var(--danger)', 'var(--danger)', '#fff', processing)}>
              {ICON.x}{blockLabel}
            </button>
          ) : (
            <span style={{ fontSize: '0.78em', color: 'var(--text-muted)' }}>
              {onlyYesNoNote}
            </span>
          )}
        </div>
      </div>
    </div>
  );
}

/**
 * Pull the human-readable paragraphs from the explanation field. The security
 * plugin emits a structured object {riskLevel, explanation, reasoning, risk}:
 * each readable field is its own paragraph, never one run-on line.
 */
function extractExplanation(raw: ApprovalCardData['explanation']): string[] {
  if (raw == null) return [];
  if (typeof raw === 'string') {
    return raw.split(/\n\s*\n/).map((p) => p.trim()).filter(Boolean);
  }
  const obj = raw as Record<string, unknown>;
  const parts: string[] = [];
  for (const key of ['explanation', 'reasoning', 'risk']) {
    const v = obj[key];
    if (typeof v === 'string' && v.trim()) parts.push(v.trim());
  }
  return parts;
}

function btnStyle(border: string, background: string, color: string, processing: boolean): React.CSSProperties {
  return {
    display: 'inline-flex',
    alignItems: 'center',
    gap: 6,
    padding: '6px 14px',
    borderRadius: 6,
    border: `1px solid ${border}`,
    background,
    color,
    fontSize: '0.82em',
    fontWeight: 500,
    cursor: processing ? 'wait' : 'pointer',
    opacity: processing ? 0.7 : 1,
  };
}
