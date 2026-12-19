export const publicPages = {
  "/": {
    title: "raccoon.fm: Let’s go diggin’.",
    description:
      "raccoon.fm digs through the playlists you trust, brings buried favorites back to the top, and keeps your mix fresh on your schedule.",
  },
  "/signin": {
    title: "Sign in - raccoon.fm",
    description: "Sign in to raccoon.fm with Google.",
    noindex: true,
  },
  "/guide": {
    title: "Playlist Guide - raccoon.fm",
    description: "Set up raccoon.fm for Spotify and learn how to collect new songs and schedule playlist updates.",
  },
  "/terms": {
    title: "Terms of Service - raccoon.fm",
    description:
      "Terms of Service for raccoon.fm, the independent Spotify playlist management app.",
  },
  "/privacy": {
    title: "Privacy Policy - raccoon.fm",
    description:
      "How raccoon.fm collects, uses, stores and protects your information.",
  },
} as const;
export type PublicPath = keyof typeof publicPages;
export function publicPage(path: string) {
  const normalized = path.replace(/\/$/, "") || "/";
  return Object.hasOwn(publicPages, normalized)
    ? publicPages[normalized as PublicPath]
    : undefined;
}
export const copyrightYear = 2026;
