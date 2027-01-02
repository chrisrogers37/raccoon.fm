import { refusedBeforePlaylistWrite } from "../../../operations/admissions.ts";
import { verifiedRestore } from "./client.ts";
import { trackCount } from "./draft-history.ts";
import type {
  Permission,
  PermissionGroup,
  WorkshopState,
  Receipt,
} from "./types.ts";
export function receiptNeedsAttention(receipt: Receipt | null): boolean {
  if (!receipt || receipt.restoredBy || receipt.holdAcknowledged) return false;
  if (
    receipt.status === "unknown" ||
    receipt.operation?.state === "needs_attention" ||
    ["partial", "unknown"].includes(receipt.result?.target_status ?? "")
  )
    return true;
  if (receipt.status !== "settled" || refusedBeforePlaylistWrite(receipt.operation)) return false;
  if (receipt.review.kind === "privacy")
    return (
      receipt.operation?.state !== "succeeded" ||
      receipt.operation.result?.success !== true ||
      typeof receipt.operation.result.public !== "boolean"
    );
  if (receipt.review.kind === "snapshot_restore")
    return (
      !receipt.operation || !verifiedRestore(receipt.operation, receipt.review)
    );
  const result = receipt.result;
  if (!result) return true;
  if (["saved", "already_applied"].includes(result.target_status))
    return (
      receipt.operation?.state !== "succeeded" ||
      receipt.operation.result?.success !== true ||
      result.saved_tracks === null ||
      !result.saved_track_uris ||
      result.saved_track_uris.length !== receipt.review.desired.length ||
      result.saved_track_uris.some(
        (u, i) => u !== receipt.review.desired[i]?.uri,
      )
    );
  return false;
}
export function workshopPermission(
  state: WorkshopState,
  group: PermissionGroup,
  target: string,
  authenticated: boolean,
  subject?: string,
): Permission {
  const no = (reason: string) => ({ allowed: false, reason });
  if (!authenticated)
    return no(
      "Confirm the original signed-in account before changing this Workshop.",
    );
  if (state.phase !== "ready")
    return no("Load this playlist before continuing.");
  if (group === "pause") return { allowed: true, reason: "" };
  const receipt = state.receipt;
  const unresolved =
    receipt &&
    (["submitting", "accepted"].includes(receipt.status) ||
      receiptNeedsAttention(receipt));
  if (unresolved) {
    const { review } = receipt;
    // A queued restore already holds an independent copy of this exact snapshot.
    const captured = group === "snapshot-delete" &&
      review.kind === "snapshot_restore" && subject === String(review.snapshotId) &&
      receipt.status === "accepted" && receipt.operation?.state === "queued";
    const blocked = group === "snapshot-create" || group === "snapshot-delete"
      ? !captured
      : review.kind === "privacy"
        ? ["metadata", "save", "review", "snapshot"].includes(group)
        : review.kind === "snapshot_restore"
          ? !["collect", "routine", "snapshot-read"].includes(group)
          : group !== "snapshot-read";
    if (blocked)
      return no(
        "Reconcile the retained operation and its result before changing this target.",
      );
  }
  if (["snapshot-read", "snapshot-create", "snapshot-delete"].includes(group)) {
    const scoped = state.claims.find(
      (c) => c.access === "write" && c.resource === `snapshot:${subject ?? ""}`,
    );
    return scoped ? no(scoped.reason) : { allowed: true, reason: "" };
  }
  if (
    ["save", "review", "snapshot", "metadata", "preview"].includes(group) &&
    Date.now() < state.retryUntil
  )
    return no(
      "Wait for the full server retry interval before submitting again.",
    );
  const resources =
    group === "collect"
      ? [`inbox:${target}`]
      : group === "routine"
        ? [`routine:${subject ?? target}`]
        : group === "metadata"
          ? [`metadata:${target}`]
          : [
              `tracks:${target}`,
              `history:${target}`,
              // An unresolvable pin blocks only what would act on it.
              ...(["preview", "review", "save"].includes(group)
                ? [`pins:${target}`]
                : []),
            ];
  const claim = state.claims.find(
    (c) => c.access === "write" && resources.includes(c.resource),
  );
  if (!claim) return { allowed: true, reason: "" };
  // A removal's last check closes the draft too. The claim's own words would read as if that check had failed.
  return no(state.removing ? `Removing ${trackCount(state.removing)} from your draft…` : claim.reason);
}
