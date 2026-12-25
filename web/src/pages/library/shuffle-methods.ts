import type { ApiClient } from "../../api/client.ts";
import type { ShuffleDefaults } from "../../api/contracts.ts";

type Listener = (id: string, method: ShuffleDefaults) => void;
const logins = new WeakMap<ApiClient, Map<string, Set<Listener>>>();
function listeners(api: ApiClient, actor: string) {
  const actors = logins.get(api) ?? new Map<string, Set<Listener>>();
  logins.set(api, actors);
  const found = actors.get(actor) ?? new Set<Listener>();
  actors.set(actor, found);
  return found;
}
/** Hear of each shuffle method that a page of this login saves or clears. */
export function onShuffleMethod(
  api: ApiClient,
  actor: string,
  listener: Listener,
) {
  listeners(api, actor).add(listener);
}
/** Tell the Library and every Workshop what a playlist starts from now. */
export function noteShuffleMethod(
  api: ApiClient,
  actor: string,
  id: string,
  method: ShuffleDefaults,
) {
  for (const listener of listeners(api, actor)) listener(id, method);
}
