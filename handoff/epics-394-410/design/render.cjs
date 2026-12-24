const { chromium } = require("playwright"); const fs = require("fs");
setTimeout(() => process.exit(3), 90000).unref();
(async () => { const b = await chromium.launch({ chromiumSandbox: false }); const boards = JSON.parse(fs.readFileSync("root/project/canvas.json")).boards; fs.mkdirSync("prev", { recursive: true });
 const only = process.argv.slice(2);
 for (const [f, v] of Object.entries(boards)) { if (only.length && !only.includes(f)) continue; const p = await b.newPage({ viewport: { width: v.w, height: v.h } }); await p.route(/^https?:/, r => r.abort()); await p.setContent(fs.readFileSync("root/project/" + f, "utf8").replace(/<script[\s\S]*?<\/script>/g, "")); 
 const over = await p.evaluate(() => { const root = document.querySelector("x-dc > div"); return { sh: root.scrollHeight, ch: root.clientHeight, sw: root.scrollWidth, cw: root.clientWidth, last: Math.max(...[...root.querySelectorAll("main,aside > div:last-child, section")].map(e => e.getBoundingClientRect().bottom)) }; });
 console.log(f, JSON.stringify(over)); await p.screenshot({ path: "prev/" + f.replace(".dc.html", ".png") }); await p.close(); }
 await b.close(); })();
