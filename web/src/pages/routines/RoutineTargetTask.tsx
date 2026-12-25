import { useState } from "react";
import type { MutableRefObject } from "react";
import type { RoutinePlaylist, RoutineRow } from "../../api/contracts";
import { isOutcomeUnknown } from "../../api/errors";
import { useSession } from "../../auth/SessionProvider";
import { playlistCues, playlistDetail, playlistLabel } from "../../components/playlist-cue";
import { Button, Select } from "../../components/ui/controls";
import { useNavigationBlocker } from "../../navigation/NavigationGuard";
import type { createRoutineClient } from "./client";
import { activationBody } from "./model";
import type { ReviewRequest } from "./model";

export function RoutineTargetTask({
  row,
  playlists,
  client,
  actor,
  saveStatus,
  onSaved,
}: {
  row: RoutineRow;
  playlists: RoutinePlaylist[];
  client: ReturnType<typeof createRoutineClient>;
  actor: string;
  saveStatus: MutableRefObject<"idle" | "saving" | "unknown">;
  onSaved: () => Promise<void>;
}) {
  const session = useSession();
  const [target, setTarget] = useState("");
  const [reviewed, setReviewed] = useState<ReturnType<typeof activationBody> | null>(null);
  const [busy, setBusy] = useState(false);
  const [unknown, setUnknown] = useState(false);
  const [saved, setSaved] = useState("");
  const [error, setError] = useState("");
  useNavigationBlocker(
    `routine-target-${row.schedule_id}`,
    unknown || saveStatus.current === "saving",
    "The playlist save may already be accepted. Leave this routine?",
  );

  async function review() {
    if (!target || busy || unknown) return;
    setBusy(true);
    setError("");
    const body: ReviewRequest = {
      request_key: crypto.randomUUID(),
      schedule_id: row.schedule_id,
      expected_revision: row.schedule_revision,
      rebind_target: true,
      create_another: false,
      definition: {},
    };
    try {
      const response = await client.review(target, body);
      if (response.definition.target_playlist_id !== target)
        throw Error("The review names a different playlist.");
      setReviewed(activationBody(body, response));
    } catch (problem) {
      setError(problem instanceof Error ? problem.message : "The playlist could not be reviewed.");
    } finally {
      setBusy(false);
    }
  }

  async function save() {
    if (
      !reviewed ||
      saveStatus.current === "saving" ||
      session.status !== "ready" ||
      !session.session.signed_in ||
      session.session.user.id !== actor
    ) return;
    saveStatus.current = "saving";
    setBusy(true);
    setError("");
    try {
      const answer = await client.activate(target, reviewed);
      setSaved(answer.state === "deleted"
        ? "This routine was deleted."
        : "Playlist saved. The routine is paused.");
      saveStatus.current = "idle";
      setUnknown(false);
      await onSaved();
    } catch (problem) {
      const unresolved = isOutcomeUnknown(problem);
      saveStatus.current = unresolved ? "unknown" : "idle";
      setUnknown(unresolved);
      if (!unresolved) setReviewed(null);
      setError(problem instanceof Error ? problem.message : "The playlist save could not be confirmed.");
    } finally {
      setBusy(false);
    }
  }

  const cues = playlistCues(playlists),
    detail = playlistDetail(playlists.find((playlist) => playlist.id === target), cues);

  return (
    <div className="sh-routine-run">
      {error && <p role="alert">{error}</p>}
      {saved ? (
        <p role="status">{saved}</p>
      ) : playlists.length === 0 ? (
        <p>No editable playlists are available.</p>
      ) : (
        <>
          <label htmlFor="routine-rebind-playlist">Playlist</label>
          <Select
            id="routine-rebind-playlist"
            value={target}
            disabled={busy || unknown}
            onChange={(event) => {
              setTarget(event.currentTarget.value);
              setReviewed(null);
              setError("");
            }}
          >
            <option value="">Choose a playlist</option>
            {playlists.map((playlist) => (
              <option key={playlist.id} value={playlist.id}>
                {playlistLabel(playlist, cues)}
              </option>
            ))}
          </Select>
          {reviewed ? (
            <>
              <p>
                Save {reviewed.definition.target_playlist_name} for routine #{row.schedule_id}.{" "}
                The routine will stay paused.
              </p>
              {detail && <p className="sh-caption sh-text-muted">{detail}</p>}
              <Button busy={busy} onClick={() => void save()}>
                {unknown ? "Check the same save request" : "Save playlist"}
              </Button>
            </>
          ) : (
            <Button busy={busy} disabled={!target} onClick={() => void review()}>
              Review playlist
            </Button>
          )}
        </>
      )}
    </div>
  );
}
