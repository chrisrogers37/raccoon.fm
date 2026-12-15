import Sortable from "sortablejs";
import type { WorkshopController } from "./core/controller";

const handle = ".sh-workshop-drag:enabled";
const edgeSize = 48;
const maxScrollSpeed = 0.8; // CSS pixels per millisecond
type SortableGestureEvent = Sortable.SortableEvent & { originalEvent?: Event };

function releasedInside(
  node: HTMLOListElement,
  event: Event | undefined,
  touchId: number | undefined,
) {
  if (event?.type === "drop")
    return event.target instanceof Node && node.contains(event.target);
  if (event?.type !== "touchend") return false;
  const { changedTouches, touches } = event as TouchEvent;
  const contact = Array.from(changedTouches).find(
    (point) => point.identifier === touchId,
  );
  if (!contact || touches.length) return false;
  return node.contains(
    node.ownerDocument.elementFromPoint(contact.clientX, contact.clientY),
  );
}

export function attachTrackDragging(
  node: HTMLOListElement,
  controller: WorkshopController,
  move: (key: string, position: number) => boolean,
  focus: (target: HTMLElement | null) => void,
) {
  const doc = node.ownerDocument;
  let dragRevision = 0;
  let touchId: number | undefined;
  let scrollFrame = 0;
  let previousFrame = 0;
  let speed = 0;

  function scroll(timestamp: number) {
    window.scrollBy({
      top: speed * Math.min(32, timestamp - previousFrame),
      behavior: "instant",
    });
    previousFrame = timestamp;
    scrollFrame = requestAnimationFrame(scroll);
  }

  function updateEdge(event: TouchEvent) {
    const point = event.touches[0];
    const viewport = window.visualViewport;
    const top = viewport?.offsetTop ?? 0;
    const bottom = top + (viewport?.height ?? window.innerHeight);
    const { left, right } = node.getBoundingClientRect();
    speed = 0;
    if (
      event.touches.length === 1 &&
      point &&
      point.identifier === touchId &&
      point.clientX >= left &&
      point.clientX <= right
    ) {
      const up = Math.max(0, edgeSize - (point.clientY - top));
      const down = Math.max(0, edgeSize - (bottom - point.clientY));
      speed = maxScrollSpeed * ((down - up) / edgeSize);
    }
    if (!speed) {
      cancelAnimationFrame(scrollFrame);
      scrollFrame = 0;
    } else if (!scrollFrame) {
      previousFrame = performance.now();
      scrollFrame = requestAnimationFrame(scroll);
    }
  }

  function stopEdgeScroll() {
    doc.removeEventListener("touchmove", updateEdge);
    cancelAnimationFrame(scrollFrame);
    scrollFrame = 0;
  }

  const options: Sortable.Options & { supportPointer: boolean } = {
    // In native-capable mode Sortable binds touchcancel only with its
    // touch listeners. Native mouse drag still uses dragstart/drop/dragend.
    supportPointer: false,
    handle,
    draggable: "[data-occurrence]",
    onChoose: ({ originalEvent }: SortableGestureEvent) => {
      dragRevision = controller.getSnapshot().revision;
      touchId =
        originalEvent?.type === "touchstart"
          ? (originalEvent as TouchEvent).touches[0]?.identifier
          : undefined;
    },
    onStart: ({ originalEvent }: SortableGestureEvent) => {
      if (originalEvent?.type !== "touchmove") return;
      // Sortable's native instance listens for dragover to drive its own
      // edge scrolling. A touch drag never fires that event.
      doc.addEventListener("touchmove", updateEdge, { passive: true });
      updateEdge(originalEvent as TouchEvent);
    },
    onUnchoose: (event) => {
      stopEdgeScroll();
      if (!event.item.getAttribute("style")?.trim())
        event.item.removeAttribute("style");
    },
    onEnd: (event: SortableGestureEvent) => {
      const key = event.item.dataset.occurrence;
      const current = controller.getSnapshot();
      const { originalEvent, newDraggableIndex } = event;
      const accepted = releasedInside(node, originalEvent, touchId);

      // React still owns the draft order. Undo Sortable's DOM preview before
      // asking the controller to apply the occurrence move.
      const elements = new Map(
        Array.from(node.children, (child) => [
          (child as HTMLElement).dataset.occurrence,
          child,
        ]),
      );
      let next = node.firstElementChild;
      for (const row of current.working) {
        const element = elements.get(row.key);
        if (!element) continue;
        if (element === next) next = next.nextElementSibling;
        else node.insertBefore(element, next);
      }

      if (current.revision !== dragRevision || !key) return;
      if (accepted && newDraggableIndex !== undefined) {
        move(key, newDraggableIndex + 1);
      } else {
        focus(event.item.querySelector<HTMLElement>(handle));
      }
    },
  };
  const sortable = Sortable.create(node, options);
  return () => {
    stopEdgeScroll();
    sortable.destroy();
  };
}
