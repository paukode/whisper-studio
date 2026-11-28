import { create } from 'zustand';

/**
 * The transcript search bar's state. Kept outside the panel because hiding
 * the transcript unmounts the panel, and the search must still be there when
 * the panel is shown again.
 */
interface TranscriptSearchState {
  query: string;
  /** The match the bar has stepped to, or null when none is selected. */
  currentId: string | null;
  setQuery: (query: string) => void;
  setCurrentId: (id: string | null) => void;
}

export const useTranscriptSearchStore = create<TranscriptSearchState>()((set) => ({
  query: '',
  currentId: null,
  setQuery: (query) => set({ query }),
  setCurrentId: (currentId) => set({ currentId }),
}));
