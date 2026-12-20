import { useState } from "react";
import { Button, Field, Select } from "../../components/ui/controls";
import { claudeConnectorSetup, oauthClients, oauthEntry } from "./model";
import type { OauthClient } from "./model";

export type AgentAccount = { name: string; workspace: string };

export function CopyValue({ label, value }: { label: string; value: string }) {
  const [copied, setCopied] = useState<"yes" | "blocked" | "">("");
  async function copy() {
    try {
      await navigator.clipboard.writeText(value);
      setCopied("yes");
    } catch {
      setCopied("blocked");
    }
  }
  return (
    <div className="sh-agent-command">
      <div className="sh-agent-command-row">
        <pre className="sh-code" aria-label={label}><code>{value}</code></pre>
        <Button variant="secondary" aria-label={`Copy ${label}`} onClick={() => void copy()}>Copy</Button>
      </div>
      <span role="status">
        {copied === "yes" ? "Copied." : copied === "blocked" ? "Copying was blocked. Select the text and copy it." : ""}
      </span>
    </div>
  );
}

function ClientSteps({ client, endpoint }: { client: OauthClient; endpoint: string }) {
  const [direct, setDirect] = useState(false);
  const setup = client === "claude" || client === "claude-desktop" ? claudeConnectorSetup(endpoint) : null;
  if (client === "claude-desktop" && !setup) {
    return <p role="status">Claude Desktop setup requires the public raccoon.fm endpoint.</p>;
  }
  const account = setup !== null && !direct;
  const name = oauthClients[client].name;
  return (
    <>
      {account && (
        <>
          <p>Use the same Claude account and organization as {name}. Revoking this connection disconnects every app using it.</p>
          {client === "claude" && (
            <p className="sh-field-help">
              Check <code>/status</code> for a Claude subscription login. API key users can use direct setup.
              If <code>/mcp</code> lists a direct server for this URL, keep it or disable it before switching.
            </p>
          )}
        </>
      )}
      {setup && (
        <div className="sh-agent-actions">
          {account && <a className="sh-button" href={setup.href} target="_blank" rel="noopener noreferrer">Open Claude connector setup</a>}
          {client === "claude" && (
            <Button variant="secondary" onClick={() => setDirect((d) => !d)}>
              {direct ? "Use Claude account connector" : "Use direct setup instead"}
            </Button>
          )}
        </div>
      )}
      {account ? (
        <>
          <p>Add raccoon.fm or choose the connector with this exact URL. If it has another name, use that name in the steps below.</p>
          <CopyValue label="Public MCP endpoint" value={setup.endpoint} />
          {client === "claude-desktop" && (
            <details>
              <summary>Can’t find raccoon.fm in Claude Desktop?</summary>
              <p>Open Plugins or Customize in the sidebar and search your connectors. Check the account and organization before adding a second connection.
                If raccoon.fm is missing, choose <strong>Add → Add custom connector</strong>, paste the URL above and select Continue.</p>
            </details>
          )}
          <p>If asked, choose <strong>OAuth</strong> → <strong>Claude’s OAuth client (CIMD)</strong>.</p>
          <p>Select <strong>Connect</strong> and confirm the workspace in raccoon.fm.</p>
          <details>
            <summary>Can’t add a connector at work?</summary>
            <p>Ask an admin to add this URL in Organization settings → Connectors. Then choose raccoon.fm from your connectors and select Connect.</p>
          </details>
          {client === "claude" && <p>In a new Claude Code session, check that the connector is active under claude.ai in <code>/mcp</code>. If it’s still starting, wait until it connects before asking Claude to find raccoon.fm’s tools.</p>}
        </>
      ) : client !== "claude-desktop" && <DirectSteps client={client} endpoint={endpoint} />}
      <CheckAgentRead connector={account ? "raccoon.fm" : oauthEntry} client={client} sharedClaude={account} />
      {(client === "codex" || client === "codex-desktop") && (
        <p className="sh-field-help">
          {client === "codex" && "Use an interactive Codex session for previews. "}
          Approving a preview tool call only opens the review. To apply a change, read the exact preview and reply “yes” in the same Codex conversation.
        </p>
      )}
    </>
  );
}

function DirectSteps({ client, endpoint }: { client: Exclude<OauthClient, "claude-desktop">; endpoint: string }) {
  if (client === "codex-desktop") {
    return (
      <>
        <p>In Codex Desktop, open <strong>Settings → MCP servers</strong>. Codex CLI shares these settings on the same host.</p>
        <p>If <code>{oauthEntry}</code> is listed, check that its URL matches the one below. Correct a different URL before authenticating.</p>
        <p>If the entry is missing, select <strong>Add server → Streamable HTTP</strong>. Enter <code>{oauthEntry}</code> and this URL, select <strong>Save</strong>, then <strong>Restart</strong>.</p>
        <CopyValue label="Codex Desktop MCP endpoint" value={endpoint} />
        <p>Select <strong>Authenticate</strong> if prompted, then review access in raccoon.fm.</p>
        <p>Type <code>/mcp</code> in your Desktop chat. Check that <code>{oauthEntry}</code> is connected
          and its tools are available in the chat. raccoon.fm can show “Connected” after a Codex CLI read
          even if Desktop can’t find the server.</p>
        <p className="sh-field-help">
          Desktop and the CLI can store sign-ins separately. If the CLI works but Desktop shows no tools
          after startup, check the server URL and authenticate in Desktop if prompted.
          To keep the CLI working, choose <strong>Add as a new connection</strong>{" "}
          if offered. At the connection limit, select <strong>Decline</strong>. Replacing a connection ends its access.
          Leave the new connection read-only for the check below.{" "}
          <a href="https://github.com/chrisrogers37/raccoon.fm/blob/main/documentation/guides/owner-interfaces.md#codex-desktop-sign-in"
            target="_blank" rel="noopener noreferrer">Troubleshoot Codex Desktop sign-in on Mac</a>
        </p>
      </>
    );
  }

  const chosen = oauthClients[client];
  return (
    <>
      <p className="sh-field-help">
        {client === "claude"
          ? "This adds one entry for your user on this computer, shared by every Claude Code project."
          : "Codex CLI and Codex Desktop share MCP settings on the same host."}
      </p>
      <h3>Add the server</h3>
      <p className="sh-field-help">If <code>{oauthEntry}</code> is already listed, go to sign-in only if its URL matches <code>{endpoint}</code>. Correct a different URL before signing in.</p>
      <CopyValue label={`${chosen.name} add command`} value={chosen.add(endpoint)} />
      <h3>Sign in</h3>
      <p className="sh-field-help">Run this if {chosen.name} doesn’t open your browser or asks you to sign in again.</p>
      <CopyValue label={`${chosen.name} sign-in command`} value={chosen.login} />
      {client === "claude" && (
        <p className="sh-field-help">
          If Claude Code keeps asking you to sign in, revoke the unused connection below and choose “Use a token instead”.
        </p>
      )}
    </>
  );
}

export function CheckAgentRead({ connector, client, sharedClaude = false }: {
  connector: string; client?: OauthClient; sharedClaude?: boolean;
}) {
  const clientName = client ? oauthClients[client].name : "agent";
  return (
    <>
      <h3>Check access</h3>
      {client === "codex" || client === "codex-desktop" ? (
        <>
          <p>Paste this into a new {clientName} session. The server mention asks Codex to wait for raccoon.fm to connect.</p>
          <CopyValue
            label={`${clientName} setup prompt`}
            value={`Use [$${connector}](mcp://${connector}) to call get_setup_status. Report only whether my raccoon.fm workspace is ready.`}
          />
        </>
      ) : (
        <p>In a new {clientName} session, ask “Use {connector} to check whether my raccoon.fm workspace is set up.”</p>
      )}
      <p className="sh-field-help">
        In that session, check that the agent called <code>get_setup_status</code> on {connector} and got a successful result.
        Then select Refresh under Connections and look for a new successful setup read{sharedClaude ? " from Claude" : ""} in History at the time of your request.
      </p>
    </>
  );
}

export function AgentSetup({ endpoint, account }: { endpoint: string; account: AgentAccount }) {
  const [client, setClient] = useState<OauthClient>(() => claudeConnectorSetup(endpoint) ? "claude-desktop" : "claude");
  return (
    <section className="sh-settings-section" aria-labelledby="agent-setup-title">
      <h2 className="sh-heading" id="agent-setup-title">Connect an agent</h2>
      <p>
        Signed in as <strong>{account.name}</strong>, workspace <strong>{account.workspace}</strong>. The agent gets
        read-only access after you approve it in this browser. Only reuse a connection approved for this workspace.
        If unsure, reconnect to confirm the workspace.
      </p>
      <Field id="agent-client" label="Your agent">
        {(props) => (
          <Select {...props} value={client} onChange={(event) => setClient(event.target.value as OauthClient)}>
            {Object.entries(oauthClients).map(([key, item]) => <option key={key} value={key}>{item.name}</option>)}
          </Select>
        )}
      </Field>
      <ClientSteps key={`${client}:${endpoint}`} client={client} endpoint={endpoint} />
    </section>
  );
}
