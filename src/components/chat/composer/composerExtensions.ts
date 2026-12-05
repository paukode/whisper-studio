import { Extension, Node, markInputRule, mergeAttributes, type Extensions } from '@tiptap/core';
import StarterKit from '@tiptap/starter-kit';
import Bold from '@tiptap/extension-bold';
import Italic from '@tiptap/extension-italic';
import { Placeholder } from '@tiptap/extensions';

/** A picked `/skill-name`: one unit in the composer, shown as a link that
 *  opens the skill in Finder (the click is the editor's handleClickOn). It
 *  goes out as `/skill-name`, the text the server reads a skill from. */
export const SkillMention = Node.create({
  name: 'skillMention',
  group: 'inline',
  inline: true,
  atom: true,
  selectable: false,

  addAttributes() {
    return {
      name: {
        default: null,
        parseHTML: (el: HTMLElement) => el.getAttribute('data-skill'),
        renderHTML: (attrs: { name?: string | null }) => ({ 'data-skill': attrs.name }),
      },
    };
  },

  parseHTML() {
    return [{ tag: 'span[data-skill]' }];
  },

  renderHTML({ node, HTMLAttributes }) {
    return [
      'span',
      mergeAttributes({ class: 'skill-link composer-skill', title: 'Show this skill in Finder' }, HTMLAttributes),
      `/${String(node.attrs.name)}`,
    ];
  },

  renderText({ node }) {
    return `/${String(node.attrs.name)}`;
  },
});

/* Typed emphasis follows the markdown rule: the text inside the delimiters
 * does not start or end with a space. So `**bold**` and `_word_` format as
 * you type, and `2 * 3 * 4` stays as typed. */
const emphasis = (delimiter: string) => {
  const d = delimiter.replace(/[*]/g, '\\*');
  const c = delimiter[0] === '*' ? '*' : '_';
  return new RegExp(`(?:^|\\s)(${d}([^${c}\\s](?:[^${c}]*[^${c}\\s])?)${d})$`);
};

/** Bold: Cmd+B stays the app's sidebar toggle. */
const ComposerBold = Bold.extend({
  addKeyboardShortcuts() {
    return {};
  },
  addInputRules() {
    return [
      markInputRule({ find: emphasis('**'), type: this.type }),
      markInputRule({ find: emphasis('__'), type: this.type }),
    ];
  },
});

/** Italic, with the markdown emphasis rule above. */
const ComposerItalic = Italic.extend({
  addInputRules() {
    return [
      markInputRule({ find: emphasis('*'), type: this.type }),
      markInputRule({ find: emphasis('_'), type: this.type }),
    ];
  },
});

/** Shift+Enter in a code block is a new line of code, as Enter is there. */
const CodeLineBreak = Extension.create({
  name: 'codeLineBreak',
  priority: 1000,
  addKeyboardShortcuts() {
    return {
      'Shift-Enter': ({ editor }) => editor.isActive('codeBlock') && editor.commands.newlineInCode(),
    };
  },
});

/** The composer's schema and behaviour. What markdown cannot hold
 *  (underline, a horizontal rule) is left out, and headings stop at three
 *  levels. Enter is decided by the component's handleKeyDown (send, or the
 *  next list item); Shift+Enter is a line break. */
export function composerExtensions(placeholder: () => string): Extensions {
  return [
    StarterKit.configure({
      bold: false,
      italic: false,
      underline: false,
      horizontalRule: false,
      trailingNode: false,
      heading: { levels: [1, 2, 3] },
      link: { openOnClick: false, autolink: true, linkOnPaste: true },
      codeBlock: { exitOnTripleEnter: true },
    }),
    ComposerBold,
    ComposerItalic,
    CodeLineBreak,
    SkillMention,
    Placeholder.configure({ placeholder }),
  ];
}
