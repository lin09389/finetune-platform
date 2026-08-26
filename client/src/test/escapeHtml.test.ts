import { describe, expect, it } from 'vitest';

import { escapeHtml } from '../utils/escapeHtml';

describe('escapeHtml', () => {
  it('escapes all HTML special characters', () => {
    expect(escapeHtml('<script>alert(1)</script>')).toBe('&lt;script&gt;alert(1)&lt;/script&gt;');
  });

  it('neutralizes img onerror XSS payloads', () => {
    const payload = '<img src=x onerror=alert(document.cookie)>';
    expect(escapeHtml(payload)).not.toMatch(/<img/);
    expect(escapeHtml(payload)).toBe('&lt;img src=x onerror=alert(document.cookie)&gt;');
  });

  it('escapes quotes (attribute-injection safety)', () => {
    expect(escapeHtml('"onmouseover="alert(1)')).toBe('&quot;onmouseover=&quot;alert(1)');
    expect(escapeHtml("' onclick='alert(1)")).toBe('&#39; onclick=&#39;alert(1)');
  });

  it('escapes ampersands first to prevent double-escape bypass', () => {
    // "&lt;script&gt;" as raw input must not become a live tag after escaping
    expect(escapeHtml('&lt;script&gt;')).toBe('&amp;lt;script&amp;gt;');
  });

  it('passes through plain text unchanged', () => {
    expect(escapeHtml('def train(model, lr=0.01): pass')).toBe('def train(model, lr=0.01): pass');
  });

  it('handles empty string', () => {
    expect(escapeHtml('')).toBe('');
  });
});
