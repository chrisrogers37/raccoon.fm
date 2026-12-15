import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { findKeys } from "./core/find";
import type { ReactNode, RefObject } from "react";
import Sortable from "sortablejs";
import { duration } from "./tools/model";
import { Artwork } from "../../components/Artwork";
import { Button, Input } from "../../components/ui/controls";
import { useAnnouncer } from "../../a11y/Announcer";
import { useWorkshop } from "./workspace";
import type { WorkshopController } from "./core/controller";
import type { Occurrence } from "./core/types";
function reveal(target: HTMLElement) {
  if (
    !target.isConnected ||
    target !== document.activeElement ||
    target.closest("[hidden],[inert]") ||
    !target.getClientRects().length
  )
    return;
  const page = target.closest(".sh-workshop-content");
  const nav = document.querySelector(".sh-app-nav")?.getBoundingClientRect();
  const footer = page
    ?.querySelector(".sh-workshop-draft-footer")
    ?.getBoundingClientRect();
  const view = window.visualViewport;
  const top = Math.max(view?.offsetTop ?? 0, nav?.bottom ?? 0) + 6;
  const bottom =
    Math.min(
      view ? view.offsetTop + view.height : innerHeight,
      footer?.top ?? innerHeight,
    ) - 6;
  const editing = target.closest(".sh-workshop-selection");
  if (!editing && target.closest(".sh-workshop-draft-footer")) return;
  const row = (
    editing
      ? page?.querySelector("[data-occurrence][data-selected]")
      : target.closest("[data-occurrence]")
  )?.getBoundingClientRect();
  if (editing && (!row || row.height > bottom - top)) return;
  const box =
    row && row.height <= bottom - top ? row : target.getBoundingClientRect();
  // A fully visible neighbor needs no adjustment just to create extra padding.
  if (row && box.top >= top - 6 && box.bottom <= bottom + 6) return;
  const dy = box.top < top ? box.top - top : Math.max(0, box.bottom - bottom);
  if (dy) window.scrollBy({ top: dy, behavior: "instant" });
}

function focusControl(target?: HTMLElement | null) {
  if (
    !target?.isConnected ||
    target.closest("[hidden],[inert]") ||
    document.activeElement?.closest(".sh-task-panel,[role=dialog]")
  )
    return;
  target.focus({ preventScroll: true });
  reveal(target);
}

// Keep typing independent of the sortable list. Mark just one mounted copy.
function Finder({
  rows,
  list,
  input,
  go,
}: {
  rows: readonly Occurrence[];
  list: RefObject<HTMLOListElement | null>;
  input: RefObject<HTMLInputElement | null>;
  go: (key: string) => void;
}) {
  const [query, setQuery] = useState(""),
    [selected, setSelected] = useState<string | null>(null);
  const matches = useMemo(() => findKeys(rows, query), [rows, query]);
  const last = useRef(0);
  const index =
    selected && matches.includes(selected)
      ? matches.indexOf(selected)
      : Math.min(last.current, matches.length - 1);
  const key = matches[index];
  const position = key ? rows.findIndex((row) => row.key === key) + 1 : 0;
  useLayoutEffect(() => {
    last.current = Math.max(index, 0);
    if (selected !== (key ?? null)) setSelected(key ?? null);
    if (!key) return;
    const row = list.current?.querySelector(
      `[data-occurrence="${CSS.escape(key)}"]`,
    );
    row?.setAttribute("aria-current", "true");
    return () => row?.removeAttribute("aria-current");
  }, [index, key, selected, list]);
  function search(value: string) {
    last.current = 0;
    setQuery(value);
    setSelected(null);
  }
  function cycle(direction: number) {
    setSelected(
      matches[(index + direction + matches.length) % matches.length] ?? null,
    );
  }
  return (
    <form
      className="sh-workshop-find"
      role="search"
      aria-label="Find in playlist"
      onSubmit={(e) => {
        e.preventDefault();
        if (key) go(key);
      }}
    >
      <Input
        ref={input}
        type="search"
        value={query}
        placeholder="Find song, artist or # position"
        aria-label="Find song, artist or # position"
        onChange={(e) => search(e.currentTarget.value)}
        onKeyDown={(e) => {
          if (e.key === "Escape") {
            e.preventDefault();
            search("");
          }
        }}
      />
      <span role="status" className="sh-caption">
        {query.trim() &&
          (key
            ? `${index + 1} of ${matches.length} · Track ${position}`
            : "No matching songs")}
      </span>
      {query && (
        <>
          <Button variant="secondary" disabled={!key} onClick={() => cycle(-1)}>
            Previous match
          </Button>
          <Button variant="secondary" disabled={!key} onClick={() => cycle(1)}>
            Next match
          </Button>
          <Button variant="secondary" type="submit" disabled={!key}>
            Go to track
          </Button>
          <Button
            variant="secondary"
            onClick={() => {
              search("");
              input.current?.focus();
            }}
          >
            Clear
          </Button>
        </>
      )}
    </form>
  );
}

export function TrackList({
  controller: c,
  renderActions,
  children,
}: {
  children: ReactNode;
  controller: WorkshopController;
  renderActions?: (row: Occurrence) => ReactNode;
}) {
  const s = useWorkshop(c),
    dock = useRef<HTMLElement>(null),
    input = useRef<HTMLInputElement>(null),
    frame = useRef(0),
    [moved, setMoved] = useState<{
      key: string;
      text: string;
      revision: number;
    } | null>(null),
    list = useRef<HTMLOListElement>(null),
    heading = useRef<HTMLHeadingElement>(null),
    [active, setActive] = useState<string | null>(null),
    announce = useAnnouncer(),
    events = useRef(0);
  // Collapsing on blur can move a footer button between pointerdown and click.
  useEffect(() => {
    if (!active) return;
    function outside(event: Event) {
      const target = event.target;
      if (
        !(target instanceof Element) ||
        dock.current?.contains(target) ||
        target.closest("[data-occurrence]")?.getAttribute("data-occurrence") ===
          active
      )
        return;
      if (event.type === "focusin" && !target.matches(":focus-visible")) return;
      setActive(null);
    }
    document.addEventListener("click", outside, true);
    document.addEventListener("focusin", outside);
    return () => {
      document.removeEventListener("click", outside, true);
      document.removeEventListener("focusin", outside);
    };
  }, [active]);
  function scheduleReveal() {
    cancelAnimationFrame(frame.current);
    frame.current = requestAnimationFrame(() => {
      const target = document.activeElement;
      if (
        target instanceof HTMLElement &&
        (list.current?.parentElement?.contains(target) ||
          dock.current?.contains(target))
      )
        reveal(target);
    });
  }
  useEffect(() => {
    const observer = new ResizeObserver(scheduleReveal);
    for (const node of [
      document.querySelector(".sh-app-nav"),
      list.current
        ?.closest(".sh-workshop-content")
        ?.querySelector(".sh-workshop-draft-footer"),
    ])
      if (node) observer.observe(node);
    const view = window.visualViewport;
    view?.addEventListener("resize", scheduleReveal);
    return () => {
      observer.disconnect();
      view?.removeEventListener("resize", scheduleReveal);
      cancelAnimationFrame(frame.current);
    };
  }, []);
  const rowFor = (key: string) =>
    list.current?.querySelector<HTMLElement>(
      `[data-occurrence="${CSS.escape(key)}"]`,
    );
  const focus = (key: string | null) =>
    requestAnimationFrame(() =>
      focusControl(
        (key &&
          rowFor(key)?.querySelector<HTMLElement>("[data-row-actions]")) ||
          heading.current,
      ),
    );
  function move(key: string, n: number, trigger?: HTMLElement | null) {
    const before = c.getSnapshot().working;
    const from = before.findIndex((row) => row.key === key);
    if (c.moveOccurrence(key, n)) {
      const { working, revision } = c.getSnapshot();
      const to = working.findIndex((row) => row.key === key);
      const text =
        from === to
          ? `${before[from]?.track.name} is already at position ${to + 1}.`
          : `${before[from]?.track.name} moved from ${from + 1} to ${to + 1}.`;
      setMoved({ key, text, revision });
      announce(text, `workshop-move-${++events.current}`);
      requestAnimationFrame(() => {
        const row = rowFor(key);
        const target =
          trigger &&
          dock.current?.contains(trigger) &&
          !trigger.matches(":disabled")
            ? trigger
            : (trigger &&
                dock.current?.querySelector<HTMLElement>(
                  ".sh-workshop-selection button:not(:disabled)",
                )) ||
              row?.querySelector<HTMLElement>("[data-row-actions]");
        focusControl(target);
      });
      return true;
    }
    return false;
  }
  function remove(key: string) {
    const rows = c.getSnapshot().working,
      index = rows.findIndex((r) => r.key === key),
      next = rows[index + 1]?.key ?? rows[index - 1]?.key ?? null,
      name = rows[index]?.track.name;
    if (c.removeOccurrence(key)) {
      setActive(null);
      focus(next);
      announce(
        `${name} removed from the local draft.`,
        `workshop-remove-${++events.current}`,
      );
    }
  }
  useEffect(() => {
    const node = list.current;
    if (!node) return;
    let dragRevision = 0;
    const sortable = Sortable.create(node, {
      animation: 0,
      forceFallback: false,
      handle: ".sh-workshop-drag",
      draggable: "[data-occurrence]",
      onStart: () => {
        dragRevision = c.getSnapshot().revision;
      },
      onEnd: (event) => {
        const key = event.item.dataset.occurrence;
        const current = c.getSnapshot();
        const shown = new Map(
          Array.from(node.children).map((row) => [
            (row as HTMLElement).dataset.occurrence,
            row,
          ]),
        );
        current.working.forEach((row) => {
          const element = shown.get(row.key);
          if (element) node.append(element);
        });
        if (
          current.revision === dragRevision &&
          key &&
          event.newDraggableIndex !== undefined
        )
          move(key, event.newDraggableIndex + 1);
        requestAnimationFrame(() => {
          node.querySelectorAll<HTMLElement>("[style]").forEach((el) => {
            if (!el.getAttribute("style")?.trim()) el.removeAttribute("style");
          });
          if (!node.getAttribute("style")?.trim())
            node.removeAttribute("style");
        });
      },
    });
    return () => sortable.destroy();
  }, [c]);
  const index = active ? s.working.findIndex((row) => row.key === active) : -1;
  const selected = s.working[index];
  const permitted = c.permission("draft").allowed;
  const close = () => {
    setActive(null);
    focus(active);
  };
  useEffect(() => {
    if (active && !selected) setActive(null);
  }, [active, selected]);
  return (
    <>
      <section
        aria-labelledby="workshop-tracks-heading"
        onFocusCapture={scheduleReveal}
      >
        <Finder rows={s.working} input={input} list={list} go={focus} />
        <h2
          className="sh-workshop-hidden"
          id="workshop-tracks-heading"
          ref={heading}
          tabIndex={-1}
        >
          Tracks
        </h2>
        <p id="workshop-track-help" className="sh-workshop-hidden">
          Drag a song or choose Actions to move it. You can move each copy
          separately.
        </p>
        {!s.working.length && (
          <p className="sh-empty">
            This draft is empty. Saving it removes every track from this
            playlist.
          </p>
        )}
        <ol
          ref={list}
          className="sh-workshop-track-list"
          aria-label="Draft tracks"
          aria-describedby="workshop-track-help"
        >
          {s.working.map((row, i) => (
            <TrackRow
              key={row.key}
              row={row}
              position={i + 1}
              held={s.locks[row.key] === true}
              active={active === row.key}
              permitted={permitted}
              onOpen={() => setActive(active === row.key ? null : row.key)}
              onClose={close}
            />
          ))}
        </ol>
      </section>
      <footer
        ref={dock}
        className="sh-workshop-draft-footer"
        onFocusCapture={scheduleReveal}
      >
        {selected && (
          <TrackActions
            key={selected.key}
            row={selected}
            position={index + 1}
            total={s.working.length}
            held={!!s.locks[selected.key]}
            permitted={permitted}
            onClose={close}
            onReturn={() => {
              setActive(null);
              focusControl(input.current);
            }}
            onMove={(n, trigger) => move(selected.key, n, trigger)}
            onRemove={() => remove(selected.key)}
            movement={
              moved?.key === selected.key && moved.revision === s.revision
                ? moved.text
                : ""
            }
          >
            {renderActions?.(selected)}
          </TrackActions>
        )}
        {children}
      </footer>
    </>
  );
}
interface TrackProps {
  row: Occurrence;
  position: number;
  held: boolean;
  permitted: boolean;
  onClose: () => void;
}
function TrackRow({
  row,
  position,
  held,
  active,
  permitted,
  onOpen,
  onClose,
}: TrackProps & {
  active: boolean;
  onOpen: () => void;
}) {
  const time =
    row.track.duration_ms == null ? (
      <>
        <span aria-hidden="true">—</span>
        <span className="sh-workshop-hidden">Duration unavailable</span>
      </>
    ) : (
      duration(row.track.duration_ms)
    );
  const title = row.track.name,
    trackURL = `https://open.spotify.com/track/${row.track.id}`;
  return (
    <li
      data-occurrence={row.key}
      data-selected={active || undefined}
      className="sh-workshop-track"
      onClick={(event) => {
        if (
          event.target instanceof Element &&
          !event.target.closest("a,button") &&
          !window.getSelection()?.toString()
        ) {
          if (active) onClose();
          else onOpen();
        }
      }}
      onKeyDown={(e) => {
        if (e.key === "Escape" && active) {
          e.preventDefault();
          onClose();
        }
      }}
    >
      <div className="sh-workshop-track-main">
        <span
          className="sh-workshop-position"
          aria-label={`Position ${position}`}
        >
          {position}
        </span>
        <Artwork
          compact
          src={row.track.album_image_url}
          name={title}
          spotifyUrl={trackURL}
        />
        <div className="sh-workshop-track-copy">
          <h3>
            {title} {held && <span className="sh-workshop-held">Held</span>}
          </h3>
          <p>
            {row.track.artists.filter(Boolean).join(", ") ||
              "Artist unavailable"}
            <span data-duration="inline"> · {time}</span>
          </p>
        </div>
        <span className="sh-workshop-album">
          {row.track.album_name ?? "Album unavailable"}
        </span>
        <span data-duration="column">{time}</span>
        <Button
          className="sh-workshop-drag"
          variant="secondary"
          aria-label={`Drag ${title} occurrence ${position}`}
          disabled={!permitted || held}
          title="Use Actions for keyboard reordering"
        >
          <span aria-hidden="true">⠿</span>
        </Button>
        <Button
          data-row-actions
          variant="secondary"
          aria-expanded={active}
          aria-controls={active ? "workshop-selection" : undefined}
          aria-label={`Actions for ${title} occurrence ${position}`}
          onClick={onOpen}
        >
          Actions
        </Button>
      </div>
    </li>
  );
}

// One editing surface for the entire playlist. The row and its neighbors keep
// their places while the selected occurrence moves through the sequence.
function TrackActions({
  row,
  position,
  held,
  permitted,
  onClose,
  onReturn,
  onMove,
  onRemove,
  total,
  children,
  movement,
}: TrackProps & {
  total: number;
  children: ReactNode;
  movement: string;
  onReturn: () => void;
  onMove: (n: number, trigger?: HTMLElement | null) => boolean;
  onRemove: () => void;
}) {
  const [value, setValue] = useState(String(position)),
    [error, setError] = useState(""),
    region = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    setValue(String(position));
    setError("");
  }, [position]);
  useLayoutEffect(() => {
    focusControl(
      region.current?.querySelector<HTMLElement>("button:not(:disabled)"),
    );
  }, []);
  const disabled = !permitted || held;
  return (
    <div
      ref={region}
      className="sh-workshop-selection"
      role="region"
      id="workshop-selection"
      aria-label={`${row.track.name} occurrence ${position} actions`}
      onKeyDown={(e) => {
        if (e.key === "Escape") {
          e.preventDefault();
          onClose();
        }
      }}
    >
      <div
        className="sh-workshop-selected-title"
        title={movement || row.track.name}
      >
        <strong>
          #{position} of {total} · {row.track.name}
        </strong>
        <span>
          {movement || row.track.album_name || row.track.artists.join(", ")}
        </span>
      </div>
      <div className="sh-workshop-movers">
        <Button
          variant="secondary"
          aria-label="Move up"
          title="Move up"
          disabled={disabled || position === 1}
          onClick={(e) => onMove(position - 1, e.currentTarget)}
        >
          ↑
        </Button>
        <Button
          variant="secondary"
          aria-label="Move down"
          title="Move down"
          disabled={disabled || position === total}
          onClick={(e) => onMove(position + 1, e.currentTarget)}
        >
          ↓
        </Button>
        <form
          noValidate
          className="sh-workshop-move-form"
          onSubmit={(e) => {
            e.preventDefault();
            const n = Number(value);
            if (!value.trim() || !Number.isFinite(n)) {
              setError(`Enter a position from 1 to ${total}.`);
              return;
            }
            setError("");
            const destination = Math.max(1, Math.min(total, Math.trunc(n)));
            if (onMove(destination, (e.nativeEvent as SubmitEvent).submitter))
              setValue(String(destination));
          }}
        >
          <label>
            <span aria-hidden="true">#</span>
            <Input
              aria-label="Move to position"
              aria-invalid={!!error}
              aria-describedby={error ? "position-error" : undefined}
              title={`Move to position (1–${total})`}
              type="number"
              min={1}
              max={total}
              step={1}
              disabled={disabled}
              inputMode="numeric"
              value={value}
              onChange={(e) => setValue(e.currentTarget.value)}
            />
          </label>
          <Button variant="secondary" type="submit" disabled={disabled}>
            Move
          </Button>
        </form>
        <Button
          variant="danger"
          aria-label="Remove from draft"
          title="Remove from draft"
          disabled={!permitted}
          onClick={onRemove}
        >
          <svg
            aria-hidden="true"
            width="18"
            height="18"
            viewBox="0 0 24 24"
            fill="none"
            stroke="currentColor"
            strokeWidth="1.8"
            strokeLinejoin="round"
            strokeLinecap="round"
          >
            <path d="M3 6h18M9 6V3h6v3M5 6l1 15h12l1-15M10 10v7m4-7v7" />
          </svg>
        </Button>
        <Button
          variant="secondary"
          aria-label="Close actions"
          title="Close actions"
          onClick={onClose}
        >
          ×
        </Button>
      </div>
      {error && (
        <p id="position-error" role="alert">
          {error}
        </p>
      )}
      {children}
      <Button
        className="sh-workshop-return"
        variant="secondary"
        onClick={onReturn}
      >
        Return to matches
      </Button>
    </div>
  );
}
