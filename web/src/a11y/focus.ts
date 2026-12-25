// Where a panel or dialog that closed in the same frame has put the focus.
let returned: HTMLElement | null = null;

/** Return the focus after a panel or dialog, unless somebody has moved on to another control by then. */
export function restoreFocus(
  trigger: HTMLElement | null,
  fallback: HTMLElement | null,
) {
  const before = document.activeElement;
  returned = null;
  requestAnimationFrame(() => {
    const at = document.activeElement,
      moved = at !== before && at !== returned;
    // The page itself and headings that only a script can focus have a tabIndex of -1.
    if (moved && at instanceof HTMLElement && at.tabIndex >= 0) return;
    const usable = (node: HTMLElement | null) =>
      node?.isConnected &&
      !node.closest("[inert], [hidden]") &&
      !node.matches(":disabled");
    const target = usable(trigger)
      ? trigger
      : usable(fallback)
        ? fallback
        : null;
    if (!target) return;
    target.focus({ preventScroll: true });
    returned = target;
  });
}
