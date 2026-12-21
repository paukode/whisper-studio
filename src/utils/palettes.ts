/**
 * The color palettes Settings > Appearance offers. Each palette has a light
 * and a dark mode; System still picks the mode. paletteTokens.ts derives
 * every theme token from these seeds.
 *
 * Night comfort rules every palette keeps (pinned in palettes.test.ts):
 * no pure black or pure white canvas, no pure white text, and dark text
 * contrast capped so bright letters do not glow on a dark page.
 *
 * Every palette is tuned for long sessions on the same plan: a dark canvas
 * lifted off black with a faint hue, text held near 11:1 instead of the
 * glare of white on black, a muted accent that does not vibrate, and a
 * light mode on a dimmed paper tone. The status colors are shared, so a
 * warning or a recording reads the same in every palette.
 */
import type { ModeSeed, Palette } from './paletteTokens';

/** The palette themes.css already holds. It needs no injected stylesheet. */
export const DEFAULT_PALETTE_ID = 'mint';

type Status = Pick<ModeSeed, 'red' | 'green' | 'amber' | 'blue' | 'violet' | 'pink' | 'orange'>;

const DARK_STATUS: Status = {
  red: '#ee7a6e', green: '#7fcb98', amber: '#e2b35a', blue: '#78b0e6',
  violet: '#b49ceb', pink: '#e596be', orange: '#e8996a',
};

const LIGHT_STATUS: Status = {
  red: '#b8352b', green: '#2c7343', amber: '#8a5a08', blue: '#2463a8',
  violet: '#6a48c4', pink: '#a23468', orange: '#a24e12',
};

export const PALETTES: readonly Palette[] = [
  {
    id: 'mint',
    name: 'Calm Mint',
    note: 'The default: soft charcoal and paper gray with a fresh mint.',
    tone: 'neutral',
    dark: {
      bg: '#17181b', text: '#c8cbd2', heading: '#e6e8ec', muted: '#868a93',
      accent: '#3ed08a', accent2: '#8e9bf0', ...DARK_STATUS, green: '#3ed08a',
    },
    light: {
      bg: '#eeefeb', text: '#2a2d31', heading: '#16181b', muted: '#666a64',
      accent: '#0f7a4a', accent2: '#4f5bd5', ...LIGHT_STATUS, green: '#0f7a4a', paper: '#fafaf7',
    },
  },
  {
    id: 'dusk',
    name: 'Dusk Indigo',
    note: 'A quiet indigo with soft violet and sky blue.',
    tone: 'cool',
    dark: {
      bg: '#191a26', text: '#c8c9dc', heading: '#e7e7f3', muted: '#8a8ba6',
      accent: '#9b8cf5', accent2: '#7fb3e8', ...DARK_STATUS,
    },
    light: {
      bg: '#ecedf3', text: '#3e3d55', heading: '#1e1d3a', muted: '#64637c',
      accent: '#5b47d6', accent2: '#2f6fc0', ...LIGHT_STATUS, paper: '#f8f8fc',
    },
  },
  {
    id: 'slate',
    name: 'Slate Sky',
    note: 'Cool slate with a soft sky blue.',
    tone: 'cool',
    dark: {
      bg: '#161b22', text: '#c5cdd8', heading: '#e4e9f0', muted: '#8691a0',
      accent: '#6cb2eb', accent2: '#e5b567', ...DARK_STATUS,
    },
    light: {
      bg: '#ebeef2', text: '#27313d', heading: '#141b24', muted: '#5d6876',
      accent: '#1e6ab0', accent2: '#9a5b10', ...LIGHT_STATUS, paper: '#f8fafc',
    },
  },
  {
    id: 'ember',
    name: 'Ember',
    note: 'Warm charcoal with a low amber glow.',
    tone: 'warm',
    dark: {
      bg: '#1b1916', text: '#d2cabe', heading: '#ece5da', muted: '#948b7f',
      accent: '#e3a857', accent2: '#8fb8a6', ...DARK_STATUS,
    },
    light: {
      bg: '#efebe4', text: '#3a332b', heading: '#221c16', muted: '#6f665b',
      accent: '#9a5a12', accent2: '#2f6f5e', ...LIGHT_STATUS, paper: '#fbf8f3',
    },
  },
  {
    id: 'forest',
    name: 'Forest',
    note: 'Green-gray with sage and a touch of gold.',
    tone: 'warm',
    dark: {
      bg: '#161c19', text: '#c7d2cb', heading: '#e3ebe5', muted: '#86958c',
      accent: '#8cc79f', accent2: '#d9b26a', ...DARK_STATUS,
    },
    light: {
      bg: '#ebefeb', text: '#26322b', heading: '#131d17', muted: '#5e6c63',
      accent: '#2c6e47', accent2: '#8a5b12', ...LIGHT_STATUS, paper: '#f7faf7',
    },
  },
  {
    id: 'tide',
    name: 'Tide',
    note: 'Deep teal-gray with aqua and coral.',
    tone: 'cool',
    dark: {
      bg: '#141c1e', text: '#c4d3d5', heading: '#e2edee', muted: '#84979a',
      accent: '#4fc4c0', accent2: '#e89a6b', ...DARK_STATUS,
    },
    light: {
      bg: '#e9efef', text: '#213335', heading: '#0f1e20', muted: '#5a6d6f',
      accent: '#0b6f6c', accent2: '#a4471c', ...LIGHT_STATUS, paper: '#f6fafa',
    },
  },
  {
    id: 'plum',
    name: 'Plum',
    note: 'Muted aubergine with dusty rose.',
    tone: 'cool',
    dark: {
      bg: '#1c1720', text: '#d3c8d6', heading: '#ede5ef', muted: '#968a9a',
      accent: '#d69bc4', accent2: '#9bb7e0', ...DARK_STATUS,
    },
    light: {
      bg: '#efeaf0', text: '#3a2d3d', heading: '#221625', muted: '#6f6172',
      accent: '#8e3a78', accent2: '#3b62a0', ...LIGHT_STATUS, paper: '#fbf8fb',
    },
  },
  {
    id: 'sand',
    name: 'Sand',
    note: 'Warm paper and candlelight, the least blue light.',
    tone: 'warm',
    dark: {
      bg: '#1e1b16', text: '#d6cbb8', heading: '#ede3d1', muted: '#9a8e7b',
      accent: '#d7a15e', accent2: '#9cb38c', ...DARK_STATUS,
    },
    light: {
      bg: '#eee6d7', text: '#42382a', heading: '#2a2218', muted: '#74695a',
      accent: '#8f5614', accent2: '#4d6b4a', ...LIGHT_STATUS, paper: '#f8f2e7',
    },
  },
  {
    id: 'frost',
    name: 'Frost',
    note: 'Arctic blue-gray with frost blue.',
    tone: 'cool',
    dark: {
      bg: '#1d222b', text: '#cdd4df', heading: '#e6ebf2', muted: '#8a94a5',
      accent: '#88bfd0', accent2: '#b79bc9', ...DARK_STATUS,
    },
    light: {
      bg: '#e7eaf0', text: '#2e3644', heading: '#1b212c', muted: '#5f697a',
      accent: '#3f6e94', accent2: '#7a4f99', ...LIGHT_STATUS, paper: '#f5f7fa',
    },
  },
  {
    id: 'clay',
    name: 'Rose Clay',
    note: 'Warm terracotta on a soft clay canvas.',
    tone: 'warm',
    dark: {
      bg: '#1d1817', text: '#d6cac6', heading: '#efe5e1', muted: '#9a8c88',
      accent: '#e48c76', accent2: '#8fb5b0', ...DARK_STATUS,
    },
    light: {
      bg: '#f0e9e6', text: '#3d2e2a', heading: '#241815', muted: '#73625d',
      accent: '#a9472f', accent2: '#2d6a66', ...LIGHT_STATUS, paper: '#fbf7f5',
    },
  },
];

export function findPalette(id: string | null | undefined): Palette {
  return PALETTES.find((p) => p.id === id) ?? PALETTES[0];
}
