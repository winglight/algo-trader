/// <reference types="vite/client" />

interface ImportMetaEnv {
  readonly VITE_API_BASE_URL?: string;
  readonly VITE_CLOUD_PLATFORM_URL?: string;
}

interface Worker {}
interface SharedWorker {}

declare namespace WebAssembly {
  interface Imports {
    [key: string]: unknown;
  }

  interface Instance {}
}
