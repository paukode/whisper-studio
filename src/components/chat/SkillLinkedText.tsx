import React from 'react';
import { post } from '@/api/client';
import { useSettingsStore } from '@/stores/settingsStore';
import { useUIStore } from '@/stores/uiStore';
import { skillMentions } from './composerMenus';

function revealSkill(name: string): void {
  post(`/api/skills/${encodeURIComponent(name)}/reveal`, {}).catch((err: unknown) => {
    const message = err instanceof Error ? err.message : String(err);
    useUIStore.getState().addToast({ type: 'error', message, duration: 4000 });
  });
}

/** The text of a user message. Each `/skill-name` of an enabled skill is a
 *  link that shows the skill in Finder. */
export const SkillLinkedText: React.FC<{ text: string }> = ({ text }) => {
  const skills = useSettingsStore((s) => s.skills);
  const mentions = skillMentions(text, skills);
  if (mentions.length === 0) return <>{text}</>;
  const parts: React.ReactNode[] = [];
  let at = 0;
  for (const m of mentions) {
    if (m.start > at) parts.push(text.slice(at, m.start));
    parts.push(
      <button
        key={m.start}
        type="button"
        className="skill-link"
        title="Show this skill in Finder"
        onClick={() => revealSkill(m.name)}
      >
        {text.slice(m.start, m.end)}
      </button>,
    );
    at = m.end;
  }
  if (at < text.length) parts.push(text.slice(at));
  return <>{parts}</>;
};
