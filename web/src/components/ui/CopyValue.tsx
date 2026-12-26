import { useState } from "react";
import { Button } from "./controls";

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
