export type OverviewSection = "artists" | "repeats" | "runs" | "checks";

export interface OverviewView {
  section: OverviewSection | null;
  group: string | null;
  cursor: string | null;
  afterEdit?: boolean;
  runMembers: ReadonlySet<string> | null;
  groupPage: number;
  minimumRun: number;
}
