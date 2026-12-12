import { create } from 'zustand';
import { createJSONStorage, persist } from 'zustand/middleware';

/**
 * The folders the user removed from the session pane ("Remove from list").
 * Only the pane forgets them: their sessions stay on disk. Starting a session
 * in the folder again (New session, Choose folder) brings the folder and its
 * sessions back.
 */
interface HiddenFoldersState {
  hidden: string[];
  hide: (path: string) => void;
  show: (path: string) => void;
}

export const useHiddenFoldersStore = create<HiddenFoldersState>()(persist((set) => ({
  hidden: [],
  hide: (path) => set((s) => (s.hidden.includes(path) ? s : { hidden: [...s.hidden, path] })),
  show: (path) => set((s) => (s.hidden.includes(path) ? { hidden: s.hidden.filter((p) => p !== path) } : s)),
}), {
  name: 'whisper-hidden-folders',
  storage: createJSONStorage(() => localStorage),
}));
