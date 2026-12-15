import { useClock } from "../library/hooks";
import { useEffect, useState } from "react";
import { Button, Field, Input } from "../../components/ui/controls";
import { useConfirm } from "../../components/tasks/ConfirmDialog";
import { useWorkshop } from "./workspace";
import { ActorTask } from "./ReviewPanel";
import type { WorkshopController } from "./core/controller";
import type { DraftTrackLabel } from "./core/types";
export function NamedDrafts({
  controller: c,
}: {
  controller: WorkshopController;
}) {
  const s = useWorkshop(c),
    now = useClock(s.retryUntil),
    [retained] = useState(() =>
      c.retainTool("named-drafts", () => ({ name: "" })),
    ),
    [selected, setSelected] = useState<number | null>(null),
    [name, setName] = useState(retained.name),
    { confirm } = useConfirm();
  useEffect(() => {
    void c.loadDrafts();
  }, [c]);
  return (
    <ActorTask actor={c.actor}>
      <div className="sh-workshop-panel-stack">
        <p>
          Save the song order in raccoon.fm. Spotify stays unchanged. Inbox
          approvals, archive actions and locks are handled separately.
        </p>
        <form
          onSubmit={(e) => {
            e.preventDefault();
            setSelected(null);
            void c.saveDraft(name);
          }}
        >
          <Field
            id="workshop-draft-name"
            label="Draft name"
            error={selected === null ? s.draftsError : ""}
          >
            {(props) => (
              <Input
                {...props}
                maxLength={255}
                value={name}
                onChange={(e) => {
                  retained.name = e.currentTarget.value;
                  setName(retained.name);
                }}
              />
            )}
          </Field>
          <Button
            type="submit"
            busy={s.draftsBusy}
            disabled={
              now < s.retryUntil ||
              s.draftsUnknown ||
              !c.permission("history").allowed
            }
          >
            Save named draft
          </Button>
        </form>
        {s.draftsUnknown && (
          <div className="sh-workshop-panel-stack">
            <p role="status">
              The previous change is unconfirmed. Refresh to check its result,
              or retry the same request safely.
            </p>
            <Button
              variant="secondary"
              busy={s.draftsBusy}
              disabled={now < s.retryUntil || !c.permission("history").allowed}
              onClick={() => {
                setSelected(null);
                void c.retryDraftWrite();
              }}
            >
              Retry saved draft change
            </Button>
          </div>
        )}
        <Button
          variant="secondary"
          busy={s.draftsBusy}
          disabled={now < s.retryUntil}
          onClick={() => {
            setSelected(null);
            void c.loadDrafts();
          }}
        >
          Refresh saved drafts
        </Button>
        {s.draftsLoaded && !s.drafts.length && <p>No named drafts yet.</p>}
        <ul className="sh-workshop-drafts">
          {s.drafts.map((d) => (
            <li key={d.id}>
              <h3>{d.session_name}</h3>
              <p>
                {d.track_count} tracks ·{" "}
                {d.updated_at ?? d.created_at ?? "Date unavailable"}
              </p>
              <SavedOrder uris={d.track_uris} labels={d.occurrence_map?.additions} />
              {d.mapUnavailable && (
                <p>
                  {d.mapUnavailable === "version"
                    ? "This saved draft uses an unsupported version."
                    : "The saved track references are invalid."}{" "}
                  You can still view the saved order.
                </p>
              )}
              {selected === d.id && s.draftsError && (
                <p role="status">
                  {s.draftsError} View the saved order here or close this panel
                  and choose Playlist tools → Compare draft with Spotify.
                  Reloading replaces your edits.
                </p>
              )}
              <div className="sh-workshop-action-buttons">
                <Button
                  variant="secondary"
                  disabled={
                    now < s.retryUntil ||
                    s.draftsBusy ||
                    !!d.mapUnavailable ||
                    c.hasUnresolvedReceipt() ||
                    c.hasRetainedSourceWork() ||
                    !c.permission("history").allowed ||
                    !c.permission("draft").allowed
                  }
                  onClick={async () => {
                    const captured = c.getSnapshot();
                    if (
                      (c.hasDraft() || !d.occurrence_map) &&
                      !(await confirm({
                        title: "Load saved draft?",
                        message: !d.occurrence_map
                          ? "This older draft saved only song order. Original copies cannot be verified. Loading replaces local edits and clears staged Inbox and Archive changes."
                          : "Replace the local draft and clear staged Inbox and Archive changes. The confirmed Spotify baseline stays unchanged.",
                        confirmLabel: "Load saved draft",
                        danger: true,
                      }))
                    )
                      return;
                    const latest = c.getSnapshot();
                    if (
                      latest.baseline !== captured.baseline ||
                      latest.drafts !== captured.drafts ||
                      latest.revision !== captured.revision ||
                      latest.sourceRevision !== captured.sourceRevision ||
                      latest.lockRevision !== captured.lockRevision
                    )
                      return;
                    setSelected(d.id);
                    void c.loadNamedDraft(d.id, true);
                  }}
                >
                  Load {d.session_name}
                </Button>
                <Button
                  variant="secondary"
                  disabled={
                    now < s.retryUntil ||
                    s.draftsBusy ||
                    s.draftsUnknown ||
                    !c.permission("history").allowed
                  }
                  onClick={async () => {
                    setSelected(null);
                    if (
                      await confirm({
                        title: "Update saved draft?",
                        message: `Replace “${d.session_name}” with the complete current local order, including repeated tracks.`,
                        confirmLabel: "Update draft",
                      })
                    )
                      void c.saveDraft(d.session_name, d.id, d.revision);
                  }}
                >
                  Update {d.session_name}
                </Button>
                <Button
                  variant="danger"
                  disabled={
                    now < s.retryUntil ||
                    s.draftsBusy ||
                    s.draftsUnknown ||
                    !c.permission("history").allowed
                  }
                  onClick={async () => {
                    setSelected(null);
                    if (
                      await confirm({
                        title: "Delete saved draft?",
                        message: `Delete “${d.session_name}”. Spotify and the current local draft will not change.`,
                        confirmLabel: "Delete draft",
                        danger: true,
                      })
                    )
                      void c.deleteDraft(d.id, d.revision);
                  }}
                >
                  Delete {d.session_name}
                </Button>
              </div>
            </li>
          ))}
        </ul>
      </div>
    </ActorTask>
  );
}

function SavedOrder({ uris, labels }: {
  uris: readonly string[];
  labels?: Record<string, DraftTrackLabel> | undefined;
}) {
  const [open, setOpen] = useState(false);
  return (
    <details
      className="sh-workshop-details"
      onToggle={(e) => setOpen(e.currentTarget.open)}
    >
      <summary>View saved order</summary>
      {open &&
        (uris.length ? (
          <ol className="sh-workshop-saved-order">
            {uris.map((uri, i) => (
              <li key={i}>
                <a
                  className="sh-workshop-text"
                  href={`https://open.spotify.com/track/${uri.split(":")[2]}`}
                  target="_blank"
                  rel="noopener noreferrer"
                >
                  #{i + 1} · {labels?.[i]?.name ?? uri.split(":")[2]} ↗
                </a>
              </li>
            ))}
          </ol>
        ) : (
          <p>Empty playlist</p>
        ))}
    </details>
  );
}
