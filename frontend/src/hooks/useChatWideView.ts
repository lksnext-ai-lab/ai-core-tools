import { useCallback, useLayoutEffect, useSyncExternalStore } from 'react';

const STORAGE_KEY = 'mattin-chat-wide-view';

const listeners = new Set<() => void>();

// Whether the screen currently mounted can show the wide view. A chat screen opts in
// through useChatWideApplicable; everywhere else the full menu stays.
let applicable = false;

function readPreference(): boolean {
  try {
    return localStorage.getItem(STORAGE_KEY) === '1';
  } catch {
    return false;
  }
}

function read(): boolean {
  return applicable && readPreference();
}

function notify(): void {
  listeners.forEach((listener) => listener());
}

function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  const onStorage = (event: StorageEvent) => {
    if (event.key === STORAGE_KEY) listener();
  };
  globalThis.addEventListener('storage', onStorage);
  return () => {
    listeners.delete(listener);
    globalThis.removeEventListener('storage', onStorage);
  };
}

function togglePreference(): void {
  try {
    localStorage.setItem(STORAGE_KEY, readPreference() ? '0' : '1');
  } catch {
    // Storage unavailable: the preference just won't persist.
  }
  notify();
}

/**
 * Expanded ("wide") view of chat screens: the user decides it, it is remembered
 * in the browser and shared by every component that calls this hook. It is only
 * ever `true` while the mounted screen supports it.
 */
export function useChatWideView(): readonly [boolean, () => void] {
  const wide = useSyncExternalStore(subscribe, read, () => false);
  const toggle = useCallback(() => togglePreference(), []);
  return [wide, toggle] as const;
}

/**
 * Declares whether the screen that calls it supports the wide view right now
 * (e.g. only on the chat tab, once loaded). Layout hides the sidebar only while
 * a mounted screen has said so.
 */
export function useChatWideApplicable(isApplicable: boolean): void {
  useLayoutEffect(() => {
    applicable = isApplicable;
    notify();
    return () => {
      applicable = false;
      notify();
    };
  }, [isApplicable]);
}
