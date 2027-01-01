/** Ref callback that moves the focus to an element when it appears. Stable, so it runs once per element. */
export function focusOnMount(element: HTMLElement | null): void {
  element?.focus();
}
