// 통통볼 유저 맵 기록 확인: server.py 가 stdin 으로 {map: [14줄], replay: [[방향, 걸음수], ...]} 를 주면
// static/bounce.html 의 물리를 그대로 돌려 정말 별을 다 먹는지 본다 → stdout {ok, steps, ms} 또는 {ok: false, why}
const fs = require("fs");
const html = fs.readFileSync(__dirname + "/static/bounce.html", "utf8");
const src = html.slice(html.indexOf("// ==PHYS=="), html.indexOf("// ==/PHYS==")) + "\nmodule.exports = { parseLevel, newState, step, DT };";
const m = {}; new Function("module", src)(m);
const { parseLevel, newState, step, DT } = m.exports;
const MAX_STEPS = 120 * 60 * 10;   // 10분

let buf = "";
process.stdin.on("data", (d) => { buf += d; });
process.stdin.on("end", () => {
  const out = (o) => process.stdout.write(JSON.stringify(o));
  try {
    const { map, replay } = JSON.parse(buf);
    const L = parseLevel(map);
    const s = newState(L);
    let n = 0;
    for (const [d, k] of replay) {
      if (![-1, 0, 1].includes(d) || !Number.isInteger(k) || k < 1) return out({ ok: false, why: "bad replay" });
      for (let i = 0; i < k; i++) {
        if (++n > MAX_STEPS) return out({ ok: false, why: "too long" });
        step(L, s, d); s.ev = [];
        if (s.dead) return out({ ok: false, why: "dead" });
        if (s.won) return out({ ok: true, steps: n, ms: Math.round(s.t * 1000) });
      }
    }
    out({ ok: false, why: "not won" });
  } catch (e) { out({ ok: false, why: "error" }); }
});
