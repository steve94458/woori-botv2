// 통통볼 판 시험: node web/통통볼풀이.js [판번호] — static/bounce.html 의 물리·판을 그대로 읽어 별을 다 먹는 길을 찾는다
// (입력은 K걸음 = 0.05초마다 왼쪽/없음/오른쪽, 최선 우선 탐색. FAIL 이면 그 판은 못 깸 — 고쳐야 함)
const fs = require("fs");
const html = fs.readFileSync(__dirname + "/static/bounce.html", "utf8");
const src = html.slice(html.indexOf("// ==PHYS=="), html.indexOf("// ==GAME==")) + "\nmodule.exports = { parseLevel, newState, step, LEVELS };";
const m = {}; new Function("module", src)(m);
const { parseLevel, newState, step, LEVELS } = m.exports;
const K = 6, LIMIT = 2_500_000;
const key = (s) => [Math.round(s.x * 10), Math.round(s.y * 10), Math.round(s.vx * 2), Math.round(s.vy), s.dash, s.got, s.broken].join(",");
class Heap { constructor() { this.a = []; } push(p, v) { const a = this.a; a.push([p, v]); let i = a.length - 1;
  while (i > 0) { const j = (i - 1) >> 1; if (a[j][0] <= a[i][0]) break; [a[i], a[j]] = [a[j], a[i]]; i = j; } }
  pop() { const a = this.a, top = a[0], last = a.pop(); if (a.length) { a[0] = last; let i = 0;
    for (;;) { const l = 2 * i + 1, r = l + 1; let m = i; if (l < a.length && a[l][0] < a[m][0]) m = l; if (r < a.length && a[r][0] < a[m][0]) m = r; if (m === i) break; [a[i], a[m]] = [a[m], a[i]]; i = m; } }
    return top[1]; } get size() { return this.a.length; } }
const pc = (n) => { let c = 0; while (n) { c += n & 1; n >>= 1; } return c; };
function score(L, s, depth) {   // 낮을수록 먼저: 별 많이, 남은 별 가까이
  let d = 99; L.stars.forEach((st, i) => { if (!(s.got & (1 << i))) d = Math.min(d, Math.hypot(s.x - st.x, s.y - st.y)); });
  return -pc(s.got) * 1000 + d * 3 + depth * 0.02;
}
function solve(L) {
  const h = new Heap(); const s0 = newState(L); h.push(0, { s: s0, d: 0 }); const seen = new Set([key(s0)]); let n = 0;
  while (h.size) {
    const { s, d } = h.pop();
    for (const inp of [-1, 0, 1]) {
      const t = { ...s, ev: [] };
      for (let i = 0; i < K && !t.dead && !t.won; i++) step(L, t, inp);
      if (t.won) return { ok: true, sec: t.t, n };
      if (t.dead) continue;
      const k = key(t); if (seen.has(k)) continue; seen.add(k); n++;
      h.push(score(L, t, d + 1), { s: t, d: d + 1 });
    }
    if (n > LIMIT) return { ok: false, n, why: "limit" };
  }
  return { ok: false, n, why: "exhausted" };
}
const only = process.argv[2] ? [+process.argv[2]] : LEVELS.map((_, i) => i + 1);
for (const i of only) {
  const lv = LEVELS[i - 1]; const L = parseLevel(lv.map);
  const t0 = Date.now(); const r = solve(L);
  console.log(String(i).padStart(2), lv.name.padEnd(12), r.ok ? `OK ${r.sec.toFixed(1)}s` : `FAIL(${r.why})`, `states ${r.n}`, `${((Date.now()-t0)/1000).toFixed(1)}s`);
}
