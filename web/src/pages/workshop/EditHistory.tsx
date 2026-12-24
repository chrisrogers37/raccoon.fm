import { useEffect, useRef } from "react";
import type { WorkshopController } from "./core/controller";
import { useWorkshop } from "./workspace";

export function EditHistory({ controller }: { controller: WorkshopController }) {
  const { labels, applied, fromSaved } = useWorkshop(controller).editHistory;
  const current = <strong>Draft is here</strong>;
  return (
    <div className="sh-workshop-panel-stack">
      <p>
        These edits are only in this draft. Undo and Redo never change your
        playlist on Spotify.
      </p>
      {labels.length ? (
        <ol className="sh-workshop-history">
          <li aria-current={applied === 0 ? "step" : undefined}>
            {fromSaved ? "The playlist as saved on Spotify" : "Earlier draft changes"}
            {applied === 0 && current}
          </li>
          {labels.map((label, index) => (
            <li
              key={index}
              aria-current={index === applied - 1 ? "step" : undefined}
              data-undone={index >= applied || undefined}
            >
              {label}
              {index === applied - 1 && current}
              {index >= applied && <span>Undone</span>}
            </li>
          ))}
        </ol>
      ) : (
        <p>There are no edits to undo or redo.</p>
      )}
      <p>
        Keeps your last 20 edits. A new history starts when you save, change a
        track lock, load another order or leave this playlist. Changing the
        linked Inbox or Archive can also start one.
      </p>
      <p>
        On a keyboard, press Ctrl+Z or ⌘Z to undo. Add Shift to redo.
      </p>
    </div>
  );
}

const editable = 'input,textarea,select,[contenteditable]:not([contenteditable="false"]),dialog,[role="dialog"]';

/** Undo and Redo keys act on the draft unless a field or dialog needs them. */
export function useEditShortcuts(step: (direction: "undo" | "redo") => void) {
  const latest = useRef(step);
  useEffect(() => {
    latest.current = step;
  });
  useEffect(() => {
    const press = (event: KeyboardEvent) => {
      const key = event.key.toLowerCase();
      if (
        event.defaultPrevented || event.isComposing || event.altKey ||
        event.ctrlKey === event.metaKey ||
        (key !== "z" && (key !== "y" || event.metaKey || event.shiftKey)) ||
        (event.target instanceof Element && event.target.closest(editable)) ||
        document.querySelector("dialog:modal")
      ) return;
      event.preventDefault();
      latest.current(key === "y" || event.shiftKey ? "redo" : "undo");
    };
    window.addEventListener("keydown", press);
    return () => window.removeEventListener("keydown", press);
  }, []);
}
