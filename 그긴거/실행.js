// 그긴거 제네레이터(https://github.com/ForUltraplayer/that-long-one-generator, MIT — LICENSE 참고) 엔진을 봇에서 부르는 곳
// stdin JSON {mode: "make"|"remove", text, seed} → stdout JSON {text, ...}
const fs = require("fs");
const vm = require("vm");
const ctx = { console };
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(__dirname + "/엔진.js", "utf8"), ctx);
const 엔진 = ctx.globalThis ? ctx.그긴거 || ctx.globalThis.그긴거 : ctx.그긴거;
const q = JSON.parse(fs.readFileSync(0, "utf8"));
let r;
if (q.mode === "remove") r = 엔진.removeEmojipasta(String(q.text));
else r = 엔진.transformText(String(q.text), { seed: q.seed | 0 || 42026 });
process.stdout.write(JSON.stringify({ text: r.text }));
