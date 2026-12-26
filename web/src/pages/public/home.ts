import type { WorkspaceSetup } from "../../api/contracts.ts";
import type { AccountStatus } from "../settings/account.ts";

/**
 * Where a signed-in person goes from the landing page. Without a Spotify app that is the step that sets one up.
 *
 * The session has no app any more as soon as a disconnect starts, but a new connection is refused until it is done.
 * So the account status decides, and in doubt it is Settings, which also reopens a closed account.
 */
export async function signedInHome(
  setup: Pick<WorkspaceSetup, "spotify_connected" | "spotify_app" | "spotify_app_pending">,
  readAccount: () => Promise<AccountStatus>,
) {
  if (setup.spotify_connected) return "/library";
  if (setup.spotify_app !== "none" || setup.spotify_app_pending) return "/settings";
  try {
    const account = await readAccount();
    return account.state === "active" && account.reconnect_ready ? "/setup/3" : "/settings";
  } catch {
    return "/settings";
  }
}
