# 밀수 — 봇 !밀수 와 웹 /smuggle 이 같이 쓰는 엔진 (계산·돈 전부 서버)
# 항구마다 밀수품 시세가 다르다(날짜·항구·물건 해시 — 모두에게 같음). 배로 물건을 싣고 다른 항구로 가서 팔면 시세차익.
# 도착할 때 세관 단속에 걸리면 화물 압수 + 벌금 + 수배도. 수배도는 시간이 지나면 식는다.
# 공장: 항구에 지으면 밀수품을 만들어 그 항구 창고에 넣는다. 운영 자금·정비·의심도를 돌보지 않으면 망한다(공장 없어짐).
# 상태는 smuggle(user_id, data JSON, ver, t) 한 줄 — 봇·웹이 같이 쓰니 ver 로 겹쳐 쓰기를 막는다(발전소.py 와 같은 방식).
import json
import math
import random
import time
from contextlib import nullcontext

import tools

잠금 = nullcontext()          # 웹은 server.py 가 _db락 을 넣는다

# ---------------------------------------------------------------- 조절값
항구 = {   # 세관 엄격함(risk), 지도 좌표(x, y — 웹 지도용, 거리 계산)
    "busan":   dict(name="부산", risk=0.05, x=62, y=58),
    "incheon": dict(name="인천", risk=0.06, x=40, y=42),
    "vlad":    dict(name="블라디보스토크", risk=0.035, x=72, y=12),
    "macau":   dict(name="마카오", risk=0.03, x=12, y=88),
    "high":    dict(name="공해 정박지", risk=0.015, x=88, y=86),
}
물건 = {   # 기준가, 부피(배 칸), 단속 가중치, 시장 깊이(하루에 한 항구에서 이만큼 팔면 값이 절반쯤)
    "game":  dict(name="해적판 게임", icon="💿", price=20_000, vol=1, risk=0.6, depth=10_000),
    "cig":   dict(name="짝퉁 담배", icon="🚬", price=50_000, vol=1, risk=0.8, depth=5_000),
    "spice": dict(name="희귀 향신료", icon="🌶️", price=300_000, vol=1, risk=0.9, depth=5_000),
    "bag":   dict(name="위조 명품", icon="👜", price=800_000, vol=2, risk=1.0, depth=3000),
    "chip":  dict(name="리마킹 반도체", icon="💾", price=1_500_000, vol=1, risk=1.1, depth=2500),
    "gold":  dict(name="출처 불명 금괴", icon="🪙", price=5_000_000, vol=1, risk=1.4, depth=1000),
    "art":   dict(name="도난 미술품", icon="🖼️", price=30_000_000, vol=3, risk=2.0, depth=170),
    # 2026-12-13 추가 (사용자 요청)
    "liquor": dict(name="밀주", icon="🍶", price=80_000, vol=2, risk=0.7, depth=4_000),
    "tonic": dict(name="가짜 보약", icon="🍵", price=120_000, vol=1, risk=0.7, depth=2_500),
    "ammo":  dict(name="탄약 상자", icon="🧨", price=250_000, vol=1, risk=1.4, depth=6000),
    "watch": dict(name="짝퉁 명품 시계", icon="⌚", price=1_200_000, vol=1, risk=1.0, depth=3000),
    "gun":   dict(name="밀수 총기", icon="🔫", price=2_500_000, vol=2, risk=1.8, depth=1500),
    "ginseng": dict(name="밀수 산삼", icon="🌱", price=3_000_000, vol=1, risk=1.0, depth=1200),
    "diamond": dict(name="블러드 다이아몬드", icon="💎", price=15_000_000, vol=1, risk=1.6, depth=350),
}
# 항구마다 물건이 싸거나 비싼 경향 (-면 산지라 쌈)
항구경향 = {
    "busan":   {"game": 0.03, "cig": -0.03, "spice": 0.072, "bag": 0.06, "chip": -0.072, "gold": 0.03, "art": 0.048, "liquor": 0.03, "tonic": 0.036, "ammo": 0.048, "watch": 0.036, "gun": 0.06, "ginseng": -0.048, "diamond": 0.036},
    "incheon": {"game": 0.06, "cig": 0.048, "spice": 0.03, "bag": 0.072, "chip": -0.048, "gold": 0.048, "art": 0.072, "liquor": 0.048, "tonic": -0.03, "ammo": 0.06, "watch": 0.048, "gun": 0.072, "ginseng": -0.072, "diamond": 0.048},
    "vlad":    {"game": 0.036, "cig": -0.072, "spice": 0.06, "bag": 0.036, "chip": 0.06, "gold": -0.06, "art": -0.03, "liquor": -0.084, "tonic": 0.048, "ammo": -0.06, "watch": 0.03, "gun": -0.084, "ginseng": 0.06, "diamond": 0.024},
    "macau":   {"game": -0.072, "cig": 0.024, "spice": -0.06, "bag": -0.084, "chip": 0.036, "gold": 0.06, "art": 0.03, "liquor": 0.036, "tonic": 0.06, "ammo": 0.03, "watch": -0.084, "gun": 0.03, "ginseng": 0.072, "diamond": -0.03},
    "high":    {"game": -0.03, "cig": -0.024, "spice": -0.03, "bag": -0.024, "chip": 0.0, "gold": -0.024, "art": -0.072, "liquor": -0.024, "tonic": -0.036, "ammo": -0.03, "watch": -0.024, "gun": -0.03, "ginseng": 0.03, "diamond": -0.072},
}
시세폭 = 0.10                 # 날마다 ±10% 흔들림 (+ 항구 경향 + 3시간마다 ±5%)
사고팔기차 = 0.03             # 살 때 +3%, 팔 때 -3%
항해_기본분 = 8
항해_거리분 = 0.45            # 지도 거리 1당 분 (부산↔마카오 ≈ 30분)
단속_최대 = 0.6
벌금율 = 0.2                  # 걸리면 화물 값(출발 항구 기준)의 20% 벌금 (가진 만큼만)
뇌물 = {0: 1.0, 3: 0.5, 8: 0.2}      # 화물 값의 % → 단속 확률 배수 (비싸고 위험한 짐일 때만 남음)
수배_출발 = 3                 # 화물 싣고 떠날 때마다 + (값이 크면 최대 +8 더)
수배_걸림 = 30
수배_식음_시간당 = 8
수배_한계 = 100               # 이 이상이면 못 떠남
잠수_분 = 30                  # 걸리면 이만큼 못 떠남
배업글 = {
    "cargo": dict(name="화물칸", desc="실을 수 있는 칸 ×1.5", max=8, base=5_000_000, mul=3),
    "speed": dict(name="엔진", desc="항해 시간 -10%", max=5, base=10_000_000, mul=3),
    "hide":  dict(name="숨김칸", desc="단속 확률 -8%", max=5, base=20_000_000, mul=3),
}
기본칸 = 20
공장종류 = {   # 시간당 생산(정비 100%), 개당 재료비, 시간당 월급, 시간당 의심(최대 생산 때)
    "game": dict(name="해적판 게임 공장", price=20_000_000, rate=150, unit=9_000, wage=200_000, sus=3.0),
    "cig":  dict(name="짝퉁 담배 공장", price=60_000_000, rate=100, unit=22_000, wage=500_000, sus=3.5),
    "bag":  dict(name="위조 명품 공방", price=400_000_000, rate=15, unit=360_000, wage=2_000_000, sus=4.0),
    "chip": dict(name="반도체 리마킹 공장", price=1_500_000_000, rate=20, unit=650_000, wage=5_000_000, sus=4.5),
    "liquor": dict(name="밀주 양조장", price=30_000_000, rate=60, unit=35_000, wage=300_000, sus=2.5),
    "tonic": dict(name="가짜 보약 제조소", price=40_000_000, rate=50, unit=50_000, wage=400_000, sus=3.0),
    "gun":  dict(name="총기 밀조 공방", price=2_000_000_000, rate=8, unit=1_100_000, wage=4_000_000, sus=6.0),
}
공장_최대 = 3
공장_정비감소_시간당 = 3.0    # 정비도 100 → 0 까지 약 33시간
공장_망함_시간 = 12           # 정비 0 이거나 자금이 바닥난 채로 이만큼 지나면 망함
공장_의심식음_시간당 = 1.0
공장_정비비율 = 0.002         # 정비비 = 공장값 × 이것 × 닳은 만큼(0~100)
공장_입막음_양 = 40           # 입막음 한 번에 의심 -40
공장_입막음비 = 2             # 입막음 한 번(-40) 값 = 시간당 생산 값(기준가) × 이것 (의심이 40 안 되면 그만큼만)
공장_철거환급 = 0.3
걸음초 = 600                  # 공장 계산 걸음 (10분)
최대따라잡기초 = 3 * 86400
기록최대 = 40


# ---------------------------------------------------------------- 시세
def _난수(*k):
    return random.Random(":".join(map(str, k))).random()


def _한국날(t):
    return int((t + 9 * 3600) // 86400)


def 시세(t=None, 포트=None, 물=None):
    """기준 시세(원/개) — 모두에게 같음"""
    t = time.time() if t is None else t
    d, 블록 = _한국날(t), int((t + 9 * 3600) // 10800)
    m = 1 + 항구경향[포트][물] + 시세폭 * (2 * _난수("day", d, 포트, 물) - 1) + 0.05 * (2 * _난수("blk", 블록, 포트, 물) - 1)
    return 물건[물]["price"] * max(0.4, m)


def 시세표(t=None):
    t = time.time() if t is None else t
    return {p: {g: round(시세(t, p, g)) for g in 물건} for p in 항구}


def 거리(a, b):
    return math.hypot(항구[a]["x"] - 항구[b]["x"], 항구[a]["y"] - 항구[b]["y"])


def 항해분(s, a, b):
    return (항해_기본분 + 항해_거리분 * 거리(a, b)) * (0.9 ** s["lv"]["speed"])


def 배칸(s):
    return int(기본칸 * 1.5 ** s["lv"]["cargo"])


def 업글값(키, 레벨):
    u = 배업글[키]
    return int(u["base"] * u["mul"] ** 레벨)


# ---------------------------------------------------------------- 상태
def 새상태(지금=None):
    지금 = 지금 or time.time()
    return {"v": 1, "t": 지금, "port": "busan", "voy": None, "wh": {}, "heat": 0.0, "lock": 0, "lv": {k: 0 for k in 배업글},
            "fac": [], "fid": 1, "sold": {}, "st": {"trips": 0, "caught": 0, "bought": 0, "earned": 0, "fines": 0},
            "ev": [], "evn": 0, "evd": 0}


def _기록(s, 종류, 글, t):
    s["ev"].append([round(t), 종류, 글])
    del s["ev"][:-기록최대]
    s["evn"] += 1


def _읽기(uid):
    with 잠금:
        tools.cursor.execute("SELECT data, ver FROM smuggle WHERE user_id = ?", (uid,))
        r = tools.cursor.fetchone()
    if not r:
        return None, -1
    s = json.loads(r[0])
    기본 = 새상태(s.get("t"))
    for k, v in 기본.items():
        s.setdefault(k, v)
    for k, v in 기본["lv"].items():
        s["lv"].setdefault(k, v)
    return s, r[1]


def _쓰기(uid, s, ver, 돈=0):
    """'ok' / 'conflict' / 'money' — 돈(원, 음수면 뺌)까지 한 트랜잭션"""
    data = json.dumps(s, ensure_ascii=False, separators=(",", ":"))
    with 잠금:
        c = tools.cursor
        c.execute("INSERT OR IGNORE INTO users (user_id, money) VALUES (?, '0')", (uid,))
        if 돈 < 0 and not tools.돈변경(uid, 돈, 커밋=False):
            return "money"
        if ver < 0:
            c.execute("INSERT OR IGNORE INTO smuggle (user_id, data, ver, t) VALUES (?, ?, 0, ?)", (uid, data, s["t"]))
        else:
            c.execute("UPDATE smuggle SET data = ?, ver = ver + 1, t = ? WHERE user_id = ? AND ver = ?", (data, s["t"], uid, ver))
        if c.rowcount == 0:
            tools.conn.rollback()
            return "conflict"
        if 돈 > 0:
            tools.돈변경(uid, 돈, 커밋=False)
        tools.conn.commit()
    return "ok"


def 돈(uid):
    with 잠금:
        tools.cursor.execute("SELECT money FROM users WHERE user_id = ?", (uid,))
        r = tools.cursor.fetchone()
    try:
        return int(r[0]) if r else 0
    except (TypeError, ValueError):
        return 0


def 표준비():
    with 잠금:
        tools.cursor.execute("CREATE TABLE IF NOT EXISTS smuggle (user_id TEXT PRIMARY KEY, data TEXT, ver INTEGER, t REAL)")
        tools.conn.commit()


표준비()


def 수배도(s, t=None):
    t = time.time() if t is None else t
    return max(0.0, s["heat"] - 수배_식음_시간당 * max(0, t - s.get("heat_t", t)) / 3600)


def _수배더하기(s, 양, t):
    s["heat"] = min(200.0, 수배도(s, t) + 양)
    s["heat_t"] = t


def _창고(s, p):
    return s["wh"].setdefault(p, {})


def _넣기(s, p, g, n):
    w = _창고(s, p)
    w[g] = w.get(g, 0) + n
    if w[g] <= 0:
        w.pop(g, None)


# ---------------------------------------------------------------- 진행 (항해 도착 + 공장)
def _공장걸음(s, f, h, t, 경고, 배율=1.0):
    k = 공장종류[f["kind"]]
    효율 = max(0.0, f["cond"]) / 100
    만들 = k["rate"] * 효율 * h
    비용 = 만들 * k["unit"] + k["wage"] * h
    if 비용 > 0 and f["fund"] < 비용:
        r = f["fund"] / 비용
        만들 *= r
        f["fund"] = 0.0
        f["broke"] = f.get("broke", 0.0) + h * (1 - r)
    else:
        f["fund"] -= 비용
        f["broke"] = max(0.0, f.get("broke", 0.0) - h)
    f["frac"] = f.get("frac", 0.0) + 만들 * 배율        # 프레스티지: 재료·월급은 그대로, 나오는 것만 늘어남
    n = int(f["frac"])
    f["frac"] -= n
    if n:
        _넣기(s, f["port"], f["kind"], n)
        f["made"] = f.get("made", 0) + n
    f["cond"] = max(0.0, f["cond"] - 공장_정비감소_시간당 * h)
    f["zero"] = f.get("zero", 0.0) + h if f["cond"] <= 0 else 0.0
    f["sus"] = max(0.0, f["sus"] + k["sus"] * (만들 / (k["rate"] * h) if h else 0) * h - 공장_의심식음_시간당 * h)
    # 경고 (한 번씩)
    이름 = f"{k['name']}({항구[f['port']]['name']})"
    for 키, 조건, 글 in (("w_cond", f["cond"] < 25, f"🔧 {이름} 정비도가 {f['cond']:.0f}%예요 — 0%로 {공장_망함_시간}시간 지나면 망해요"),
                         ("w_fund", f["fund"] < (k["rate"] * k["unit"] + k["wage"]) * 3, f"💸 {이름} 운영 자금이 3시간치도 안 남았어요"),
                         ("w_sus", f["sus"] >= 75, f"👀 {이름} 의심도가 {f['sus']:.0f}이에요 — 100이면 급습당해요")):
        if 조건 and not f.get(키):
            f[키] = 1
            경고.append(글)
        elif not 조건:
            f.pop(키, None)
    if f["sus"] >= 100:
        return f"🚨 {이름}이(가) 경찰 급습으로 문을 닫았어요 (공장 압수)"
    if f["zero"] >= 공장_망함_시간:
        return f"🏚️ {이름}이(가) 정비를 못 받아 무너졌어요 (공장 망함)"
    if f.get("broke", 0) >= 공장_망함_시간:
        return f"🏃 {이름} 직원들이 월급을 못 받아 다 도망갔어요 (공장 망함)"
    return None


def _따라잡기(s, 지금, 배율=1.0):
    시작 = max(s["t"], 지금 - 최대따라잡기초)
    # 항해 도착
    v = s.get("voy")
    if v and v["arr"] <= 지금:
        s["voy"] = None
        s["port"] = v["to"]
        짐 = ", ".join(f"{물건[g]['name']} {n:,}" for g, n in v["cargo"].items()) or "빈 배"
        if v.get("caught"):
            s["st"]["caught"] += 1
            _수배더하기(s, 수배_걸림, v["arr"])
            s["lock"] = v["arr"] + 잠수_분 * 60
            s["fine_due"] = s.get("fine_due", 0) + v["fine"]
            _기록(s, "caught", f"🚨 {항구[v['to']]['name']} 세관에 걸렸어요 — {짐} 압수, 벌금 {v['fine']:,}원. {잠수_분}분 동안 잠수", v["arr"])
        else:
            for g, n in v["cargo"].items():
                _넣기(s, v["to"], g, n)
            _기록(s, "arrive", f"⚓ {항구[v['to']]['name']}에 무사히 도착했어요 ({짐})", v["arr"])
    # 공장
    if s["fac"]:
        t = 시작
        while t < 지금 - 1e-6:
            dt = min(걸음초, 지금 - t)
            경고 = []
            남은 = []
            for f in s["fac"]:
                망 = _공장걸음(s, f, dt / 3600, t + dt, 경고, 배율)
                if 망:
                    _기록(s, "fac_dead", 망, t + dt)
                else:
                    남은.append(f)
            s["fac"] = 남은
            for 글 in 경고:
                _기록(s, "fac_warn", 글, t + dt)
            t += dt
    s["t"] = 지금
    # 오래된 판매 기록 지움
    오늘 = _한국날(지금)
    s["sold"] = {d: v for d, v in s["sold"].items() if int(d) >= 오늘}


def 진행(uid, 지금=None, 고치기=None, 비용칸=None, 알림=False, 만들기=True):
    """따라잡고(+ 고치기(s) — 오류 글이면 실패) 저장. 비용칸[0] 원을 뺌(음수면 줌). (상태, 오류, 새 알림)"""
    비용칸 = 비용칸 if 비용칸 is not None else [0]
    for _ in range(8):
        t = time.time() if 지금 is None else 지금
        s, ver = _읽기(uid)
        if s is None:
            if not 만들기:
                return None, None, []
            s, ver = 새상태(t), -1
        if s["fac"]:
            with 잠금:
                배율 = tools.프레스티지배율(uid)
        else:
            배율 = 1.0
        _따라잡기(s, t, 배율)
        벌금 = 0
        if s.get("fine_due"):
            벌금 = min(s["fine_due"], max(0, 돈(uid)))
            s["st"]["fines"] += 벌금
            s["fine_due"] = 0
        비용칸[0] = 0
        if 고치기:
            오류 = 고치기(s)
            if 오류:
                return s, 오류, []
        새것 = []
        if 알림 and s["evd"] < s["evn"]:
            k = s["evn"] - s["evd"]
            새것 = s["ev"][-k:] if k <= len(s["ev"]) else list(s["ev"])
            s["evd"] = s["evn"]
        r = _쓰기(uid, s, ver, -int(비용칸[0]) - 벌금)
        if r == "money":
            if 벌금 and not 고치기:
                continue
            return s, "돈이 모자라요", []
        if r == "conflict":
            continue
        return s, None, 새것
    return s, "잠시 뒤에 다시 해 주세요 (동시에 바뀌었어요)", []


# ---------------------------------------------------------------- 사고팔기
def 살값(t, p, g, n):
    return math.ceil(시세(t, p, g) * (1 + 사고팔기차) * n)


def 팔값(s, t, p, g, n):
    """그날 그 항구에서 많이 팔수록 값이 내려감(시장 깊이) — 판 수의 가운데 기준"""
    d = str(_한국날(t))
    이미 = s["sold"].get(d, {}).get(p, {}).get(g, 0)
    가운데 = 이미 + n / 2
    return int(시세(t, p, g) * (1 - 사고팔기차) * n / (1 + 가운데 / 물건[g]["depth"]))


판매경고율 = 0.85       # 시세(-3%)의 이 비율 밑으로 팔리면 확인을 받음


def 판매율(s, t, p, g, n):
    """이번에 n개 팔면 받는 값이 시세(-3%)의 몇 배인지, 90% 이상 받으며 팔 수 있는 개수"""
    이미 = s["sold"].get(str(_한국날(t)), {}).get(p, {}).get(g, 0)
    dp = 물건[g]["depth"]
    return 1 / (1 + (이미 + n / 2) / dp), max(0, int(2 * (dp / 9 - 이미)))


def 단속확률(s, 출발, 도착, 짐, 뇌물퍼센트, t=None):
    if not 짐:
        return 0.0
    t = time.time() if t is None else t
    값 = sum(시세(t, 출발, g) * n for g, n in 짐.items())
    무게 = sum(물건[g]["risk"] * 시세(t, 출발, g) * n for g, n in 짐.items()) / 값 if 값 else 1
    경로 = 항구[도착]["risk"] + 항구[출발]["risk"] / 2
    크기 = 1 + 0.1 * math.log10(1 + 값 / 1e8)
    p = 경로 * 무게 * 크기 * (1 + 수배도(s, t) / 100) * (1 - 0.08 * s["lv"]["hide"]) * 뇌물.get(뇌물퍼센트, 1.0)
    return min(단속_최대, p)


def _수(a, k, 최소=1, 최대=10**9):
    try:
        n = int(a.get(k))
    except (TypeError, ValueError):
        return None
    return n if 최소 <= n <= 최대 else None


# ---------------------------------------------------------------- 행동 (봇·웹 공용)
def 행동(uid, op, a):
    """(상태, 오류 or None, 알림 글 or None)"""
    a = a or {}
    비용 = [0]
    글칸 = [None]
    지금 = time.time()

    def 정박(s):
        if s.get("voy"):
            return "배가 항해 중이에요"

    def 사기(s):
        if (e := 정박(s)):
            return e
        g, n = a.get("good"), _수(a, "n")
        if g not in 물건 or not n:
            return "물건이나 개수가 이상해요"
        값 = 살값(지금, s["port"], g, n)
        _넣기(s, s["port"], g, n)
        s["st"]["bought"] += 값
        비용[0] = 값
        글칸[0] = f"{항구[s['port']]['name']}에서 {물건[g]['name']} {n:,}개를 {값:,}원에 샀어요"

    def 팔기(s):
        if (e := 정박(s)):
            return e
        g, n = a.get("good"), _수(a, "n")
        p = s["port"]
        있음 = _창고(s, p).get(g, 0)
        if g not in 물건 or not n:
            return "물건이나 개수가 이상해요"
        if 있음 < n:
            return f"{항구[p]['name']} 창고에 {물건[g]['name']}이(가) {있음:,}개뿐이에요"
        율, 적정 = 판매율(s, 지금, p, g, n)
        if 율 < 판매경고율 and not a.get("ok"):
            return (f"⚠️ 한 번에 너무 많이 팔아요 — 시세의 {율 * 100:.0f}%만 받아요 (약 {팔값(s, 지금, p, g, n):,}원). "
                    f"오늘 이 항구에선 {적정:,}개 정도까지가 90% 이상이에요. 다른 항구에 나눠 팔거나 내일 파는 게 좋아요.")
        값 = 팔값(s, 지금, p, g, n)
        _넣기(s, p, g, -n)
        d = s["sold"].setdefault(str(_한국날(지금)), {}).setdefault(p, {})
        d[g] = d.get(g, 0) + n
        s["st"]["earned"] += 값
        비용[0] = -값
        글칸[0] = f"{항구[p]['name']}에서 {물건[g]['name']} {n:,}개를 {값:,}원에 팔았어요"

    def 출발(s):
        if (e := 정박(s)):
            return e
        to = a.get("to")
        if to not in 항구 or to == s["port"]:
            return "갈 항구를 골라 주세요"
        if s.get("lock", 0) > 지금:
            return f"잠수 중이에요 — {math.ceil((s['lock'] - 지금) / 60)}분 뒤에 떠날 수 있어요"
        짐 = {}
        for g, n in (a.get("cargo") or {}).items():
            try:
                n = int(n)
            except (TypeError, ValueError):
                return "화물 개수가 이상해요"
            if g in 물건 and n > 0:
                짐[g] = n
        창 = _창고(s, s["port"])
        for g, n in 짐.items():
            if 창.get(g, 0) < n:
                return f"창고에 {물건[g]['name']}이(가) {창.get(g, 0):,}개뿐이에요"
        칸 = sum(물건[g]["vol"] * n for g, n in 짐.items())
        if 칸 > 배칸(s):
            return f"배에 {배칸(s):,}칸까지 실을 수 있어요 (지금 {칸:,}칸)"
        뇌 = int(a.get("bribe") or 0)
        if 뇌 not in 뇌물:
            return "뇌물은 0·3·8% 중에서 골라 주세요"
        if 짐 and 수배도(s, 지금) >= 수배_한계:
            return f"수배도가 너무 높아요 ({수배도(s, 지금):.0f}) — 식을 때까지 빈 배로만 움직일 수 있어요"
        값 = sum(시세(지금, s["port"], g) * n for g, n in 짐.items())
        p = 단속확률(s, s["port"], to, 짐, 뇌, 지금)
        for g, n in 짐.items():
            _넣기(s, s["port"], g, -n)
        분 = 항해분(s, s["port"], to)
        걸림 = random.random() < p
        s["voy"] = {"from": s["port"], "to": to, "dep": 지금, "arr": 지금 + 분 * 60, "cargo": 짐, "p": round(p, 4), "bribe": 뇌,
                    "caught": 걸림, "fine": int(값 * 벌금율) if 걸림 else 0}
        if 짐:
            s["st"]["trips"] += 1
            _수배더하기(s, 수배_출발 + min(8, 2 * math.log10(1 + 값 / 1e7)), 지금)
        비용[0] = int(값 * 뇌 / 100)
        글칸[0] = f"⛵ {항구[to]['name']}로 출발했어요 — {분:.0f}분 뒤 도착" + (f", 단속 확률 {p * 100:.1f}%" if 짐 else " (빈 배)")

    def 업글(s):
        u = a.get("u")
        if u not in 배업글:
            return "없는 업그레이드예요"
        l = s["lv"][u]
        if l >= 배업글[u]["max"]:
            return "이미 최대예요"
        비용[0] = 업글값(u, l)
        s["lv"][u] = l + 1
        글칸[0] = f"{배업글[u]['name']} Lv.{l + 1}"

    def 공장짓기(s):
        k, p = a.get("kind"), a.get("port")
        if k not in 공장종류 or p not in 항구:
            return "공장 종류나 항구가 이상해요"
        if len(s["fac"]) >= 공장_최대:
            return f"공장은 {공장_최대}개까지예요"
        s["fac"].append({"id": s["fid"], "kind": k, "port": p, "fund": 0.0, "cond": 100.0, "sus": 0.0, "built": 지금, "made": 0, "w_fund": 1})
        s["fid"] += 1
        비용[0] = 공장종류[k]["price"]
        글칸[0] = f"🏭 {항구[p]['name']}에 {공장종류[k]['name']}을(를) 지었어요 — 운영 자금을 넣어야 돌아가요"

    def 공장찾기(s):
        try:
            i = int(a.get("id"))
        except (TypeError, ValueError):
            return None
        return next((f for f in s["fac"] if f["id"] == i), None)

    def 자금(s):
        f = 공장찾기(s)
        if not f:
            return "없는 공장이에요"
        try:
            n = int(a.get("amount"))
        except (TypeError, ValueError):
            return "금액이 이상해요"
        if n == 0 or abs(n) > 10**15:
            return "금액이 이상해요"
        if n < 0 and f["fund"] < -n:
            return f"자금이 {int(f['fund']):,}원뿐이에요"
        f["fund"] += n
        비용[0] = n
        글칸[0] = f"운영 자금 {'넣음' if n > 0 else '뺌'} {abs(n):,}원"

    def 정비(s):
        f = 공장찾기(s)
        if not f:
            return "없는 공장이에요"
        if f["cond"] >= 99.5:
            return "정비할 게 없어요"
        비용[0] = int(공장종류[f["kind"]]["price"] * 공장_정비비율 * (100 - f["cond"]))
        f["cond"] = 100.0
        f["zero"] = 0.0
        글칸[0] = f"🔧 정비했어요 ({비용[0]:,}원)"

    def 입막음(s):
        f = 공장찾기(s)
        if not f:
            return "없는 공장이에요"
        if f["sus"] < 1:
            return "의심받고 있지 않아요"
        비용[0] = 입막음비(f)
        f["sus"] = max(0.0, f["sus"] - 공장_입막음_양)
        글칸[0] = f"🤫 입막음했어요 ({비용[0]:,}원)"

    def 공장철거(s):
        f = 공장찾기(s)
        if not f:
            return "없는 공장이에요"
        s["fac"].remove(f)
        환급 = int(공장종류[f["kind"]]["price"] * 공장_철거환급) + int(f["fund"])
        비용[0] = -환급
        글칸[0] = f"공장을 정리했어요 (+{환급:,}원, 남은 자금 포함)"

    표 = {"buy": 사기, "sell": 팔기, "depart": 출발, "upgrade": 업글, "fbuild": 공장짓기, "fund": 자금, "fix": 정비, "hush": 입막음, "fdemolish": 공장철거}
    if op not in 표:
        return None, "없는 행동이에요", None
    s, 오류, _ = 진행(uid, 지금=지금, 고치기=표[op], 비용칸=비용)
    return s, 오류, 글칸[0]


def 입막음비(f):
    k = 공장종류[f["kind"]]
    return int(k["rate"] * 물건[f["kind"]]["price"] * 공장_입막음비 * min(공장_입막음_양, f["sus"]) / 공장_입막음_양)


def 정비비(f):
    return int(공장종류[f["kind"]]["price"] * 공장_정비비율 * (100 - f["cond"]))


# ---------------------------------------------------------------- 봇 루프
def 전부진행():
    """모든 사람 따라잡기 → [(uid, [기록...])] 새 알림(도착·단속·공장 경고·망함)"""
    with 잠금:
        tools.cursor.execute("SELECT user_id FROM smuggle")
        uids = [r[0] for r in tools.cursor.fetchall()]
    out = []
    for uid in uids:
        try:
            s, 오류, 새것 = 진행(uid, 알림=True, 만들기=False)
            if 새것:
                out.append((uid, 새것))
        except Exception as e:
            print(f"[밀수] {uid} 진행 실패: {e}")
    return out


# ---------------------------------------------------------------- 화면 자료
def 정의자료():
    return {"ports": 항구, "goods": 물건, "ups": {k: {**v, "prices": [업글값(k, l) for l in range(v["max"])]} for k, v in 배업글.items()},
            "factories": 공장종류, "facMax": 공장_최대, "bribe": list(뇌물), "baseCargo": 기본칸, "heatMax": 수배_한계,
            "spread": 사고팔기차, "sellWarn": 판매경고율, "fixRate": 공장_정비비율, "dieH": 공장_망함_시간}


def 화면자료(uid, s):
    t = time.time()
    가격 = 시세표(t)
    경로 = {}
    if not s.get("voy"):
        for p in 항구:
            if p != s["port"]:
                경로[p] = {"min": round(항해분(s, s["port"], p), 1), "risk": round(항구[p]["risk"] + 항구[s["port"]]["risk"] / 2, 3)}
    팔림 = s["sold"].get(str(_한국날(t)), {})
    s = dict(s)
    if s.get("voy"):        # 걸렸는지는 도착할 때까지 비밀
        s["voy"] = {k: v for k, v in s["voy"].items() if k not in ("caught", "fine")}
    return {"s": s, "money": 돈(uid), "now": t, "prices": 가격, "heat": round(수배도(s, t), 1), "cargoCap": 배칸(s), "routes": 경로, "soldToday": 팔림,
            "facCost": {str(f["id"]): {"fix": 정비비(f), "hush": 입막음비(f) if f["sus"] >= 1 else 0} for f in s["fac"]}}


def 단속미리(uid, 출발, 도착, 짐, 뇌물퍼센트):
    s, _ = _읽기(uid)
    s = s or 새상태()
    return 단속확률(s, 출발, 도착, 짐, 뇌물퍼센트)
