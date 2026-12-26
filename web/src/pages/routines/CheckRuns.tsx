import { Link } from "react-router";

/** Said after a routine was activated: where its runs show, because no email comes by itself. */
export function CheckRuns() {
  return (
    <>
      To check a run, open <Link className="sh-routine-proof-link" to="/activity">Activity</Link>. We only email you if you
      ask. <Link className="sh-routine-proof-link" to="/settings#activity-email">Email settings</Link>
    </>
  );
}
