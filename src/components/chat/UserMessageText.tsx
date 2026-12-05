import React, { useCallback } from 'react';
import { post } from '@/api/client';
import { MarkdownRenderer } from '@/components/markdown/MarkdownRenderer';
import { useSettingsStore } from '@/stores/settingsStore';
import { useUIStore } from '@/stores/uiStore';
import { skillMentions, type SkillLike } from './composerMenus';

/** Show a skill's folder (or file) in Finder. */
export function revealSkill(name: string): void {
  post(`/api/skills/${encodeURIComponent(name)}/reveal`, {}).catch((err: unknown) => {
    const message = err instanceof Error ? err.message : String(err);
    useUIStore.getState().addToast({ type: 'error', message, duration: 4000 });
  });
}

/** Text inside these is never a skill link. */
const NO_LINK = 'code, pre, a, button';

/** Turn each `/skill-name` of an enabled skill in the rendered message into
 *  a link that shows the skill in Finder. Gives back the cleanup. */
export function linkSkillMentions(root: HTMLElement, skills: SkillLike[]): () => void {
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  const texts: Text[] = [];
  for (let n = walker.nextNode(); n; n = walker.nextNode()) {
    if (!(n.parentElement?.closest(NO_LINK))) texts.push(n as Text);
  }
  const links: HTMLElement[] = [];
  for (const node of texts) {
    const text = node.data;
    const mentions = skillMentions(text, skills);
    if (mentions.length === 0) continue;
    const frag = document.createDocumentFragment();
    let at = 0;
    for (const m of mentions) {
      if (m.start > at) frag.append(text.slice(at, m.start));
      const link = document.createElement('button');
      link.type = 'button';
      link.className = 'skill-link';
      link.title = 'Show this skill in Finder';
      link.dataset.skill = m.name;
      link.textContent = text.slice(m.start, m.end);
      links.push(link);
      frag.append(link);
      at = m.end;
    }
    if (at < text.length) frag.append(text.slice(at));
    node.replaceWith(frag);
  }
  const onClick = (e: MouseEvent) => {
    const link = (e.target as HTMLElement | null)?.closest<HTMLElement>('.skill-link[data-skill]');
    if (link && root.contains(link)) revealSkill(link.dataset.skill ?? '');
  };
  root.addEventListener('click', onClick);
  // The cleanup puts the text back, so the next run (a skill turned on or
  // off) starts from the message as rendered.
  return () => {
    root.removeEventListener('click', onClick);
    for (const link of links) link.replaceWith(link.textContent ?? '');
    root.normalize();
  };
}

/** The text of a user message, rendered as markdown the way the composer
 *  wrote it: a single newline is a line break, raw HTML shows as text, and
 *  each `/skill-name` of an enabled skill links to the skill. */
export const UserMessageText: React.FC<{ text: string }> = ({ text }) => {
  const skills = useSettingsStore((s) => s.skills);
  const enhance = useCallback((root: HTMLElement) => linkSkillMentions(root, skills), [skills]);
  return <MarkdownRenderer content={text} rawHtml={false} breaks enhance={enhance} />;
};
