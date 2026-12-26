import { useEffect } from "react";
import { Link } from "react-router";
import { Artwork } from "../../../components/Artwork";
import { Button, Field, Input, Toggle } from "../../../components/ui/controls";
import { useConfirm } from "../../../components/tasks/ConfirmDialog";
import { useTasks } from "../../../components/tasks/TaskPanel";
import type { WorkshopToolContext } from "../workspace";
import {
  PendingFindChoices,
  dismissalConfirmation,
  useSelectedFindsReview,
} from "./SelectedFinds";
import { SourceSetupPanel } from "./SourceSetupPanel";
import {
  SourceActor,
  ActionReceipt,
  Continuations,
  SourceFeedback,
  readMessage,
  useRowReturn,
  useSources,
} from "./hooks";
import { useOpenRun } from "./RunReview";
import { describePendingDraft } from "./model";
export function InboxPanel(context: WorkshopToolContext) {
  const { controller: c } = context,
    { t, state, workshop } = useSources(c),
    tasks = useTasks(),
    confirm = useConfirm(),
    rowReturn = useRowReturn(),
    run = useOpenRun(context),
    reviewSelected = useSelectedFindsReview(c, t),
    pending = t.visiblePending(),
    staged = state.stagedPending.length > 0,
    awaitingUpdate = workshop.retainedSourceWork.some((work) => work.kind === "raid_promotion"),
    reviewed = staged || awaitingUpdate,
    showActionHelp = !reviewed || pending.length > 0,
    selection = state.pendingSelection,
    // A find that is being dismissed leaves the list before its check is dropped.
    checked =
      selection?.filter((row) => pending.some((find) => find.id === row.id)) ??
      null,
    selectedCount = checked?.length ?? 0,
    link = state.status.value?.raid_link,
    drip = state.status.value?.drip_count_range,
    linked = state.status.value?.linked_routines,
    canDraft = c.permission("draft"),
    canSelect = t.canEditInbox();
  useEffect(() => {
    if (t.getSnapshot().pending.phase === "idle") void t.loadPending();
    if (t.getSnapshot().status.phase === "idle") void t.loadStatus();
  }, [t]);
  const setup = (trigger: HTMLElement) =>
    tasks.openTask(
      {
        id: `${c.actor}:${c.playlistId}:source-setup`,
        title: "Source setup",
        content: (
          <SourceActor controller={c}>
            <SourceSetupPanel {...context} />
          </SourceActor>
        ),
        trigger,
        fallback: context.fallback,
        scrollKey: `${c.actor}:${c.playlistId}:source-setup`,
      },
      "push",
    );
  const dismissAll = async () => {
    const ids = t.visiblePending().map((x) => x.id);
    if (!ids.length) return;
    if (
      await confirm.confirm({
        title: "Dismiss all pending tracks?",
        message: `Dismiss the ${ids.length} currently shown pending tracks. Staged tracks stay staged. Confirmed inbox dismissal remains even if collection cleanup fails.`,
        confirmLabel: `Dismiss ${ids.length} pending tracks`,
        danger: true,
      })
    ) {
      void t.dismissMany(ids, state);
      rowReturn.fallback.current?.focus();
    }
  };
  const dismissChecked = async () => {
    const review = t.reviewDismissal();
    if (review && (await confirm.confirm(dismissalConfirmation(review)))) {
      void t.dismissSelection(review);
      // The dialog returns focus to its trigger on the next frame; move on after that.
      requestAnimationFrame(() => rowReturn.fallback.current?.focus());
    }
  };
  return (
    <div className="sh-sources-stack">
      <SourceFeedback controller={c} />
      <section className="sh-sources-stack" aria-labelledby="pending-heading">
        <h3 id="pending-heading" ref={rowReturn.fallback} tabIndex={-1}>
          {reviewed ? "Left to review" : "Pending tracks"} ({pending.length})
        </h3>
        <div className="sh-selected-finds">
          <p>
            Destination{" "}
            <strong>
              {workshop.context?.playlist.name.trim() || c.playlistId}
            </strong>
          </p>
          <p role="status">
            {staged && (
              <strong>
                {describePendingDraft(state.stagedPending, workshop.working)}
              </strong>
            )}
          </p>
          <p>
            {staged
              ? "Reviewed finds stay pending until Workshop saves the playlist, finishes any collection cleanup and updates the Inbox."
              : showActionHelp && "Add to draft is local until Review & save."}
            {awaitingUpdate &&
              " Workshop hasn’t confirmed the Inbox update. See Saved source work below."}
            {!selection && showActionHelp &&
              " Dismiss now confirms inbox removal first, then attempts cleanup of its captured collection."}
            {selection && showActionHelp &&
              " Dismissed finds leave the Inbox as soon as you confirm."}
          </p>
        </div>
        {state.missingPending.length > 0 && (
          <div className="sh-sources-warning">
            <h4>Staged finds no longer in the Inbox</h4>
            <p>
              Release a missing find’s Inbox link to keep its song in the draft.
              You can undo this in Workshop.
            </p>
            <ul className="sh-sources-list">
              {state.missingPending.map((id) => (
                <li
                  key={id}
                  className="sh-sources-actions"
                  data-missing-pending-id={id}
                >
                  <Button
                    variant="secondary"
                    aria-disabled={!canSelect}
                    onClick={(event) => {
                      const back = rowReturn.after(
                        event.currentTarget,
                        "data-missing-pending-id",
                        "button",
                      );
                      if (t.releasePending(id)) back();
                    }}
                  >
                    Keep song and release pending #{id}
                  </Button>
                </li>
              ))}
            </ul>
          </div>
        )}
        <Button
          variant="secondary"
          busy={state.pending.phase === "loading"}
          onClick={() => {
            void t.loadPending();
          }}
        >
          Refresh pending tracks
        </Button>
        {readMessage(
          state.pending,
          () => {
            void t.loadPending();
          },
          "pending tracks",
        )}
        {(pending.length > 0 || selection) && (
          <div className="sh-sources-actions">
            <Button
              variant="secondary"
              aria-disabled={!selection && !canSelect}
              onClick={() => {
                if (selection) t.endSelection();
                else t.startSelection();
              }}
            >
              {selection ? "Done" : "Select finds"}
            </Button>
            {selection && (
              <>
                <Button
                  variant="secondary"
                  aria-disabled={!selectedCount}
                  onClick={() => t.clearSelection()}
                >
                  Clear
                </Button>
                <Button
                  aria-disabled={!selectedCount || !canSelect}
                  onClick={(event) => {
                    void reviewSelected(
                      event.currentTarget,
                      rowReturn.fallback.current,
                    );
                  }}
                >
                  Review {selectedCount} {selectedCount === 1 ? "find" : "finds"}
                </Button>
                <Button
                  variant="secondary"
                  aria-disabled={!selectedCount || !canSelect}
                  onClick={() => {
                    void dismissChecked();
                  }}
                >
                  Dismiss {selectedCount} {selectedCount === 1 ? "find" : "finds"} now
                </Button>
              </>
            )}
          </div>
        )}
        {!pending.length && !reviewed && state.pending.phase === "ready" && (
          <p>
            No pending tracks. Collect for review checks your watched sources.
          </p>
        )}
        {selection ? (
          <PendingFindChoices
            pending={pending}
            checked={checked!}
            disabled={!canSelect}
            onToggle={(id) => t.togglePending(id)}
          />
        ) : (
          <ul className="sh-sources-list">
            {pending.map((track) => (
              <li
                className="sh-sources-track"
                key={track.id}
                data-pending-id={track.id}
              >
                <Artwork
                  name={track.track_name}
                  src={track.track_image_url}
                  spotifyUrl={`https://open.spotify.com/track/${track.track_uri.split(":").pop()}`}
                />
                <div>
                  <h4>{track.track_name}</h4>
                  <p>{track.track_artists ?? "Artist unavailable"}</p>
                  <p className="sh-sources-muted">
                    From {track.source_name?.trim() || "Unknown source"} · Pending #
                    {track.id}
                  </p>
                  <div className="sh-sources-actions">
                    <Button
                      variant="secondary"
                      aria-disabled={!canSelect}
                      onClick={async (e) => {
                        const back = rowReturn.after(
                          e.currentTarget,
                          "data-pending-id",
                          "button",
                        );
                        if (await t.stagePending([track.id])) back();
                      }}
                    >
                      Add to draft
                    </Button>
                    <Button
                      variant="secondary"
                      aria-disabled={
                        !c.permission("collect").allowed ||
                        state.status.phase !== "ready"
                      }
                      onClick={(e) => {
                        const back = rowReturn.after(
                          e.currentTarget,
                          "data-pending-id",
                          "button",
                        );
                        void t.dismiss([track.id], state).then(back);
                      }}
                    >
                      Dismiss now
                    </Button>
                  </div>
                </div>
              </li>
            ))}
          </ul>
        )}
        {!selection && pending.length > 0 && (
          <div className="sh-sources-actions">
            <Button
              aria-disabled={!canSelect}
              onClick={async () => {
                if (await t.stagePending(pending.map((x) => x.id)))
                  rowReturn.fallback.current?.focus();
              }}
            >
              Add all to draft
            </Button>
            <Button
              variant="secondary"
              onClick={() => {
                void dismissAll();
              }}
            >
              Dismiss all now
            </Button>
          </div>
        )}
        {!canDraft.allowed && <p>{canDraft.reason}</p>}
      </section>
      <section className="sh-sources-stack" aria-labelledby="collect-heading">
        <h3 id="collect-heading">Collect from sources</h3>
        <p>
          Each action reviews its exact settings and resources before it runs.
        </p>
        <Button
          aria-disabled={
            !state.status.value?.source_count ||
            !c.permission("collect").allowed
          }
          onClick={(e) => {
            void run("raid", e.currentTarget);
          }}
        >
          Collect for review
        </Button>
        {link && (
          <>
            <Button
              variant="secondary"
              onClick={(e) => {
                void run("drip", e.currentTarget);
              }}
            >
              Add collected tracks now
            </Button>
            <Button
              variant="secondary"
              aria-disabled={!state.status.value?.source_count}
              onClick={(e) => {
                void run("raid_and_drip", e.currentTarget);
              }}
            >
              Collect &amp; add now
            </Button>
          </>
        )}
        {readMessage(
          state.status,
          () => {
            void t.loadStatus();
          },
          "source status",
        )}
        <Button
          variant="secondary"
          onClick={(e) => {
            void setup(e.currentTarget);
          }}
        >
          Source setup
        </Button>
        <Link
          to={`/playlist/${c.playlistId}/setup?return_target=playlist`}
          className="sh-button-secondary"
        >
          Playlist setup
        </Link>
      </section>
      {link && drip && (
        <section
          className="sh-sources-stack"
          aria-labelledby="automatic-heading"
        >
          <h3 id="automatic-heading">Automatic adding</h3>
          <p>
            These settings save separately. A manual one-shot can run while
            automatic adding is paused.
          </p>
          <Toggle
            label="Add collected tracks automatically"
            checked={link.drip_enabled}
            onChange={() => {
              void t.toggleDrip();
            }}
          />
          {linked && (
            <p>
              {link.drip_enabled ? "If you switch it off: " : "If you switch it on: "}
              {link.drip_enabled ? linked.off : linked.on}
            </p>
          )}
          <Field
            id="source-drip-count"
            label="Tracks per run"
            help={`A whole number from ${drip[0]} to ${drip[1]}. Your unsaved value survives refresh.`}
          >
            {(props) => (
              <Input
                {...props}
                type="number"
                min={drip[0]}
                max={drip[1]}
                value={state.dripInput}
                onChange={(e) => t.setDripInput(e.currentTarget.value)}
              />
            )}
          </Field>
          {linked && state.dripInput !== String(link.drip_count) && <p>{linked.count}</p>}
          {state.dripInput !== String(link.drip_count) && (
            <Button
              busy={state.busy}
              onClick={() => {
                void t.saveCount().then((ok) => {
                  if (ok) document.getElementById("source-drip-count")?.focus();
                });
              }}
            >
              Save count now
            </Button>
          )}
        </section>
      )}
      <Continuations controller={c} />
      {state.actions
        .filter((a) => !state.retained.some((x) => x.task.id === a.id))
        .map((a) => (
          <ActionReceipt key={a.id} controller={c} action={a} />
        ))}
    </div>
  );
}
