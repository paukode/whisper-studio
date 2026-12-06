import { useCallback, useState } from 'react';
import { useActiveChatStore } from '@/stores/sessionRuntimes';
import type { PendingApproval } from '@/stores/chatStore';
import { answerApproval } from '@/hooks/chatStream/approvalLeg';
import { ApprovalCard } from './ApprovalCard';

/**
 * The approval card of the open chat's paused turn (ApprovalCard draws it).
 * A background agent's card is AgentApprovalBanner.
 */
export function ApprovalBanner() {
  const currentApproval = useActiveChatStore((s) => s.currentApproval);
  const approvalQueue = useActiveChatStore((s) => s.approvalQueue);
  // The sessions whose answer is still running. This one banner draws the
  // card of whichever session is open (ChatPanel is not remounted on a
  // session switch), and an answer runs until the resumed turn ends, so a
  // single flag held "Running…" on every other session's card for that long.
  const [answering, setAnswering] = useState<ReadonlySet<string>>(() => new Set());

  // One handler for every button. The leg binds the approval's OWNING session
  // store up front (the continuation can outlive a session switch) and keeps
  // that session busy from the click until the resumed turn has the stream,
  // so Stop, ESC and the composer all see it working (hooks/chatStream/approvalLeg).
  const handleAnswer = useCallback(async (approval: PendingApproval, accepted: boolean, forSession: boolean) => {
    const sessionId = approval.sessionId;
    setAnswering((prev) => new Set(prev).add(sessionId));
    try {
      // The leg also shows the next queued card when it is done.
      await answerApproval(approval, accepted, forSession);
    } finally {
      // Always recover the card UI. Skipping this on the failure path left
      // the session marked answering, which disabled every button on its NEXT
      // approval card ("Running...") until a reload.
      setAnswering((prev) => {
        const next = new Set(prev);
        next.delete(sessionId);
        return next;
      });
    }
  }, []);

  if (!currentApproval) return null;

  return (
    <ApprovalCard
      approval={currentApproval}
      title="Approval needed"
      more={approvalQueue.length}
      processing={answering.has(currentApproval.sessionId)}
      onlyYesNoNote="This action always asks."
      onAnswer={(accepted, forSession) => void handleAnswer(currentApproval, accepted, forSession)}
    />
  );
}
