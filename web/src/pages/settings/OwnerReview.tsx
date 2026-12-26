import { useEffect, useState } from "react";
import { Link } from "react-router";
import { record } from "../../api/guards";
import { useServices } from "../../auth/SessionProvider";
import { AgentConnectionsPage } from "../agent/AgentConnectionsPage";
import { AgentConsentPage } from "../agent/AgentConsentPage";
import type { AgentAccount } from "../agent/AgentSetup";
import { grantRef } from "../agent/model";
import { AccountControls } from "./AccountControls";
import type { AccountStatus } from "./account";
import { ActivityEmail } from "./ActivityEmail";
import { CliSessions } from "./CliSessions";

const actions = {
  "email recipient": "Review your Activity email address",
  "spotify setup": "Set up your Spotify app",
  "spotify connect": "Review your Spotify connection",
  "spotify disconnect": "Review Spotify withdrawal",
  "account change": "Review your account",
  "connection list": "Check connections",
  "connection set": "Review agent access",
  "connection create": "Create a manual connection",
  "connection rotate": "Replace a manual token",
  "connection write": "Review permission for confirmed changes",
  "connection revoke": "Revoke a connection",
  "connection history": "Check connection history",
  "connection consent": "Check the authorization request",
};

type Options = {
  action?: string;
  intent?: string;
  enabled?: boolean;
  grant_ref?: string;
  request_ref?: string;
  expires_in_days?: number;
  label?: string;
  limit?: number;
  cursor?: string;
};

export type Review = {
  command: keyof typeof actions;
  options: Options;
  source: "mcp" | "cli";
  audience: "mcp" | "cli" | null;
  expires_at: string;
};

function valid(value: unknown): value is Review {
  if (!record(value) || typeof value.command !== "string" || !Object.hasOwn(actions, value.command) ||
      (value.source !== "mcp" && value.source !== "cli") ||
      (value.audience !== "mcp" && value.audience !== "cli" && value.audience !== null) ||
      typeof value.expires_at !== "string" || !(Date.parse(value.expires_at) > Date.now()) ||
      !record(value.options)) return false;
  const options = value.options;
  const reference = (item: unknown) => typeof item === "string" && grantRef.test(item);
  const number = (item: unknown, max: number) =>
    typeof item === "number" && Number.isInteger(item) && item >= 1 && item <= max;
  switch (value.command) {
    case "connection consent": return reference(options.request_ref);
    case "connection set": return typeof options.enabled === "boolean";
    case "connection create": return number(options.expires_in_days, 90) &&
      (options.label === undefined || typeof options.label === "string");
    case "connection rotate": return value.audience === "mcp" && reference(options.grant_ref) && number(options.expires_in_days, 90);
    case "connection write": return value.audience !== null && reference(options.grant_ref) && typeof options.enabled === "boolean";
    case "connection revoke": return value.audience !== null && reference(options.grant_ref);
    case "connection history": return number(options.limit, 100) &&
      (options.cursor === undefined || (typeof options.cursor === "string" && /^[1-9][0-9]{0,17}$/u.test(options.cursor)));
    case "account change": return options.action === "close" || options.action === "restore";
    case "email recipient": return typeof options.action === "string" && ["confirm", "replace", "cancel", "use_sign_in"].includes(options.action);
    case "spotify connect": return typeof options.intent === "string" && ["connect", "repair", "reconnect"].includes(options.intent);
    default: return Object.keys(options).length === 0;
  }
}

type Owner = { mcpUrl: string | null; account: AgentAccount; workspaceId: number; emailAvailable: boolean };

/** The fragment selects a view only. No redirect, consent or action is run on load. */
export function OwnerReview({ instruction, owner }: { instruction: string; owner: Owner }) {
  const { api } = useServices();
  const [review, setReview] = useState<Review | null>();
  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    const unavailable = () => { if (!signal.aborted) setReview(null); };
    if (!/^[A-Za-z0-9_-]{32,2048}$/u.test(instruction)) {
      unavailable();
      return;
    }
    api.request<unknown>("/api/owner/web/v1/continuations/resolve", {
      method: "POST", json: { instruction }, cache: "no-store", signal,
    }).then(result => {
      if (signal.aborted) return;
      if (result.status !== "completed" || !record(result.data) || !valid(result.data.review)) {
        unavailable();
        return;
      }
      // Expiry gates navigation only. Dismissing the first-party view later could lose a one-time response.
      setReview(result.data.review);
    }, unavailable);
    return () => controller.abort();
  }, [api, instruction]);

  return <>
    <div className="sh-container sh-settings-page">
      <div className="sh-settings-content">
        {review === undefined ? <p role="status">Checking this request…</p> : review === null ? (
          <p role="alert">This request expired or is unavailable for this workspace. Start again from the original connection.</p>
        ) : <header className="sh-settings-heading">
          {review.command === "connection consent"
            ? <p>{actions[review.command]}</p>
            : <h1 className="sh-heading" tabIndex={-1}>{actions[review.command]}</h1>}
          <p>Requested by {review.source === "cli" ? "raccoon.fm CLI" : "an agent"} for <strong>{owner.account.workspace}</strong>.
            Opening this page makes no changes.</p>
          {review.options.grant_ref && <p>Selected {review.audience === "cli" ? "CLI session" : "agent connection"} <code>{review.options.grant_ref}</code></p>}
          {review.options.enabled !== undefined && <p>Requested setting <strong>{review.options.enabled ? "On" : "Off"}</strong></p>}
        </header>}
        <Link className="sh-settings-link" to="/settings" replace>Back to Settings</Link>
      </div>
    </div>
    {review && <ReviewControls review={review} owner={owner} />}
  </>;
}

function ReviewControls({ review, owner }: { review: Review; owner: Owner }) {
  const [account, setAccount] = useState<AccountStatus | null>(null);
  const { command, options } = review;
  if (command === "connection consent" && options.request_ref) {
    return <AgentConsentPage account={owner.account} request={options.request_ref} />;
  }
  if (command.startsWith("connection ") && review.audience !== "cli") {
    return <>
      {command === "connection list" && <section className="sh-container" aria-labelledby="cli-list-title">
        <h2 id="cli-list-title" className="sh-heading">CLI sessions</h2>
        <CliSessions review={review} />
      </section>}
      <AgentConnectionsPage mcpUrl={owner.mcpUrl} account={owner.account} review={review} />
    </>;
  }
  return <div className="sh-container sh-settings-page"><div className="sh-settings-content">
    {review.audience === "cli" ? <CliSessions review={review} />
      : command === "email recipient" ? (owner.emailAvailable
        ? <ActivityEmail workspaceId={owner.workspaceId} action={options.action} />
        : <p role="status">Activity email is unavailable in this workspace.</p>)
      : command === "spotify setup" ? <Link className="sh-settings-link" to="/setup/3">Open Spotify app setup</Link>
      : command === "spotify connect" && options.intent === "repair" ? <Link className="sh-settings-link" to="/setup/problem">Review Spotify app settings</Link>
      : <AccountControls account={account} onStatus={setAccount} review={review} />}
  </div></div>;
}
