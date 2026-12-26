import { useEffect, useLayoutEffect } from "react";
import type { RefObject } from "react";

/** A bar that sticks to the bottom of the screen and has a page's own buttons. */
const bars = ".sh-workshop-draft-footer";
type Box = Pick<DOMRect, "top" | "right" | "bottom" | "left">;

/** How far the button has to rise so that it stands on top of every bar that reaches its corner. */
export function liftOver(boxes: Box[], button: Box, height: number): number {
  const corner = height - (button.bottom - button.top) - 16;
  return Math.max(0, ...boxes
    .filter((box) => box.bottom > corner && box.top < height && box.right > button.left && box.left < button.right)
    .map((box) => height - box.top));
}

/** Keeps the raccoon above a page's bottom bar, and inside the part of a phone's screen the keyboard leaves free. */
export function useFreePlace(
  place: RefObject<HTMLElement | null>, button: RefObject<HTMLElement | null>, hidden: boolean,
) {
  useEffect(() => {
    const node = place.current;
    if (!node || hidden) return;
    let frame = 0;
    const measure = () => {
      frame = 0;
      // A page that somebody zoomed into keeps its size, only the part they see is smaller.
      const view = (window.visualViewport?.scale ?? 1) > 1.01 ? null : window.visualViewport;
      const corner = button.current?.getBoundingClientRect();
      const lift = corner
        ? liftOver([...document.querySelectorAll(bars)].map((bar) => bar.getBoundingClientRect()), corner, innerHeight)
        : 0;
      for (const [name, value] of [
        ["--raccoon-lift", lift],
        ["--raccoon-view-top", view?.offsetTop ?? 0],
        ["--raccoon-view-height", view?.height ?? innerHeight],
      ] as const)
        node.style.setProperty(name, `${value}px`);
    };
    const soon = () => {
      frame ||= requestAnimationFrame(measure);
    };
    const size = new ResizeObserver(soon), content = new MutationObserver(soon);
    size.observe(document.body);
    content.observe(document.body, { childList: true, subtree: true });
    window.addEventListener("scroll", soon, { passive: true });
    window.addEventListener("resize", soon);
    window.visualViewport?.addEventListener("resize", soon);
    window.visualViewport?.addEventListener("scroll", soon);
    measure();
    return () => {
      cancelAnimationFrame(frame);
      size.disconnect();
      content.disconnect();
      window.removeEventListener("scroll", soon);
      window.removeEventListener("resize", soon);
      window.visualViewport?.removeEventListener("resize", soon);
      window.visualViewport?.removeEventListener("scroll", soon);
    };
  }, [place, button, hidden]);
}

/** The card covers the page below this width (raccoon.css). */
export const coversPage = () => matchMedia("(width < 640px)").matches;

/** While the card covers the page, nothing behind it takes the focus or is read out. */
export function useCoveredPage(open: boolean) {
  useLayoutEffect(() => {
    if (!open) return;
    const cover = (covered: boolean) =>
      document.querySelectorAll(".sh-app-shell").forEach((page) => {
        if (page.hasAttribute("inert") !== covered) page.toggleAttribute("inert", covered);
      });
    const update = () => cover(coversPage());
    const pages = new MutationObserver(update);
    pages.observe(document.body, { childList: true, subtree: true });
    window.addEventListener("resize", update);
    update();
    return () => {
      pages.disconnect();
      window.removeEventListener("resize", update);
      cover(false);
    };
  }, [open]);
}
