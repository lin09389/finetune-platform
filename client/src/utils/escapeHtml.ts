/**
 * Shared HTML escaping for untrusted text rendered via `dangerouslySetInnerHTML`.
 *
 * SECURITY: any string that flows into `dangerouslySetInnerHTML` MUST be escaped
 * first (or produced by a highlighting library that escapes internally, e.g.
 * highlight.js `highlight()`). Fallback paths that bypass the highlighter must
 * use this function - see `pages/Training/components/highlightLog.ts` for the
 * escape-then-highlight convention.
 */

/** Escape HTML special characters in untrusted text. */
export const escapeHtml = (str: string): string =>
  str
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
