/// <reference types="vite/client" />

interface ImportMetaEnv {
  /** Backend origin for deployed builds, e.g. https://rag-api.onrender.com (unset in dev). */
  readonly VITE_API_BASE_URL?: string;
}

interface ImportMeta {
  readonly env: ImportMetaEnv;
}
