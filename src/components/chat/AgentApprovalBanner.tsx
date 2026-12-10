import { useState } from 'react';
import { useSessionStore } from '@/stores/sessionStore';
import { agentApprovalsOf, useAgentApprovalStore } from '@/stores/agentApprovalStore';
import { useUIStore } from '@/stores/uiStore';
import { ApprovalCard } from './ApprovalCard';

/**
 * The approval card of a background agent that this chat started
 * (stores/agentApprovalStore). The agent waits on the server until the
 * person answers: Yes runs the action and No gives the call a denial. No
 * turn of the chat resumes, and the composer stays free while it waits.
 */
export function AgentApprovalBanner() {
  const sessionId = useSessionStore((s) => s.currentSessionId);
  const all = useAgentApprovalStore((s) => s.cards);
  const answer = useAgentApprovalStore((s) => s.answer);
  const [answering, setAnswering] = useState<string | null>(null);

  const waiting = sessionId ? agentApprovalsOf(all, sessionId) : [];
  const card = waiting[0];
  if (!card) return null;

  const onAnswer = async (accepted: boolean) => {
    setAnswering(card.cardId);
    try {
      const error = await answer(card, accepted);
      if (error) {
        useUIStore.getState().addToast({ type: 'warning', message: `Agent ${card.agentName}: ${error}` });
      }
    } finally {
      setAnswering(null);
    }
  };

  return (
    <ApprovalCard
      approval={card}
      title={<>Approval needed: agent {card.agentName}</>}
      more={waiting.length - 1}
      processing={answering === card.cardId}
      onlyYesNoNote="A background agent waits for this answer."
      onAnswer={(accepted) => void onAnswer(accepted)}
    />
  );
}
