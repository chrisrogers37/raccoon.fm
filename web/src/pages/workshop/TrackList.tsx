import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { findKeys } from "./core/find";
import type { KeyboardEvent, ReactNode, RefObject } from "react";
import { attachTrackDragging } from "./trackDragging";
import { GroupActions, tabsBackOut, type GroupView } from "./GroupActions";
import { artistLine } from "./core/occurrences";
import { duration } from "./tools/model";
import { Artwork } from "../../components/Artwork";
import { Button, Input } from "../../components/ui/controls";
import { useAnnouncer } from "../../a11y/Announcer";
import { useWorkshop } from "./workspace";
import type { WorkshopController } from "./core/controller";
import type { RemovalAnswer, RemovalChoice } from "./core/source-types";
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
  clearJump,
  select,
}: {
  rows: readonly Occurrence[];
  list: RefObject<HTMLOListElement | null>;
  input: RefObject<HTMLInputElement | null>;
  go: (key: string) => void;
  clearJump: () => void;
  select: ReactNode;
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
    clearJump();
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
        placeholder="Find song, artist or #"
        aria-label="Find song, artist or # position"
        onChange={(e) => search(e.currentTarget.value)}
        onKeyDown={(e) => {
          if (e.key === "Escape") {
            e.preventDefault();
            search("");
          }
        }}
      />
      {select}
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
            aria-label="Clear search"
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
  rowReturn,
  children,
}: {
  children: ReactNode;
  controller: WorkshopController;
  renderActions?: (row: Occurrence) => ReactNode;
  rowReturn?: { key: string; content: ReactNode } | undefined;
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
    [view, setView] = useState<GroupView>("choose"),
    [jumped, setJumped] = useState<string | null>(null),
    announce = useAnnouncer(),
    events = useRef(0);
  const [removal, setRemoval] = useState<{
    choice: RemovalChoice;
    name: string;
    position: number;
    last: boolean;
    held: boolean;
  } | null>(null);
  const removalDialog = useRef<HTMLDialogElement>(null);
  const cancelRemoval = useRef<HTMLButtonElement>(null);
  const resolveRemoval = useRef<((answer: RemovalAnswer) => void) | null>(null);
  const removalRequest = useRef<AbortController | null>(null);
  const [removalError, setRemovalError] = useState("");

  useLayoutEffect(() => {
    if (removal) {
      removalDialog.current?.showModal();
      cancelRemoval.current?.focus();
    }
  }, [removal]);
  useLayoutEffect(() => () => {
    removalRequest.current?.abort();
    removalRequest.current = null;
    resolveRemoval.current?.(null);
    resolveRemoval.current = null;
  }, [c]);
  useEffect(() => setRemovalError(""), [active]);

  function finishRemoval(answer: RemovalAnswer) {
    const resolve = resolveRemoval.current;
    if (!resolve) return;
    resolveRemoval.current = null;
    removalDialog.current?.close();
    if (!answer) focusControl(dock.current?.querySelector<HTMLElement>("[data-remove]"));
    setRemoval(null);
    resolve(answer);
  }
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
                  ".sh-workshop-selection button:enabled:not([data-remove])",
                )) ||
              row?.querySelector<HTMLElement>("[data-row-actions]");
        focusControl(target);
      });
      return true;
    }
    return false;
  }
  async function remove(key: string) {
    if (removalRequest.current) return;
    const { working: rows, locks } = c.getSnapshot();
    const index = rows.findIndex((row) => row.key === key);
    const row = rows[index];
    if (!row) return;
    const next = rows[index + 1]?.key ?? rows[index - 1]?.key ?? null;
    const request = new AbortController();
    removalRequest.current = request;
    setRemovalError("");
    try {
      const removed = await c.requestRemoval(key, (choice) => {
        return new Promise<RemovalAnswer>((resolve) => {
          resolveRemoval.current = resolve;
          setRemoval({
            choice,
            name: row.track.name,
            position: index + 1,
            last: rows.length === 1,
            held: locks[key] === true,
          });
        });
      }, request.signal);
      if (!removed || request.signal.aborted) return;
      setActive(null);
      focus(next);
      announce(
        `${row.track.name} removed from the local draft. ${rows.length - 1} remaining.`,
        `workshop-remove-${++events.current}`,
      );
    } catch (error) {
      if (!request.signal.aborted)
        setRemovalError(error instanceof Error ? error.message : "The song could not be removed.");
    } finally {
      if (removalRequest.current === request) removalRequest.current = null;
    }
  }
  useEffect(() => {
    const node = list.current;
    if (!node || s.selection) return;
    return attachTrackDragging(node, c, move, focusControl);
  }, [c, !!s.selection]);
  const group = s.selection;
  const selectable = c.canSelectTracks();
  const checked = new Set(group?.keys);
  const copies = useMemo(() => {
    const total = new Map<string, number>(), seen = new Map<string, number>();
    for (const row of s.working) total.set(row.uri, (total.get(row.uri) ?? 0) + 1);
    return s.working.map(({ uri }) => {
      const n = (seen.get(uri) ?? 0) + 1;
      seen.set(uri, n);
      return total.get(uri)! > 1 ? `copy ${n} of ${total.get(uri)}` : "";
    });
  }, [s.working]);
  function focusBar() {
    requestAnimationFrame(() => focusControl(
      dock.current?.querySelector(".sh-group-actions button:enabled, .sh-group-actions input:enabled"),
    ));
  }
  function focusCheck(key: string | null) {
    requestAnimationFrame(() => {
      const row = key && rowFor(key);
      if (!row) return;
      focusControl(row.querySelector<HTMLElement>("input:enabled, [data-row-actions]"));
    });
  }
  function startGroup(key?: string) {
    if (!c.beginSelection(key)) return;
    focusCheck(c.getSnapshot().selection!.active);
  }
  function clearGroup() {
    if (c.getSnapshot().removing) return;
    c.clearSelection();
    focus(group?.active ?? null);
  }
  function check(key: string, extend: boolean) {
    if (!group) return;
    const confirm = view === "through" || typeof view === "object";
    if (!confirm && c.toggleTrack(key, extend)) {
      setView("choose");
      focusCheck(key);
      return;
    }
    if (!confirm && !extend) return;
    c.focusTrack(key);
    const selection = c.getSnapshot().selection;
    if (selection) setView({ selection, end: key });
    focusBar();
  }
  function onGroupKeyDown(event: KeyboardEvent) {
    if (!group || event.key !== "Escape") return;
    event.preventDefault();
    if (view === "choose") clearGroup();
    else {
      setView("choose");
      focusCheck(group?.active ?? null);
    }
  }
  useLayoutEffect(() => {
    setView("choose");
    if (s.selection) setActive(null);
  }, [s.revision, !!s.selection]);
  useLayoutEffect(() => {
    if (group?.anchor || (view !== "through" && typeof view !== "object")) return;
    setView("choose");
    if (dock.current?.contains(document.activeElement)) {
      if (group?.active) focusCheck(group.active);
      else focusBar();
    }
  }, [group?.anchor, view]);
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
        <Finder
          rows={s.working}
          input={input}
          list={list}
          go={(key) => {
            setJumped(key);
            if (group) focusCheck(key);
            else focus(key);
          }}
          clearJump={() => setJumped(null)}
          select={!group && s.working.length > 0 && (
            <Button
              className="sh-select-tracks"
              variant="secondary"
              disabled={!selectable || s.working.every((row) => s.locks[row.key])}
              onClick={() => startGroup()}
            >
              Select tracks
            </Button>
          )}
        />
        <h2
          className="sh-workshop-hidden"
          id="workshop-tracks-heading"
          ref={heading}
          tabIndex={-1}
        >
          Tracks
        </h2>
        <p id="workshop-track-help" className="sh-workshop-hidden">
          {group
            ? "Check tracks to move them together. Shift selects a range. Held tracks cannot be selected."
            : "Drag a song or choose Actions to move it. You can move each copy separately."}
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
          onKeyDown={onGroupKeyDown}
        >
          {s.working.map((row, i) => (
            <TrackRow
              key={row.key}
              row={row}
              position={i + 1}
              held={s.locks[row.key] === true}
              active={(group ? group.active : active) === row.key}
              marked={group ? checked.has(row.key) : undefined}
              copy={copies[i]!}
              returnAction={rowReturn?.key === row.key ? rowReturn.content : undefined}
              permitted={group ? selectable : permitted}
              onCheck={(extend) => check(row.key, extend)}
              onOpen={() => {
                if (!group) return setActive(active === row.key ? null : row.key);
                c.focusTrack(row.key);
                focusBar();
              }}
              onClose={close}
            />
          ))}
        </ol>
      </section>
      <footer
        ref={dock}
        data-finder-jump={active && jumped === active ? true : undefined}
        className="sh-workshop-draft-footer"
        onFocusCapture={scheduleReveal}
        onKeyDown={onGroupKeyDown}
      >
        {group ? (
          <GroupActions
            controller={c}
            selection={group}
            view={view}
            setView={setView}
            copies={copies}
            clear={clearGroup}
            focusCheck={focusCheck}
            focusRow={focus}
            reveal={(key) => key && rowFor(key)?.scrollIntoView({ block: "center", behavior: "instant" })}
            returnToFind={jumped ? () => focusControl(input.current) : undefined}
            focus={focusControl}
          />
        ) : selected && (
          <TrackActions
            key={selected.key}
            row={selected}
            position={index + 1}
            total={s.working.length}
            held={!!s.locks[selected.key]}
            permitted={permitted}
            onClose={close}
            onReturn={() => {
              setJumped(null);
              setActive(null);
              focusControl(input.current);
            }}
            onMove={(n, trigger) => move(selected.key, n, trigger)}
            onRemove={() => remove(selected.key)}
            onSelect={selectable ? () => startGroup(selected.key) : undefined}
            movement={
              moved?.key === selected.key && moved.revision === s.revision
                ? moved.text
                : ""
            }
          >
            {removalError && <p role="alert">{removalError}</p>}
            {renderActions?.(selected)}
          </TrackActions>
        )}
        {children}
        <dialog
          ref={removalDialog}
          className="sh-task-panel sh-panel-modal sh-confirm-dialog sh-archive-removal"
          aria-labelledby="workshop-remove-title"
          aria-describedby="workshop-remove-effects"
          onKeyDown={(event) => {
            if (event.key !== "Tab") return;
            const buttons = event.currentTarget.querySelectorAll("button");
            const first = buttons[0], last = buttons[buttons.length - 1];
            if (event.shiftKey && event.target === first) {
              event.preventDefault();
              last?.focus();
            } else if (!event.shiftKey && event.target === last) {
              event.preventDefault();
              first?.focus();
            }
          }}
          onCancel={(event) => {
            event.preventDefault();
            finishRemoval(null);
          }}
        >
          {removal && (
            <>
              <div className="sh-panel-header">
                <h2 id="workshop-remove-title">Remove #{removal.position} · {removal.name}?</h2>
              </div>
              <div className="sh-panel-body" id="workshop-remove-effects">
                <p>
                  {removal.choice.eligible && removal.choice.automatic
                    ? "Saving will add 1 song to "
                    : removal.choice.eligible ? "1 song is eligible for " : "0 songs are eligible for "}
                  <strong>{removal.choice.archiveName}</strong>.
                  Changes stay in this draft until you save.
                </p>
                {removal.choice.detail && <p>{removal.choice.detail}</p>}
                {removal.held && <p>Removing this song leaves its hold setting unchanged.</p>}
                {removal.last && <p>Saving the empty draft removes every track from this playlist.</p>}
              </div>
              <div className="sh-panel-footer">
                <Button ref={cancelRemoval} variant="secondary" onClick={() => finishRemoval(null)}>
                  Cancel
                </Button>
                {(!removal.choice.automatic || !removal.choice.eligible) && (
                  <Button variant="secondary" onClick={() => finishRemoval("remove")}>
                    Remove only
                  </Button>
                )}
                {removal.choice.eligible && (
                  <Button variant="danger" onClick={() => finishRemoval("archive")}>
                    Remove and archive
                  </Button>
                )}
              </div>
            </>
          )}
        </dialog>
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
  marked,
  copy,
  onCheck,
  permitted,
  onOpen,
  onClose,
  returnAction,
}: TrackProps & {
  active: boolean;
  marked: boolean | undefined;
  copy: string;
  returnAction?: ReactNode;
  onCheck: (extend: boolean) => void;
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
      data-marked={marked || undefined}
      className="sh-workshop-track"
      onClick={(event) => {
        if (
          event.target instanceof Element &&
          !event.target.closest("a,button,input,label") &&
          ((marked !== undefined && event.shiftKey) || !window.getSelection()?.toString())
        ) {
          if (marked !== undefined) {
            if (!held && permitted) onCheck(event.shiftKey);
          } else if (active) onClose();
          else onOpen();
        }
      }}
      onKeyDown={(e) => {
        if (e.key === "Escape" && active && marked === undefined) {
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
            {artistLine(row.track)}
            <span data-duration="inline"> · {time}</span>
          </p>
        </div>
        <span className="sh-workshop-album">
          {row.track.album_name ?? "Album unavailable"}
        </span>
        <span data-duration="column">{time}</span>
        {marked !== undefined ? (
          <label className="sh-workshop-check">
            <input
              type="checkbox"
              aria-label={`Select ${title}, ${artistLine(row.track)}, ${copy ? copy + ", " : ""}position ${position}${held ? ", held" : ""}`}
              disabled={!permitted || held}
              checked={marked}
              onChange={(event) => onCheck((event.nativeEvent as MouseEvent).shiftKey)}
              onKeyDown={(event) => {
                if (event.shiftKey && event.key === " ") {
                  event.preventDefault();
                  if (!event.repeat) onCheck(true);
                }
              }}
            />
          </label>
        ) : <Button
          className="sh-workshop-drag"
          variant="secondary"
          aria-label={`Drag ${title} occurrence ${position}`}
          disabled={!permitted || held}
          title="Use Actions for keyboard reordering"
        >
          <span aria-hidden="true">⠿</span>
        </Button>}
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
      {returnAction}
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
  onSelect,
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
  onSelect: (() => void) | undefined;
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
      region.current?.querySelector<HTMLElement>("button:enabled:not([data-remove])"),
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
        // Step back to the invoking row instead of the final song.
        if (e.key === "Escape" || tabsBackOut(e)) {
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
            if (!Number.isInteger(n) || n < 1 || n > total) {
              setError(`Enter a position from 1 to ${total}.`);
              return;
            }
            setError("");
            if (onMove(n, (e.nativeEvent as SubmitEvent).submitter))
              setValue(String(n));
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
              onChange={(e) => {
                setValue(e.currentTarget.value);
                setError("");
              }}
            />
          </label>
          <Button variant="secondary" type="submit" disabled={disabled}>
            Move
          </Button>
        </form>
        <Button
          variant="secondary"
          className="sh-workshop-select-more"
          aria-label="Select more"
          title="Select more"
          disabled={disabled || !onSelect}
          onClick={onSelect}
        >
          <svg aria-hidden="true" width="20" height="20" viewBox="0 0 24 24"
               fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
            <rect x="3" y="3" width="14" height="14" rx="3" />
            <path d="m6 10 3 3 5-6M8 21h10a3 3 0 0 0 3-3V8" />
          </svg>
          <span>Select more</span>
        </Button>
        <Button
          variant="secondary"
          aria-label="Close actions"
          title="Close actions"
          onClick={onClose}
        >
          ×
        </Button>
        <Button
          data-remove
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
