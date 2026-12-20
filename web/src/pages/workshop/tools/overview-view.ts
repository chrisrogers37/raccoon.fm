export type OverviewSection = "artists" | "repeats" | "runs";

export interface OverviewView {
  section: OverviewSection | null;
  group: string | null;
  cursor: string | null;
  runMembers: ReadonlySet<string> | null;
  groupPage: number;
  minimumRun: number;
}
