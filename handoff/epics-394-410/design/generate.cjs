const fs = require("fs");
const out = "root/project/";
const c = { base: "#15101f", surface: "#1d1729", raised: "#262035", ink: "#f3effa", muted: "#b5adca", border: "#3c3452", control: "#8177a2", accent: "#cba3ff", warn: "#f2cf83", warnS: "#2d251b", ok: "#8edcc1", cover: "#372f4d" };
const ui = "'DM Sans', Arial, sans-serif", disp = "Manrope, Arial, sans-serif";
const doc = (title, w, h, bg, body) => `<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>${title}</title>
<script src="./support.js"></script>
</head>
<body>
<x-dc>
<helmet>
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=DM+Sans:wght@400;500;600;700&family=Manrope:wght@600;700&display=swap">
<style>
body{margin:0}
a{color:${c.accent}}a:hover{color:#dbbfff}
</style>
</helmet>
<div style="width: ${w}px; height: ${h}px; box-sizing: border-box; position: relative; overflow: hidden; background: ${bg}; color: ${c.ink}; font-family: ${ui}; font-size: 14px; line-height: 22px">
${body}
</div>
</x-dc>
<script type="text/x-dc" data-dc-script data-props='{"$preview":{"width":${w},"height":${h}}}'>
class Component extends DCLogic {
renderVals() { return {}; }
}
</script>
</body>
</html>
`;
const chev = `<svg aria-hidden="true" width="12" height="12" viewBox="0 0 12 12" fill="none" stroke="currentColor" stroke-width="1.6"><path d="M2.5 4.5 6 8l3.5-3.5"/></svg>`;
const right = `<svg aria-hidden="true" width="12" height="12" viewBox="0 0 12 12" fill="none" stroke="currentColor" stroke-width="1.6"><path d="M4.5 2.5 8 6l-3.5 3.5"/></svg>`;
const left = `<svg aria-hidden="true" width="12" height="12" viewBox="0 0 12 12" fill="none" stroke="currentColor" stroke-width="1.6"><path d="M7.5 2.5 4 6l3.5 3.5"/></svg>`;
const btn = (t, { s = "", dis = false, icon = "" } = {}) => `<button type="button"${dis ? " disabled" : ""} style="min-height: 44px; padding: 0 18px; border: 1px solid ${dis ? c.border : c.control}; border-radius: 8px; background: ${dis ? c.raised : "transparent"}; color: ${dis ? c.muted : c.ink}; font: 600 14px/22px ${ui}; display: inline-flex; align-items: center; justify-content: center; gap: 10px; white-space: nowrap; ${s}">${t}${icon}</button>`;
const primary = (t, s = "") => `<button type="button" style="min-height: 44px; padding: 0 18px; border: 0; border-radius: 8px; background: ${c.accent}; color: #1e0d3d; font: 700 14px/22px ${ui}; white-space: nowrap; ${s}">${t}</button>`;
const logo = (size) => `<span style="font: 700 ${size}px/1.2 ${disp}; letter-spacing: -0.03em">raccoon<span style="color: ${c.accent}">.fm</span></span>`;
const navD = `<div style="height: 84px; border-bottom: 1px solid ${c.border}; display: flex; align-items: center; justify-content: space-between; padding: 0 160px; box-sizing: border-box">${logo(25)}
<nav aria-label="Main" style="display: flex; gap: 4px; font-weight: 500">${["Library", "Workshop", "Routines", "Activity", "Settings"].map((n) => `<a href="#" ${n === "Workshop" ? 'aria-current="page" ' : ""}style="padding: 11px 12px; border-radius: 8px; ${n === "Workshop" ? `background: ${c.raised}; color: ${c.accent}; text-decoration: underline; text-underline-offset: 4px` : `color: ${c.muted}; text-decoration: none`}">${n}</a>`).join("")}</nav></div>`;
const navP = `<div style="height: 68px; border-bottom: 1px solid ${c.border}; display: flex; align-items: center; justify-content: space-between; padding: 0 20px; box-sizing: border-box">${logo(22)}<div style="display: flex; align-items: center; gap: 12px"><span style="font-size: 12px; color: ${c.muted}">Workshop</span><button type="button" style="min-height: 44px; border: 0; background: none; color: ${c.ink}; font: 600 14px/22px ${ui}; display: inline-flex; align-items: center; gap: 6px; padding: 0">Menu ${chev}</button></div></div>`;
const art = (n = 40, hue = c.cover) => `<span aria-hidden="true" style="width: ${n}px; height: ${n}px; flex: none; border-radius: 4px; background: ${hue}; display: inline-flex; align-items: center; justify-content: center; color: ${c.muted}"><svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.4"><circle cx="4.5" cy="12" r="2"/><circle cx="11.5" cy="10.5" r="2"/><path d="M6.5 12V4l7-1.5v8"/></svg></span>`;
const sp = `<a href="#" style="font-size: 12px; color: ${c.muted}; white-space: nowrap; padding: 11px 0">Open on Spotify</a>`;

// ---------- #399 ----------
const kinds = {
  save: { word: "Save needs attention", color: c.warn, icon: `<path d="M6 1.5 11 10.5H1Z"/><path d="M6 5v2.4M6 8.8v.2"/>` },
  draft: { word: "Unfinished draft", color: c.accent, icon: `<path d="M2 10l.6-2.4L8.2 2l1.8 1.8L4.4 9.4Z"/>` },
  inbox: { word: "Inbox", color: c.ok, icon: `<path d="M1.5 7h2.8l.8 1.5h1.8L7.700 7h2.8M1.500 7l1.300-4.500h6.400L10.500 7v3.500h-9Z"/>` },
};
const cue = (k, word) => `<span style="display: inline-flex; align-items: center; gap: 6px; color: ${kinds[k].color}; font-weight: 600; font-size: 13px; line-height: 20px"><svg aria-hidden="true" width="13" height="13" viewBox="0 0 12 12" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linejoin="round" stroke-linecap="round">${kinds[k].icon}</svg>${word ?? kinds[k].word}</span>`;
const work = ({ name, meta, k, word, text, go, phone }) => phone ? `<li><a href="#" style="border: 1px solid ${c.border}; border-radius: 12px; background: ${c.surface}; padding: 12px 14px 12px 10px; display: flex; gap: 12px; align-items: center; color: ${c.ink}; text-decoration: none">${art(40)}<span style="flex: 1; min-width: 0"><strong style="display: block">${name}</strong><span style="display: block; color: ${c.muted}; font-size: 12px; line-height: 18px">${meta}</span>${cue(k, word)}<span style="display: block; color: ${c.muted}; font-size: 13px; line-height: 19px">${text}</span><span style="display: block; font-weight: 600; padding-top: 4px">${go}</span></span><span style="color: ${c.muted}; display: inline-flex">${right}</span></a></li>` : `<li style="border: 1px solid ${c.border}; border-radius: 12px; background: ${c.surface}; padding: ${phone ? "14px" : "14px 18px"}; display: flex; ${phone ? "flex-direction: column; gap: 12px" : "align-items: center; gap: 24px"}">
<div style="display: flex; gap: 12px; align-items: ${phone ? "flex-start" : "center"}; ${phone ? "" : "flex: 0 0 330px;"} min-width: 0">${art(44)}<div style="min-width: 0"><strong style="display: block; font-size: 15px">${name}</strong><span style="display: block; color: ${c.muted}; font-size: 12px; line-height: 18px">${meta}</span></div></div>
<div style="${phone ? "" : "flex: 1;"} min-width: 0">${cue(k, word)}<span style="display: block; color: ${c.muted}; font-size: 13px; line-height: 20px">${text}</span></div>
<a href="#" style="min-height: 44px; box-sizing: border-box; padding: 0 16px; border: 1px solid ${c.control}; border-radius: 8px; color: ${c.ink}; font-weight: 600; text-decoration: none; display: inline-flex; align-items: center; justify-content: center; white-space: nowrap; ${phone ? "" : "flex: 0 0 172px;"}">${go}</a></li>`;
const pick = ({ name, meta, cues = [], phone, current, narrow }) => `<li style="border: 1px solid ${current ? c.accent : c.border}; border-radius: 12px; background: ${c.surface}; min-height: 64px; box-sizing: border-box; padding: 9px 14px 9px 10px; display: flex; align-items: center; gap: 12px">${art(40)}<div style="flex: 1; min-width: 0">${current ? `<strong style="display: block">${name}</strong>` : `<a href="#" style="display: block; color: ${c.ink}; text-decoration: none; font-weight: 700">${name}</a>`}<span style="display: block; color: ${c.muted}; font-size: 12px; line-height: 18px">${meta}</span>${current ? `<span style="display: block; color: ${c.accent}; font-size: 12px; line-height: 18px">Current playlist</span>` : ""}${cues.length ? `<span style="display: flex; flex-wrap: wrap; gap: 2px 14px">${cues.join("")}</span>` : ""}</div>${narrow || phone ? "" : sp}</li>`;
const head = (t, extra = "", id = "") => `<div style="display: flex; align-items: baseline; justify-content: space-between; gap: 12px"><h2 style="margin: 0; font: 700 19px/26px ${disp}; letter-spacing: -0.02em">${t}</h2>${extra ? `<span style="color: ${c.muted}; font-size: 13px">${extra}</span>` : ""}</div>`;
const list = (items, cols = 1) => `<ul style="list-style: none; margin: 0; padding: 0; display: grid; grid-template-columns: repeat(${cols}, minmax(0, 1fr)); gap: 8px">${items.join("\n")}</ul>`;
const sect = (h, l, note = "") => `<section style="display: flex; flex-direction: column; gap: 10px">${h}${note}${l}</section>`;
const search = (phone, val = "") => `<div style="display: flex; ${phone ? "flex-wrap: wrap;" : ""} gap: 8px; align-items: end"><div style="flex: 1 1 ${phone ? "100%" : "0"}; min-width: 0"><label for="find" style="display: block; font-weight: 500; margin-bottom: 8px">Find a playlist</label><input id="find" type="search" value="${val}" style="width: 100%; height: 45px; box-sizing: border-box; border: 1px solid ${c.control}; border-radius: 8px; background: ${c.surface}; color: ${c.ink}; font: 400 15px/22px ${ui}; padding: 0 12px"></div>${phone ? "" : btn("Refresh playlists")}</div>`;
const W = [
  { name: "Evening Collection", meta: "ID ending x4Qd · 555 tracks", k: "save", text: "Yesterday’s save may not have finished. Nothing is resent unless you choose.", go: "Review the save" },
  { name: "Rainy Sunday", meta: "84 tracks", k: "draft", text: "4 edits kept on this browser, last changed today.", go: "Continue draft" },
  { name: "New Finds", meta: "212 tracks", k: "inbox", word: "7 songs in the Inbox", text: "From 2 sources, newest added this morning.", go: "Open the Inbox" },
];
const fav = [
  { name: "Late Night Drive", meta: "148 tracks" },
  { name: "Rainy Sunday", meta: "84 tracks", cues: [cue("draft")] },
];
const recent = [
  { name: "Evening Collection", meta: "ID ending x4Qd · 555 tracks · Saved yesterday", cues: [cue("save")] },
  { name: "Sunday Kitchen", meta: "63 tracks · Saved 3 days ago" },
];
const all = [
  { name: "Deep Focus Hours", meta: "310 tracks" },
  { name: "Evening Collection", meta: "ID ending m81R · 41 tracks" },
  { name: "Evening Collection", meta: "ID ending x4Qd · 555 tracks", cues: [cue("save")] },
  { name: "Garden Party", meta: "97 tracks" },
];
const title = `<div><h1 style="margin: 0; font: 700 32px/38px ${disp}; letter-spacing: -0.03em">Workshop</h1><p style="margin: 4px 0 0; font-size: 15px">Pick up where you left off or choose a playlist to arrange.</p></div>`;
const picker = (phone) => `${title}${search(phone)}
${sect(head("Continue", "3 playlists"), list(W.map((x) => work({ ...x, phone }))))}
${sect(head("Favorites"), list(fav.map((x) => pick({ ...x, phone })), phone ? 1 : 2))}
${sect(head("Recently saved here"), list(recent.map((x) => pick({ ...x, phone })), phone ? 1 : 2))}
${sect(head("All playlists", "46 playlists"), list(all.map((x) => pick({ ...x, phone })), phone ? 1 : 2))}`;
fs.writeFileSync(out + "Main.dc.html", doc("Workshop picker, desktop", 1440, 1130, c.base, `${navD}<main style="padding: 26px 160px 40px; display: flex; flex-direction: column; gap: 28px">${picker(false)}</main>`));
fs.writeFileSync(out + "PickerPhone.dc.html", doc("Workshop picker, phone", 390, 1680, c.base, `${navP}<main style="padding: 26px 20px 40px; display: flex; flex-direction: column; gap: 28px">${picker(true)}</main>`));
const stale = `<div role="status" style="border: 1px solid ${c.warn}; border-radius: 12px; background: ${c.warnS}; padding: 14px; display: flex; flex-direction: column; gap: 10px; align-items: flex-start"><span style="font-size: 14px"><strong style="color: ${c.warn}">Couldn’t check for unfinished work.</strong> This list is from 10 minutes ago, so something may be missing or already done.</span>${btn("Check again")}</div>`;
fs.writeFileSync(out + "PickerStalePhone.dc.html", doc("Picker when status can’t be checked, phone", 390, 1060, c.base, `${navP}<main style="padding: 26px 20px 40px; display: flex; flex-direction: column; gap: 28px">${title}${search(true)}
${sect(head("Continue", "Checked 10 minutes ago"), list([W[1], { ...W[2], text: "The count may be out of date." }].map((x) => work({ ...x, phone: true }))), stale)}
${sect(head("Favorites"), list(fav.map((x) => pick({ ...x, phone: true }))))}
</main>`));
const searchPhone = sect(head("Results", "2 playlists"), list([all[2], all[1]].map((x) => pick({ ...x, phone: true }))));
fs.writeFileSync(out + "PickerSearchPhone.dc.html", doc("Picker while searching, phone", 390, 844, c.base, `${navP}<main style="padding: 26px 20px 40px; display: flex; flex-direction: column; gap: 28px">${title}${search(true, "evening")}
${searchPhone}</main>`));

// ---------- editor backdrop ----------
const songs = [["Soft Signal", "Mara Vale"], ["Late Windows", "Glassline"], ["Silver Harbor", "Aster Field"], ["Quiet Echoes", "Mica Lane"], ["Paper Water", "Fern Atlas"], ["Northern Sunday", "North Ferry"], ["Warm Horizon", "Sable Current"], ["Lost Static", "Juniper Relay"], ["Open Roads", "Threadbare Blue"], ["Blue Skies", "Selene March"], ["Distant Tides", "Dove Street"], ["Slow Weather", "Violet Coast"], ["Golden Trains", "Kestrel Hours"], ["Hidden Bridges", "Low Lantern"], ["Morning Static", "Mara Vale"], ["Cedar Line", "Aster Field"], ["Winter Bus", "Glassline"], ["Salt Air", "Fern Atlas"]];
const row = ([t, a], i, phone, hi) => `<div style="height: ${phone ? 56 : 53}px; box-sizing: border-box; border-top: 1px solid ${c.border}; display: flex; align-items: center; gap: 12px; ${hi ? `background: ${c.raised}; outline: 2px solid ${c.accent}; outline-offset: -2px;` : ""} ${phone ? "padding: 0 6px" : "padding: 0 12px"}"><span style="width: ${phone ? 28 : 40}px; text-align: right; color: ${c.muted}; font-variant-numeric: tabular-nums; flex: none">${i}</span>${art(phone ? 36 : 40)}<div style="flex: 1; min-width: 0"><strong style="display: block; line-height: 20px">${t}</strong><span style="display: block; color: ${c.muted}; font-size: 13px; line-height: 19px">${a}${phone ? " · 3:03" : ""}</span></div>${phone ? "" : `<span style="color: ${c.muted}">3:03</span>`}<button type="button" style="min-height: 44px; border: 0; background: none; color: ${c.ink}; font: 600 14px/22px ${ui}; display: inline-flex; align-items: center; gap: 8px">Actions ${chev}</button></div>`;
const editorD = (h, panel, open, n) => `${navD}
<div style="display: flex; padding-left: 40px; gap: 64px; height: ${h - 84}px; box-sizing: border-box">
<div style="width: 976px; flex: none; position: relative; padding-top: 12px; box-sizing: border-box"><div style="display: flex; justify-content: space-between; align-items: center"><div><h1 style="margin: 0; font: 600 24px/32px ${disp}; letter-spacing: -0.03em">Rainy Sunday</h1><div style="display: flex; gap: 12px; color: ${c.muted}; align-items: center">84 tracks · 4 hr 15 min <button type="button" aria-expanded="${open === "switch"}" style="min-height: 44px; border: 0; background: none; padding: 0; color: ${c.accent}; font: 600 14px/22px ${ui}; display: inline-flex; align-items: center; gap: 8px">Switch playlist ${chev}</button></div></div><div style="display: flex; gap: 8px">${btn("Add tracks")}${btn("Preview shuffle")}${btn("Playlist tools", { icon: chev, s: open === "tools" ? `border-color: ${c.accent}; color: ${c.accent};` : "" })}</div></div>
<div style="display: flex; gap: 8px; padding: 14px 0 9px"><input aria-label="Find song, artist or number" placeholder="Find song, artist or #" style="width: 340px; height: 45px; box-sizing: border-box; border: 1px solid ${c.control}; border-radius: 8px; background: ${c.surface}; color: ${c.ink}; font: 400 14px/22px ${ui}; padding: 0 12px">${btn("Select tracks", { s: "padding: 0 10px;" })}</div>
${songs.slice(0, n).map((s, i) => row(s, i + 1, false)).join("\n")}
<div style="position: absolute; left: 0; right: 0; bottom: 0; height: 58px; background: ${c.base}; border-top: 1px solid ${c.border}; display: flex; align-items: center; gap: 16px"><strong style="flex: 1">Draft changes</strong>${btn("Undo move")}${btn("Discard draft")}${primary("Review changes")}</div></div>
<aside aria-label="Task panel" style="width: 360px; flex: none; box-sizing: border-box; margin: 24px 0; border: 1px solid ${c.border}; border-radius: 12px; background: ${c.surface}; overflow: hidden">${panel}</aside></div>`;
const phead = (t, back) => `<div style="padding: 24px; border-bottom: 1px solid ${c.border}; display: flex; align-items: center; justify-content: space-between; gap: 12px"><div>${back ? `<button type="button" style="min-height: 44px; border: 0; background: none; padding: 0; color: ${c.accent}; font: 600 14px/22px ${ui}; display: inline-flex; align-items: center; gap: 8px">${left} All tools</button>` : ""}<h2 style="margin: 0; font: 600 21px/29px ${disp}">${t}</h2></div>${btn("Close")}</div>`;
fs.writeFileSync(out + "SwitchPlaylist.dc.html", doc("Switch playlist panel, desktop", 1440, 1000, c.base, editorD(1000, `${phead("Switch playlist")}<div style="padding: 20px 24px; display: flex; flex-direction: column; gap: 20px"><div><label for="find" style="display: block; font-weight: 500; margin-bottom: 8px">Find a playlist</label><input id="find" type="search" style="width: 100%; height: 45px; box-sizing: border-box; border: 1px solid ${c.control}; border-radius: 8px; background: ${c.base}; color: ${c.ink}; font: 400 15px/22px ${ui}; padding: 0 12px"></div>
<p style="margin: 0; color: ${c.muted}; font-size: 13px; line-height: 20px">Your draft of Rainy Sunday has 4 edits. You’ll be asked what to do with it before another playlist opens.</p>
${sect(head("Continue"), list([pick({ name: "Evening Collection", meta: "ID ending x4Qd · 555 tracks", cues: [cue("save")], narrow: true }), pick({ name: "New Finds", meta: "212 tracks", cues: [cue("inbox", "7 songs in the Inbox")], narrow: true })]))}
${sect(head("Favorites"), list([pick({ name: "Late Night Drive", meta: "148 tracks", narrow: true }), pick({ name: "Rainy Sunday", meta: "84 tracks", current: true, narrow: true })]))}
${sect(head("Recently saved here"), list([pick({ name: "Sunday Kitchen", meta: "63 tracks · Saved 3 days ago", narrow: true })]))}
</div>`, "switch", 13)));

// ---------- #402 ----------
const tag = (t) => { const m = { "Draft only": c.accent, "Look only": c.muted, "Applies right away": c.warn, "Asks first": c.warn }; return `<span style="font-size: 12px; line-height: 18px; font-weight: 600; color: ${m[t]}; white-space: nowrap">${t}</span>`; };
const tool = (n, d, t, extra = "") => `<li style="border-top: 1px solid ${c.border}"><button type="button" style="width: 100%; min-height: 60px; border: 0; background: none; padding: 9px 0; color: ${c.ink}; font: 400 14px/22px ${ui}; text-align: left; display: flex; align-items: center; gap: 12px"><span style="flex: 1; min-width: 0"><span style="display: flex; justify-content: space-between; gap: 10px; align-items: baseline"><strong style="font-weight: 600">${n}${extra}</strong>${tag(t)}</span><span style="display: block; color: ${c.muted}; font-size: 13px; line-height: 19px">${d}</span></span><span style="color: ${c.muted}; display: inline-flex">${right}</span></button></li>`;
const count = (t) => ` <span style="font-weight: 600; color: ${c.ok}">· ${t}</span>`;
const G = [
  ["Add music", [["Add tracks", "Search Spotify for songs.", "Draft only"], ["Inbox", "Songs your sources found for this playlist.", "Draft only", count("7 new")], ["Archive", "Bring back songs you removed.", "Draft only"], ["Copy from a playlist", "Take songs from another playlist.", "Draft only"]]],
  ["Arrange", [["Shuffle options", "Choose how a shuffle mixes the order.", "Draft only"], ["Playlist overview", "See repeats and runs of one artist.", "Look only"], ["Track locks", "Hold songs in place during shuffles.", "Applies right away"]]],
  ["Go back or compare", [["Edit history", "Step back through this session’s edits.", "Draft only"], ["Saved drafts", "Name an order to return to later.", "Asks first"], ["Keep drafts here", "Remember unsaved edits on this browser for 7 days.", "Applies right away"], ["Snapshots", "Load an earlier saved order.", "Asks first"], ["Compare with Spotify", "See what differs from the saved playlist.", "Look only"]]],
  ["Manage this playlist", [["Playlist details", "Counts, dates and who can see it.", "Asks first"], ["Routines", "What runs here and when.", "Look only"], ["Playlist hold", "Check a save that blocked changes.", "Asks first"]]],
];
const chooser = `<p style="margin: 0; color: ${c.muted}; font-size: 13px; line-height: 20px">“Draft only” changes reach Spotify when you review and save.</p>
${G.map(([g, ts]) => `<section><h3 style="margin: 0 0 8px; font: 700 15px/22px ${disp}">${g}</h3><ul style="list-style: none; margin: 0; padding: 0">${ts.map((t) => tool(...t)).join("\n")}</ul></section>`).join("\n")}`;
fs.writeFileSync(out + "ToolsDesktop.dc.html", doc("Playlist tools by task, desktop", 1440, 1480, c.base, editorD(1480, `${phead("Playlist tools")}<div style="padding: 18px 24px; display: flex; flex-direction: column; gap: 22px">${chooser}</div>`, "tools", 18)));
fs.writeFileSync(out + "ToolsPhone.dc.html", doc("Playlist tools by task, phone", 390, 1430, c.base, `${navP}<div style="margin-top: 12px; border: 1px solid ${c.border}; border-radius: 12px; background: ${c.surface}; min-height: 1350px">${phead("Playlist tools").replace("padding: 24px", "padding: 16px")}<div style="padding: 18px 16px; display: flex; flex-direction: column; gap: 22px">${chooser}</div></div>`));
const lockRow = (n, a, p) => `<li style="border-top: 1px solid ${c.border}; min-height: 60px; display: flex; align-items: center; gap: 12px">${art(36)}<span style="flex: 1; min-width: 0"><strong style="display: block; line-height: 20px">${n}</strong><span style="display: block; color: ${c.muted}; font-size: 13px; line-height: 19px">${a} · held at #${p}</span></span>${btn("Release", { s: "padding: 0 14px;" })}</li>`;
fs.writeFileSync(out + "ToolOpenPhone.dc.html", doc("One tool open, phone", 390, 844, c.base, `${navP}<div style="margin-top: 12px; border: 1px solid ${c.border}; border-radius: 12px; background: ${c.surface}; height: 764px">${phead("Track locks", true).replace("padding: 24px", "padding: 8px 16px 14px")}<div style="padding: 18px 16px; display: flex; flex-direction: column; gap: 18px">
<div style="border: 1px solid ${c.warn}; border-radius: 12px; background: ${c.warnS}; padding: 12px 14px"><strong style="color: ${c.warn}">Applies right away</strong><span style="display: block; font-size: 13px; line-height: 20px">Holding or releasing a song takes effect in raccoon.fm now, not when you save. Spotify and your draft’s order don’t change.</span></div>
<section><h3 style="margin: 0 0 8px; font: 700 15px/22px ${disp}">2 songs held</h3><ul style="list-style: none; margin: 0; padding: 0">${lockRow("Soft Signal", "Mara Vale", 1)}${lockRow("Quiet Echoes", "Mica Lane", 4)}</ul></section>
<p style="margin: 0; color: ${c.muted}; font-size: 13px; line-height: 20px">To hold another song, close this and use its Actions.</p></div></div>`));
fs.writeFileSync(out + "ToolClosedPhone.dc.html", doc("Back in the draft after closing, phone", 390, 844, c.base, `${navP}<div style="padding: 12px 20px 0"><div style="display: flex; align-items: center; justify-content: space-between; gap: 8px; padding-bottom: 10px"><strong style="font: 600 18px/24px ${disp}">Rainy Sunday</strong>${btn("Playlist tools", { icon: chev, s: `outline: 3px solid ${c.accent}; outline-offset: 3px;` })}</div>
${songs.slice(3, 14).map((s, i) => row(s, i + 41, true)).join("\n")}</div>
<div style="position: absolute; left: 0; right: 0; bottom: 0; background: ${c.base}; border-top: 1px solid ${c.border}; padding: 10px 20px 14px; display: flex; align-items: center; gap: 8px"><strong style="flex: 1">Draft changes</strong>${btn("Undo", { s: "padding: 0 14px;" })}${primary("Review changes")}</div>`));

const B = (x, y, w, h, title, page) => ({ x, y, w, h, title, page });
const boards = {
  "Main.dc.html": B(0, 0, 1440, 1130, "Picker, desktop", "picker"),
  "PickerPhone.dc.html": B(1520, 0, 390, 1680, "Picker, phone", "picker"),
  "PickerSearchPhone.dc.html": B(1990, 0, 390, 844, "While searching, phone", "picker"),
  "PickerStalePhone.dc.html": B(2460, 0, 390, 1060, "Status can’t be checked, phone", "picker"),
  "SwitchPlaylist.dc.html": B(0, 1250, 1440, 1000, "Switch playlist, desktop", "picker"),
  "ToolsDesktop.dc.html": B(0, 0, 1440, 1480, "Playlist tools, desktop", "tools"),
  "ToolsPhone.dc.html": B(1520, 0, 390, 1430, "Playlist tools, phone", "tools"),
  "ToolOpenPhone.dc.html": B(1990, 0, 390, 844, "One tool open, phone", "tools"),
  "ToolClosedPhone.dc.html": B(2460, 0, 390, 844, "After closing, phone", "tools"),
};
fs.writeFileSync(out + "canvas.json", JSON.stringify({ v: 3, createdOnFiles: { v: 1, at: new Date().toISOString() }, title: "Workshop picker and Playlist tools designs", launch: { view: "canvas", page: "picker" }, pages: [{ id: "picker", name: "Picker (issue 399)" }, { id: "tools", name: "Playlist tools (issue 402)" }], boards, order: Object.keys(boards), notes: {
  t1: { x: 0, y: -320, text: "Find a playlist or carry on with unfinished work", kind: "title1", maxW: 2850, page: "picker" },
  t2: { x: 0, y: -320, text: "Playlist tools grouped by what you want to do", kind: "title1", maxW: 2850, page: "tools" } }, designSystems: [] }, null, 1));
