/**
 * Where this UI is mounted.
 *
 * A daemon serves the bundle at the site root. Behind the nebo gateway —
 * one port fronting every project's daemon — the same bundle is served
 * under `/p/<project>/`, with the gateway stripping that prefix before the
 * request reaches the daemon. Nothing is baked in at build time: the prefix
 * is read off the page URL, so one build works in both places.
 *
 * Everything that addresses the daemon (REST, the WebSocket, media URLs,
 * copied embed links) must go through `BASE_PATH`; a root-relative `/runs`
 * would land on the gateway itself, which serves no API.
 */
export function detectBasePath(pathname: string): string {
  const match = /^\/p\/[^/]+/.exec(pathname)
  return match ? match[0] : ''
}

export const BASE_PATH: string =
  typeof window === 'undefined' ? '' : detectBasePath(window.location.pathname)
