// Fork: label each chapter with its release (scanlation group or official
// publisher). Display only: nothing is picked, skipped or renamed by this.
import type { Chapter } from "./api/types";

export interface ChapterRelease {
  name: string | null; // null = unknown
  listed: string[]; // every group the sources list for this number
  fromFile: boolean; // recorded when Mangarr downloaded the file
}

export function splitGroups(value: string | undefined | null): string[] {
  return (value ?? "").split("\n").map((g) => g.trim()).filter(Boolean);
}

export function chapterRelease(ch: Chapter): ChapterRelease {
  const listed = splitGroups(ch.listed_groups);
  if (ch.file_group) return { name: ch.file_group, listed, fromFile: true };
  if (listed.length === 1) return { name: listed[0], listed, fromFile: false };
  return { name: null, listed, fromFile: false };
}

const key = (name: string) => name.toLowerCase().replace(/[\W_]+/g, "");

export function isOfficial(name: string | null, officialNames: string[]): boolean {
  if (!name) return false;
  if (name.toLowerCase().includes("official")) return true;
  const k = key(name);
  return !!k && officialNames.some((n) => key(n) === k);
}

/** A stable color per group name, readable on the dark theme. */
export function groupColor(name: string): string {
  let hash = 0;
  for (const ch of name.toLowerCase()) hash = (hash * 31 + ch.charCodeAt(0)) >>> 0;
  const hue = hash % 360;
  return `hsl(${hue} 55% 62%)`;
}

export const OFFICIAL_COLOR = "#e5b93c";
