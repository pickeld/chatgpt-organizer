/// <reference types="vite/client" />

interface ImportMetaEnv {
  /** "1" runs the UI against the in-memory synthetic mock (npm run dev:mock). */
  readonly VITE_MOCK?: string;
}

interface ImportMeta {
  readonly env: ImportMetaEnv;
}
