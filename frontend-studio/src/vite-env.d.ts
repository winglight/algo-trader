/// <reference types="vite/client" />

interface Worker {}
interface SharedWorker {}

declare namespace WebAssembly {
  interface Imports {
    [key: string]: unknown;
  }

  interface Instance {}
}
