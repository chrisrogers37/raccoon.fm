import type { ReactNode } from "react";
import { id } from "../../api/guards";

export function ResultActivityLink({
  operationId,
  children,
}: {
  operationId: number;
  children: ReactNode;
}) {
  if (!id(operationId)) return null;
  return (
    <a
      className="sh-button-secondary"
      href={`/activity#run-${operationId}`}
      target="_blank"
      rel="noopener noreferrer"
    >
      {children} (opens in a new tab)
    </a>
  );
}
