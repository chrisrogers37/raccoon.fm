import { useContext, useState } from "react";
import { record } from "../../api/guards";
import { useServices } from "../../auth/SessionProvider";
import { ProofScopeContext } from "../../auth/useProofReadAuthority";
import { Button } from "../../components/ui/controls";

const labels = {
  promote: "Promote Inbox tracks",
  return: "Remove returned tracks from the archive",
  append: "Append removed tracks to the archive",
};
type Task = { kind: keyof typeof labels; task_ref: string; selected_count: number };
type Review = Task & {
  status: "ready" | "unknown" | "pending" | "blocked" | "complete";
  affects_all_matching_copies: boolean;
  matching_source_count: number;
  retry_allowed: boolean;
  preview_ref?: string;
  request_key?: string;
};

function task(value: unknown): value is Task {
  return record(value) && typeof value.kind === "string" && Object.hasOwn(labels, value.kind) &&
    typeof value.task_ref === "string" && /^[a-zA-Z0-9_-]{32}$/u.test(value.task_ref) &&
    typeof value.selected_count === "number" && Number.isSafeInteger(value.selected_count) && value.selected_count > 0;
}
function review(value: unknown): value is Review {
  if (!record(value) || value.target_write !== false ||
      typeof value.status !== "string" || !["ready", "unknown", "pending", "blocked", "complete"].includes(value.status) ||
      typeof value.affects_all_matching_copies !== "boolean" ||
      typeof value.matching_source_count !== "number" || !Number.isSafeInteger(value.matching_source_count) ||
      value.matching_source_count < 0 || value.retry_allowed !== (value.status === "ready")) return false;
  return (!value.retry_allowed || (typeof value.preview_ref === "string" && /^[0-9a-f]{64}$/u.test(value.preview_ref) &&
    typeof value.request_key === "string" && /^source-\d+-[0-2]:[0-9a-f]{64}$/u.test(value.request_key))) && task(value);
}

const explanation = {
  ready: "The saved playlist stays unchanged.",
  complete: "Source work verified.",
  pending: "Queued or in progress. Check again to verify.",
  unknown: "The outcome is uncertain. Check again before making any source changes.",
  blocked: "Review the playlists before continuing.",
};

export function SourceTasks({ operationId }: { operationId: number }) {
  const scope = useContext(ProofScopeContext);
  return scope ? <ScopedTasks key={scope} operationId={operationId} scope={scope} /> : null;
}

function ScopedTasks({ operationId, scope }: { operationId: number; scope: string }) {
  const { api } = useServices();
  const [items, setItems] = useState<Task[]>();
  const [selected, setSelected] = useState<Review>();
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  const path = `/api/operations/${operationId}/cleanup`;
  const headers = { "X-Spotify-Grant-Scope": scope };

  async function inspect(item?: Task) {
    setBusy(true);
    setSelected(undefined);
    setMessage("");
    try {
      const response = await api.request<unknown>(item ? path + "/review" : path, item
        ? { method: "POST", headers, json: { task_ref: item.task_ref } }
        : { headers });
      if (response.status !== "completed" || !record(response.data)) throw new Error();
      const data = response.data;
      if (item && review(data.review) && data.review.task_ref === item.task_ref && data.review.kind === item.kind) {
        setSelected(data.review);
      } else if (!item && Array.isArray(data.items) && data.items.length <= 3 && data.items.every(task)) {
        setItems(data.items);
        if (!data.items.length) setMessage("There are no source tasks on this save.");
      } else throw new Error();
    } catch {
      setMessage("Could not verify this save. Check the current playlists and try again.");
    } finally {
      setBusy(false);
    }
  }

  async function confirm(current: Review) {
    if (!current.retry_allowed || !current.request_key || !current.preview_ref) return;
    setBusy(true);
    setMessage("");
    try {
      const result = await api.request<unknown>(path + "/confirm", {
        method: "POST", headers: { ...headers, "Idempotency-Key": current.request_key },
        json: { preview_ref: current.preview_ref, confirmed: true },
      });
      if (result.status !== "accepted") throw new Error();
      setMessage(`Source work queued as run #${result.operation.id}. Check again to verify.`);
    } catch {
      setMessage("Could not confirm the outcome. Check the source status before trying again.");
    } finally {
      setSelected(undefined);
      setBusy(false);
    }
  }

  return (
    <section aria-label="Workshop source work">
      {!items && <Button variant="secondary" disabled={busy} onClick={() => void inspect()}>Review source work</Button>}
      {items?.map((item) => (
        <Button key={item.task_ref} variant="secondary" disabled={busy} onClick={() => void inspect(item)}>
          {labels[item.kind]} ({item.selected_count}) · Review
        </Button>
      ))}
      {selected && (
        <div>
          <p>{labels[selected.kind]} ({selected.selected_count}). {explanation[selected.status]}</p>
          {selected.affects_all_matching_copies && selected.retry_allowed &&
            <p>Removes all {selected.matching_source_count} matching copies from the linked source.</p>}
          {selected.retry_allowed &&
            <Button disabled={busy} onClick={() => void confirm(selected)}>Confirm source changes</Button>}
        </div>
      )}
      <p role="status">{busy ? "Checking…" : message}</p>
    </section>
  );
}
