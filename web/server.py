"""
우리거래소 — 우리봇v2 주식/채굴 웹사이트

봇과 같은 라즈베리파이에서 돌린다.
봇 폴더의 tools.py 와 bot.db 를 그대로 가져다 쓰므로
웹에서 한 거래와 디스코드에서 한 거래가 완전히 같은 규칙을 따른다.

실행:
    cd web
    uvicorn server:app --host 0.0.0.0 --port 8000
"""

import os
import sys
import time
import secrets
import threading
from datetime import date, datetime, timedelta
from urllib.parse import urlencode
import math
import json
import io
import re
import httpx
from fastapi import FastAPI, Request, HTTPException, Query
from fastapi.responses import RedirectResponse, FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware


# ============================================================
# 설정 — 환경변수 또는 web/.env 에서 읽는다
# ============================================================

def _env파일_읽기():
    경로 = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if not os.path.exists(경로):
        return
    with open(경로, encoding="utf-8") as f:
        for 줄 in f:
            줄 = 줄.strip()
            if not 줄 or 줄.startswith("#") or "=" not in 줄:
                continue
            키, 값 = 줄.split("=", 1)
            os.environ.setdefault(키.strip(), 값.strip().strip('"').strip("'"))


_env파일_읽기()

CLIENT_ID = os.environ.get("DISCORD_CLIENT_ID", "")
CLIENT_SECRET = os.environ.get("DISCORD_CLIENT_SECRET", "")
REDIRECT_URI = os.environ.get("DISCORD_REDIRECT_URI", "http://localhost:8000/callback")
SESSION_SECRET = os.environ.get("SESSION_SECRET", "")
# 비어 있으면 web 폴더의 한 칸 위(봇 폴더)를 쓴다
BOT_DIR = (os.environ.get("BOT_DIR") or "").strip() or os.path.dirname(
    os.path.dirname(os.path.abspath(__file__))
)
HTTPS_ONLY = os.environ.get("HTTPS_ONLY", "0") == "1"

# nginx 등에서 하위 경로(예: /stock)로 서비스할 때 설정한다. 루트면 비워둔다.
BASE_PATH = os.environ.get("BASE_PATH", "").strip().rstrip("/")
if BASE_PATH and not BASE_PATH.startswith("/"):
    BASE_PATH = "/" + BASE_PATH

if not SESSION_SECRET:
    SESSION_SECRET = secrets.token_hex(32)
    print("[경고] SESSION_SECRET 이 없어 임시 값을 씁니다. 서버를 재시작하면 모두 로그아웃됩니다.")

if not CLIENT_ID or not CLIENT_SECRET:
    print("[경고] DISCORD_CLIENT_ID / DISCORD_CLIENT_SECRET 이 없습니다. 로그인이 동작하지 않습니다.")


# ============================================================
# 봇의 tools.py 불러오기
# ============================================================

if not os.path.exists(os.path.join(BOT_DIR, "tools.py")):
    raise SystemExit(
        f"[오류] {BOT_DIR} 에 tools.py 가 없습니다.\n"
        f"       tools.py 가 봇 폴더에 있는지, .env 의 BOT_DIR 이 맞는지 확인하세요."
    )
sys.path.insert(0, BOT_DIR)
import tools  # noqa: E402
import 주식  # noqa: E402  (장 시간·캔들·레버리지·예약 주문·배당·ETF. 주가 계산·체결·청산·지급은 봇 루프가 한다)

# tools 는 연결 하나를 공유하므로 요청이 동시에 DB를 만지지 않게 잠근다
_db락 = threading.Lock()


def db(함수, *인자, **키워드):
    with _db락:
        return 함수(*인자, **키워드)


def _조회(sql, 파라미터=()):
    with _db락:
        tools.cursor.execute(sql, 파라미터)
        return tools.cursor.fetchall()


def _실행(sql, 파라미터=()):
    with _db락:
        tools.cursor.execute(sql, 파라미터)
        tools.conn.commit()


# ============================================================
# 앱
# ============================================================

app = FastAPI(title="우리거래소", docs_url=None, redoc_url=None)
app.add_middleware(
    SessionMiddleware,
    secret_key=SESSION_SECRET,
    session_cookie="uri_session",
    max_age=60 * 60 * 24 * 14,
    same_site="lax",
    https_only=HTTPS_ONLY,
    path=(BASE_PATH or "") + "/",
)

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


def _로그인유저(request: Request):
    user = request.session.get("user")
    if not user:
        raise HTTPException(status_code=401, detail="로그인이 필요합니다.")
    return user


def _쓰기요청_확인(request: Request):
    """다른 사이트에서 몰래 거래를 보내는 것(CSRF)을 막는다."""
    if request.headers.get("x-requested-with") != "uri-web":
        raise HTTPException(status_code=403, detail="잘못된 요청입니다.")


def _점검확인(시스템, uid):
    """꺼져 있으면 막는다. 관리자는 통과."""
    with _db락:
        if tools.시스템켜짐(시스템):
            return
        try:
            import RPG
            if RPG.관리자인가(uid):
                return
        except Exception:
            pass
    이름 = "경제 시스템(주식·채굴)" if 시스템 == "경제" else "RPG"
    raise HTTPException(status_code=503, detail=f"🔧 지금 {이름}이 점검 중이에요. 잠시 후에 다시 시도해주세요.")


def _시스템상태():
    with _db락:
        return {"economy": tools.시스템켜짐("경제"), "rpg": tools.시스템켜짐("RPG")}


_마지막요청 = {}


def _속도제한(user_id, 간격=0.7):
    지금 = time.monotonic()
    if 지금 - _마지막요청.get(user_id, 0) < 간격:
        raise HTTPException(status_code=429, detail="너무 빠르게 요청하고 있습니다.")
    _마지막요청[user_id] = 지금


def _유저등록(user_id, 이름):
    """디스코드로 처음 들어온 사람도 봇 DB에 자리를 만든다."""
    with _db락:
        tools.cursor.execute(
            "INSERT OR IGNORE INTO users (user_id, money) VALUES (?, '0')", (user_id,)
        )
        tools.cursor.execute(
            "UPDATE users SET name = ? WHERE user_id = ? AND (name IS NULL OR name = '익명')",
            (이름, user_id),
        )
        tools.conn.commit()


# ============================================================
# 페이지 / 로그인
# ============================================================

@app.get("/")
def 첫화면():
    # 화면 파일을 고쳤을 때 폰 브라우저가 옛날 것을 붙잡고 있지 않게 한다
    return FileResponse(
        os.path.join(STATIC_DIR, "index.html"),
        headers={"Cache-Control": "no-cache"},
    )


@app.get("/login")
def 로그인(request: Request):
    상태값 = secrets.token_urlsafe(16)
    request.session["oauth_state"] = 상태값
    주소 = "https://discord.com/oauth2/authorize?" + urlencode({
        "client_id": CLIENT_ID,
        "redirect_uri": REDIRECT_URI,
        "response_type": "code",
        "scope": "identify",
        "state": 상태값,
        "prompt": "none",
    })
    return RedirectResponse(주소)


@app.get("/callback")
def 로그인완료(request: Request, code: str = "", state: str = ""):
    if not code or state != request.session.pop("oauth_state", None):
        return RedirectResponse(f"{BASE_PATH}/?error=login")

    try:
        토큰 = httpx.post(
            "https://discord.com/api/oauth2/token",
            data={
                "client_id": CLIENT_ID,
                "client_secret": CLIENT_SECRET,
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": REDIRECT_URI,
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=10,
        )
        토큰.raise_for_status()
        접근토큰 = 토큰.json()["access_token"]

        내정보 = httpx.get(
            "https://discord.com/api/users/@me",
            headers={"Authorization": f"Bearer {접근토큰}"},
            timeout=10,
        )
        내정보.raise_for_status()
        u = 내정보.json()
    except Exception as e:
        print(f"[{datetime.now()}] 디스코드 로그인 실패: {e}")
        return RedirectResponse(f"{BASE_PATH}/?error=login")

    아바타 = (
        f"https://cdn.discordapp.com/avatars/{u['id']}/{u['avatar']}.png?size=64"
        if u.get("avatar")
        else f"https://cdn.discordapp.com/embed/avatars/{(int(u['id']) >> 22) % 6}.png"
    )
    이름 = u.get("global_name") or u.get("username") or "익명"

    request.session["user"] = {"id": u["id"], "name": 이름, "avatar": 아바타}
    _유저등록(u["id"], 이름)
    print(f"[{datetime.now()}] 웹 로그인: {이름} ({u['id']})")
    return RedirectResponse(f"{BASE_PATH}/")


@app.get("/logout")
def 로그아웃(request: Request):
    request.session.clear()
    return RedirectResponse(f"{BASE_PATH}/")


# ============================================================
# 업비트 — 코인 그래프와 등락률을 업비트에서 바로 가져온다
# ============================================================

업비트 = "https://api.upbit.com/v1"
_업비트캐시 = {}          # 키: (종류, 인자) → (저장시각, 값)
_캐시락 = threading.Lock()

# 기간별 캔들: (업비트 캔들 종류, 개수)
_캔들설정 = {"1h": ("minutes/1", 60), "1d": ("minutes/10", 144), "1w": ("minutes/60", 168), "all": ("days", 200)}


def _캐시(키, 유효초, 가져오기):
    지금 = time.monotonic()
    with _캐시락:
        저장 = _업비트캐시.get(키)
        if 저장 and 지금 - 저장[0] < 유효초:
            return 저장[1]
    try:
        값 = 가져오기()
    except Exception as e:
        print(f"[{datetime.now()}] 업비트 조회 실패 {키}: {e}")
        return 저장[1] if 저장 else None      # 실패하면 예전 값이라도 쓴다
    with _캐시락:
        _업비트캐시[키] = (지금, 값)
    return 값


def _업비트캔들(마켓, 구간):
    종류, 개수 = _캔들설정.get(구간, _캔들설정["1d"])

    def 가져오기():
        r = httpx.get(
            f"{업비트}/candles/{종류}",
            params={"market": 마켓, "count": 개수},
            headers={"Accept": "application/json"},
            timeout=5,
        )
        r.raise_for_status()
        # 최신이 먼저 오므로 뒤집는다
        원 = lambda v: int(round(float(v)))       # noqa: E731
        return [
            {"t": c["candle_date_time_kst"], "o": 원(c["opening_price"]), "h": 원(c["high_price"]),
             "l": 원(c["low_price"]), "c": 원(c["trade_price"])}
            for c in reversed(r.json())
        ]

    return _캐시(("캔들", 마켓, 구간), 60, 가져오기)


def _업비트등락률(마켓들):
    """전일 종가 대비 등락률 {마켓: 비율}. 한 번에 모든 코인을 가져온다."""
    if not 마켓들:
        return {}
    키 = ("등락", ",".join(sorted(마켓들)))

    def 가져오기():
        r = httpx.get(
            f"{업비트}/ticker",
            params={"markets": ",".join(sorted(마켓들))},
            headers={"Accept": "application/json"},
            timeout=5,
        )
        r.raise_for_status()
        return {t["market"]: float(t.get("signed_change_rate") or 0) for t in r.json()}

    return _캐시(키, 30, 가져오기) or {}


def _코인마켓맵():
    """{심볼: 업비트 마켓}"""
    return {심볼: 마켓 for 심볼, 마켓 in _조회(
        "SELECT symbol, api_market FROM stocks WHERE is_premium = 2 AND api_market IS NOT NULL"
    )}


# ============================================================
# 조회 API
# ============================================================

@app.get("/api/me")
def 내정보(request: Request):
    user = request.session.get("user")
    if not user:
        return {"loggedIn": False}

    uid = user["id"]
    현금 = db(tools._get_money, uid) or 0
    사토시 = db(tools._사토시잔액, uid)
    return {
        "loggedIn": True,
        "systems": _시스템상태(),
        "id": uid,
        "name": user["name"],
        "avatar": user["avatar"],
        "cash": 현금,
        "satoshi": 사토시,
    }


@app.get("/api/stocks")
def 종목목록():
    심볼들 = [r[0] for r in _조회(
        "SELECT symbol FROM stocks ORDER BY is_premium DESC, CAST(price AS INTEGER) DESC"
    )]
    코인마켓 = _코인마켓맵()
    코인등락 = _업비트등락률(list(코인마켓.values()))
    전일 = db(주식.전일종가들, tools.cursor)
    정지 = db(주식.정지목록, tools.cursor)
    거래량 = db(주식.오늘거래량, tools.cursor)
    배당 = {x["symbol"]: x for x in db(주식.배당표)}
    다음배당 = 주식.다음배당일()
    ETF요약 = {x["symbol"]: x for x in db(주식.요약, tools.cursor)}
    지금 = datetime.now()

    결과 = []
    for 심볼 in 심볼들:
        정보 = db(tools.시장정보, 심볼)
        if not 정보:
            continue
        마켓 = 코인마켓.get(심볼)
        if 마켓 and 마켓 in 코인등락:
            등락 = 코인등락[마켓]
        else:
            이전 = 전일.get(심볼)
            등락 = (정보["price"] - 이전) / 이전 if 이전 else 0
        결과.append({
            "symbol": 심볼,
            "name": 정보["name"],
            "market": 정보["market"],
            "marketName": tools.시장_이름.get(정보["market"], "?"),
            "sector": 정보.get("sector"),
            "price": 정보["price"],
            "change": 등락,
            "changeBasis": "전일 대비",
            "supply": 정보["supply"],
            "remain": 정보["remain"],
            "held": 정보["held"],
            "limit": tools.지분한도(정보),
            "stale": bool(db(tools.코인시세_확인, 정보)) if 정보["market"] == 2 else False,
            **(_제도정보(심볼, 정지, 거래량, 배당, 다음배당, 지금, bool(정보.get("etf"))) if 정보["market"] != 2 else {}),
            "etf": _ETF칸(정보, ETF요약.get(심볼)),
        })
    return 결과


def _ETF칸(정보, 요약):
    e = 정보.get("etf")
    if not e:
        return None
    return {"lev": e["lev"], "levName": 주식.배율이름(e["lev"]), "index": 주식.지수이름(e["rule"]),
            "fee": e["fee"], "desc": e["desc"], "count": (요약 or {}).get("count", 0)}


def _정지글(v):
    return {"kind": v["종류"], "until": v["끝"], "left": v["남은초"], "text": v["글"]} if v else None


def _제도정보(심볼, 정지, 거래량, 배당, 다음배당, 지금, etf=False):
    실적 = None if etf else 주식.다음실적(심볼, 지금)        # ETF 는 실적 발표가 없다
    x = 배당.get(심볼) or {}
    v, 대금 = 거래량.get(심볼, (0, 0))
    return {
        "halt": _정지글(정지.get(심볼)),
        "volume": round(v), "turnover": 대금,
        "dividendYield": x.get("yield", 0), "dividendPerShare": x.get("dps", 0),
        "nextDividend": f"{다음배당:%Y-%m-%d}" if 다음배당 and x.get("yield") else None,
        "nextEarnings": f"{실적:%Y-%m-%d}" if 실적 else None, "earningsToday": bool(실적) and 실적.date() == 지금.date(),
    }


@app.get("/api/etf/{symbol}")
def ETF상세(symbol: str):
    d = db(주식.상세, tools.cursor, symbol.upper())
    if d is None:
        raise HTTPException(404, "ETF 가 아닙니다.")
    d["yield"] = db(주식.배당률, d["symbol"]) or 0
    return d


def _봉(b):
    return {"t": b[0], "o": b[1], "h": b[2], "l": b[3], "c": b[4], "v": round(b[5], 1) if len(b) > 5 and b[5] else 0}


@app.get("/api/stocks/{symbol}/history")
def 가격기록조회(symbol: str, 구간: str = Query("1d", alias="range")):
    """캔들 [{t, o, h, l, c}]. range: 1h(1분봉) 1d(5분봉) 1w(1시간봉) all(일봉). t 는 한국 시각."""
    심볼 = symbol.upper()
    if 구간 not in _캔들설정:
        구간 = "1d"

    # 코인은 업비트의 실제 과거 시세로 그린다
    마켓 = _코인마켓맵().get(심볼)
    if 마켓:
        캔들 = list(_업비트캔들(마켓, 구간) or [])
        정보 = db(tools.시장정보, 심볼)
        if 캔들 and 정보:                      # 마지막 봉은 지금 가격으로 맞춘다
            끝, 가격 = dict(캔들[-1]), 정보["price"]
            끝["c"], 끝["h"], 끝["l"] = 가격, max(끝["h"], 가격), min(끝["l"], 가격)
            캔들[-1] = 끝
        return 캔들

    return [_봉(b) for b in db(주식.캔들조회, tools.cursor, 심볼, 구간)]


@app.get("/api/live")
def 실시간(symbol: str = "", 구간: str = Query("1d", alias="range")):
    """
    화면이 몇 초마다 부르는 가벼운 시세.
    market: 장 상태, prices: {심볼: [현재가, 등락률]}, candle: 보고 있는 종목의 마지막 봉 (코인은 None)
    """
    with _db락:
        tools.cursor.execute("SELECT symbol, price, is_premium, api_market FROM stocks")
        행들 = tools.cursor.fetchall()
        전일 = 주식.전일종가들(tools.cursor)
        봉 = 주식.마지막캔들(tools.cursor, symbol.upper(), 구간 if 구간 in _캔들설정 else "1d") if symbol else None
        정지 = 주식.정지목록(tools.cursor)
    코인등락 = _업비트등락률([m for _, _, 시장, m in 행들 if 시장 == 2 and m])

    가격들 = {}
    코인 = False
    for 심볼, 가격, 시장, 마켓 in 행들:
        가격 = int(float(가격))
        if 시장 == 2:
            등락 = 코인등락.get(마켓, 0)
            코인 = 코인 or 심볼 == symbol.upper()
        else:
            이전 = 전일.get(심볼)
            등락 = (가격 - 이전) / 이전 if 이전 else 0
        가격들[심볼] = [가격, 등락]
    return {"market": 주식.장상태(), "prices": 가격들, "candle": _봉(봉) if 봉 and not 코인 else None,
            "halts": {k: _정지글(v) for k, v in 정지.items()}}


@app.get("/api/stocks/{symbol}/holders")
def 지분조회(symbol: str, request: Request):
    심볼 = symbol
    정보 = db(tools.시장정보, 심볼)
    if not 정보:
        raise HTTPException(404, "없는 종목입니다.")

    행 = _조회(
        "SELECT p.user_id, COALESCE(u.name, '익명'), CAST(p.quantity AS INTEGER) "
        "FROM portfolio p LEFT JOIN users u ON u.user_id = p.user_id "
        "WHERE p.symbol = ? AND CAST(p.quantity AS INTEGER) > 0 "
        "ORDER BY CAST(p.quantity AS INTEGER) DESC",
        (정보["symbol"],),
    )
    내아이디 = (request.session.get("user") or {}).get("id")

    조각 = []
    for uid, 이름, 수량 in 행[:6]:
        조각.append({"label": 이름, "value": 수량, "me": uid == 내아이디})
    기타 = sum(r[2] for r in 행[6:])
    if 기타:
        조각.append({"label": f"그 외 {len(행) - 6}명", "value": 기타, "me": False})
    if 정보["remain"]:
        조각.append({"label": "남은 물량", "value": 정보["remain"], "me": False, "free": True})

    return {
        "symbol": 정보["symbol"],
        "name": 정보["name"],
        "total": 정보["supply"] or sum(r[2] for r in 행),
        "holders": len(행),
        "slices": 조각,
    }


@app.get("/api/portfolio")
def 내포트폴리오(request: Request):
    uid = _로그인유저(request)["id"]
    행 = _조회(
        "SELECT symbol, quantity, buyed_val FROM portfolio "
        "WHERE user_id = ? AND CAST(quantity AS INTEGER) > 0",
        (uid,),
    )
    결과 = []
    for 심볼, 수량, 매입 in 행:
        정보 = db(tools.시장정보, 심볼)
        if not 정보:
            continue
        수량, 매입 = int(float(수량)), int(float(매입 or 0))
        with _db락:
            매도평균, 평가 = tools.청산가치(정보, 수량)   # 지금 전부 팔면 실제로 받는 돈
        결과.append({
            "symbol": 심볼,
            "name": 정보["name"],
            "market": 정보["market"],
            "qty": 수량,
            "avg": 매입 // 수량 if 수량 else 0,
            "price": 정보["price"],
            "sellAvg": 매도평균,
            "value": 평가,
            "profit": 평가 - 매입,
            "rate": (평가 - 매입) / 매입 if 매입 else 0,
        })
    return 결과


@app.get("/api/mining")
def 채굴현황(request: Request):
    uid = _로그인유저(request)["id"]
    with _db락:
        목록 = tools._채굴기_목록()
        보유 = tools._보유장비(uid)
        사토시, 누적, 정전, 누적wh, 미납, 마지막청구 = tools._채굴정보(uid)

    장비 = []
    총해시 = 총와트 = 0
    for 코드, 수량 in 보유.items():
        if 코드 not in 목록:
            continue
        이름, 가격, 해시, 설명, 와트 = 목록[코드]
        총해시 += 해시 * 수량
        총와트 += 와트 * 수량
        장비.append({"code": 코드, "name": 이름, "qty": 수량, "hash": 해시, "watt": 와트})

    상점 = [
        {
            "code": 코드, "name": 이름, "price": 가격, "hash": 해시,
            "watt": 와트, "desc": 설명,
            "dailySat": 해시 * 144,
            "dailyBill": round(와트 / 1000 * 24 * tools.전기요금_kwh),
        }
        for 코드, (이름, 가격, 해시, 설명, 와트) in 목록.items()
    ]

    다음청구 = None
    if 마지막청구:
        다음청구 = (마지막청구 + timedelta(hours=tools.청구_주기_시간)).isoformat(timespec="minutes")

    return {
        "satoshi": 사토시,
        "totalMined": 누적,
        "rigs": 장비,
        "rigCount": sum(보유.values()),
        "rigLimit": tools.최대_채굴기,
        "hashPer10m": 총해시,
        "watt": 총와트,
        "dailyBill": round(총와트 / 1000 * 24 * tools.전기요금_kwh),
        "pendingBill": tools._요금계산(누적wh),
        "unpaid": 미납,
        "blackoutUntil": 정전.isoformat(timespec="minutes") if 정전 else None,
        "nextBill": 다음청구,
        "shop": 상점,
        "refundRate": tools.채굴기_환급률,
    }



@app.get("/api/quote")
def 견적(request: Request, symbol: str, side: str = "buy", qty: str = "1"):
    """실제로 거래하지 않고 예상 체결가를 계산한다."""
    user = request.session.get("user")
    with _db락:
        정보 = tools.시장정보(symbol)
        if not 정보:
            raise HTTPException(404, "없는 종목입니다.")
        코인 = 정보["market"] == 2
        단위 = "sat" if (코인 and side == "buy") else "원"
        if not 코인 and not 주식.장중():
            상태 = 주식.장상태()
            return {"ok": False, "message": f"{상태['text']} · 주식은 장중({상태['hours']})에만 거래할 수 있어요"}
        정지글 = None if 코인 else 주식.거래정지(tools.cursor, 정보["symbol"])
        if 정지글:
            return {"ok": False, "message": 정지글}

        if qty.strip() in tools._전부:
            if not user:
                return {"ok": False, "message": "로그인하면 최대 수량을 계산해드려요."}
            if side == "buy":
                예산 = tools._사토시잔액(user["id"]) if 코인 else (tools._get_money(user["id"]) or 0)
                가능 = None if 코인 else tools.추가매수가능(정보, user["id"])
                개수 = tools._최대매수수량(정보, 예산, 가능)
            else:
                tools.cursor.execute(
                    "SELECT quantity FROM portfolio WHERE user_id = ? AND symbol = ?",
                    (user["id"], 정보["symbol"]),
                )
                행 = tools.cursor.fetchone()
                개수 = int(float(행[0])) if 행 else 0
        else:
            try:
                개수 = int(qty.replace(",", ""))
            except ValueError:
                return {"ok": False, "message": "수량은 숫자로 입력해주세요."}

        if 개수 <= 0:
            return {"ok": False, "message": "거래할 수 있는 수량이 없습니다."}
        if side == "buy" and 정보["remain"] is not None and 개수 > 정보["remain"]:
            return {"ok": False, "message": f"{정보['remain']:,}주만 남아 있습니다."}
        if side == "buy" and user and not 코인:
            가능 = tools.추가매수가능(정보, user["id"])
            if 가능 is not None and 개수 > 가능:
                return {"ok": False, "message": (
                    f"1인 최대 {tools.지분한도(정보):,}주까지라 {가능:,}주만 더 살 수 있어요."
                )}

        체결가, 후, _ = tools._예상체결(정보, 개수, side == "buy")

    원금 = 체결가 * 개수
    수수료 = 0 if (코인 and side == "buy") else int(원금 * tools.거래_수수료)
    거래세 = int(원금 * tools.거래세율(정보)) if side == "sell" else 0
    return {
        "ok": True,
        "qty": 개수,
        "fill": 체결가,
        "total": 원금 + 수수료 if side == "buy" else 원금 - 수수료 - 거래세,
        "fee": 수수료,
        "tax": 거래세,
        "after": 후,
        "unit": 단위,
    }


# ============================================================
# 거래 API
# ============================================================

@app.post("/api/trade")
async def 거래(request: Request):
    _쓰기요청_확인(request)
    uid = _로그인유저(request)["id"]
    _점검확인("경제", uid)
    _속도제한(uid)

    몸 = await request.json()
    심볼 = str(몸.get("symbol", "")).strip()
    방향 = 몸.get("side")
    수량 = str(몸.get("qty", "")).strip()

    if 방향 not in ("buy", "sell") or not 심볼 or not 수량:
        raise HTTPException(400, "종목, 매수/매도, 수량을 모두 정해주세요.")

    함수 = tools.매수실행 if 방향 == "buy" else tools.매도실행
    성공, 결과 = db(함수, uid, 심볼, 수량)
    if not 성공:
        return JSONResponse({"ok": False, "message": 결과}, status_code=400)

    print(f"[{datetime.now()}] 웹 {'매수' if 방향 == 'buy' else '매도'}: {uid} {심볼} {수량}")
    return {"ok": True, "result": 결과}


@app.get("/api/orders")
def 내주문(request: Request):
    uid = _로그인유저(request)["id"]
    with _db락:
        열린 = 주식.주문목록(uid)
        끝난 = 주식.주문목록(uid, 열린것=False, 개수=10)
    return {"open": 열린, "done": 끝난, "max": 주식.주문_최대, "days": 주식.주문_유효일}


@app.post("/api/orders")
async def 주문하기(request: Request):
    _쓰기요청_확인(request)
    uid = _로그인유저(request)["id"]
    _점검확인("경제", uid)
    _속도제한(uid)
    몸 = await request.json()
    if 몸.get("action") == "cancel":
        성공, 결과 = db(주식.주문취소, uid, str(몸.get("id", "")))
    else:
        성공, 결과 = db(주식.주문넣기, uid, str(몸.get("kind", "")), str(몸.get("symbol", "")),
                       str(몸.get("price", "")), str(몸.get("qty", "")), None)
    if not 성공:
        return JSONResponse({"ok": False, "message": 결과}, status_code=400)
    print(f"[{datetime.now()}] 웹 주문 {몸.get('action', 'place')}: {uid} {몸}")
    return {"ok": True, "result": 결과}


@app.get("/api/tax")
def 내세금(request: Request):
    uid = _로그인유저(request)["id"]
    with _db락:
        세금 = tools.세금조회(uid)
        세전, 세 = 주식.예상배당(uid)
        받은 = 주식.내배당(uid, 10)
    다음 = 주식.다음배당일()
    return {**세금, "nextDividend": f"{다음:%Y-%m-%d}" if 다음 else None, "expectedDividend": 세전, "expectedDividendTax": 세,
            "received": [{"date": a, "name": b, "symbol": c, "qty": d, "gross": e, "tax": f} for a, b, c, d, e, f in 받은]}


@app.get("/api/calendar")
def 일정():
    지금 = datetime.now()
    이름들 = dict(_조회(f"SELECT symbol, name FROM stocks WHERE is_premium IN (0, 1) AND {주식.아님}"))
    목록 = 주식.실적일정(list(이름들), 21, 지금)
    다음 = 주식.다음배당일()
    return {
        "earnings": [{"date": f"{d:%Y-%m-%d}", "symbol": s, "name": 이름들[s]} for d, s in 목록],
        "seasons": [list(x) for x in 주식.실적_시즌],
        "nextDividend": f"{다음:%Y-%m-%d}" if 다음 else None,
        "dividendMonths": list(주식.배당월),
        "rules": {"vi": 주식.VI_기준, "viMinutes": 주식.VI_분, "circuit": [list(x) for x in 주식.서킷_단계],
                  "tradeTax": tools.증권거래세, "cgtRate": tools.양도세율, "cgtDeduction": tools.양도세_공제,
                  "dividendTax": tools.배당세율, "fee": tools.거래_수수료},
    }


@app.get("/api/leverage")
def 내레버리지(request: Request):
    uid = _로그인유저(request)["id"]
    with _db락:
        목록 = 주식.목록(uid)
        기록 = 주식.기록(uid, 10)
    키 = ("id", "symbol", "name", "side", "lev", "margin", "price", "move", "value", "profit", "rate", "liq", "opened_at",
         "auto_refill", "added", "refills", "invested")
    return {
        "positions": [{k: p[k] for k in 키} for p in 목록],
        "history": 기록,
        "levels": list(주식.배율들), "fee": 주식.수수료,
        "minMargin": 주식.최소증거금, "maxMargin": 주식.최대증거금, "maxPositions": 주식.최대포지션,
        "loan": {"max": tools.최대_대출금, "rate": tools.대출_이자율, "days": tools.대출_기한_일},
    }


@app.post("/api/leverage/{action}")
async def 레버리지거래(action: str, request: Request):
    _쓰기요청_확인(request)
    uid = _로그인유저(request)["id"]
    _점검확인("경제", uid)
    _속도제한(uid)
    몸 = await request.json()
    if action == "open":
        성공, 결과 = db(주식.열기, uid, str(몸.get("symbol", "")), str(몸.get("side", "")),
                       str(몸.get("lev", "")), str(몸.get("margin", "")).strip(), None, 몸.get("auto") is True)
    elif action == "close":
        성공, 결과 = db(주식.닫기, uid, str(몸.get("id", "")))
    else:
        raise HTTPException(404, "없는 동작입니다.")
    if not 성공:
        return JSONResponse({"ok": False, "message": 결과}, status_code=400)
    print(f"[{datetime.now()}] 웹 레버리지 {action}: {uid} {몸}")
    return {"ok": True, "result": 결과}


@app.post("/api/mining/{action}")
async def 채굴조작(action: str, request: Request):
    동작 = action
    _쓰기요청_확인(request)
    uid = _로그인유저(request)["id"]
    _점검확인("경제", uid)
    _속도제한(uid)
    몸 = await request.json() if (await request.body()) else {}

    if 동작 not in ("buy", "sell", "pay"):
        raise HTTPException(404, "없는 동작입니다.")

    # tools 의 채굴 함수는 결과를 문장으로만 돌려주므로,
    # 실행 전후의 상태를 비교해서 성공 여부를 판단한다.
    with _db락:
        전장비 = sum(tools._보유장비(uid).values())
        전미납 = tools._채굴정보(uid)[4]

        if 동작 == "buy":
            메시지 = tools.채굴기구매(uid, 몸.get("code"), 몸.get("qty") or 1)
            성공 = sum(tools._보유장비(uid).values()) > 전장비
        elif 동작 == "sell":
            메시지 = tools.채굴기판매(uid, 몸.get("code"), 몸.get("qty"))
            성공 = sum(tools._보유장비(uid).values()) < 전장비
        else:
            메시지 = tools.전기납부(uid)
            성공 = tools._채굴정보(uid)[4] < 전미납

    print(f"[{datetime.now()}] 웹 채굴 {동작}: {uid} → {메시지[:60]}")
    return JSONResponse({"ok": 성공, "message": 메시지}, status_code=200 if 성공 else 400)


# ============================================================
# RPG — 봇 폴더의 RPG.py 를 그대로 쓴다
# ============================================================

import RPG  # noqa: E402
RPG.프로그램 = "web"          # 웹에서 시작한 전투는 웹이 다시 켜질 때 되살린다
RPG.전투복원()

@app.get("/rpg")
def RPG화면():
    return FileResponse(os.path.join(STATIC_DIR, "rpg.html"), headers={"Cache-Control": "no-cache"})


def _rpg유저(request):
    u = _로그인유저(request)
    return u["id"]


def _전투정보(b):
    if b is None:
        return None
    c = b._c()          # 로그라이크는 모두 같은 캐릭터로 싸운다
    w = RPG.무기[c["weapon"]]
    탄약 = None
    if w["탄약"]:
        탄약 = {"name": w["탄약"][0], "need": w["탄약"][1], "have": RPG.보유(b.uid, "item", w["탄약"][0])}
    return {
        "floor": b.층, "state": b.상태, "log": b.로그[-10:],
        "title": (RPG.특수제목(b) if b.비밀 in RPG.특수던전 else RPG.비밀공간_제목.get(b.비밀)) if b.비밀 else None,
        "special": _특수전투정보(b, c),
        "zone": None if b.비밀 else {"name": RPG.구역이름(b.층), "desc": RPG.구역[RPG.구역키(b.층)]["설명"]},
        "raid": ({"turn": b.레이드["턴"], "limit": RPG.레이드_턴제한, "score": round(b.레이드["점수"], 1),
                  "practice": b.레이드["연습"]} if b.비밀 == "레이드" else None),
        "raidScore": round(b.레이드점수, 1) if hasattr(b, "레이드점수") else None,
        "hp": None if b.악세효과["숨김"] else b.체력, "maxHp": None if b.악세효과["숨김"] else b.최대체력,
        "danger": b.체력 < b.최대체력 * 0.15,
        "canWindow": b.상태 == "클리어" and b.층 == 50 and not b.비밀,
        "rewardAccessory": getattr(b, "보상악세", None),
        "effects": {(f"독{b.독중첩}중첩" if k == "독" else k): v for k, v in b.효과.items()}, "cooldowns": {k: v for k, v in b.쿨.items() if v},
        "fuel": b.화염충전 if c["weapon"] == "화염방사기" else None,
        "ammo": 탄약,
        "enemies": [
            {"name": e["이름"], "hp": e["hp"], "max": e["최대"], "type": e["종류"],
             "shield": e["방패"], "effects": {k: ("∞" if v > 99 else v) for k, v in e["효과"].items()}, "boss": e["보스"],
             "patterns": e.get("패턴", []), "aiming": e.get("조준", False), "enraged": e.get("광폭", False)}
            for e in b.살아있는적()
        ],
        "items": [
            {"name": n, "qty": q, "desc": RPG.아이템[n]["설명"]}
            for n, d in RPG.아이템.items()
            if d["전투"] and (b.상태 == "전투" or n in RPG.회복아이템) and not b.아이템불가(n)
            and (q := RPG.보유(b.uid, "item", n)) > 0
        ],
        "merchant": [
            {"name": n, "discount": 할인, "price": math.ceil(RPG.아이템[n]["price"] * (1 - 할인))}
            for n, 할인 in b.상인
        ],
        "gold": round(getattr(b, "누적골드", 0) + b.획득골드),
        "snacks": getattr(b, "누적간식", 0),
        "pet": ({"name": b.펫.get("별명", b.펫["이름"]), "emoji": RPG.펫[b.펫["이름"]]["이모지"], "hp": b.펫["hp"], "max": b.펫["최대"],
                 "weapon": b.펫["무기"],
                 "skill": RPG.펫능력문구(b.펫["이름"], b.펫["능력lv"])} if b.펫 else None),
        "kills": b.처치수,
        "combo": ({"count": b.콤보["수"], "bonus": round(b._콤보보너스() * 100)}
                  if b._콤보능력() and getattr(b, "콤보", None) and b.콤보.get("수") else None),
        "overdose": b._과복용문구(),
        "fear": b._공포문구(),
        "admin": b._투약문구(),
        "newAchievements": b.새업적,
        "newLog": list(b.새로그),
    }


def _특수전투정보(b, c):
    """일일 던전·로그라이크·보스 러시 전투 중에만 붙는 정보"""
    if b.비밀 not in RPG.특수던전:
        return None
    d = b.던전
    로그라 = b.비밀 == "로그라이크"
    고를것 = d.get("선택지") or [] if b.상태 == "클리어" else []
    return {
        "mode": b.비밀,
        "result": RPG.특수결과문구(b),
        "next": {"일일": f"{d['단계'] + 1}/{RPG.일일_층수}층으로", "보스러시": "다음 보스"}.get(b.비밀),
        "weapon": c["weapon"] if 로그라 else None,
        "buffs": RPG.강화문구(b) if 로그라 else None,
        "choices": [{"emoji": RPG.로그_강화[k]["이모지"], "name": RPG.로그_강화[k]["이름"], "desc": RPG.로그_강화[k]["설명"]}
                    for k in 고를것],
        "autoRate": b.비밀 == "보스러시",      # 잡을 때 골드를 주는 모드만 자동 효율이 걸린다
    }


def _특수정보(uid):
    목록 = []
    for 모드 in RPG.특수던전:
        s = RPG.특수상태(uid, 모드)
        s["rank"] = [{"rank": i, "name": n, "score": 점수} for i, n, 점수 in s["rank"]]
        s["mine"] = {"rank": s["mine"][0], "score": s["mine"][1]} if s["mine"] else None
        목록.append(s)
    return 목록


def _레이드정보(uid):
    s = RPG.레이드상태(uid)
    s["ends"] = s["ends"].isoformat(timespec="seconds")
    s["hp"], s["max"] = round(s["hp"], 1), round(s["max"], 1)
    s["rank"] = [{"rank": i, "name": n, "score": round(d, 1), "reward": rw} for i, n, d, rw in s["rank"]]
    s["mine"] = {"rank": s["mine"][0], "score": round(s["mine"][1], 1)} if s["mine"] else None
    if s["last"]:
        l = s["last"]
        s["last"] = {"boss": l["boss"], "killed": l["killed"],
                     "top": [{"name": n, "score": round(d, 1)} for n, d, _ in l["top"]],
                     "reward": l["mine"][1] if l["mine"] else None}
    return s


def _진행전투(uid):
    """이 서버에서 진행 중인 전투. 오래 방치됐으면 정리한다."""
    b = RPG.진행중.get(uid)
    if b and b.방치됨():
        b.철수()
        return None
    return b


@app.get("/api/rpg/me")
def RPG내정보(request: Request):
    uid = _rpg유저(request)
    with _db락:
        c = RPG.캐릭터(uid)
        if c is None:
            return {"character": None}
        RPG._기본장비(uid)
        RPG.관리자혜택(uid)
        RPG.conn.commit()
        새업적 = RPG.업적확인(uid)
        c = RPG.캐릭터(uid)
        가진악세 = {a["이름"]: a["장착"] for a in RPG.내악세서리(uid)}
        s = RPG.전투능력(c)
        RPG.cursor.execute(
            "SELECT kind, name, qty, enhance FROM rpg_inventory WHERE user_id = ? AND qty > 0 ORDER BY kind, name",
            (uid,),
        )
        가방 = [{"kind": k, "name": n, "qty": q, "enhance": e} for k, n, q, e in RPG.cursor.fetchall()]
        for x in 가방:
            if x["kind"] == "weapon":
                x["display"] = RPG.무기표시(uid, x["name"])
        RPG.conn.commit()
        b = _진행전투(uid)
        다른곳전투 = b is None and RPG.전투중(uid)
        return {
            "character": {
                "name": c["name"], "level": c["level"], "exp": c["exp"], "expNeed": RPG.필요경험치(c["level"]),
                "stats": {k: c[k] for k in RPG.능력치}, "points": c["points"], "gold": c["gold"],
                "weapon": c["weapon"], "weaponDisplay": RPG.무기표시(uid, c["weapon"]), "armor": c["armor"], "best": c["best"],
            },
            "derived": {"atk": s["공격력"], "weaponDmg": round(s["무기피해"]), "hp": s["최대체력"],
                        "def": s["방어력"], "evade": s["회피"], "crit": s["치명"], "enhance": s["강화"]},
            "statMax": RPG.능력치_최대,
            "inventory": 가방,
            "battle": _전투정보(b),
            "battleElsewhere": 다른곳전투,
            "startFloor": RPG.시작층(uid),
            "autoRate": RPG.자동_효율,
            "enhanceRate": RPG.강화_골드배율,
            "snacks": RPG.간식(uid),
            "petWeapon": RPG.펫무기(uid),
            "accessoryMax": RPG.악세_최대,
            "accessories": [{"name": n, "emoji": d["이모지"], "desc": d["설명"], "hint": d.get("힌트") if n not in 가진악세 else None,
                             "owned": n in 가진악세, "equipped": 가진악세.get(n, False)}
                            for n, d in RPG.악세서리.items() if n not in RPG.황금빛정신],
            "hyper": (lambda h: {"rate": h[0], "until": h[1].isoformat(timespec="milliseconds")} if h[1] else None)(RPG.하이퍼버닝()),
            "pets": _펫정보(uid),
            "stand": _스탠드정보(uid),
            "goldRate": RPG.골드_환율,
            "goldSellRate": RPG.골드_판매환율,
            "cash": RPG._현금(uid),
            "newAchievements": 새업적,
            "admin": RPG.관리자인가(uid),
            "raid": _레이드정보(uid),
            "dungeons": _특수정보(uid),
            "secretRooms": ([{"key": k, "title": RPG.비밀공간_제목.get(k, k)} for k in RPG.비밀공간_바로가기]
                            if RPG.관리자인가(uid) else []),
            "systems": {"economy": tools.시스템켜짐("경제"), "rpg": tools.시스템켜짐("RPG")},
        }


def _펫정보(uid):
    가진 = {p["이름"]: p for p in RPG.내펫들(uid)}
    결과 = []
    for n, d in RPG.펫.items():
        p = 가진.get(n)
        if d.get("숨김") and not p:
            continue
        결과.append({
            "name": n, "nickname": p["별명"] if p else n, "emoji": d["이모지"], "price": d["price"], "desc": d["설명"],
            "owned": p is not None, "equipped": bool(p and p["장착"]),
            "hpLv": p["체력lv"] if p else 0, "skillLv": p["능력lv"] if p else 0,
            "maxHp": RPG.펫최대체력(n, p["체력lv"] if p else 0),
            "skill": RPG.펫능력문구(n, p["능력lv"] if p else 0),
            "hpCost": 10 * ((p["체력lv"] if p else 0) + 1), "skillCost": 10 * ((p["능력lv"] if p else 0) + 1),
        })
    return 결과


def _스탠드정보(uid):
    st = RPG.내스탠드(uid)
    return {
        "hint": RPG.스탠드디스크_힌트,
        "disks": RPG.스탠드디스크수(uid),
        "changeCost": RPG.스탠드_변경비용,
        "stands": [{"no": x["번호"], "name": x["이름"], "level": x["레벨"], "abilities": len(x["능력들"]), "active": x["id"] == (st or {}).get("id")}
                   for x in RPG.내스탠드들(uid)],
        "stand": ({"name": st["이름"], "level": st["레벨"], "exp": st["경험"], "next": st["다음"],
                   "slots": RPG.스탠드능력칸(st["레벨"]), "abilities": [{"name": a["이름"], "desc": RPG.스탠드능력문구(a, st["레벨"])} for a in st["능력들"]]}
                  if st else None),
        "pending": [{"id": r["id"], "kind": r["종류"], "text": r["내용"]} for r in RPG.스탠드요청목록(uid)],
        "recent": [{"id": r["id"], "kind": r["종류"], "status": r["상태"], "note": r["메모"]}
                   for r in RPG.스탠드요청목록(uid, None)[-5:] if r["상태"] != "대기"],
    }


def _친선전정보(d, uid):
    if d is None:
        return None
    if d["status"] != "active" and d["status"] != "done":
        return {"id": d["id"], "status": d["status"]}
    g = d["game"]
    return {
        "id": d["id"], "status": d["status"], "log": g.로그[-10:], "end": g.끝,
        "turn": None if g.끝 else g.지금()["uid"] == uid, "turnName": None if g.끝 else g.지금()["이름"],
        "turnNo": g.턴 + 1, "maxTurn": RPG.친선전_최대턴, "timeLimit": RPG.친선전_턴제한초,
        "winner": None if g.승자 is None else g.승자["이름"], "iWon": bool(g.승자 and g.승자["uid"] == uid),
        "players": [{"name": x["이름"], "hp": x["hp"], "max": x["최대"], "cp": x["전투력"],
                     "adj": round((x["보정"] - 1) * 100), "adjLabel": "체력" if RPG.친선전_모드 == "체력" else "공격·체력", "weapon": x["무기"], "enh": x["강화"],
                     "me": x["uid"] == uid} for x in g.p],
    }


@app.get("/api/rpg/duels")
def RPG친선전목록(request: Request):
    uid = _rpg유저(request)
    with _db락:
        목록 = RPG.내친선전(uid)
        진행 = RPG.친선전찾기(목록["active"]) if 목록["active"] else None
        마지막 = request.query_params.get("last")
        끝난것 = RPG.친선전찾기(int(마지막)) if (마지막 and 마지막.isdigit() and not 진행) else None
        if 끝난것 and uid not in (끝난것["a"], 끝난것["b"]):
            끝난것 = None
        return {
            "incoming": 목록["incoming"], "outgoing": 목록["outgoing"],
            "duel": _친선전정보(진행 or 끝난것, uid),
            "record": {"win": RPG.카운트(uid, "친선전_승"), "lose": RPG.카운트(uid, "친선전_패"), "draw": RPG.카운트(uid, "친선전_무")},
        }


@app.post("/api/rpg/duel/{action}")
async def RPG친선전(action: str, request: Request):
    uid, 몸 = await _rpg요청(request)
    with _db락:
        if action == "challenge":
            상대 = RPG.이름으로찾기(몸.get("name", ""))
            if 상대 is None:
                return _결과(False, "그 이름의 캐릭터가 없어요.")
            성공, r = RPG.친선전신청(uid, 상대)
        elif action == "accept":
            성공, r = RPG.친선전수락(int(몸.get("id", 0)), uid)
        elif action in ("decline", "cancel"):
            성공, r = RPG.친선전거절(int(몸.get("id", 0)), uid)
        elif action == "act":
            성공, r = RPG.친선전행동(int(몸.get("id", 0)), uid, str(몸.get("type", "공격")))
        else:
            raise HTTPException(404, "없는 동작입니다.")
    return _결과(성공, r)


@app.post("/api/rpg/accessory")
async def RPG악세(request: Request):
    uid, 몸 = await _rpg요청(request)
    with _db락:
        성공, r = RPG.악세장착(uid, 몸.get("name") or None, 해제=bool(몸.get("off")))
    return _결과(성공, r)


@app.post("/api/rpg/pet/{action}")
async def RPG펫(action: str, request: Request):
    uid, 몸 = await _rpg요청(request)
    이름 = str(몸.get("name", ""))
    with _db락:
        if action == "buy":
            성공, r = RPG.펫구매(uid, 이름)
        elif action == "equip":
            성공, r = RPG.펫장착(uid, 이름 or None)
        elif action == "upgrade":
            성공, r = RPG.펫강화(uid, 이름, 몸.get("kind", ""))
        elif action == "rename":
            성공, r = RPG.펫이름설정(uid, 이름, str(몸.get("nickname", "")))
        else:
            raise HTTPException(404, "없는 동작입니다.")
    return _결과(성공, r)


@app.post("/api/rpg/stand")
async def RPG스탠드(request: Request):
    """스탠드 요청. kind = create(name, text) / ability(text) / change(text, target=능력 번호, 골드 RPG.스탠드_변경비용)
    / switch(target=스탠드 번호 — 낄 스탠드 바꾸기)"""
    uid, 몸 = await _rpg요청(request)
    with _db락:
        if 몸.get("kind") == "create":
            성공, r = RPG.스탠드요청(uid, "생성", str(몸.get("text", "")), str(몸.get("name", "")))
        elif 몸.get("kind") == "ability":
            성공, r = RPG.스탠드요청(uid, "능력", str(몸.get("text", "")))
        elif 몸.get("kind") == "switch":
            성공, r = RPG.스탠드바꾸기(uid, str(몸.get("target", "")))
            return _결과(성공, {"name": r["이름"]} if 성공 else r)
        elif 몸.get("kind") == "change":
            성공, r = RPG.스탠드요청(uid, "변경", str(몸.get("text", "")), 대상=몸.get("target"))
        else:
            raise HTTPException(404, "없는 동작입니다.")
    return _결과(성공, {"id": r} if 성공 else r)


@app.get("/api/rpg/shop")
def RPG상점(request: Request, cat: str = "무기"):
    uid = _rpg유저(request)
    with _db락:
        결과 = []
        c = RPG.캐릭터(uid)
        if cat in ("무기", "갑옷"):
            표, 종류 = (RPG.무기, "weapon") if cat == "무기" else (RPG.갑옷, "armor")
            착용 = c["weapon"] if 종류 == "weapon" else c["armor"]
            for n, d in 표.items():
                if d.get("숨김") and not RPG.보유(uid, 종류, n):
                    continue
                됨, 이유 = RPG.해금여부(uid, 종류, n)
                결과.append({
                    "name": n, "price": d["price"], "owned": bool(RPG.보유(uid, 종류, n)),
                    "equipped": n == 착용,
                    "locked": not 됨, "reason": 이유,
                    "atk": d.get("atk"), "def": d.get("dfn"),
                    "ammo": d["탄약"][0] if 종류 == "weapon" and d["탄약"] else None,
                    "penalty": d.get("pen"), "resist": d.get("저항"),
                    "desc": d.get("설명", ""),
                    "enhance": RPG.강화수치(uid, n) if 종류 == "weapon" else 0,
                })
        else:
            for n, d in RPG.아이템.items():
                결과.append({"name": n, "price": d["price"], "have": RPG.보유(uid, "item", n),
                             "desc": d["설명"], "combat": d["전투"]})
        return 결과


@app.get("/api/rpg/achievements")
def RPG업적(request: Request):
    uid = _rpg유저(request)
    with _db락:
        새로 = RPG.업적확인(uid)
        진행 = RPG.업적진행(uid)
        return {
            "new": 새로,
            "list": [{"name": n, "desc": d["설명"], "reward": d["보상"], "rewardText": RPG.업적보상문구(n), "done": RPG.업적보유(uid, n),
                      "progress": [{"label": a, "cur": min(b, c), "goal": c} for a, b, c in 진행.get(n, [])]}
                     for n, d in RPG.업적.items()],
        }


async def _rpg요청(request):
    _쓰기요청_확인(request)
    uid = _rpg유저(request)
    _점검확인("RPG", uid)
    _속도제한(uid, 0.35)
    몸 = await request.json() if (await request.body()) else {}
    return uid, 몸


def _결과(성공, 결과):
    if not 성공:
        return JSONResponse({"ok": False, "message": 결과}, status_code=400)
    return {"ok": True, "result": 결과}


@app.post("/api/rpg/create")
async def RPG생성(request: Request):
    uid, 몸 = await _rpg요청(request)
    with _db락:
        성공, r, 첫 = RPG.생성(uid, str(몸.get("name", "")))
    return _결과(성공, {"first": 첫} if 성공 else r)


@app.post("/api/rpg/stat")
async def RPG스탯(request: Request):
    uid, 몸 = await _rpg요청(request)
    with _db락:
        성공, r = RPG.포인트사용(uid, 몸.get("stat"), 몸.get("n", 1))
    return _결과(성공, "ok" if 성공 else r)


@app.post("/api/rpg/gold")
async def RPG골드(request: Request):
    uid, 몸 = await _rpg요청(request)
    with _db락:
        성공, r = RPG.골드환전(uid, "구매" if 몸.get("dir") == "buy" else "판매", 몸.get("qty", 0))
    return _결과(성공, r)


@app.post("/api/rpg/{action}")
async def RPG상점조작(action: str, request: Request):
    if action == "autoenhance":
        uid, 몸 = await _rpg요청(request)
        with _db락:
            if RPG.전투중(uid):
                return _결과(False, "전투 중에는 강화할 수 없습니다.")
            성공, r = RPG.자동강화(uid, str(몸.get("name", "")) or None, 몸.get("target"))
        return _결과(성공, r)
    if action not in ("buy", "sell", "equip", "enhance"):
        raise HTTPException(404, "없는 동작입니다.")
    uid, 몸 = await _rpg요청(request)
    이름 = str(몸.get("name", ""))
    with _db락:
        if action == "buy":
            성공, r = RPG.구매(uid, 이름, 몸.get("qty", 1))
        elif action == "sell":
            try:
                성공, r = RPG.판매(uid, 이름, 몸.get("qty", 1))
            except ValueError:
                성공, r = False, "수량이 올바르지 않습니다."
        elif action == "equip":
            성공, r = RPG.장착(uid, 이름)
        else:
            성공, r = RPG.강화(uid, 이름 or None)
    return _결과(성공, r)


@app.post("/api/rpg/dungeon/{action}")
async def RPG던전(action: str, request: Request):
    uid, 몸 = await _rpg요청(request)
    with _db락:
        b = _진행전투(uid)
        if action == "secret":
            성공, r = RPG.비밀공간바로입장(uid, str(몸.get("room", "")))
            return _결과(성공, _전투정보(r) if 성공 else r)

        if action == "raid":
            if b:
                return _결과(False, "이미 던전에 들어가 있어요. 진행 중인 전투를 마치고 오세요.")
            성공, r = RPG.레이드입장(uid)
            return _결과(성공, _전투정보(r) if 성공 else r)

        if action == "special":
            모드 = str(몸.get("mode", ""))
            if 모드 not in RPG.특수던전:
                return _결과(False, "없는 던전입니다.")
            if b:
                return _결과(False, "이미 던전에 들어가 있어요. 진행 중인 전투를 마치고 오세요.")
            성공, r = RPG.특수입장(uid, 모드)
            return _결과(성공, _전투정보(r) if 성공 else r)

        if action == "start":
            if b or RPG.전투중(uid):
                return _결과(False, "이미 던전에 들어가 있어요. 진행 중인 전투를 마치고 오세요.")
            if "petWeapon" in 몸:
                성공, r = RPG.펫무기설정(uid, 몸.get("petWeapon") or None)
                if not 성공:
                    return _결과(False, r)
            층 = RPG.시작층(uid)
            원하는층 = 몸.get("floor")
            if 원하는층:
                원하는층 = int(원하는층)
                if not (원하는층 % 10 == 1 and 원하는층 <= 층):
                    return _결과(False, f"시작할 수 있는 층은 1층, 11층 … {층}층 이에요.")
                층 = 원하는층
            b = RPG.전투(uid, 층)
            RPG.진행중[uid] = b
            return _결과(True, _전투정보(b))

        if b is None:
            return _결과(False, "진행 중인 전투가 없습니다.")

        if action == "act":
            b.행동(str(몸.get("type", "공격")), 대상=int(몸.get("target", 0) or 0), 아이템이름=몸.get("item"))
        elif action == "next":
            b.다음층()
        elif action == "pick":
            번호 = 몸.get("index")
            if not isinstance(번호, int) or not b.강화선택(번호):
                return _결과(False, "지금은 고를 수 없습니다.")
        elif action == "window":
            if not b.창밖():
                return _결과(False, "지금은 창밖으로 나갈 수 없습니다.")
        elif action == "shout":
            # 디스코드 채팅으로 외치는 것과 같다 (외침_비밀의 대사면 그 비밀공간으로)
            말 = str(몸.get("text", "")).strip()[:200]
            if not 말:
                return _결과(False, "외칠 말을 써 주세요.")
            if not b.외침(말):
                return _결과(False, f"📣 \"{말[:40]}\" … 아무 일도 일어나지 않았다.")
        elif action == "leave":
            b.철수()
            b.기록("🏳️ 던전에서 나왔다")
        elif action == "auto":
            결과 = b.자동행동(풀오토=bool(몸.get("full")))
            정보 = _전투정보(b)
            정보["autoStop"] = 결과[3:] if 결과.startswith("정지:") else None
            b.새업적 = []
            b.새로그 = []
            return _결과(True, 정보)
        elif action == "merchant":
            이름 = str(몸.get("name", ""))
            할인 = dict(b.상인).get(이름)
            if 할인 is None or b.상태 != "클리어":
                return _결과(False, "상인이 파는 물건이 아닙니다.")
            성공, r = RPG.구매(uid, 이름, 1, 할인=할인)
            b.기록(f"🛒 {이름} 구매 ({r['가격']}골드)" if 성공 else f"🛒 {r}")
        else:
            raise HTTPException(404, "없는 동작입니다.")

        정보 = _전투정보(b)
        b.새업적 = []
        b.새로그 = []
        return _결과(True, 정보)


# ============================================================
# TRPG (Cyberpunk 2020)
# ============================================================

import TRPG  # noqa: E402


# ============================================================
# 로켓 게임 (웹 전용) — 진행은 브라우저가 계산하고 서버는 저장만 한다.
# 화폐 SW(스페이스 원). 환전(SW → 봇 돈, 한 방향, 2026-11-29): 바꿀수록 비율이 떨어지는 로그 곡선 —
#   받는 원 = 처음비율 × K × ln((K + 누적 + x) / (K + 누적)), 누적은 `로켓_환전반감초`마다 절반 (그만큼 회복).
#   SW 는 브라우저가 계산해 조작할 수 있으니 저장 때 '증가 허용량'(분당 `로켓_증가분당`, 최대 8시간분)을 넘는 증가는 깎는다.
#   환전하면 그만큼 허용량도 줄어서, 환전 뒤 옛 저장값을 다시 보내 SW 를 되살리는 것도 같은 한도에 걸린다.
# ============================================================

로켓_저장최대 = 200_000          # 저장 JSON 글자 수 한도
로켓_환전처음 = tools.로켓_환전처음   # 원/SW (누적 0일 때) — 환전 곡선 값은 tools.py 에 (봇 !돈·!순위도 씀)
로켓_환전K = tools.로켓_환전K       # 누적이 이만큼이면 비율이 절반
로켓_환전반감초 = tools.로켓_환전반감초   # 누적이 절반으로 줄어드는 시간
로켓_증가분당 = 300_000           # SW 가 늘 수 있는 속도 (2026-12-02 3만 → 30만 — 분당 수익 13.5만인 사람이 계속 깎였음)
로켓_증가최대 = 로켓_증가분당 * 480   # 모아 둘 수 있는 허용량 (8시간분)
로켓_증가제한 = False            # 2026-12-03 관리자 요청으로 끔 — True 면 위 허용량으로 SW 증가를 깎음
# 구매(봇 돈 → SW, 2026-11-30): 1 SW 값 = 처음값 × (1 + 구매누적 / K) — 살수록 비싸지고, 누적은 환전처럼 7일마다 절반.
#   처음값이 환전 최고 비율(1,000원)의 2배라 사서 되파는 이득은 없다. 100만 SW = 30억, 그다음 100만 = 50억.
로켓_구매처음 = 2000             # 원/SW (구매 누적 0일 때)
로켓_구매K = 1_000_000           # 구매 누적이 이만큼이면 1 SW 값이 처음의 2배
로켓_구매최대 = 100_000_000      # 한 번에 살 수 있는 SW

with _db락:
    tools.cursor.execute("CREATE TABLE IF NOT EXISTS rocket_saves (user_id TEXT PRIMARY KEY, data TEXT NOT NULL, updated TEXT)")
    # 관리자가 넣어 주는 설계 — 열린 창이 옛 저장으로 덮어도 저장 때마다 다시 끼워 넣고, 브라우저가 받아서 다시 보내면 지운다
    tools.cursor.execute("CREATE TABLE IF NOT EXISTS rocket_gift_designs (user_id TEXT, name TEXT, data TEXT, PRIMARY KEY (user_id, name))")
    # 관리자가 넣어 준 부품 (2026-12-01) — 저장할 때마다 owned 에 있게 해 줌 (열린 창이 옛 owned 로 덮어도 안 사라짐), 줄은 지우지 않음
    tools.cursor.execute("CREATE TABLE IF NOT EXISTS rocket_gift_parts (user_id TEXT, part TEXT, PRIMARY KEY (user_id, part))")
    tools.cursor.execute("CREATE TABLE IF NOT EXISTS rocket_wallet (user_id TEXT PRIMARY KEY, bucket REAL, bucket_t REAL, "
                         "ex_sum REAL DEFAULT 0, ex_t REAL DEFAULT 0, won_total INTEGER DEFAULT 0, sw_total REAL DEFAULT 0)")
    for 열 in ("buy_sum REAL DEFAULT 0", "buy_t REAL DEFAULT 0", "buy_won INTEGER DEFAULT 0", "buy_sw REAL DEFAULT 0"):
        try:
            tools.cursor.execute(f"ALTER TABLE rocket_wallet ADD COLUMN {열}")
        except Exception:
            pass                                   # 이미 있음
    tools.conn.commit()


def _로켓구매누적(uid):
    """시간이 지나 줄어든 구매 누적. _db락 안에서, _로켓지갑 뒤에 (행이 있어야 함)"""
    tools.cursor.execute("SELECT buy_sum, buy_t FROM rocket_wallet WHERE user_id = ?", (uid,))
    r = tools.cursor.fetchone() or (0, 0)
    return (r[0] or 0) * 0.5 ** (max(0, time.time() - (r[1] or time.time())) / 로켓_환전반감초)


def _로켓구매값(누적, x):
    """x SW 값 (원) — 1 SW 값을 누적에서 누적+x 까지 적분"""
    return math.ceil(로켓_구매처음 * (x + (누적 * x + x * x / 2) / 로켓_구매K))


def _로켓지갑(uid):
    """(허용량, 환전 누적) — 시간이 지난 만큼 채우고 줄인 값. _db락 안에서"""
    지금 = time.time()
    tools.cursor.execute("SELECT bucket, bucket_t, ex_sum, ex_t FROM rocket_wallet WHERE user_id = ?", (uid,))
    r = tools.cursor.fetchone()
    if not r:
        tools.cursor.execute("INSERT INTO rocket_wallet (user_id, bucket, bucket_t, ex_sum, ex_t) VALUES (?, ?, ?, 0, ?)", (uid, 로켓_증가최대, 지금, 지금))
        return 로켓_증가최대, 0.0
    통 = min(로켓_증가최대, (r[0] or 0) + 로켓_증가분당 * max(0, 지금 - (r[1] or 지금)) / 60)
    누적 = (r[2] or 0) * 0.5 ** (max(0, 지금 - (r[3] or 지금)) / 로켓_환전반감초)
    return 통, 누적


def _로켓환전액(누적, x):
    return tools.로켓환전액(누적, x)


def _로켓저장SW(uid):
    tools.cursor.execute("SELECT data FROM rocket_saves WHERE user_id = ?", (uid,))
    r = tools.cursor.fetchone()
    return (json.loads(r[0]) if r else None)


# ============================================================
# 라노벨 (웹) — 목록·읽기·쓰기·EPUB·AI. 저장은 tools 라노벨 칸, 디스코드 포럼 글은 봇이 넣는다.
#   AI 글은 Gemini(`소설_AI모델`), 표지는 Gemini 이미지 → 무료 키에선 막혀 있어(한도 0) Pollinations 로 넘어간다.
#   AI 는 오래 걸려서(nginx 60초 한도) 작업을 만들고 `/api/novel-ai/job/{id}` 로 결과를 물어본다.
# ============================================================
import base64
from urllib.parse import quote
from fastapi.responses import Response

소설_서버 = 100000000000000003                # 라노벨 포럼이 있는 서버 (글 링크용)
소설_AI한도 = {"text": 20, "cover": 8}          # 하루 (관리자는 없음)
소설_AI모델 = ["gemini-3.5-flash", "gemini-3.5-flash-lite"]
소설_이미지모델 = "gemini-3.1-flash-image"
소설_FLUX모델 = "@cf/black-forest-labs/flux-1-schnell"     # .env CF_ACCOUNT_ID·CF_API_TOKEN 있으면
소설_분량 = {"short": 2000, "normal": 4000, "long": 7000}
_소설작업 = {}
_소설작업락 = threading.Lock()
_소설_이미지막힘 = [0.0]
_제미나이 = [None]


def _봇환경(이름):
    """봇 폴더 .env 값 (웹 환경변수에 없으면)"""
    값 = os.environ.get(이름, "")
    if not 값:
        try:
            for 줄 in open(os.path.join(BOT_DIR, ".env"), encoding="utf-8"):
                if 줄.strip().startswith(이름 + "="):
                    값 = 줄.split("=", 1)[1].strip().strip("'\"")
        except OSError:
            pass
    return 값


def _제미나이클라이언트():
    if _제미나이[0] is None:
        from google import genai
        키 = os.environ.get("GEMINI_API_KEY", "")
        if not 키:
            for 줄 in open(os.path.join(BOT_DIR, ".env"), encoding="utf-8"):
                if 줄.strip().startswith("GEMINI_API_KEY"):
                    키 = 줄.split("=", 1)[1].strip().strip("'\"")
        _제미나이[0] = genai.Client(api_key=키)
    return _제미나이[0]


def _소설관리자(uid):
    with _db락:
        try:
            import RPG
            return bool(RPG.관리자인가(uid))
        except Exception:
            return False


def _소설공개(n):
    return {
        "id": n["id"], "title": n["title"], "theme": n["theme"], "tags": n["tags"], "synopsis": n["synopsis"],
        "cover": f"novel/cover/{n['id']}?v={quote(n['cover'])}" if n["cover"] else None,
        "author": n["author_name"] or "익명", "authorId": str(n["author_id"] or ""), "source": n["source"],
        "thread": f"https://discord.com/channels/{소설_서버}/{n['thread_id']}" if n["source"] == "discord" and n["thread_id"] else None,
        "chapters": n.get("chapters", len(n.get("chapterList", []))), "chars": n.get("chars", sum(c["chars"] or 0 for c in n.get("chapterList", []))),
        "views": n["views"] or 0, "updated": n["updated"], "created": n["created"], "hidden": bool(n["hidden"]),
    }


def _소설가져오기(nid):
    with _db락:
        n = tools.소설(nid)
    if not n:
        raise HTTPException(status_code=404, detail="없는 소설이에요.")
    return n


def _소설주인(request, nid, 웹만=False):
    user = _로그인유저(request)
    n = _소설가져오기(nid)
    if str(n["author_id"]) != str(user["id"]) and not _소설관리자(user["id"]):
        raise HTTPException(status_code=403, detail="작가만 고칠 수 있어요.")
    if 웹만 and n["source"] == "discord":
        raise HTTPException(status_code=400, detail="디스코드 포럼 소설은 포럼에서 고쳐요.")
    return user, n


def _소설글(v, 최대):
    return str(v or "").replace("\r", "")[:최대]


def _소설태그(v):
    if isinstance(v, str):
        v = re.split(r"[,，#]", v)
    return [str(t).strip()[:20] for t in (v or []) if str(t).strip()][:15]


@app.get("/novel")
def 소설화면():
    return FileResponse(os.path.join(STATIC_DIR, "novel.html"), headers={"Cache-Control": "no-cache"})


@app.get("/novel/cover/{nid}")
def 소설표지(nid: int):
    n = _소설가져오기(nid)
    if not n["cover"]:
        raise HTTPException(status_code=404, detail="표지 없음")
    p = os.path.join(tools.소설_표지폴더, os.path.basename(n["cover"]))
    if not os.path.exists(p):
        raise HTTPException(status_code=404, detail="표지 없음")
    return FileResponse(p, headers={"Cache-Control": "public, max-age=86400"})


@app.get("/api/novels")
def 소설목록API(request: Request):
    user = request.session.get("user")
    with _db락:
        목록 = tools.소설목록()
    return {"ok": True, "me": ({"id": str(user["id"]), "name": user["name"], "admin": _소설관리자(user["id"])} if user else None),
            "novels": [_소설공개(n) for n in 목록]}


@app.get("/api/novels/{nid}")
def 소설상세API(nid: int, request: Request, full: int = 0):
    n = _소설가져오기(nid)
    user = request.session.get("user")
    if n["hidden"] and not (user and _소설관리자(user["id"])):
        raise HTTPException(status_code=404, detail="없는 소설이에요.")
    d = _소설공개(n)
    d["chapterList"] = [{"idx": c["idx"], "title": c["title"], "chars": c["chars"]} for c in n["chapterList"]]
    d["canEdit"] = bool(user and (str(user["id"]) == str(n["author_id"]) or _소설관리자(user["id"])))
    if full and d["canEdit"]:                 # 편집 화면: 본문까지
        with _db락:
            d["chapterList"] = [{"idx": c["idx"], "title": c["title"], "body": c["body"]} for c in tools.소설(nid, 본문=True)["chapterList"]]
    return {"ok": True, "novel": d}


@app.post("/api/novels/{nid}/view")
def 소설조회수(nid: int, request: Request):
    _쓰기요청_확인(request)
    본 = request.session.get("novel_seen") or []
    if nid not in 본:
        request.session["novel_seen"] = (본 + [nid])[-200:]
        _실행("UPDATE novels SET views = COALESCE(views, 0) + 1 WHERE id = ?", (nid,))
    return {"ok": True}


@app.get("/api/novels/{nid}/chapters/{idx}")
def 소설회차API(nid: int, idx: int):
    n = _소설가져오기(nid)
    if n["hidden"]:
        raise HTTPException(status_code=404, detail="없는 소설이에요.")
    with _db락:
        c = tools.소설회차(nid, idx)
    if not c:
        raise HTTPException(status_code=404, detail="없는 화예요.")
    return {"ok": True, "chapter": c, "title": n["title"], "chapterList": [{"idx": x["idx"], "title": x["title"]} for x in n["chapterList"]]}


@app.get("/api/novels/{nid}/epub")
def 소설epubAPI(nid: int):
    with _db락:
        r = tools.소설epub(nid)
    if not r:
        raise HTTPException(status_code=404, detail="없는 소설이에요.")
    이름, 데이터 = r
    return Response(데이터, media_type="application/epub+zip",
                    headers={"Content-Disposition": f"attachment; filename=\"novel_{nid}.epub\"; filename*=UTF-8''{quote(이름)}"})


@app.post("/api/novels")
async def 소설만들기(request: Request):
    _쓰기요청_확인(request)
    user = _로그인유저(request)
    _속도제한(("novel", user["id"]), 2)
    b = await request.json()
    제목 = _소설글(b.get("title"), tools.소설_제목최대).strip()
    if not 제목:
        raise HTTPException(status_code=400, detail="제목을 적어 주세요.")
    with _db락:
        c = tools.cursor
        c.execute("SELECT COUNT(*) FROM novels WHERE author_id = ? AND source != 'discord'", (str(user["id"]),))
        if c.fetchone()[0] >= 50:
            raise HTTPException(status_code=400, detail="웹 소설은 한 사람당 50권까지예요.")
        지금 = datetime.now().isoformat(timespec="seconds")
        c.execute("INSERT INTO novels (source, author_id, author_name, title, theme, tags, synopsis, created, updated) VALUES ('web', ?, ?, ?, ?, ?, ?, ?, ?)",
                  (str(user["id"]), user["name"], 제목, _소설글(b.get("theme"), 40), json.dumps(_소설태그(b.get("tags")), ensure_ascii=False),
                   _소설글(b.get("synopsis"), 2000), 지금, 지금))
        nid = c.lastrowid
        if b.get("chapters"):
            tools.소설회차교체(nid, [(_소설글(x.get("title"), 100), _소설글(x.get("body"), tools.소설_회차최대)) for x in b["chapters"]])
        tools.conn.commit()
    return {"ok": True, "id": nid}


@app.put("/api/novels/{nid}")
async def 소설고치기(nid: int, request: Request):
    _쓰기요청_확인(request)
    _소설주인(request, nid, 웹만=True)
    b = await request.json()
    제목 = _소설글(b.get("title"), tools.소설_제목최대).strip()
    if not 제목:
        raise HTTPException(status_code=400, detail="제목을 적어 주세요.")
    with _db락:
        tools.cursor.execute("UPDATE novels SET title = ?, theme = ?, tags = ?, synopsis = ?, updated = ? WHERE id = ?",
                             (제목, _소설글(b.get("theme"), 40), json.dumps(_소설태그(b.get("tags")), ensure_ascii=False), _소설글(b.get("synopsis"), 2000),
                              datetime.now().isoformat(timespec="seconds"), nid))
        if isinstance(b.get("chapters"), list):
            tools.소설회차교체(nid, [(_소설글(x.get("title"), 100), _소설글(x.get("body"), tools.소설_회차최대)) for x in b["chapters"]])
        tools.conn.commit()
    return {"ok": True}


@app.delete("/api/novels/{nid}")
def 소설지우기(nid: int, request: Request):
    _쓰기요청_확인(request)
    user, n = _소설주인(request, nid)
    with _db락:
        if n["source"] == "discord":       # 포럼 글은 다시 동기화되니 숨긴다 (관리자만)
            if not _소설관리자(user["id"]):
                raise HTTPException(status_code=400, detail="디스코드 포럼 소설은 포럼 글을 지우면 사라져요.")
            tools.cursor.execute("UPDATE novels SET hidden = 1 - COALESCE(hidden, 0) WHERE id = ?", (nid,))
            tools.conn.commit()
        else:
            tools.소설삭제(nid)
    return {"ok": True}


def _소설표지넣기(nid, 데이터):
    """그림 bytes → 세로 1200px 안 JPEG 로 저장"""
    from PIL import Image
    try:
        im = Image.open(io.BytesIO(데이터))
        im.load()
    except Exception:
        raise HTTPException(status_code=400, detail="그림 파일이 아니에요.")
    im = im.convert("RGB")
    if im.height > 1200:
        im = im.resize((round(im.width * 1200 / im.height), 1200))
    b = io.BytesIO()
    im.save(b, "JPEG", quality=88)
    with _db락:
        return tools.소설표지저장(nid, b.getvalue(), "jpg")


@app.post("/api/novels/{nid}/cover")
async def 소설표지올리기(nid: int, request: Request):
    _쓰기요청_확인(request)
    _소설주인(request, nid)
    b = await request.json()
    s = str(b.get("data") or "")
    if len(s) > 12_000_000:
        raise HTTPException(status_code=413, detail="그림이 너무 커요 (8MB까지).")
    try:
        데이터 = base64.b64decode(s.split(",", 1)[-1])
    except Exception:
        raise HTTPException(status_code=400, detail="그림을 못 읽었어요.")
    _소설표지넣기(nid, 데이터)
    return {"ok": True}


# ---------- AI ----------
def _소설AI시작(user, 종류, 일):
    """한도 확인 후 백그라운드 작업 → 작업 id"""
    uid = str(user["id"])
    with _소설작업락:
        if any(j["user"] == uid and j["status"] == "run" for j in _소설작업.values()):
            raise HTTPException(status_code=429, detail="AI가 아직 다른 걸 쓰는 중이에요.")
    관리자 = _소설관리자(user["id"])
    with _db락:
        if not tools.소설AI사용(uid, 종류, None if 관리자 else 소설_AI한도[종류]):
            raise HTTPException(status_code=429, detail=f"오늘 AI {'글쓰기' if 종류 == 'text' else '표지'}는 {소설_AI한도[종류]}번까지예요.")
    jid = secrets.token_hex(8)
    with _소설작업락:
        for k in [k for k, j in _소설작업.items() if time.time() - j["t"] > 1800]:
            del _소설작업[k]
        _소설작업[jid] = {"user": uid, "status": "run", "t": time.time(), "result": None, "error": None}

    def 실행():
        try:
            결과 = 일()
            with _소설작업락:
                _소설작업[jid].update(status="done", result=결과)
        except HTTPException as e:
            with _소설작업락:
                _소설작업[jid].update(status="error", error=e.detail)
        except Exception as e:
            print(f"[{datetime.now()}] 라노벨 AI 실패: {e!r}")
            with _소설작업락:
                _소설작업[jid].update(status="error", error="AI가 지금 바빠요. 잠시 뒤 다시 해 주세요.")
    threading.Thread(target=실행, daemon=True).start()
    return jid


@app.get("/api/novel-ai/job/{jid}")
def 소설AI결과(jid: str, request: Request):
    user = _로그인유저(request)
    with _소설작업락:
        j = _소설작업.get(jid)
        if not j or j["user"] != str(user["id"]):
            raise HTTPException(status_code=404, detail="없는 작업이에요.")
        return {"ok": True, "status": j["status"], "result": j["result"], "error": j["error"]}


_소설_AI지시 = ("너는 한국어 라이트노벨 작가다. 생생한 장면 묘사와 대사, 짧은 문단, 라이트노벨 특유의 경쾌한 문체로 쓴다. "
             "15세 이용가 수위를 지키고(노골적 성묘사·과도한 잔혹 묘사 금지), 실존 인물을 비방하지 않는다. 결과는 요청한 JSON 으로만 답한다.")


def _소설AI글(내용, 분량):
    from google.genai import types
    설정 = types.GenerateContentConfig(system_instruction=_소설_AI지시, response_mime_type="application/json",
                                     max_output_tokens=min(30000, 분량 * 3), temperature=1.0)
    마지막 = None
    for 모델 in 소설_AI모델:
        for 번 in range(2):
            try:
                r = _제미나이클라이언트().models.generate_content(model=모델, contents=내용, config=설정)
                return json.loads(r.text)
            except Exception as e:
                마지막 = e
                time.sleep(3 + 5 * 번)
    raise 마지막


@app.post("/api/novel-ai/draft")
async def 소설AI처음(request: Request):
    _쓰기요청_확인(request)
    user = _로그인유저(request)
    b = await request.json()
    아이디어 = _소설글(b.get("premise"), 2000).strip()
    if not 아이디어:
        raise HTTPException(status_code=400, detail="어떤 이야기인지 적어 주세요.")
    분량 = 소설_분량.get(b.get("length"), 4000)
    주제, 태그 = _소설글(b.get("theme"), 40), ", ".join(_소설태그(b.get("tags")))

    def 일():
        d = _소설AI글(f"새 라이트노벨을 시작한다.\n아이디어: {아이디어}\n" + (f"주제/장르: {주제}\n" if 주제 else "") + (f"태그: {태그}\n" if 태그 else "")
                     + f"1화 본문은 약 {분량}자. JSON: {{\"title\": 작품 제목(20자 이내), \"theme\": 장르(10자 이내), \"tags\": [태그 3~6개], "
                       "\"synopsis\": 소개 2~4문장, \"chapterTitle\": 1화 제목(번호 없이), \"body\": 1화 본문(문단은 빈 줄로 구분)}", 분량)
        return {k: d.get(k) for k in ("title", "theme", "tags", "synopsis", "chapterTitle", "body")}
    return {"ok": True, "job": _소설AI시작(user, "text", 일)}


@app.post("/api/novel-ai/next")
async def 소설AI이어쓰기(request: Request):
    _쓰기요청_확인(request)
    user = _로그인유저(request)
    b = await request.json()
    분량 = 소설_분량.get(b.get("length"), 4000)
    앞글 = _소설글(b.get("previous"), 200000)[-14000:]
    지시 = _소설글(b.get("direction"), 1500).strip()
    머리 = (f"작품 제목: {_소설글(b.get('title'), 60)}\n주제: {_소설글(b.get('theme'), 40)}\n태그: {', '.join(_소설태그(b.get('tags')))}\n"
          f"소개: {_소설글(b.get('synopsis'), 2000)}\n")
    n화 = int(b.get("chapterNo") or 1)

    def 일():
        d = _소설AI글(머리 + (f"\n지금까지 내용(끝부분):\n{앞글}\n" if 앞글 else "") + f"\n이어서 {n화}화를 써라. 약 {분량}자."
                     + (f"\n작가의 요청: {지시}" if 지시 else "") + "\nJSON: {\"chapterTitle\": 이번 화 제목(번호 없이), \"body\": 본문(문단은 빈 줄로 구분)}", 분량)
        return {"chapterTitle": d.get("chapterTitle"), "body": d.get("body")}
    return {"ok": True, "job": _소설AI시작(user, "text", 일)}


def _소설표지_클라우드플레어(영어):
    """Cloudflare Workers AI FLUX.1 schnell (무료 하루 1만 뉴런 ≈ 표지 180장). 정사각형만 나와서 가운데를 2:3 으로 자른다"""
    계정, 토큰 = _봇환경("CF_ACCOUNT_ID"), _봇환경("CF_API_TOKEN")
    if not (계정 and 토큰):
        return None
    r = httpx.post(f"https://api.cloudflare.com/client/v4/accounts/{계정}/ai/run/{소설_FLUX모델}", headers={"Authorization": f"Bearer {토큰}"},
                   json={"prompt": 영어[:2000], "steps": 8}, timeout=90)
    j = r.json()
    if not j.get("success"):
        raise RuntimeError(f"Cloudflare {r.status_code} {j.get('errors')}")
    from PIL import Image
    im = Image.open(io.BytesIO(base64.b64decode(j["result"]["image"]))).convert("RGB")
    w, h = im.size
    cw = min(w, round(h * 2 / 3))
    b = io.BytesIO()
    im.crop(((w - cw) // 2, 0, (w - cw) // 2 + cw, h)).save(b, "JPEG", quality=90)
    return b.getvalue()


def _소설표지그림(영어):
    """표지 그림 bytes — Gemini 이미지(무료 키는 막힘, 한 시간 쉼) → Cloudflare FLUX → Pollinations"""
    if time.time() > _소설_이미지막힘[0]:
        try:
            from google.genai import types
            r = _제미나이클라이언트().models.generate_content(model=소설_이미지모델, contents=영어, config=types.GenerateContentConfig(
                response_modalities=["IMAGE"], image_config=types.ImageConfig(aspect_ratio="2:3")))
            for p in r.candidates[0].content.parts:
                if p.inline_data and p.inline_data.data:
                    return p.inline_data.data
        except Exception as e:
            print(f"[{datetime.now()}] 라노벨 표지: Gemini 이미지 실패 → Cloudflare·Pollinations ({str(e)[:80]})")
            _소설_이미지막힘[0] = time.time() + 3600
    try:
        그림 = _소설표지_클라우드플레어(영어)
        if 그림:
            return 그림
    except Exception as e:
        print(f"[{datetime.now()}] 라노벨 표지: Cloudflare 실패 → Pollinations ({str(e)[:120]})")
    r = httpx.get(f"https://image.pollinations.ai/prompt/{quote(영어)}", params={"width": 768, "height": 1152, "nologo": "true", "seed": secrets.randbelow(10**9)},
                  timeout=120, follow_redirects=True)
    r.raise_for_status()
    if not r.headers.get("content-type", "").startswith("image/"):
        raise HTTPException(status_code=502, detail="그림 서비스가 그림을 안 줬어요.")
    return r.content


@app.post("/api/novels/{nid}/cover-ai")
async def 소설AI표지(nid: int, request: Request):
    _쓰기요청_확인(request)
    user, n = _소설주인(request, nid)
    b = await request.json()
    추가 = _소설글(b.get("extra"), 500)

    def 일():
        from google.genai import types
        글 = (f"제목: {n['title']}\n주제: {n['theme']}\n태그: {', '.join(n['tags'])}\n소개: {(n['synopsis'] or '')[:800]}\n" + (f"작가 요청: {추가}\n" if 추가 else ""))
        영어 = ("Anime key visual illustration, tall portrait framing with the main character centered, fantasy light novel heroine, "
              "dramatic lighting, detailed background, clean image without any text, letters, logo, title or watermark")
        for 모델 in 소설_AI모델[::-1]:
            try:
                r = _제미나이클라이언트().models.generate_content(model=모델, contents=글 + "\n위 라이트노벨의 표지 그림을 그릴 영어 프롬프트를 60단어 이내로 한 문단만 써라. "
                    "인물·배경·분위기·구도를 구체적으로, 'Anime key visual illustration, tall portrait framing with the main character centered' 로 시작하고 "
                    "'clean image without any text, letters, logo, title or watermark' 로 끝내라. 'cover'·'book'·'title' 같은 낱말은 쓰지 마라(글자를 그려 넣음).",
                    config=types.GenerateContentConfig(max_output_tokens=400))
                영어 = (r.text or "").strip()[:900] or 영어
                break
            except Exception:
                time.sleep(2)
        _소설표지넣기(nid, _소설표지그림(영어))
        return {"cover": f"novel/cover/{nid}?v={int(time.time())}"}
    return {"ok": True, "job": _소설AI시작(user, "cover", 일)}


@app.get("/rocket")
def 로켓화면():
    return FileResponse(os.path.join(STATIC_DIR, "rocket.html"), headers={"Cache-Control": "no-cache"})


@app.get("/api/rocket/save")
def 로켓불러오기(request: Request):
    user = request.session.get("user")
    if not user:
        return {"ok": True, "loggedIn": False, "data": None}
    행 = _조회("SELECT data FROM rocket_saves WHERE user_id = ?", (str(user["id"]),))
    return {"ok": True, "loggedIn": True, "name": user["name"], "data": json.loads(행[0][0]) if 행 else None,
            "season": _시즌()}


def _시즌():
    """일순(일순.py)마다 +1 — 로켓 브라우저가 일순 전에 열어 둔 창·localStorage 의 옛 저장을 다시 올리지 못하게"""
    행 = _조회("SELECT value FROM bot_settings WHERE key = 'season'")
    try:
        return int(행[0][0]) if 행 else 0
    except (TypeError, ValueError):
        return 0


@app.post("/api/rocket/save")
async def 로켓저장(request: Request):
    _쓰기요청_확인(request)
    uid = str(_로그인유저(request)["id"])
    _속도제한(("rocket", uid), 1.5)
    원 = (await request.body()).decode("utf-8", "replace")
    if len(원) > 로켓_저장최대:
        raise HTTPException(status_code=413, detail="저장 데이터가 너무 커요.")
    try:
        몸 = json.loads(원)
        data = 몸["data"]
        if not isinstance(data, dict):
            raise ValueError
    except Exception:
        raise HTTPException(status_code=400, detail="잘못된 저장 데이터예요.")
    if int(몸.get("season") or 0) != _시즌():
        raise HTTPException(status_code=409, detail="season")       # 일순 전 저장 — 브라우저가 새로고침
    try:
        새 = float(data.get("sw", 0))
        if not math.isfinite(새):
            raise ValueError
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="잘못된 SW 값이에요.")
    깎음 = False
    with _db락:
        예전 = _로켓저장SW(uid)
        옛 = float((예전 or {}).get("sw", 500) or 0)
        통, _ = _로켓지갑(uid)
        늘음 = 새 - 옛
        if 로켓_증가제한 and 늘음 > 통:          # 정상 플레이로는 불가능한 속도 → 허용량까지만
            새, 통, 깎음 = 옛 + 통, 0, True
        elif 늘음 > 0:
            통 -= 늘음
        data["sw"] = 새
        받은설계 = {}
        tools.cursor.execute("SELECT name, data FROM rocket_gift_designs WHERE user_id = ?", (uid,))
        for 이름, 설계 in tools.cursor.fetchall():
            if not isinstance(data.get("designs"), dict):
                data["designs"] = {}
            if 이름 in data["designs"]:              # 브라우저가 받아 갔음
                tools.cursor.execute("DELETE FROM rocket_gift_designs WHERE user_id = ? AND name = ?", (uid, 이름))
            else:
                data["designs"][이름] = 받은설계[이름] = json.loads(설계)
        받은부품 = []
        tools.cursor.execute("SELECT part FROM rocket_gift_parts WHERE user_id = ?", (uid,))
        for (부품,) in tools.cursor.fetchall():
            if not isinstance(data.get("owned"), list):
                data["owned"] = []
            if 부품 not in data["owned"]:
                data["owned"].append(부품)
                받은부품.append(부품)
        # 남이 낸 행성 이용료 (rocket_credits) — 저장할 때 SW 에 더하고 지움, 브라우저도 그만큼 더함
        tools.cursor.execute("SELECT id, amount, why FROM rocket_credits WHERE user_id = ?", (uid,))
        받을돈 = tools.cursor.fetchall()
        if 받을돈:
            새 += sum(r[1] for r in 받을돈)
            data["sw"] = 새
            tools.cursor.execute(f"DELETE FROM rocket_credits WHERE id IN ({','.join('?' * len(받을돈))})", [r[0] for r in 받을돈])
        tools.cursor.execute("UPDATE rocket_wallet SET bucket = ?, bucket_t = ? WHERE user_id = ?", (통, time.time(), uid))
        tools.cursor.execute("INSERT INTO rocket_saves (user_id, data, updated) VALUES (?, ?, ?) "
                             "ON CONFLICT(user_id) DO UPDATE SET data = excluded.data, updated = excluded.updated",
                             (uid, json.dumps(data, ensure_ascii=False), datetime.now().isoformat(timespec="seconds")))
        tools.conn.commit()
    if 깎음:
        print(f"[{datetime.now()}] 로켓 SW 증가 깎음 {uid}: {옛:.0f} → 요청 {float(몸['data'].get('sw', 0)):.0f} → {새:.0f}")
    return {"ok": True, "sw": 새, "clamped": 깎음, "designsAdded": 받은설계, "partsAdded": 받은부품,
            "credits": [{"amount": r[1], "why": r[2]} for r in 받을돈]}


@app.get("/api/rocket/exchange")
def 로켓환전정보(request: Request):
    user = request.session.get("user")
    if not user:
        return {"ok": True, "loggedIn": False}
    uid = str(user["id"])
    with _db락:
        d = _로켓저장SW(uid)
        _, 누적 = _로켓지갑(uid)
        tools.conn.commit()
        tools.cursor.execute("SELECT won_total, sw_total FROM rocket_wallet WHERE user_id = ?", (uid,))
        합 = tools.cursor.fetchone() or (0, 0)
    return {"ok": True, "loggedIn": True, "sw": float((d or {}).get("sw", 0) or 0), "spent": 누적,
            "rate": 로켓_환전처음 * 로켓_환전K / (로켓_환전K + 누적), "r0": 로켓_환전처음, "K": 로켓_환전K,
            "halfDays": 로켓_환전반감초 / 86400, "wonTotal": 합[0] or 0, "swTotal": 합[1] or 0}


@app.post("/api/rocket/exchange")
async def 로켓환전(request: Request):
    _쓰기요청_확인(request)
    uid = str(_로그인유저(request)["id"])
    _속도제한(("rocket-ex", uid), 2)
    if RPG.환전_막기:
        raise HTTPException(status_code=403, detail=RPG.환전_막힘문구)
    b = await request.json()
    try:
        x = int(b.get("sw"))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="바꿀 SW 를 적어 주세요.")
    if x < 1:
        raise HTTPException(status_code=400, detail="1 SW 이상 바꿀 수 있어요.")
    with _db락:
        d = _로켓저장SW(uid)
        있음 = float((d or {}).get("sw", 0) or 0)
        if not d or x > 있음:
            raise HTTPException(status_code=400, detail=f"SW 가 모자라요 (저장된 SW {int(있음):,}).")
        통, 누적 = _로켓지갑(uid)
        원 = _로켓환전액(누적, x)
        if 원 < 1:
            raise HTTPException(status_code=400, detail="너무 적어서 바꿀 돈이 0원이에요.")
        d["sw"] = 있음 - x
        tools.cursor.execute("UPDATE rocket_saves SET data = ?, updated = ? WHERE user_id = ?",
                             (json.dumps(d, ensure_ascii=False), datetime.now().isoformat(timespec="seconds"), uid))
        tools.cursor.execute("UPDATE rocket_wallet SET bucket = ?, bucket_t = ?, ex_sum = ?, ex_t = ?, won_total = COALESCE(won_total, 0) + ?, "
                             "sw_total = COALESCE(sw_total, 0) + ? WHERE user_id = ?", (max(0, 통 - x), time.time(), 누적 + x, time.time(), 원, x, uid))
        if not tools.돈변경(uid, 원, 커밋=False):
            tools.conn.rollback()
            raise HTTPException(status_code=400, detail="봇 계정을 못 찾았어요. 디스코드에서 봇을 한 번 써 주세요.")
        tools.conn.commit()
        돈 = tools._get_money(uid)
    print(f"[{datetime.now()}] 로켓 환전 {uid}: {x:,} SW → {원:,}원 (누적 {누적:,.0f} → {누적 + x:,.0f})")
    return {"ok": True, "won": 원, "sw": d["sw"], "spent": 누적 + x, "rate": 로켓_환전처음 * 로켓_환전K / (로켓_환전K + 누적 + x), "money": 돈}


@app.get("/api/rocket/buy")
def 로켓구매정보(request: Request):
    user = request.session.get("user")
    if not user:
        return {"ok": True, "loggedIn": False}
    uid = str(user["id"])
    with _db락:
        d = _로켓저장SW(uid)
        _로켓지갑(uid)
        누적 = _로켓구매누적(uid)
        tools.conn.commit()
        tools.cursor.execute("SELECT buy_won, buy_sw FROM rocket_wallet WHERE user_id = ?", (uid,))
        합 = tools.cursor.fetchone() or (0, 0)
        돈 = tools._get_money(uid)
    return {"ok": True, "loggedIn": True, "sw": float((d or {}).get("sw", 0) or 0), "money": 돈, "bought": 누적,
            "price": 로켓_구매처음 * (1 + 누적 / 로켓_구매K), "p0": 로켓_구매처음, "K": 로켓_구매K, "max": 로켓_구매최대,
            "halfDays": 로켓_환전반감초 / 86400, "wonTotal": 합[0] or 0, "swTotal": 합[1] or 0}


@app.post("/api/rocket/buy")
async def 로켓구매(request: Request):
    _쓰기요청_확인(request)
    uid = str(_로그인유저(request)["id"])
    _속도제한(("rocket-buy", uid), 2)
    if RPG.환전_막기:
        raise HTTPException(status_code=403, detail=RPG.환전_막힘문구)
    b = await request.json()
    try:
        x = int(b.get("sw"))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="살 SW 를 적어 주세요.")
    if not 1 <= x <= 로켓_구매최대:
        raise HTTPException(status_code=400, detail=f"1 ~ {로켓_구매최대:,} SW 까지 살 수 있어요.")
    with _db락:
        d = _로켓저장SW(uid)
        if not d:
            raise HTTPException(status_code=400, detail="로켓 저장이 없어요. 로그인한 채로 한 번 플레이해 주세요.")
        _로켓지갑(uid)
        누적 = _로켓구매누적(uid)
        값 = _로켓구매값(누적, x)
        if not tools.돈변경(uid, -값, 커밋=False):        # 차감 먼저 (모자라면 돈변경이 롤백)
            돈 = tools._get_money(uid)
            raise HTTPException(status_code=400, detail=f"돈이 모자라요 ({값:,}원 필요, 잔고 {돈 or 0:,}원)." if 돈 is not None
                                else "봇 계정을 못 찾았어요. 디스코드에서 봇을 한 번 써 주세요.")
        d["sw"] = float(d.get("sw", 0) or 0) + x
        tools.cursor.execute("UPDATE rocket_saves SET data = ?, updated = ? WHERE user_id = ?",
                             (json.dumps(d, ensure_ascii=False), datetime.now().isoformat(timespec="seconds"), uid))
        tools.cursor.execute("UPDATE rocket_wallet SET buy_sum = ?, buy_t = ?, buy_won = COALESCE(buy_won, 0) + ?, "
                             "buy_sw = COALESCE(buy_sw, 0) + ? WHERE user_id = ?", (누적 + x, time.time(), 값, x, uid))
        tools.conn.commit()
        돈 = tools._get_money(uid)
    print(f"[{datetime.now()}] 로켓 SW 구매 {uid}: {값:,}원 → {x:,} SW (누적 {누적:,.0f} → {누적 + x:,.0f})")
    return {"ok": True, "won": 값, "sw": d["sw"], "bought": 누적 + x, "price": 로켓_구매처음 * (1 + (누적 + x) / 로켓_구매K), "money": 돈}


# ── 로켓 순위·설계 공유 (2026-12-01) ──
#   순위는 저장 JSON 에서 뽑는다 (SW 처럼 클라이언트 계산이라 조작은 막지 못함 — 재미용). 이름은 users.name.
#   공유 설계는 짧은 코드(6자)로 — 아무나(로그인 안 해도) 코드로 받아 볼 수 있고, 최근 공유 목록도 공개.
로켓_순위캐시초 = 30
로켓_공유최대 = 50                # 1인 공유 설계 수 (넘으면 오래된 것부터 지움)
로켓_공유부품최대 = 800
로켓_공유글자 = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_로켓순위 = {"t": 0, "rows": None}

with _db락:
    tools.cursor.execute("CREATE TABLE IF NOT EXISTS rocket_shared (code TEXT PRIMARY KEY, user_id TEXT, name TEXT, data TEXT, "
                         "created TEXT, uses INTEGER DEFAULT 0)")
    tools.conn.commit()


def _로켓순위행들():
    if _로켓순위["rows"] is not None and time.time() - _로켓순위["t"] < 로켓_순위캐시초:
        return _로켓순위["rows"]
    rows = []
    for uid, 이름, 원 in _조회("SELECT r.user_id, COALESCE(u.name, '익명'), r.data FROM rocket_saves r "
                              "LEFT JOIN users u ON u.user_id = r.user_id"):
        try:
            d = json.loads(원)
            rec = d.get("rec") if isinstance(d.get("rec"), dict) else {}
            miles = d.get("miles") if isinstance(d.get("miles"), dict) else {}
            con = d.get("contracts") if isinstance(d.get("contracts"), dict) else {}
            숫자 = lambda v: float(v) if isinstance(v, (int, float)) and math.isfinite(v) else 0.0
            rows.append({"uid": uid, "name": 이름,
                         "miles": len(miles), "land": sum(1 for k in miles if str(k).startswith("land_")),
                         "v": 숫자(rec.get("v")), "ly": 숫자(rec.get("ly")), "alt": 숫자(d.get("best")),
                         "earned": 숫자(rec.get("earned")), "inc": 숫자(rec.get("inc")),
                         "flights": 숫자(d.get("flights")), "contracts": 숫자(con.get("done")),
                         "stations": len(d.get("stations") or []) if isinstance(d.get("stations"), list) else 0,
                         "bases": len(d.get("bases") or []) if isinstance(d.get("bases"), list) else 0,
                         "terra": len(d.get("terra") or {}) if isinstance(d.get("terra"), dict) else 0})
        except Exception:
            continue
    소유 = dict(_조회("SELECT owner, COUNT(*) FROM rocket_planets GROUP BY owner"))
    for r in rows:
        r["planets"] = 소유.get(r["uid"], 0)
    _로켓순위.update(t=time.time(), rows=rows)
    return rows


@app.get("/api/rocket/rank")
def 로켓순위(request: Request):
    내 = str((request.session.get("user") or {}).get("id", ""))
    return {"ok": True, "rows": [{**{k: v for k, v in r.items() if k != "uid"}, "me": r["uid"] == 내} for r in _로켓순위행들()]}


def _로켓설계정리(d):
    """공유 설계 검사·정리 → {parts, crew?, keyMode?}. 이상하면 ValueError"""
    if not isinstance(d, dict) or not isinstance(d.get("parts"), list) or not 1 <= len(d["parts"]) <= 로켓_공유부품최대:
        raise ValueError
    부품 = []
    for p in d["parts"]:
        if not isinstance(p, dict) or not re.fullmatch(r"[a-z0-9]{1,12}", str(p.get("id", ""))):
            raise ValueError
        x, y = float(p.get("x")), float(p.get("y"))
        if not (math.isfinite(x) and math.isfinite(y) and -200 <= x <= 200 and -200 <= y <= 200):
            raise ValueError
        q = {"id": p["id"], "x": round(x, 3), "y": round(y, 3)}
        if isinstance(p.get("key"), int) and 1 <= p["key"] <= 9:
            q["key"] = p["key"]
        부품.append(q)
    r = {"parts": 부품}
    if isinstance(d.get("crew"), int) and 0 <= d["crew"] <= 500:
        r["crew"] = d["crew"]
    if isinstance(d.get("keyMode"), dict):
        r["keyMode"] = {k: "on" for k, v in d["keyMode"].items() if v == "on" and k in list("123456789")}
    return r


@app.post("/api/rocket/share")
async def 로켓공유(request: Request):
    _쓰기요청_확인(request)
    uid = str(_로그인유저(request)["id"])
    _속도제한(("rocket-share", uid), 3)
    원 = (await request.body()).decode("utf-8", "replace")
    if len(원) > 100_000:
        raise HTTPException(status_code=413, detail="설계가 너무 커요.")
    try:
        b = json.loads(원)
        설계 = _로켓설계정리(b.get("data"))
    except Exception:
        raise HTTPException(status_code=400, detail="잘못된 설계예요.")
    이름 = re.sub(r"[\x00-\x1f]", "", str(b.get("name") or "이름 없는 로켓")).strip()[:30] or "이름 없는 로켓"
    글 = json.dumps(설계, ensure_ascii=False, sort_keys=True)
    with _db락:
        tools.cursor.execute("SELECT code FROM rocket_shared WHERE user_id = ? AND data = ?", (uid, 글))
        r = tools.cursor.fetchone()
        if r:                                              # 같은 설계는 같은 코드 (이름만 새로)
            tools.cursor.execute("UPDATE rocket_shared SET name = ? WHERE code = ?", (이름, r[0]))
            tools.conn.commit()
            return {"ok": True, "code": r[0]}
        for _ in range(20):
            코드 = "".join(secrets.choice(로켓_공유글자) for _ in range(6))
            tools.cursor.execute("SELECT 1 FROM rocket_shared WHERE code = ?", (코드,))
            if not tools.cursor.fetchone():
                break
        tools.cursor.execute("INSERT INTO rocket_shared (code, user_id, name, data, created, uses) VALUES (?, ?, ?, ?, ?, 0)",
                             (코드, uid, 이름, 글, datetime.now().isoformat(timespec="seconds")))
        tools.cursor.execute("DELETE FROM rocket_shared WHERE user_id = ? AND code NOT IN "
                             "(SELECT code FROM rocket_shared WHERE user_id = ? ORDER BY created DESC LIMIT ?)", (uid, uid, 로켓_공유최대))
        tools.conn.commit()
    return {"ok": True, "code": 코드}


@app.get("/api/rocket/share/{code}")
def 로켓공유받기(code: str, request: Request):
    code = code.strip().upper()
    if not re.fullmatch(r"[A-Z0-9]{6}", code):
        raise HTTPException(status_code=400, detail="코드는 6자예요.")
    행 = _조회("SELECT s.name, COALESCE(u.name, '익명'), s.data, s.created, s.uses, s.user_id FROM rocket_shared s "
              "LEFT JOIN users u ON u.user_id = s.user_id WHERE s.code = ?", (code,))
    if not 행:
        raise HTTPException(status_code=404, detail="그런 코드의 설계가 없어요.")
    이름, 작가, 글, 언제, 횟수, 주인 = 행[0]
    내 = str((request.session.get("user") or {}).get("id", ""))
    if 내 and 내 != 주인:
        _실행("UPDATE rocket_shared SET uses = uses + 1 WHERE code = ?", (code,))
    return {"ok": True, "code": code, "name": 이름, "author": 작가, "data": json.loads(글), "created": 언제, "uses": 횟수, "mine": 내 == 주인}


@app.get("/api/rocket/shared")
def 로켓공유목록(request: Request, sort: str = "new"):
    내 = str((request.session.get("user") or {}).get("id", ""))
    순서 = "s.uses DESC, s.created DESC" if sort == "popular" else "s.created DESC"
    행 = _조회(f"SELECT s.code, s.name, COALESCE(u.name, '익명'), s.created, s.uses, s.user_id, s.data FROM rocket_shared s "
              f"LEFT JOIN users u ON u.user_id = s.user_id ORDER BY {순서} LIMIT 60")
    return {"ok": True, "items": [{"code": c, "name": n, "author": a, "created": t, "uses": k, "mine": o == 내,
                                    "parts": len(json.loads(d).get("parts", []))} for c, n, a, t, k, o, d in 행]}


@app.post("/api/rocket/share/{code}/delete")
def 로켓공유지우기(code: str, request: Request):
    _쓰기요청_확인(request)
    uid = str(_로그인유저(request)["id"])
    with _db락:
        tools.cursor.execute("DELETE FROM rocket_shared WHERE code = ? AND user_id = ?", (code.strip().upper(), uid))
        n = tools.cursor.rowcount
        tools.conn.commit()
    if not n:
        raise HTTPException(status_code=404, detail="내가 공유한 설계가 아니에요.")
    return {"ok": True}


# ── 로켓 나만의 항성계 공유 (2026-12-04) ──
#   rocket.html POCKET_STARS·POCKET_KINDS·POCKET_MAX 와 같게. 행성 간격 검사는 브라우저(pocketBuild)가 함 — 여기선 값 범위만.
로켓_항성계별 = {"red", "orange", "sun", "white", "blue"}
로켓_항성계종류 = {"rock", "earth", "ocean", "desert", "ice", "lava", "gas"}
with _db락:
    tools.cursor.execute("CREATE TABLE IF NOT EXISTS rocket_pockets (user_id TEXT PRIMARY KEY, code TEXT UNIQUE, data TEXT, updated TEXT, visits INTEGER DEFAULT 0)")
    tools.conn.commit()


def _로켓글자(v, n, 기본):
    return re.sub(r"[\x00-\x1f<>]", "", str(v or "")).strip()[:n] or 기본


def _로켓항성계정리(d):
    if not isinstance(d, dict) or d.get("star") not in 로켓_항성계별:
        raise ValueError
    pl = d.get("planets")
    if not isinstance(pl, list) or not 1 <= len(pl) <= 8:
        raise ValueError
    out, pids = [], set()
    for p in pl:
        if not isinstance(p, dict) or p.get("kind") not in 로켓_항성계종류:
            raise ValueError
        pid, size, moons, au = int(p.get("pid")), int(p.get("size", 1)), int(p.get("moons", 0)), float(p.get("au"))
        if not (1 <= pid <= 9999 and pid not in pids and 0 <= size <= 2 and 0 <= moons <= 3 and math.isfinite(au) and 0.01 <= au <= 60):
            raise ValueError
        pids.add(pid)
        q = {"pid": pid, "name": _로켓글자(p.get("name"), 16, f"행성 {pid}"), "kind": p["kind"], "size": size, "au": round(au, 4), "moons": moons}
        if p["kind"] == "gas" and p.get("ring"):
            q["ring"] = True
        out.append(q)
    return {"name": _로켓글자(d.get("name"), 20, "이름 없는 항성계"), "star": d["star"], "planets": out}


@app.post("/api/rocket/pocket")
async def 로켓항성계공유(request: Request):
    _쓰기요청_확인(request)
    uid = str(_로그인유저(request)["id"])
    _속도제한(("rocket-pocket", uid), 3)
    원 = (await request.body()).decode("utf-8", "replace")
    if len(원) > 20_000:
        raise HTTPException(status_code=413, detail="너무 커요.")
    try:
        자료 = _로켓항성계정리(json.loads(원).get("data"))
    except Exception:
        raise HTTPException(status_code=400, detail="잘못된 항성계예요.")
    글 = json.dumps(자료, ensure_ascii=False)
    with _db락:
        tools.cursor.execute("SELECT code FROM rocket_pockets WHERE user_id = ?", (uid,))
        r = tools.cursor.fetchone()
        if r:
            코드 = r[0]
            tools.cursor.execute("UPDATE rocket_pockets SET data = ?, updated = ? WHERE user_id = ?", (글, datetime.now().isoformat(timespec="seconds"), uid))
        else:
            for _ in range(20):
                코드 = "".join(secrets.choice(로켓_공유글자) for _ in range(6))
                tools.cursor.execute("SELECT 1 FROM rocket_pockets WHERE code = ?", (코드,))
                if not tools.cursor.fetchone():
                    break
            tools.cursor.execute("INSERT INTO rocket_pockets (user_id, code, data, updated, visits) VALUES (?, ?, ?, ?, 0)",
                                 (uid, 코드, 글, datetime.now().isoformat(timespec="seconds")))
        tools.conn.commit()
    return {"ok": True, "code": 코드}


@app.get("/api/rocket/pocket/{code}")
def 로켓항성계받기(code: str, request: Request):
    code = code.strip().upper()
    if not re.fullmatch(r"[A-Z0-9]{6}", code):
        raise HTTPException(status_code=400, detail="코드는 6자예요.")
    행 = _조회("SELECT p.user_id, COALESCE(u.name, '익명'), p.data, p.visits FROM rocket_pockets p "
              "LEFT JOIN users u ON u.user_id = p.user_id WHERE p.code = ?", (code,))
    if not 행:
        raise HTTPException(status_code=404, detail="그런 코드의 항성계가 없어요.")
    주인, 이름, 글, 횟수 = 행[0]
    내 = str((request.session.get("user") or {}).get("id", ""))
    if 내 != 주인:
        _실행("UPDATE rocket_pockets SET visits = visits + 1 WHERE code = ?", (code,))
    return {"ok": True, "code": code, "author": 이름, "data": json.loads(글), "visits": 횟수, "mine": 내 == 주인}


# ── 행성 소유 (2026-12-01) ──
#   테라포밍을 먼저 끝낸 사람이 그 행성 주인(rocket_planets). 남이 그 행성에 착륙·위성 배치·기지 건설할 때 이용료를 낸다.
#   낸 돈은 낸 사람의 저장 SW 에서 빼고, 주인 몫은 rocket_credits 에 쌓았다가 주인이 다음에 저장할 때 더한다 (주인의 열린 창이 덮어쓰지 않게).
#   계산이 다 브라우저라 안 내고 버티는 건 못 막음 (SW 와 같은 수준).
로켓_이용료최대 = 50_000_000
로켓_이용료기본 = {"land": 2000, "sat": 1000, "base": 20000}   # × 천체 F (rocket.html FEE_BASE 와 같게)
로켓_이용료배수 = 3                                           # 주인이 정할 수 있는 최대 = 기본 × 3


def _로켓천체표():
    """rocket.html BODIES → {id: {F, solid, rho, T}} (이용료 상한·테라포밍 값 계산용 — 천체 값은 rocket.html 한 곳에서만 관리)"""
    표 = {}
    try:
        글 = open(os.path.join(STATIC_DIR, "rocket.html"), encoding="utf-8").read()
        칸 = 글.split("const BODIES = {", 1)[1].split("\n};", 1)[0]
    except (OSError, IndexError):
        return 표
    지금, 모음 = None, {}
    for 줄 in 칸.split("\n"):
        m = re.match(r'\s+([a-z0-9_]+):\s*\{ name: "', 줄)
        if m:
            지금 = m[1]
            모음[지금] = 줄
        elif 지금 and not 줄.strip().startswith("//"):
            모음[지금] += 줄
    for id_, t in 모음.items():
        f = re.search(r'\bF: ([\d.]+)', t)
        a = re.search(r'atm: \{ rho: ([\d.e+-]+),.*?\bT: ([\d.]+)', t)
        nm = re.search(r'name: "([^"]*)"', t)
        표[id_] = {"name": nm[1] if nm else id_, "F": float(f[1]) if f else 0.0, "solid": "solid: true" in t, "star": "star: true" in t,
                   "rho": float(a[1]) if a else None, "T": float(a[2]) if a else None}
    return 표


_로켓천체 = _로켓천체표()
로켓_천체이름 = {k: v["name"] for k, v in _로켓천체.items()}
_로켓배율 = {k: v["F"] for k, v in _로켓천체.items() if v["F"]}
# 테라포밍 (rocket.html TF_* · habitOf · tfDiff · tfCost · tfDur 와 같게)
로켓_테라T = (180, 400)
로켓_테라밀도 = 0.01
로켓_테라기본SW = 3_000_000
로켓_테라기본초 = 3 * 3600
로켓_테라온실최대 = 12                 # 온실 효과는 12개 몫까지만 (저장 데이터는 클라이언트가 보내니) — rocket.html TF_FARM_MAX
로켓_테라생성기최대 = 5                # 대기 생성기 2개째부터 하나마다 +50%, 5개 몫까지 — rocket.html TF_GEN_MAX


def _로켓테라막힘(body):
    t = _로켓천체.get(body)
    if body == "earth" or not t or not t["solid"]:
        return "그 천체는 테라포밍할 수 없어요."
    if t["rho"] is None:
        return "대기가 없어요."
    if not 로켓_테라T[0] <= t["T"] <= 로켓_테라T[1] or t["rho"] < 로켓_테라밀도:
        return "생물이 살 수 없는 환경이에요."
    return None


def _로켓테라난이도(body):
    t = _로켓천체[body]
    tS = max(0.0, 1 - abs(t["T"] - 288) / 150)
    pS = max(0.0, 1 - abs(math.log10(t["rho"] / 1.225)) / 2.5)
    return 1 + (1 - tS * pS) * 4


def _로켓요금상한(body, kind):
    return 로켓_이용료기본[kind] * _로켓배율.get(body, 0) * 로켓_이용료배수
with _db락:
    tools.cursor.execute("CREATE TABLE IF NOT EXISTS rocket_planets (body TEXT PRIMARY KEY, owner TEXT, since TEXT, "
                         "fee_land REAL, fee_sat REAL, fee_base REAL, earned REAL DEFAULT 0)")
    tools.cursor.execute("CREATE TABLE IF NOT EXISTS rocket_credits (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT, amount REAL, why TEXT, created TEXT)")
    # 서버가 기록한 테라포밍 (시작 시각은 서버 시계) — 이게 끝나야 행성을 차지할 수 있다
    tools.cursor.execute("CREATE TABLE IF NOT EXISTS rocket_tf (user_id TEXT, body TEXT, start REAL, dur REAL, cost REAL, PRIMARY KEY (user_id, body))")
    tools.conn.commit()


@app.post("/api/rocket/terraform/start")
async def 로켓테라포밍시작(request: Request):
    _쓰기요청_확인(request)
    uid = str(_로그인유저(request)["id"])
    _속도제한(("rocket-tf", uid), 2)
    b = await request.json()
    body = str(b.get("body", ""))
    막힘 = _로켓테라막힘(body)
    if 막힘:
        raise HTTPException(status_code=400, detail=막힘)
    with _db락:
        tools.cursor.execute("SELECT owner FROM rocket_planets WHERE body = ?", (body,))
        if tools.cursor.fetchone():
            raise HTTPException(status_code=400, detail="이미 주인이 있는 행성이에요.")
        tools.cursor.execute("SELECT 1 FROM rocket_tf WHERE user_id = ? AND body = ?", (uid, body))
        if tools.cursor.fetchone():
            raise HTTPException(status_code=400, detail="이미 테라포밍 중이에요.")
        d = _로켓저장SW(uid)
        기지 = next((x for x in (d or {}).get("bases") or [] if isinstance(x, dict) and x.get("body") == body), None)
        mods = (기지 or {}).get("mods") if isinstance((기지 or {}).get("mods"), dict) else {}
        if not 기지 or not mods.get("tf") or int((기지 or {}).get("crew") or 0) < 2:
            raise HTTPException(status_code=400, detail="그 천체 기지에 대기 생성기와 승무원 2명이 있어야 해요 (저장된 기록 기준).")
        난이도 = _로켓테라난이도(body)
        비용 = round(로켓_테라기본SW * 난이도 / 1000) * 1000
        온실 = max(0, min(로켓_테라온실최대, int(mods.get("farm") or 0)))
        생성기 = max(1, min(로켓_테라생성기최대, int(mods.get("tf") or 0)))
        걸림 = 로켓_테라기본초 * 난이도 / (1 + 0.5 * 온실) / (1 + 0.5 * (생성기 - 1))
        있음 = float(d.get("sw", 0) or 0)
        if 있음 < 비용:
            raise HTTPException(status_code=400, detail=f"SW 가 모자라요 ({비용:,} SW 필요, 저장된 SW {int(있음):,}).")
        d["sw"] = 있음 - 비용
        지금 = time.time()
        tools.cursor.execute("UPDATE rocket_saves SET data = ?, updated = ? WHERE user_id = ?",
                             (json.dumps(d, ensure_ascii=False), datetime.now().isoformat(timespec="seconds"), uid))
        tools.cursor.execute("INSERT INTO rocket_tf (user_id, body, start, dur, cost) VALUES (?, ?, ?, ?, ?)", (uid, body, 지금, 걸림, 비용))
        tools.conn.commit()
    print(f"[{datetime.now()}] 로켓 테라포밍 시작 {uid}: {body} {비용:,} SW {걸림 / 3600:.1f}시간")
    return {"ok": True, "start": 지금 * 1000, "dur": 걸림 * 1000, "cost": 비용, "sw": d["sw"]}


def _로켓요금(v, body=None, kind=None):
    try:
        v = float(v)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="이용료가 이상해요.")
    상한 = min(로켓_이용료최대, _로켓요금상한(body, kind)) if body else 로켓_이용료최대
    if not math.isfinite(v) or not 0 <= v <= 상한:
        raise HTTPException(status_code=400, detail=f"이용료는 0 ~ {상한:,.0f} SW 예요.")
    return round(v)


@app.get("/api/rocket/planets")
def 로켓행성목록(request: Request):
    내 = str((request.session.get("user") or {}).get("id", ""))
    행 = _조회("SELECT p.body, p.owner, COALESCE(u.name, '익명'), p.since, p.fee_land, p.fee_sat, p.fee_base, p.earned FROM rocket_planets p "
              "LEFT JOIN users u ON u.user_id = p.owner")
    return {"ok": True, "planets": {b: {"owner": 이름, "mine": o == 내, "since": t, "fees": {"land": fl, "sat": fs, "base": fb},
                                        **({"earned": e} if o == 내 else {})} for b, o, 이름, t, fl, fs, fb, e in 행}}


@app.post("/api/rocket/planet/claim")
async def 로켓행성차지(request: Request):
    _쓰기요청_확인(request)
    uid = str(_로그인유저(request)["id"])
    _속도제한(("rocket-claim", uid), 2)
    b = await request.json()
    body = str(b.get("body", ""))
    if not re.fullmatch(r"[a-z0-9_]{1,16}", body) or body == "earth" or body not in _로켓배율:
        raise HTTPException(status_code=400, detail="그 천체는 가질 수 없어요.")
    fees = {k: min(_로켓요금상한(body, k) / 로켓_이용료배수, max(0, float(b.get("fees", {}).get(k, 0) or 0))) for k in ("land", "sat", "base")}
    with _db락:
        tools.cursor.execute("SELECT start, dur FROM rocket_tf WHERE user_id = ? AND body = ?", (uid, body))
        기록 = tools.cursor.fetchone()                 # 서버가 기록한 테라포밍만 (저장 데이터는 믿지 않음)
        if not 기록:
            tools.cursor.execute("SELECT owner FROM rocket_planets WHERE body = ?", (body,))
            r = tools.cursor.fetchone()
            if r:
                return {"ok": True, "mine": r[0] == uid}
            raise HTTPException(status_code=400, detail="서버에 기록된 테라포밍이 없어요.")
        if 기록[0] + 기록[1] > time.time():
            raise HTTPException(status_code=409, detail="아직 테라포밍 중이에요.")
        tools.cursor.execute("INSERT OR IGNORE INTO rocket_planets (body, owner, since, fee_land, fee_sat, fee_base, earned) VALUES (?, ?, ?, ?, ?, ?, 0)",
                             (body, uid, datetime.now().isoformat(timespec="seconds"), fees["land"], fees["sat"], fees["base"]))
        tools.cursor.execute("SELECT owner FROM rocket_planets WHERE body = ?", (body,))
        주인 = tools.cursor.fetchone()[0]
        # 행성 주인이 정해지면 같은 행성 테라포밍 기록은 끝 — 진 사람들은 비용 절반을 rocket_credits 로 (다음 저장 때 SW 에 들어감)
        tools.cursor.execute("SELECT user_id, cost FROM rocket_tf WHERE body = ? AND user_id != ?", (body, 주인))
        for 남, 비용 in tools.cursor.fetchall():
            tools.cursor.execute("INSERT INTO rocket_credits (user_id, amount, why, created) VALUES (?, ?, ?, ?)",
                                 (남, round(비용 / 2), f"남이 먼저 끝낸 {body} 테라포밍 비용 절반 환불", datetime.now().isoformat(timespec="seconds")))
        tools.cursor.execute("DELETE FROM rocket_tf WHERE body = ?", (body,))
        tools.conn.commit()
    if 주인 == uid:
        print(f"[{datetime.now()}] 로켓 행성 소유 {uid}: {body}")
    return {"ok": True, "mine": 주인 == uid}


@app.post("/api/rocket/planet/pay")
async def 로켓이용료(request: Request):
    _쓰기요청_확인(request)
    uid = str(_로그인유저(request)["id"])
    _속도제한(("rocket-pay", uid), 1)
    b = await request.json()
    body, kind = str(b.get("body", "")), str(b.get("kind", ""))
    if kind not in ("land", "sat", "base"):
        raise HTTPException(status_code=400, detail="잘못된 요청이에요.")
    이름표 = {"land": "착륙료", "sat": "위성 궤도 사용료", "base": "기지 부지료"}
    with _db락:
        tools.cursor.execute(f"SELECT owner, fee_{kind} FROM rocket_planets WHERE body = ?", (body,))
        r = tools.cursor.fetchone()
        if not r or r[0] == uid:
            return {"ok": True, "fee": 0}
        주인 = r[0]
        d = _로켓저장SW(uid)
        if not d:
            raise HTTPException(status_code=400, detail="로켓 저장이 없어요.")
        있음 = float(d.get("sw", 0) or 0)
        # 가진 만큼만 옮긴다 (없는 SW 를 만들어 주인에게 주지 않게 — 마이너스로 빼고 전액 적립하면 부계정으로 무한 복사가 됐음)
        요금 = min(float(r[1] or 0), _로켓요금상한(body, kind), max(0.0, 있음))
        if 요금 <= 0:
            return {"ok": True, "fee": 0}
        d["sw"] = 있음 - 요금
        tools.cursor.execute("UPDATE rocket_saves SET data = ?, updated = ? WHERE user_id = ?",
                             (json.dumps(d, ensure_ascii=False), datetime.now().isoformat(timespec="seconds"), uid))
        tools.cursor.execute("SELECT COALESCE(name, '익명') FROM users WHERE user_id = ?", (uid,))
        낸이 = (tools.cursor.fetchone() or ["익명"])[0]
        tools.cursor.execute("INSERT INTO rocket_credits (user_id, amount, why, created) VALUES (?, ?, ?, ?)",
                             (주인, 요금, f"{낸이}님이 {body} {이름표[kind]}", datetime.now().isoformat(timespec="seconds")))
        tools.cursor.execute("UPDATE rocket_planets SET earned = earned + ? WHERE body = ?", (요금, body))
        tools.conn.commit()
    return {"ok": True, "fee": 요금}


@app.post("/api/rocket/planet/fees")
async def 로켓이용료설정(request: Request):
    _쓰기요청_확인(request)
    uid = str(_로그인유저(request)["id"])
    b = await request.json()
    body = str(b.get("body", ""))
    fees = {k: _로켓요금(b.get(k), body, k) for k in ("land", "sat", "base")}
    with _db락:
        tools.cursor.execute("UPDATE rocket_planets SET fee_land = ?, fee_sat = ?, fee_base = ? WHERE body = ? AND owner = ?",
                             (fees["land"], fees["sat"], fees["base"], str(b.get("body", "")), uid))
        n = tools.cursor.rowcount
        tools.conn.commit()
    if not n:
        raise HTTPException(status_code=403, detail="내 행성이 아니에요.")
    return {"ok": True}


# ── 오비탈 캐논은 2026-12-02 에 없앰 (설치된 캐논은 설치비를 rocket_credits 로 돌려주고 rocket_cannons 비움, 부품은 rocket.html REMOVED_PARTS 로 환불) ──


# ── 주간 챌린지 (2026-12-01) ──
#   주마다(한국 시각 월요일) 과제 하나 — 모두 같은 조건. 기록은 rocket_challenge (주·사람마다 최고 하나), 순위는 보여 주기만.
#   설계 값(cost)은 서버가 rocket.html PARTS 값으로 다시 세고, 부품 수·값·승무원 조건도 서버가 봄. 연료·시간·고도·속도 점수는 브라우저 계산(SW 와 같은 수준).
로켓_챌린지시작 = date(2026, 1, 5)          # 월요일 — 여기서부터 주 번호
로켓_챌린지 = [
    {"key": "cheap_moon", "title": "저예산 달 착륙", "desc": "가장 싼 로켓으로 달에 착륙하기", "goal": "land", "body": "moon", "score": "cost", "reward": 500_000},
    {"key": "fuel_orbit", "title": "연료 아껴 지구 궤도", "desc": "연료를 가장 적게 써서 지구 궤도에 오르기", "goal": "orbit", "body": "earth", "score": "fuel", "limit": {"parts": 20}, "reward": 300_000},
    {"key": "fast_mars", "title": "화성 최단 착륙", "desc": "점화부터 가장 빨리 화성에 착륙하기", "goal": "land", "body": "mars", "score": "time", "reward": 1_000_000},
    {"key": "alt_small", "title": "작은 로켓 최고 고도", "desc": "부품 6개 이하·설계 값 1만 SW 이하로 지구에서 가장 높이", "goal": "alt", "body": "earth", "score": "alt", "limit": {"parts": 6, "cost": 10_000}, "reward": 200_000},
    {"key": "moon_return", "title": "달 왕복 (유인)", "desc": "승무원을 태우고 달에 착륙했다가 지구로 무사히 돌아오기 — 가장 싼 로켓으로", "goal": "return", "body": "moon", "score": "cost", "limit": {"crew": 1}, "reward": 1_500_000},
    {"key": "speed_cheap", "title": "50만 SW 최고 속도", "desc": "설계 값 50만 SW 이하 로켓으로 가장 빠르게", "goal": "speed", "body": None, "score": "speed", "limit": {"cost": 500_000}, "reward": 500_000},
    {"key": "cheap_orbit", "title": "가장 싼 지구 궤도", "desc": "가장 싼 로켓으로 지구 궤도에 오르기", "goal": "orbit", "body": "earth", "score": "cost", "reward": 200_000},
    {"key": "fast_jupiter", "title": "목성 최단 궤도", "desc": "점화부터 가장 빨리 목성 궤도에 오르기", "goal": "orbit", "body": "jupiter", "score": "time", "reward": 2_000_000},
]
_로켓낮을수록 = {"cost", "fuel", "time"}
with _db락:
    tools.cursor.execute("CREATE TABLE IF NOT EXISTS rocket_challenge (week INTEGER, user_id TEXT, score REAL, data TEXT, at TEXT, PRIMARY KEY (week, user_id))")
    tools.conn.commit()


def _로켓부품값표():
    """rocket.html PARTS → {id: price} (챌린지 설계 값 계산용)"""
    try:
        글 = open(os.path.join(STATIC_DIR, "rocket.html"), encoding="utf-8").read()
        칸 = 글.split("const PARTS = {", 1)[1].split("\n};", 1)[0]
    except (OSError, IndexError):
        return {}
    return {m[1]: int(m[2]) for m in re.finditer(r'^\s+([a-z0-9]+): \{ name: "[^"]*",.*?\bprice: (\d+)', 칸, re.M)}


_로켓부품값 = _로켓부품값표()


def _로켓주(t=None):
    """(주 번호, 그 주가 끝나는 시각 ms)"""
    지금 = t or datetime.now()
    n = (지금.date() - 로켓_챌린지시작).days // 7
    끝 = datetime.combine(로켓_챌린지시작 + timedelta(days=7 * (n + 1)), datetime.min.time())
    return n, int(끝.timestamp() * 1000)


def _로켓과제(n):
    c = dict(로켓_챌린지[n % len(로켓_챌린지)])
    c.setdefault("limit", {})
    return c


def _로켓챌린지순위(n, score):
    순서 = "ASC" if score in _로켓낮을수록 else "DESC"
    return _조회(f"SELECT c.user_id, COALESCE(u.name, '익명'), c.score FROM rocket_challenge c LEFT JOIN users u ON u.user_id = c.user_id "
                f"WHERE c.week = ? ORDER BY c.score {순서}, c.at ASC", (n,))


@app.get("/api/rocket/challenge")
def 로켓챌린지(request: Request):
    내 = str((request.session.get("user") or {}).get("id", ""))
    n, 끝 = _로켓주()
    c = _로켓과제(n)
    행 = _로켓챌린지순위(n, c["score"])
    mine = next(({"rank": i + 1, "score": s} for i, (u, _, s) in enumerate(행) if u == 내), None)
    p = _로켓과제(n - 1)
    지난 = _로켓챌린지순위(n - 1, p["score"])[:3]
    return {"ok": True, "week": n, "ends": 끝, "ch": c, "mine": mine,
            "rows": [{"name": nm, "score": s, "me": u == 내} for u, nm, s in 행[:10]],
            "prev": {"title": p["title"], "score": p["score"], "rows": [{"name": nm, "score": s} for _, nm, s in 지난]}}


@app.post("/api/rocket/challenge")
async def 로켓챌린지기록(request: Request):
    _쓰기요청_확인(request)
    uid = str(_로그인유저(request)["id"])
    _속도제한(("rocket-ch", uid), 3)
    b = await request.json()
    n, _ = _로켓주()
    if int(b.get("week", -1)) != n:
        raise HTTPException(status_code=400, detail="챌린지 주가 바뀌었어요 — 새 과제로 다시 해 주세요.")
    c = _로켓과제(n)
    try:
        d = _로켓설계정리(b.get("design"))
        score = float(b.get("score"))
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail="설계·점수가 이상해요.")
    if any(p["id"] not in _로켓부품값 for p in d["parts"]):
        raise HTTPException(status_code=400, detail="모르는 부품이 있어요.")
    값 = sum(_로켓부품값[p["id"]] for p in d["parts"])
    L = c["limit"]
    if L.get("parts") and len(d["parts"]) > L["parts"]:
        raise HTTPException(status_code=400, detail=f"부품은 {L['parts']}개까지예요.")
    if L.get("cost") and 값 > L["cost"]:
        raise HTTPException(status_code=400, detail=f"설계 값은 {L['cost']:,} SW 까지예요.")
    if L.get("crew") and (d.get("crew", 0) < L["crew"] or int(b.get("crew", 0) or 0) < L["crew"]):
        raise HTTPException(status_code=400, detail=f"승무원 {L['crew']}명 이상이어야 해요.")
    if c["score"] == "cost":
        score = 값
    if not math.isfinite(score) or score < 0 or score > 1e15 or (c["score"] not in _로켓낮을수록 and score <= 0):
        raise HTTPException(status_code=400, detail="점수가 이상해요.")
    낮을 = c["score"] in _로켓낮을수록
    with _db락:
        tools.cursor.execute("SELECT score FROM rocket_challenge WHERE week = ? AND user_id = ?", (n, uid))
        r = tools.cursor.fetchone()
        좋아짐 = r is None or (score < r[0] if 낮을 else score > r[0])
        if 좋아짐:
            tools.cursor.execute("INSERT OR REPLACE INTO rocket_challenge (week, user_id, score, data, at) VALUES (?, ?, ?, ?, ?)",
                                 (n, uid, score, json.dumps(d, ensure_ascii=False), datetime.now().isoformat(timespec="seconds")))
            tools.conn.commit()
        best = score if 좋아짐 else r[0]
    행 = _로켓챌린지순위(n, c["score"])
    rank = next((i + 1 for i, (u, _, _) in enumerate(행) if u == uid), None)
    return {"ok": True, "score": score, "best": best, "improved": 좋아짐, "rank": rank, "reward": c["reward"] if r is None else 0}


@app.get("/trpg")
def TRPG화면():
    return FileResponse(os.path.join(STATIC_DIR, "trpg.html"), headers={"Cache-Control": "no-cache"})


async def _trpg요청(request):
    _쓰기요청_확인(request)
    uid = _로그인유저(request)["id"]
    _속도제한(uid, 0.35)
    몸 = await request.json() if (await request.body()) else {}
    return uid, 몸


def _트pg채널(uid):
    """웹 플레이는 유저마다 자기 방을 쓴다"""
    return f"web:{uid}"


def _trpg정보(uid):
    c = TRPG.캐릭터(uid)
    if c is None:
        return None
    상태, 스턴, 치명 = TRPG.부상정보(c["damage"])
    체격, btm = TRPG.체격정보(c["stat_body"])
    ch = _트pg채널(uid)

    무기이름 = c["weapon"] or "주먹"
    무기정보 = None
    if 무기이름 in TRPG.무기:
        분류, 스킬명, wa, 피해식, 연사, 사거리m, 가격, 설명 = TRPG.무기[무기이름]
        무기정보 = {"name": 무기이름, "damage": 피해식, "skill": 스킬명,
                    "wa": wa, "rof": 연사, "range": 사거리m, "desc": 설명}
    방어정보 = None
    if c["armor"] and c["armor"] in TRPG.방어구:
        sp, 부위들, 가격, 설명 = TRPG.방어구[c["armor"]]
        방어정보 = {"name": c["armor"], "sp": sp, "areas": 부위들}

    역할정보 = TRPG.역할표.get(c["role"], ("", "", "", []))
    사이버 = TRPG.설치목록(uid)
    보너스 = TRPG.사이버보너스(uid)

    cursor = TRPG.cursor
    cursor.execute("SELECT name FROM trpg_gear WHERE user_id = ? AND kind = 'program'", (str(uid),))
    프로그램들 = [r[0] for r in cursor.fetchall()]
    cursor.execute("SELECT name, qty FROM trpg_gear WHERE user_id = ? AND kind = 'vehicle'", (str(uid),))
    차량들 = [{"name": n, "qty": q} for n, q in cursor.fetchall()]

    넷 = []
    for 이름 in TRPG.넷시스템목록(ch):
        d = TRPG.넷시스템(ch, 이름)
        if d:
            넷.append({"name": 이름, "difficulty": d["난이도"], "alarm": d["경보"],
                       "nodes": [{"n": n["번호"], "kind": n["종류"], "ice": n["ICE"], "open": n["뚫림"]}
                                 for n in d["노드"]]})

    return {
        "name": c["name"], "role": c["role"], "roleEmoji": 역할정보[0],
        "special": 역할정보[1], "specialDesc": 역할정보[2], "specialLv": c["special"],
        "stats": {k: c[f"stat_{k.lower()}"] for k in TRPG.능력치순서},
        "current": {k: TRPG.능력(c, k) for k in TRPG.능력치순서},
        "statNames": {k: v[0] for k, v in TRPG.능력치표.items()},
        "skills": c["스킬"],
        "damage": c["damage"], "wound": 상태, "stunPenalty": 스턴, "mortal": 치명,
        "stunSave": max(0, c["stat_body"] + 스턴),
        "deathSave": (c["stat_body"] - 치명) if 치명 is not None else None,
        "bodyType": 체격, "btm": btm,
        "humanity": TRPG.인간성(c), "humanityMax": TRPG.최대인간성(c),
        "money": c["money"], "linked": bool(c.get("linked")),
        "weapon": 무기정보, "armor": 방어정보,
        "cyber": [{"name": n, "qty": q, "desc": TRPG.사이버웨어.get(n, ("", "", 0, "", {}))[3]}
                  for n, q in 사이버.items()],
        "cyberBonus": {k: v for k, v in 보너스.items() if v},
        "martial": TRPG._내유파(uid),
        "programs": 프로그램들, "vehicles": 차량들, "net": 넷,
        "npcs": [{"name": n, "body": b, "ref": r, "skill": s, "armor": a,
                  "damage": d, "wound": TRPG.부상정보(d)[0]}
                 for n, b, r, s, a, d in TRPG.NPC목록(ch)],
        "initiative": [{"name": n, "roll": v} for n, v in TRPG.이니시목록(ch)],
        "lifepath": TRPG.라이프패스읽기(uid),
    }


@app.get("/api/trpg/me")
def TRPG내정보(request: Request):
    uid = _로그인유저(request)["id"]
    with _db락:
        정보 = _trpg정보(uid)
    if 정보 is None:
        rc = TRPG.RPG캐릭터읽기(uid)
        return {"ok": True, "result": None,
                "rpg": ({"name": rc["name"], "level": rc["level"]} if rc else None)}
    return {"ok": True, "result": 정보}


@app.get("/api/trpg/data")
def TRPG자료():
    """상점과 규칙 자료. 로그인 없이도 본다"""
    return {"ok": True, "result": {
        "roles": {n: {"emoji": d[0], "special": d[1], "desc": d[2], "skills": d[3]}
                  for n, d in TRPG.역할표.items()},
        "weapons": {n: {"class": d[0], "skill": d[1], "wa": d[2], "damage": d[3],
                        "rof": d[4], "range": d[5], "price": d[6], "desc": d[7]}
                    for n, d in TRPG.무기.items()},
        "armors": {n: {"sp": d[0], "areas": d[1], "price": d[2], "desc": d[3]}
                   for n, d in TRPG.방어구.items()},
        "items": {n: {"price": d[0], "desc": d[1]} for n, d in TRPG.아이템.items()},
        "cyber": {n: {"class": d[0], "loss": d[1], "price": d[2], "desc": d[3]}
                  for n, d in TRPG.사이버웨어.items()},
        "programs": {n: {"class": d[0], "str": d[1], "price": d[2], "desc": d[3]}
                     for n, d in TRPG.프로그램.items()},
        "ice": {n: {"class": d[0], "str": d[1], "damage": d[2], "desc": d[3]}
                for n, d in TRPG.ICE.items()},
        "vehicles": {n: {"class": d[0], "sdp": d[1], "sp": d[2], "speed": d[3],
                         "seats": d[4], "price": d[5], "desc": d[6]}
                     for n, d in TRPG.차량.items()},
        "martial": {n: {"diff": d[0], "bonus": d[1], "desc": d[2]} for n, d in TRPG.마셜아츠.items()},
        "techniques": {n: {"damage": d[0], "desc": d[1]} for n, d in TRPG.격투기술.items()},
        "difficulty": TRPG.난이도표,
        "ranges": {n: v[0] for n, v in TRPG.사거리표.items()},
        "driveSituations": TRPG.운전난이도,
        "stats": TRPG.능력치순서,
        "statNames": {k: {"ko": v[0], "desc": v[1]} for k, v in TRPG.능력치표.items()},
        "skills": {n: {"stat": d[0], "desc": d[1]} for n, d in TRPG.스킬표.items()},
        "guide": TRPG.설명,
        "guideOrder": list(TRPG.설명),
        "wounds": [{"upTo": u, "name": n, "stun": st, "mortal": m} for u, n, st, m in TRPG.부상표],
        "bodyTypes": [{"upTo": u, "name": n, "btm": b} for u, n, b in TRPG.체격표],
        "hitLocations": [{"range": list(r), "name": n} for r, n, _ in TRPG.부위표],
        "goldRate": TRPG.RPG_환율,
    }}


@app.post("/api/trpg/{action}")
async def TRPG조작(action: str, request: Request):
    uid, 몸 = await _trpg요청(request)
    ch = _트pg채널(uid)

    def 글(x):
        return str(몸.get(x) or "").strip()

    def 수(x, 기본=0):
        try:
            return int(몸.get(x, 기본))
        except (TypeError, ValueError):
            return 기본

    with _db락:
        # ---- 캐릭터 ----
        if action == "create":
            성공, r = TRPG.생성(uid, 글("name"), 글("role"))
            return _결과(성공, "ok" if 성공 else r)

        if action == "createLinked":
            성공, r = TRPG.RPG연동생성(uid, 글("role"), 글("name") or None)
            return _결과(성공, r)

        if action == "delete":
            성공, r = TRPG.삭제(uid)
            return _결과(성공, r)

        if action == "stats":
            값 = 몸.get("stats") or {}
            ok, r = TRPG.능력치_검사(값)
            if not ok:
                return _결과(False, r)
            TRPG.cursor.execute(
                "UPDATE trpg_characters SET stat_int=?, stat_ref=?, stat_tech=?, stat_cool=?, "
                "stat_attr=?, stat_luck=?, stat_ma=?, stat_body=?, stat_emp=?, emp_base=? WHERE user_id=?",
                (r["INT"], r["REF"], r["TECH"], r["COOL"], r["ATTR"], r["LUCK"],
                 r["MA"], r["BODY"], r["EMP"], r["EMP"], str(uid)))
            TRPG.conn.commit()
            return _결과(True, "ok")

        if action == "skill":
            성공, r = TRPG.스킬설정(uid, 글("name"), 수("level"))
            return _결과(성공, r)

        if action == "lifepath":
            d = TRPG.라이프패스생성()
            TRPG.라이프패스저장(uid, d)
            return _결과(True, d)

        # ---- 판정 ----
        if action == "roll":
            r, err = TRPG.판정(uid, 글("stat"), 글("skill") or None,
                              몸.get("difficulty"), 수("modifier"))
            return _결과(err is None, r if err is None else err)

        if action == "attack":
            r, err = TRPG.공격(ch, 공격자_uid=uid, 대상=글("target"),
                              무기이름=글("weapon") or None, 사거리=글("range") or "중거리",
                              보정=수("modifier"), 연사=수("burst", 1))
            if err:
                return _결과(False, err)
            return _결과(True, {"data": r, "text": TRPG.공격문장(r)})

        if action == "damage":
            대상 = 글("target") or "me"
            isnpc = 대상.lower() != "me" and TRPG.NPC(ch, 대상) is not None
            r, err = TRPG.피해적용(ch, 대상 if isnpc else uid, 수("amount"), NPC여부=isnpc)
            return _결과(err is None, r if err is None else err)

        if action == "heal":
            성공, r = TRPG.회복(uid, 몸.get("amount"))
            return _결과(성공, r)

        if action == "stabilize":
            대상 = 글("target") or "me"
            isnpc = 대상.lower() != "me" and TRPG.NPC(ch, 대상) is not None
            r, err = TRPG.안정화(uid, 대상 if isnpc else uid, NPC여부=isnpc, channel_id=ch)
            return _결과(err is None, r if err is None else err)

        # ---- 장비 ----
        if action == "buy":
            성공, r = TRPG.구매(uid, 글("name"), 수("qty", 1))
            return _결과(성공, r)

        if action == "equip":
            성공, r = TRPG.장비장착(uid, 글("name"))
            return _결과(성공, r)

        # ---- 사이버웨어 ----
        if action == "cyberInstall":
            성공, r = TRPG.사이버설치(uid, 글("name"))
            return _결과(성공, r)

        if action == "cyberRemove":
            성공, r = TRPG.사이버제거(uid, 글("name"))
            return _결과(성공, r)

        if action == "sanity":
            r, err = TRPG.사이버사이코판정(uid)
            return _결과(err is None, r if err is None else err)

        # ---- 넷러닝 ----
        if action == "programBuy":
            성공, r = TRPG.프로그램구매(uid, 글("name"), 수("qty", 1))
            return _결과(성공, r)

        if action == "netCreate":
            d = TRPG.넷시스템생성(ch, 글("name") or "무명 시스템", 글("difficulty") or "보통")
            return _결과(True, d)

        if action == "netRun":
            r, err = TRPG.넷침입(uid, ch, 글("system"), 글("program") or None, 수("modifier"))
            if err:
                return _결과(False, err)
            return _결과(True, {"data": r, "text": TRPG.넷침입글(r)})

        if action == "netClear":
            return _결과(True, TRPG.넷시스템삭제(ch, 글("name") or None))

        # ---- 차량 ----
        if action == "vehicleBuy":
            성공, r = TRPG.차량구매(uid, 글("name"), 수("qty", 1))
            return _결과(성공, r)

        if action == "drive":
            r, err = TRPG.운전판정(uid, 글("situation") or "추격전",
                                 수("modifier"), 글("vehicle") or None)
            return _결과(err is None, r if err is None else err)

        # ---- 격투 ----
        if action == "learnMartial":
            성공, r = TRPG.유파배우기(uid, 글("name"))
            return _결과(성공, r)

        if action == "melee":
            r, err = TRPG.격투판정(uid, 글("technique") or "타격",
                                 대상=글("target") or None, channel_id=ch, 보정=수("modifier"))
            if err:
                return _결과(False, err)
            return _결과(True, {"data": r, "text": TRPG.격투글(r)})

        # ---- NPC / 이니셔티브 ----
        if action == "npcAdd":
            r = TRPG.NPC추가(ch, 글("name") or "적", 수("body", 5), 수("ref", 5),
                            수("skill", 4), 수("armor", 0), 글("weapon") or "중권총")
            return _결과(True, r)

        if action == "npcClear":
            return _결과(True, TRPG.NPC정리(ch))

        if action == "initiative":
            if 글("npc"):
                n = TRPG.NPC(ch, 글("npc"))
                if n is None:
                    return _결과(False, "그런 NPC가 없습니다.")
                r, err = TRPG.이니시굴림(ch, 이름=n["name"], REF=n["ref"])
            else:
                r, err = TRPG.이니시굴림(ch, user_id=uid)
            return _결과(err is None, r if err is None else err)

        if action == "initiativeClear":
            return _결과(True, TRPG.이니시초기화(ch))

        # ---- 환전 ----
        if action == "exchange":
            성공, r = TRPG.골드환전(uid, 글("dir") or "골드→eb", 수("qty"))
            return _결과(성공, r)

    raise HTTPException(404, "없는 동작입니다.")


# ============================================================
# 텍사스 홀덤 — /holdem (2026-12-04)
# 노리밋 홀덤, 테이블마다 6자리. 앉을 때 봇 돈에서 바이인을 빼서 칩으로, 일어날 때 칩을 돈으로.
# 판 상태는 메모리(웹 프로세스 하나)에, 칩은 판이 끝날 때마다 holdem_seats 에 적어 둔다 —
# 웹이 판 도중에 꺼지면 켤 때 그 칩(= 그 판 시작 때 칩)을 돌려주고 자리를 비운다(그 판은 없던 걸로).
# 집이 떼는 몫(레이크) 없음. 규칙 칸(==HOLDEM== ~ ==END HOLDEM==)은 DB 를 안 써서 떼어 시험할 수 있다.
# ============================================================

# ==HOLDEM==
import itertools as _홀덤_it
from collections import Counter as _홀덤_Counter

홀덤_랜덤 = secrets.SystemRandom()
홀덤_좌석수 = 6
홀덤_행동초 = 25            # 차례마다 생각할 시간, 넘으면 체크(못 하면 폴드)
홀덤_시간초과퇴장 = 2        # 연속으로 이만큼 시간을 넘기면 그 판 끝나고 일어남
홀덤_쇼다운쉼 = 6            # 판이 끝나고 다음 판까지 (카드를 깐 판)
홀덤_폴드쉼 = 3              # 모두 접어서 끝난 판
홀덤_숫자 = "23456789TJQKA"
홀덤_족보 = ["하이카드", "원페어", "투페어", "트리플", "스트레이트", "플러시", "풀하우스", "포카드", "스트레이트 플러시"]
홀덤_무늬글 = {"s": "♠", "h": "♥", "d": "♦", "c": "♣"}


def 홀덤_덱():
    return [r + s for r in 홀덤_숫자 for s in "shdc"]


def 홀덤_글(c):
    return ("10" if c[0] == "T" else c[0]) + 홀덤_무늬글[c[1]]


def _홀덤_5장(c):
    """5장 족보 값 (클수록 셈)"""
    v = sorted((홀덤_숫자.index(x[0]) + 2 for x in c), reverse=True)
    플 = len({x[1] for x in c}) == 1
    u = sorted(set(v), reverse=True)
    스 = None
    if len(u) == 5:
        if u[0] - u[4] == 4:
            스 = u[0]
        elif u == [14, 5, 4, 3, 2]:
            스 = 5                                # A-2-3-4-5
    묶 = sorted(_홀덤_Counter(v).items(), key=lambda x: (x[1], x[0]), reverse=True)
    순 = [k for k, _ in 묶]
    모양 = [n for _, n in 묶]
    if 스 and 플:
        return (8, 스)
    if 모양[0] == 4:
        return (7, *순)
    if 모양 == [3, 2]:
        return (6, *순)
    if 플:
        return (5, *v)
    if 스:
        return (4, 스)
    if 모양[0] == 3:
        return (3, *순)
    if 모양[:2] == [2, 2]:
        return (2, *순)
    if 모양[0] == 2:
        return (1, *순)
    return (0, *v)


def 홀덤_최고(카드):
    """7장(이하)에서 가장 센 5장: (족보 값, 5장)"""
    return max(((_홀덤_5장(c), list(c)) for c in _홀덤_it.combinations(카드, 5)), key=lambda x: x[0])


def 홀덤_족보이름(값):
    return "로열 플러시" if 값[0] == 8 and 값[1] == 14 else 홀덤_족보[값[0]]


class 홀덤판:
    def __init__(self, tid, 이름, sb, bb, 최소, 최대):
        self.id, self.이름, self.sb, self.bb, self.최소, self.최대 = tid, 이름, sb, bb, 최소, 최대
        self.좌석 = [None] * 홀덤_좌석수
        self.상태 = "대기"          # 대기 / 진행 / 결과
        self.딜러 = -1
        self.보드, self.덱 = [], []
        self.거리 = 0               # 0 프리플랍 1 플랍 2 턴 3 리버
        self.현재베팅 = 0
        self.최소레이즈 = bb
        self.차례 = -1
        self.마감 = 0.0
        self.판번호 = 0
        self.로그 = []
        self.결과 = None
        self.다음판 = 0.0
        self.버전 = 0
        self.이벤트 = []            # 웹이 DB 에 반영: ("빼기", uid, 칩) / ("판끝", [(uid, 기여, 받음, 칩), ...])

    # ---------- 도우미 ----------
    def _기록(self, 글):
        self.로그.append(글)
        del self.로그[:-40]

    def _바뀜(self):
        self.버전 += 1

    def 앉은(self, uid):
        return next((i for i, s in enumerate(self.좌석) if s and s["uid"] == uid), None)

    def _참가가능(self, s):
        return bool(s) and s["칩"] > 0 and not s["나감"]

    def _참가가능수(self):
        return sum(1 for s in self.좌석 if self._참가가능(s))

    def _다음(self, i, 조건):
        for k in range(1, 홀덤_좌석수 + 1):
            j = (i + k) % 홀덤_좌석수
            if 조건(j):
                return j
        return None

    def _살아(self):
        return [i for i, s in enumerate(self.좌석) if s and s["참가"] and not s["폴드"]]

    def _행동가능(self):
        return [i for i in self._살아() if not self.좌석[i]["올인"]]

    def 팟(self):
        return sum(s["기여"] for s in self.좌석 if s and s["참가"])

    def _내기(self, i, 양):
        s = self.좌석[i]
        양 = max(0, min(int(양), s["칩"]))
        s["칩"] -= 양
        s["베팅"] += 양
        s["기여"] += 양
        if s["칩"] == 0 and s["참가"]:
            s["올인"] = True
        return 양

    # ---------- 앉기 / 일어나기 / 칩 추가 ----------
    def 앉기(self, 자리, uid, 이름, 칩, 지금):
        self.좌석[자리] = {"uid": uid, "이름": 이름, "칩": int(칩), "참가": False, "폴드": False, "올인": False,
                         "베팅": 0, "기여": 0, "카드": [], "행동함": False, "레이즈권": True, "초과": 0,
                         "나감": False, "마지막": ""}
        self._기록(f"🪑 {이름} 착석 ({int(칩):,})")
        if self.상태 != "진행" and not self.다음판 and self._참가가능수() >= 2:
            self.다음판 = 지금 + 3
        self._바뀜()

    def 일어나기(self, uid, 지금):
        """바로 일어나면 돌려줄 칩, 판 도중이면 None (판이 끝나면 '빼기' 이벤트로 돌려줌)"""
        i = self.앉은(uid)
        if i is None:
            return 0
        s = self.좌석[i]
        if self.상태 == "진행" and s["참가"]:
            if not s["나감"]:
                s["나감"] = True
                self._기록(f"🚪 {s['이름']} — 이번 판 끝나면 일어나요")
            if not s["폴드"] and not s["올인"]:
                s["폴드"] = True
                s["마지막"] = "폴드"
                self._기록(f"{s['이름']}: 폴드")
                if len(self._살아()) == 1:
                    self._판끝(지금)
                elif self.차례 == i:
                    self._진행(지금)
            self._바뀜()
            return None
        self.좌석[i] = None
        self._기록(f"🚪 {s['이름']} 일어남 ({s['칩']:,})")
        if self.상태 == "대기" and self._참가가능수() < 2:
            self.다음판 = 0
        self._바뀜()
        return s["칩"]

    def 칩추가검사(self, uid, 양):
        i = self.앉은(uid)
        if i is None:
            return "앉아 있지 않아요."
        s = self.좌석[i]
        if self.상태 == "진행" and s["참가"]:
            return "이번 판이 끝나고 추가할 수 있어요."
        if s["나감"]:
            return "일어나는 중이에요."
        if 양 <= 0 or s["칩"] + 양 > self.최대:
            return f"칩은 최대 {self.최대:,}까지예요 (지금 {s['칩']:,})."
        return None

    def 칩추가(self, uid, 양, 지금):
        s = self.좌석[self.앉은(uid)]
        s["칩"] += int(양)
        self._기록(f"💰 {s['이름']} 칩 추가 +{int(양):,}")
        if self.상태 != "진행" and not self.다음판 and self._참가가능수() >= 2:
            self.다음판 = 지금 + 3
        self._바뀜()

    # ---------- 판 진행 ----------
    def _판시작(self, 지금):
        for i, s in enumerate(self.좌석):
            if s and (s["나감"] or s["칩"] <= 0):
                self.이벤트.append(("빼기", s["uid"], s["칩"]))
                self._기록(f"🚪 {s['이름']} 일어남" + (f" ({s['칩']:,})" if s["칩"] else " (칩 없음)"))
                self.좌석[i] = None
        참가 = [i for i, s in enumerate(self.좌석) if self._참가가능(s)]
        self.결과 = None
        self.보드 = []
        if len(참가) < 2:
            self.상태, self.차례, self.다음판 = "대기", -1, 0
            for s in self.좌석:
                if s:
                    s.update(참가=False, 폴드=False, 올인=False, 베팅=0, 기여=0, 카드=[], 마지막="")
            self._바뀜()
            return
        self.판번호 += 1
        self.딜러 = self._다음(self.딜러, lambda j: j in 참가)
        for i, s in enumerate(self.좌석):
            if s:
                s.update(참가=i in 참가, 폴드=False, 올인=False, 베팅=0, 기여=0, 카드=[], 행동함=False, 레이즈권=True, 마지막="")
        self.덱 = 홀덤_덱()
        홀덤_랜덤.shuffle(self.덱)
        for _ in range(2):
            for i in 참가:
                self.좌석[i]["카드"].append(self.덱.pop())
        if len(참가) == 2:
            sb = self.딜러                       # 헤즈업: 딜러가 스몰 블라인드, 프리플랍 먼저
        else:
            sb = self._다음(self.딜러, lambda j: j in 참가)
        bb = self._다음(sb, lambda j: j in 참가)
        self._내기(sb, self.sb)
        self._내기(bb, self.bb)
        self.좌석[sb]["마지막"], self.좌석[bb]["마지막"] = "SB", "BB"
        self.상태, self.거리 = "진행", 0
        self.현재베팅, self.최소레이즈 = self.bb, self.bb
        self._기록(f"── #{self.판번호} 딜러 {self.좌석[self.딜러]['이름']} · 블라인드 {self.sb:,}/{self.bb:,}")
        self.차례 = bb
        self._진행(지금)
        self._바뀜()

    def _진행(self, 지금):
        """다음 차례를 정하거나, 베팅이 끝났으면 다음 카드·쇼다운"""
        while True:
            살, 가능 = self._살아(), self._행동가능()
            최고 = max(self.좌석[i]["베팅"] for i in 살)

            def 남음(j):
                t = self.좌석[j]
                return not (t["행동함"] and t["베팅"] == self.현재베팅)

            끝 = (not 가능 or (len(가능) == 1 and self.좌석[가능[0]]["베팅"] >= 최고)
                 or not any(남음(j) for j in 가능))
            if not 끝:
                self.차례 = self._다음(self.차례, lambda j: j in 가능 and 남음(j))
                self.마감 = 지금 + 홀덤_행동초
                return
            for s in self.좌석:
                if s:
                    s["베팅"] = 0
            if self.거리 == 3 or len(가능) <= 1:
                while len(self.보드) < 5:
                    self._카드깔기()
                self._판끝(지금, 쇼다운=True)
                return
            self._카드깔기()
            self.현재베팅, self.최소레이즈 = 0, self.bb
            for j in 가능:
                self.좌석[j].update(행동함=False, 레이즈권=True, 마지막="")
            self.차례 = self.딜러

    def _카드깔기(self):
        n = 3 if len(self.보드) == 0 else 1
        새 = [self.덱.pop() for _ in range(n)]
        self.보드 += 새
        self.거리 = {3: 1, 4: 2, 5: 3}[len(self.보드)]
        self._기록(f"{['', '플랍', '턴', '리버'][self.거리]}: {' '.join(홀덤_글(c) for c in 새)}")

    def 행동(self, uid, 종류, 금액, 지금, 시간초과=False):
        """종류: fold / check / call / raise(금액 = 이번 거리 총 베팅) / allin. 잘못이면 문구, 되면 None"""
        i = self.앉은(uid)
        if self.상태 != "진행" or i is None or i != self.차례:
            return "지금은 차례가 아니에요."
        s = self.좌석[i]
        콜 = self.현재베팅 - s["베팅"]
        전베팅 = self.현재베팅
        if 종류 == "fold":
            s["폴드"] = True
            글 = "폴드"
        elif 종류 == "check":
            if 콜 > 0:
                return f"체크할 수 없어요 (콜 {콜:,})."
            글 = "체크"
        elif 종류 == "call":
            if 콜 <= 0:
                글 = "체크"
            else:
                낸 = self._내기(i, 콜)
                글 = f"콜 {낸:,}" + (" (올인)" if s["올인"] else "")
        elif 종류 in ("raise", "allin"):
            최대 = s["베팅"] + s["칩"]
            try:
                목표 = 최대 if 종류 == "allin" else int(금액)
            except (TypeError, ValueError):
                return "금액이 이상해요."
            목표 = min(목표, 최대)
            if 종류 == "allin" and not s["레이즈권"]:
                목표 = min(목표, self.현재베팅)                 # 레이즈 못 하는 차례면 올인 = 콜
            if 목표 <= self.현재베팅:
                if 목표 < 최대 and 종류 == "raise":
                    return f"레이즈는 {self.현재베팅:,}보다 커야 해요."
                낸 = self._내기(i, 목표 - s["베팅"])          # 콜(도 안 되는 올인)
                글 = (f"콜 {낸:,}" + (" (올인)" if s["올인"] else "")) if 낸 else "체크"
            else:
                if not s["레이즈권"]:
                    return "이번엔 레이즈할 수 없어요 (콜·폴드만)."
                최소목표 = self.현재베팅 + self.최소레이즈
                if 목표 < 최소목표 and 목표 < 최대:
                    return f"최소 {최소목표:,}까지 올려야 해요."
                크기 = 목표 - self.현재베팅
                self._내기(i, 목표 - s["베팅"])
                완전 = 크기 >= self.최소레이즈
                for j in self._행동가능():
                    if j == i:
                        continue
                    t = self.좌석[j]
                    if 완전:
                        t["행동함"], t["레이즈권"] = False, True
                    elif t["행동함"]:                           # 모자란 올인 레이즈: 이미 한 사람은 콜·폴드만
                        t["행동함"], t["레이즈권"] = False, False
                if 완전:
                    self.최소레이즈 = 크기
                self.현재베팅 = 목표
                글 = f"{'벳' if 전베팅 == 0 else '레이즈'} {목표:,}" + (" (올인)" if s["올인"] else "")
        else:
            return "모르는 행동이에요."
        s["행동함"] = True
        s["마지막"] = 글.split(" (")[0] if not s["올인"] else "올인"
        if not 시간초과:
            s["초과"] = 0
        self._기록(f"{s['이름']}: {글}" + (" ⏰" if 시간초과 else ""))
        if len(self._살아()) == 1:
            self._판끝(지금)
        else:
            self._진행(지금)
        self._바뀜()
        return None

    def _판끝(self, 지금, 쇼다운=False):
        살 = self._살아()
        참가 = [i for i, s in enumerate(self.좌석) if s and s["참가"]]
        받음 = {i: 0 for i in 참가}
        팟 = self.팟()
        보임, 족보 = {}, {}
        if len(살) == 1:
            받음[살[0]] = 팟
            쇼다운 = False
        else:
            for i in 살:
                값, 다섯 = 홀덤_최고(self.좌석[i]["카드"] + self.보드)
                족보[i] = 값
                보임[i] = {"cards": self.좌석[i]["카드"], "best": 다섯, "hand": 홀덤_족보이름(값)}
            기여 = {i: self.좌석[i]["기여"] for i in 참가}
            이전, 남은, 팟들 = 0, 0, []
            for L in sorted({v for v in 기여.values() if v > 0}):
                양 = sum(min(v, L) - min(v, 이전) for v in 기여.values()) + 남은
                자격 = [i for i in 살 if 기여[i] >= L]
                이전 = L
                if not 자격:
                    if 팟들:
                        팟들[-1][0] += 양
                    else:
                        남은 = 양
                    continue
                남은 = 0
                if 팟들 and 팟들[-1][1] == 자격:
                    팟들[-1][0] += 양
                else:
                    팟들.append([양, 자격])
            for 양, 자격 in 팟들:
                최고 = max(족보[i] for i in 자격)
                승 = sorted([i for i in 자격 if 족보[i] == 최고], key=lambda i: (i - self.딜러 - 1) % 홀덤_좌석수)
                몫, 나머지 = divmod(양, len(승))
                for k, i in enumerate(승):
                    받음[i] += 몫 + (1 if k < 나머지 else 0)
        for i in 참가:
            self.좌석[i]["칩"] += 받음[i]
        승자 = [{"seat": i, "name": self.좌석[i]["이름"], "amount": 받음[i], "hand": 보임.get(i, {}).get("hand")}
              for i in 참가 if 받음[i] > 0]
        for w in 승자:
            self._기록(f"🏆 {w['name']} +{w['amount']:,}" + (f" ({w['hand']})" if w["hand"] else ""))
        self.결과 = {"pot": 팟, "winners": 승자, "shown": {str(k): v for k, v in 보임.items()}, "showdown": 쇼다운}
        self.이벤트.append(("판끝", [(self.좌석[i]["uid"], self.좌석[i]["기여"], 받음[i], self.좌석[i]["칩"]) for i in 참가]))
        self.상태, self.차례 = "결과", -1
        self.다음판 = 지금 + (홀덤_쇼다운쉼 if 쇼다운 else 홀덤_폴드쉼)

    def tick(self, 지금):
        if self.상태 == "진행" and 지금 >= self.마감:
            s = self.좌석[self.차례]
            s["초과"] += 1
            if s["초과"] >= 홀덤_시간초과퇴장 and not s["나감"]:
                s["나감"] = True
                self._기록(f"⏰ {s['이름']} 자리 비움 — 이번 판 끝나면 일어나요")
            self.행동(s["uid"], "check" if self.현재베팅 - s["베팅"] <= 0 else "fold", 0, 지금, 시간초과=True)
        elif self.상태 != "진행" and self.다음판 and 지금 >= self.다음판:
            self._판시작(지금)

    # ---------- 화면에 줄 것 ----------
    def 상태글(self, uid, 지금):
        나 = self.앉은(uid) if uid else None
        보임 = (self.결과 or {}).get("shown", {}) if self.상태 == "결과" else {}
        자리들 = []
        for i, s in enumerate(self.좌석):
            if not s:
                자리들.append(None)
                continue
            카드 = s["카드"] if (i == 나 or str(i) in 보임) and s["카드"] else None
            자리들.append({"name": s["이름"], "chips": s["칩"], "bet": s["베팅"], "inHand": s["참가"], "folded": s["폴드"],
                        "allin": s["올인"], "last": s["마지막"], "leaving": s["나감"], "me": i == 나,
                        "cards": 카드, "hasCards": bool(s["참가"] and s["카드"] and not s["폴드"])})
        선택 = None
        if 나 is not None and self.상태 == "진행" and self.차례 == 나:
            s = self.좌석[나]
            콜 = self.현재베팅 - s["베팅"]
            최대 = s["베팅"] + s["칩"]
            선택 = {"call": min(콜, s["칩"]), "canCheck": 콜 <= 0,
                  "canRaise": s["레이즈권"] and 최대 > self.현재베팅,
                  "minTo": min(최대, self.현재베팅 + self.최소레이즈), "maxTo": 최대, "bet": s["베팅"]}
        return {"id": self.id, "name": self.이름, "sb": self.sb, "bb": self.bb, "min": self.최소, "max": self.최대,
                "state": self.상태, "seats": 자리들, "board": self.보드, "pot": self.팟(), "curBet": self.현재베팅,
                "dealer": self.딜러, "toAct": self.차례, "deadline": self.마감 if self.상태 == "진행" else None,
                "turnSec": 홀덤_행동초, "hand": self.판번호, "log": self.로그[-25:], "result": self.결과 if self.상태 == "결과" else None,
                "nextStart": self.다음판 or None, "v": self.버전, "me": 나, "options": 선택, "now": 지금}
# ==END HOLDEM==

import asyncio  # noqa: E402

홀덤_테이블설정 = [          # id, 이름, 스몰·빅 블라인드, 바이인 최소·최대 (20~100 빅 블라인드)
    ("t1", "🟢 입문", 1_000, 2_000, 40_000, 200_000),
    ("t2", "🔵 중수", 10_000, 20_000, 400_000, 2_000_000),
    ("t3", "🟣 고수", 100_000, 200_000, 4_000_000, 20_000_000),
    ("t4", "🔴 하이롤러", 1_000_000, 2_000_000, 40_000_000, 200_000_000),
]
홀덤_테이블들 = {t[0]: 홀덤판(*t) for t in 홀덤_테이블설정}
_홀덤락 = threading.RLock()       # 순서는 늘 _홀덤락 → _db락


def _홀덤DB준비():
    with _db락:
        c = tools.cursor
        c.execute("CREATE TABLE IF NOT EXISTS holdem_seats (user_id TEXT PRIMARY KEY, table_id TEXT, chips TEXT, joined TEXT)")
        c.execute("CREATE TABLE IF NOT EXISTS holdem_stats (user_id TEXT PRIMARY KEY, hands INTEGER DEFAULT 0, "
                  "wins INTEGER DEFAULT 0, profit TEXT DEFAULT '0', best TEXT DEFAULT '0')")
        행들 = c.execute("SELECT user_id, chips FROM holdem_seats").fetchall()
        try:
            for uid, 칩 in 행들:        # 웹이 꺼지기 전 칩(그 판 시작 때) 돌려주기
                if int(칩) > 0:
                    tools.돈변경(uid, int(칩), 커밋=False)
            c.execute("DELETE FROM holdem_seats")
            tools.conn.commit()
        except Exception:
            tools.conn.rollback()
            raise
    if 행들:
        print(f"[{datetime.now()}] 홀덤: 자리 {len(행들)}개 칩 돌려줌")


_홀덤DB준비()


def _홀덤이벤트(t):
    ev, t.이벤트 = t.이벤트, []
    if not ev:
        return
    with _db락:
        c = tools.cursor
        try:
            for e in ev:
                if e[0] == "빼기":
                    _, uid, 칩 = e
                    c.execute("DELETE FROM holdem_seats WHERE user_id = ? AND table_id = ?", (uid, t.id))
                    if c.rowcount and 칩 > 0:
                        tools.돈변경(uid, 칩, 커밋=False)
                elif e[0] == "판끝":
                    for uid, 기여, 받음, 칩 in e[1]:
                        c.execute("UPDATE holdem_seats SET chips = ? WHERE user_id = ? AND table_id = ?", (str(칩), uid, t.id))
                        c.execute("INSERT OR IGNORE INTO holdem_stats (user_id) VALUES (?)", (uid,))
                        c.execute("UPDATE holdem_stats SET hands = hands + 1, wins = wins + ?, "
                                  "profit = CAST(CAST(profit AS INTEGER) + ? AS TEXT), "
                                  "best = CASE WHEN ? > CAST(best AS INTEGER) THEN ? ELSE best END WHERE user_id = ?",
                                  (1 if 받음 > 기여 else 0, 받음 - 기여, 받음, str(받음), uid))
            tools.conn.commit()
        except Exception as ex:
            tools.conn.rollback()
            print(f"[{datetime.now()}] 홀덤 DB 반영 실패 {t.id}: {ex}")


def _홀덤시계():
    while True:
        time.sleep(0.3)
        try:
            with _홀덤락:
                for t in 홀덤_테이블들.values():
                    t.tick(time.time())
                    _홀덤이벤트(t)
        except Exception as ex:
            print(f"[{datetime.now()}] 홀덤 시계 오류: {ex}")


threading.Thread(target=_홀덤시계, daemon=True).start()


def _홀덤테이블(tid):
    t = 홀덤_테이블들.get(str(tid or ""))
    if t is None:
        raise HTTPException(404, "없는 테이블이에요.")
    return t


@app.get("/holdem")
def 홀덤화면():
    return FileResponse(os.path.join(STATIC_DIR, "holdem.html"), headers={"Cache-Control": "no-cache"})


@app.get("/api/holdem/lobby")
def 홀덤로비(request: Request):
    user = request.session.get("user")
    uid = str(user["id"]) if user else None
    with _홀덤락:
        목록 = [{"id": t.id, "name": t.이름, "sb": t.sb, "bb": t.bb, "min": t.최소, "max": t.최대,
               "players": sum(1 for s in t.좌석 if s), "seats": 홀덤_좌석수, "state": t.상태,
               "names": [s["이름"] for s in t.좌석 if s], "mine": bool(uid and t.앉은(uid) is not None)}
              for t in 홀덤_테이블들.values()]
    순위 = _조회("SELECT s.user_id, COALESCE(u.name, '익명'), s.hands, s.wins, s.profit, s.best FROM holdem_stats s "
               "LEFT JOIN users u ON u.user_id = s.user_id ORDER BY CAST(s.profit AS INTEGER) DESC LIMIT 10")
    나 = None
    if uid:
        r = _조회("SELECT hands, wins, profit, best FROM holdem_stats WHERE user_id = ?", (uid,))
        나 = {"name": user["name"], "cash": db(tools._get_money, uid) or 0,
             "stats": {"hands": r[0][0], "wins": r[0][1], "profit": int(r[0][2]), "best": int(r[0][3])} if r else None}
    return {"tables": 목록, "me": 나, "turnSec": 홀덤_행동초,
            "rank": [{"name": n, "hands": h, "wins": w, "profit": int(p), "best": int(b)} for _, n, h, w, p, b in 순위]}


@app.get("/api/holdem/state")
async def 홀덤상태(request: Request, table: str = "", v: int = -1):
    user = request.session.get("user")
    uid = str(user["id"]) if user else None
    t = _홀덤테이블(table)
    for _ in range(80):              # 버전이 바뀔 때까지 최대 20초 기다림 (롱 폴링)
        if t.버전 != v:
            break
        await asyncio.sleep(0.25)
    with _홀덤락:
        return t.상태글(uid, time.time())


@app.post("/api/holdem/sit")
async def 홀덤앉기(request: Request):
    _쓰기요청_확인(request)
    user = _로그인유저(request)
    uid = str(user["id"])
    _점검확인("경제", uid)
    _속도제한(("holdem", uid), 0.5)
    b = await request.json()
    t = _홀덤테이블(b.get("table"))
    try:
        자리, 양 = int(b.get("seat")), int(b.get("buyin"))
    except (TypeError, ValueError):
        raise HTTPException(400, "자리·바이인이 이상해요.")
    if not 0 <= 자리 < 홀덤_좌석수:
        raise HTTPException(400, "없는 자리예요.")
    if not t.최소 <= 양 <= t.최대:
        raise HTTPException(400, f"바이인은 {t.최소:,} ~ {t.최대:,}원이에요.")
    with _홀덤락:
        if t.좌석[자리] is not None:
            raise HTTPException(409, "이미 누가 앉은 자리예요.")
        if any(x.앉은(uid) is not None for x in 홀덤_테이블들.values()):
            raise HTTPException(409, "이미 테이블에 앉아 있어요 (일어나는 중이면 판이 끝날 때까지 기다려 주세요).")
        with _db락:
            c = tools.cursor
            c.execute("SELECT 1 FROM holdem_seats WHERE user_id = ?", (uid,))
            if c.fetchone():
                raise HTTPException(409, "아직 다른 자리 정리가 안 끝났어요. 잠시 뒤에 다시 해 주세요.")
            if not tools.돈변경(uid, -양, 커밋=False):
                raise HTTPException(400, f"돈이 모자라요 (바이인 {양:,}원).")
            try:
                c.execute("INSERT INTO holdem_seats (user_id, table_id, chips, joined) VALUES (?, ?, ?, ?)",
                          (uid, t.id, str(양), datetime.now().isoformat(timespec="seconds")))
                tools.conn.commit()
            except Exception:
                tools.conn.rollback()
                raise
        t.앉기(자리, uid, user["name"], 양, time.time())
        print(f"[{datetime.now()}] 홀덤 착석 {t.id} {user['name']} ({uid}) {양:,}")
        return t.상태글(uid, time.time())


@app.post("/api/holdem/leave")
async def 홀덤일어나기(request: Request):
    _쓰기요청_확인(request)
    uid = str(_로그인유저(request)["id"])
    b = await request.json()
    t = _홀덤테이블(b.get("table"))
    with _홀덤락:
        칩 = t.일어나기(uid, time.time())
        if 칩 is not None:
            with _db락:
                c = tools.cursor
                try:
                    c.execute("DELETE FROM holdem_seats WHERE user_id = ? AND table_id = ?", (uid, t.id))
                    if c.rowcount and 칩 > 0:
                        tools.돈변경(uid, 칩, 커밋=False)
                    tools.conn.commit()
                except Exception:
                    tools.conn.rollback()
                    raise
        _홀덤이벤트(t)
        return {"ok": True, "refund": 칩, "later": 칩 is None, "state": t.상태글(uid, time.time())}


@app.post("/api/holdem/rebuy")
async def 홀덤칩추가(request: Request):
    _쓰기요청_확인(request)
    uid = str(_로그인유저(request)["id"])
    _점검확인("경제", uid)
    _속도제한(("holdem", uid), 0.5)
    b = await request.json()
    t = _홀덤테이블(b.get("table"))
    try:
        양 = int(b.get("amount"))
    except (TypeError, ValueError):
        raise HTTPException(400, "금액이 이상해요.")
    with _홀덤락:
        문 = t.칩추가검사(uid, 양)
        if 문:
            raise HTTPException(400, 문)
        with _db락:
            if not tools.돈변경(uid, -양, 커밋=False):
                raise HTTPException(400, f"돈이 모자라요 ({양:,}원).")
            c = tools.cursor
            c.execute("UPDATE holdem_seats SET chips = CAST(CAST(chips AS INTEGER) + ? AS TEXT) WHERE user_id = ? AND table_id = ?",
                      (양, uid, t.id))
            if c.rowcount == 0:
                tools.conn.rollback()
                raise HTTPException(409, "자리 정보가 없어요.")
            tools.conn.commit()
        t.칩추가(uid, 양, time.time())
        return t.상태글(uid, time.time())


@app.post("/api/holdem/act")
async def 홀덤행동(request: Request):
    _쓰기요청_확인(request)
    uid = str(_로그인유저(request)["id"])
    b = await request.json()
    t = _홀덤테이블(b.get("table"))
    with _홀덤락:
        문 = t.행동(uid, str(b.get("action") or ""), b.get("amount"), time.time())
        _홀덤이벤트(t)
        if 문:
            raise HTTPException(400, 문)
        return t.상태글(uid, time.time())
