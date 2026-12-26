import type { Page } from "@playwright/test";

/**
 * Wait for the page's next frame. After a step such as ticking a track, the Workshop puts the
 * focus back in the next frame. A key pressed on another control before that goes to the wrong one.
 * Use it only where the focus ends up where it already was, so there is no change to wait for.
 */
export function nextFrame(page: Page) {
  return page.evaluate(() => new Promise<void>((resolve) => requestAnimationFrame(() => resolve())));
}
