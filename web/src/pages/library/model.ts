import type {
  Algorithm,
  AlgorithmParameter,
  LibraryContext,
  LibraryGreeting,
  LibraryRow,
  ShuffleDefaults,
  ShuffleParams,
} from "../../api/contracts.ts";
export type Sections = LibraryContext["sections"];
export type Section = keyof Sections;
export const sectionNames: Record<Section, string> = {
  favorites: "Favorites",
  playlists: "All playlists",
  hidden: "Hidden",
};
const savedBeforeWords: Record<string, string> = {
  shuffle: "a shuffle",
  workshop: "a save in the Workshop",
  agent: "a change by a connected agent",
  routine: "a routine ran",
  collect: "Collect ran",
  drip: "Drip ran",
  restore: "an earlier version was restored",
};
/** What an automatic snapshot was saved before. The server can know a reason that this page does not. */
export const savedBefore = (reason: string) =>
  savedBeforeWords[reason] ?? "a change in raccoon.fm";
export interface ShuffleDraft {
  algorithm: string;
  values: Record<string, Record<string, string>>;
  revision: number;
}
export type ShuffleForm = { algorithm: string } & Record<string, string>;
/** What a playlist starts from: its own method, then the user's default. */
const starts = (row: LibraryRow, defaults: ShuffleDefaults) => [
  row.shuffle_method,
  defaults,
];
/** The first of these that names a method in the list. */
export const startingAlgorithm = <A extends { readonly class_name: string }>(
  algorithms: readonly A[],
  candidates: readonly ({ readonly algorithm: string | null } | undefined)[],
): A | undefined =>
  candidates
    .map((start) =>
      algorithms.find((method) => method.class_name === start?.algorithm),
    )
    .find(Boolean);
function defaultsFor(
  algorithm: Algorithm,
  row: LibraryRow,
  defaults: ShuffleDefaults,
): Record<string, string> {
  const saved: ShuffleParams =
    starts(row, defaults).find(
      (start) => start?.algorithm === algorithm.class_name,
    )?.params ?? {};
  return Object.fromEntries(
    Object.entries(algorithm.parameters).map(([name, info]) => {
      const candidate = saved[name as keyof ShuffleParams];
      let value: string | number = info.default;
      if (info.type === "string") {
        if (typeof candidate === "string" && info.options.includes(candidate))
          value = candidate;
      } else if (
        typeof candidate === "number" &&
        Number.isFinite(candidate) &&
        (info.type !== "integer" || Number.isInteger(candidate)) &&
        (info.min === undefined || candidate >= info.min) &&
        (info.max === undefined || candidate <= info.max)
      )
        value = candidate;
      if (name === "keep_first")
        value = Math.min(Number(value), row.track_count);
      return [name, String(value)];
    }),
  );
}
export function createShuffleDraft(
  row: LibraryRow,
  algorithms: Algorithm[],
  defaults: ShuffleDefaults,
  revision = 0,
): ShuffleDraft {
  const algorithm = startingAlgorithm(algorithms, starts(row, defaults));
  return {
    algorithm: algorithm?.class_name ?? "",
    values: algorithm
      ? { [algorithm.class_name]: defaultsFor(algorithm, row, defaults) }
      : {},
    revision,
  };
}
/** Whether a field shows the saved option: "25.50" is 25.5, but an empty field is not 0. */
export const sameOption = (shown: string | undefined, saved: string) =>
  shown === saved || (!!shown?.trim() && Number(shown) === Number(saved));
/** Whether the controls show exactly what this playlist starts from. */
export function showsStart(
  draft: ShuffleDraft,
  row: LibraryRow,
  context: Pick<LibraryContext, "algorithms" | "shuffle_defaults">,
): boolean {
  const start = createShuffleDraft(
    row,
    context.algorithms,
    context.shuffle_defaults,
  );
  return (
    draft.algorithm === start.algorithm &&
    Object.entries(start.values[start.algorithm] ?? {}).every(
      ([name, value]) =>
        sameOption(draft.values[draft.algorithm]?.[name], value),
    )
  );
}
/** Whether a changed row shows something else than what it starts from. */
export function hasUnsavedOptions(
  drafts: ReadonlyMap<string, ShuffleDraft>,
  context: LibraryContext,
): boolean {
  return Object.values(context.sections)
    .flat()
    .some((row) => {
      const draft = drafts.get(row.id);
      return !!draft && draft.revision > 0 && !showsStart(draft, row, context);
    });
}
/** Keep changed controls. The others follow a method saved elsewhere. */
export function refreshDrafts(
  drafts: ReadonlyMap<string, ShuffleDraft>,
  before: LibraryContext | null,
  context: LibraryContext,
): Map<string, ShuffleDraft> {
  const next = new Map(drafts),
    earlier = new Map(
      before
        ? Object.values(before.sections)
            .flat()
            .map((row) => [row.id, row] as const)
        : [],
    );
  for (const row of Object.values(context.sections).flat()) {
    const draft = next.get(row.id),
      old = earlier.get(row.id),
      follows =
        draft &&
        before &&
        old &&
        showsStart(draft, old, before) &&
        !showsStart(draft, row, context);
    if (!draft || follows)
      next.set(
        row.id,
        createShuffleDraft(
          row,
          context.algorithms,
          context.shuffle_defaults,
          draft && draft.revision + 1,
        ),
      );
  }
  return next;
}
export function selectMethod(
  draft: ShuffleDraft,
  method: string,
  row: LibraryRow,
  algorithms: Algorithm[],
  defaults: ShuffleDefaults,
): ShuffleDraft {
  const algorithm = algorithms.find((value) => value.class_name === method);
  return {
    ...draft,
    algorithm: method,
    values:
      algorithm && !draft.values[method]
        ? { ...draft.values, [method]: defaultsFor(algorithm, row, defaults) }
        : draft.values,
    revision: draft.revision + 1,
  };
}
export function setParameter(
  draft: ShuffleDraft,
  name: string,
  value: string,
): ShuffleDraft {
  return {
    ...draft,
    values: {
      ...draft.values,
      [draft.algorithm]: { ...draft.values[draft.algorithm], [name]: value },
    },
    revision: draft.revision + 1,
  };
}
export function parameterError(
  info: AlgorithmParameter,
  value: string | undefined,
  name: string,
  trackCount: number,
): string | null {
  if (value === undefined || !value.trim()) return "Enter a value.";
  if (info.type === "string")
    return info.options.includes(value)
      ? null
      : "Choose one of the available options.";
  const number = Number(value),
    max = name === "keep_first" ? trackCount : info.max;
  if (
    !Number.isFinite(number) ||
    (info.type === "integer" && !Number.isInteger(number))
  )
    return info.type === "integer"
      ? "Enter a whole number."
      : "Enter a number.";
  if (info.min !== undefined && number < info.min)
    return `Choose ${info.min} or more.`;
  if (max !== undefined && number > max) return `Choose ${max} or less.`;
  return null;
}
export function validateShuffle(
  draft: ShuffleDraft,
  row: LibraryRow,
  algorithms: Algorithm[],
): Record<string, string> {
  const algorithm = algorithms.find(
    (value) => value.class_name === draft.algorithm,
  );
  if (!algorithm) return { algorithm: "Choose a shuffle method." };
  if (row.track_count <= 0)
    return { algorithm: "Add tracks in Workshop before shuffling." };
  return Object.fromEntries(
    Object.entries(algorithm.parameters).flatMap(([name, info]) => {
      const error = parameterError(
        info,
        draft.values[draft.algorithm]?.[name],
        name,
        row.track_count,
      );
      return error ? [[name, error]] : [];
    }),
  );
}
/** A method with the options shown, typed as the server stores them. */
export function typedMethod(
  algorithm: Algorithm,
  values: Readonly<Record<string, string>>,
): { algorithm: string; params: ShuffleParams } {
  return {
    algorithm: algorithm.class_name,
    params: Object.fromEntries(
      Object.entries(algorithm.parameters).map(([name, info]) => {
        const value = values[name]!;
        return [name, info.type === "string" ? value : Number(value)];
      }),
    ) as ShuffleParams,
  };
}
/** The method shown, with typed options as the server stores them. */
export function shuffleMethod(
  draft: ShuffleDraft,
  row: LibraryRow,
  algorithms: Algorithm[],
): { algorithm: string; params: ShuffleParams } {
  if (Object.keys(validateShuffle(draft, row, algorithms)).length)
    throw new TypeError("Check the shuffle method and its options.");
  const method = algorithms.find(
    (value) => value.class_name === draft.algorithm,
  )!;
  return typedMethod(method, draft.values[draft.algorithm] ?? {});
}
export function shuffleForm(
  draft: ShuffleDraft,
  row: LibraryRow,
  algorithms: Algorithm[],
): ShuffleForm {
  const { algorithm, params } = shuffleMethod(draft, row, algorithms);
  return {
    algorithm,
    ...Object.fromEntries(
      Object.entries(params).map(([name, value]) => [name, String(value)]),
    ),
  };
}
export function findRow(
  sections: Sections,
  id: string,
): LibraryRow | undefined {
  return [
    ...sections.favorites,
    ...sections.playlists,
    ...sections.hidden,
  ].find((row) => row.id === id);
}
export function rowSection(sections: Sections, id: string): Section | null {
  return (
    (Object.keys(sections) as Section[]).find((section) =>
      sections[section].some((row) => row.id === id),
    ) ?? null
  );
}
export function orderedIds(sections: Sections): string[] {
  return [...sections.favorites, ...sections.playlists].map((row) => row.id);
}
export function placeRow(
  sections: Sections,
  id: string,
  change: Partial<Pick<LibraryRow, "pinned" | "hidden">>,
): Sections {
  const old = rowSection(sections, id),
    previous = findRow(sections, id);
  if (!previous || !old) return sections;
  const row = { ...previous, ...change },
    destination: Section = row.hidden
      ? "hidden"
      : row.pinned
        ? "favorites"
        : "playlists";
  if (old === destination)
    return {
      ...sections,
      [old]: sections[old].map((value) => (value.id === id ? row : value)),
    };
  const next = {
    ...sections,
    [old]: sections[old].filter((value) => value.id !== id),
  };
  return {
    ...next,
    [destination]:
      destination === "playlists"
        ? [row, ...next[destination]]
        : [...next[destination], row],
  };
}
export function moveRow(
  sections: Sections,
  id: string,
  position: number,
): Sections {
  if (!Number.isFinite(position))
    throw new TypeError("Enter a valid position.");
  const section = rowSection(sections, id);
  if (!section || section === "hidden") return sections;
  const rows = sections[section],
    from = rows.findIndex((row) => row.id === id),
    to = Math.max(0, Math.min(rows.length - 1, Math.trunc(position) - 1));
  if (from === to) return sections;
  const next = [...rows],
    row = next.splice(from, 1)[0]!;
  next.splice(to, 0, row);
  return { ...sections, [section]: next };
}
export function greeting(value: LibraryGreeting): {
  welcome: string;
  detail: string;
  /** The detail is about something that Activity shows. */
  activity: boolean;
  onboarding: boolean;
  /** Routines that need a look, and where to look. */
  problem: { text: string; to: string } | null;
} {
  const name = value.display_name ? `, ${value.display_name}` : "";
  const [first, ...others] = value.problem_routine_ids ?? [];
  const problem = first === undefined ? null : others.length === 0
    ? { text: "One of your routines didn’t run as planned.", to: `/routines?routine_id=${first}&view=history` }
    : { text: `${others.length + 1} of your routines didn’t run as planned.`, to: "/routines" };
  return value.is_returning_user
    ? {
        welcome: `Welcome back${name}!`,
        detail:
          value.activity_since_last_login_count > 0
            ? `${value.activity_since_last_login_count} thing${value.activity_since_last_login_count === 1 ? "" : "s"} happened since your last visit.`
            : problem ? "" : "Everything is up to date.",
        activity: value.activity_since_last_login_count > 0,
        onboarding: false,
        problem,
      }
    : {
        welcome: `Welcome to raccoon.fm${name}!`,
        detail:
          "Open a playlist to arrange its tracks, or use its Playlist actions for a quick shuffle.",
        activity: false,
        onboarding: true,
        problem,
      };
}
