# 봇 데이터 백업. cron 이 매일 새벽에 `venv/bin/python 백업.py` 로 돌리고, 봇 `!백업`이 상태를 보거나 바로 돌린다.
# 백업 폴더(`백업_폴더`) 아래 daily/날짜/ 에 DB 마다 .db.gz(SQLite 백업 API → quick_check → gzip) + 기타 파일 묶음 files.tar.gz.
# 남기는 개수: 매일 `남길_매일`개, 일요일 것은 weekly/ 에 `남길_매주`개, 매달 1일 것은 monthly/ 에 `남길_매달`개.
# 결과는 `상태_파일`(마지막 성공·실패) — 봇이 보고 실패하면 관리자 DM.
# 밖에도 한 부: 끝나면 Cloudflare R2(`.env` R2_ACCESS_KEY_ID·R2_SECRET_ACCESS_KEY·R2_BUCKET, 계정은 CF_ACCOUNT_ID)에
#   파일마다 AES-256-GCM 으로 잠가(.enc, 키는 `.env` R2_BACKUP_KEY — 없으면 처음에 만들어 적음) daily|weekly|monthly/날짜/ 에 올림.
#   R2 실패는 로컬 백업을 망치지 않고 상태 r2_error 에만 적음(봇이 알림). 키가 없으면 건너뜀.
#   R2 키를 잃으면 클라우드 사본은 못 엶 — R2_BACKUP_KEY 는 파이 밖(비번 관리자 등)에도 적어 둘 것.
# 쓰기: python 백업.py (지금 백업) / python 백업.py 목록 / python 백업.py r2목록
#       python 백업.py r2받기 daily/2026-12-15/bot.db.gz.enc 받을파일   (받아서 풀어 줌 — .gz 그대로)
#       python 백업.py 풀기 파일.enc 받을파일
import base64, gzip, hashlib, hmac, json, os, shutil, sqlite3, sys, tarfile, time
from datetime import datetime, timezone
from urllib.parse import quote

봇폴더 = os.path.dirname(os.path.abspath(__file__))
백업_폴더 = os.path.expanduser("~/backups/woori-bot")
상태_파일 = os.path.join(백업_폴더, "상태.json")
백업_DB = ["bot.db", "서버채팅.db"]
백업_파일 = [".env", "web/.env", "서버요약.json", "음악상태.json", "web/novel_covers", "말투학습/이름.json", "말투학습/빼기.txt"]
남길_매일 = 14
남길_매주 = 8
남길_매달 = 6


# ── R2 (S3 호환 API, SigV4 직접 서명 — boto3 없이) ─────────────────────────
R2_시간 = 300


def _env():
    값 = {}
    try:
        with open(os.path.join(봇폴더, ".env")) as f:
            for 줄 in f:
                줄 = 줄.strip()
                if 줄 and not 줄.startswith("#") and "=" in 줄:
                    k, v = 줄.split("=", 1)
                    값[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return 값


def _r2설정():
    e = _env()
    필요 = ("CF_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET")
    if not all(e.get(k) for k in 필요):
        return None
    return e


def _잠금키():
    """R2_BACKUP_KEY(32바이트 base64). 없으면 만들어 .env 끝에 적음 — 화면엔 안 찍음."""
    e = _env()
    if e.get("R2_BACKUP_KEY"):
        return base64.b64decode(e["R2_BACKUP_KEY"])
    키 = os.urandom(32)
    with open(os.path.join(봇폴더, ".env"), "a") as f:
        f.write(f"\nR2_BACKUP_KEY={base64.b64encode(키).decode()}\n")
    return 키


def 잠그기(데이터, 키):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    n = os.urandom(12)
    return b"WBK1" + n + AESGCM(키).encrypt(n, 데이터, b"WBK1")


def 풀기(데이터, 키):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    if 데이터[:4] != b"WBK1":
        raise ValueError("백업 잠금 파일이 아니에요")
    return AESGCM(키).decrypt(데이터[4:16], 데이터[16:], b"WBK1")


def _r2요청(e, 방법, 키="", 쿼리=None, 몸=b""):
    import requests
    호스트 = f"{e['CF_ACCOUNT_ID']}.r2.cloudflarestorage.com"
    경로 = "/" + e["R2_BUCKET"] + ("/" + quote(키, safe="/~") if 키 else "")
    쿼리 = 쿼리 or {}
    qs = "&".join(f"{quote(k, safe='~')}={quote(str(v), safe='~')}" for k, v in sorted(쿼리.items()))
    지금 = datetime.now(timezone.utc)
    amz = 지금.strftime("%Y%m%dT%H%M%SZ"); 날 = 지금.strftime("%Y%m%d")
    해시 = hashlib.sha256(몸).hexdigest()
    머리 = {"host": 호스트, "x-amz-content-sha256": 해시, "x-amz-date": amz}
    서명머리 = ";".join(sorted(머리))
    정규 = "\n".join([방법, 경로, qs, "".join(f"{k}:{머리[k]}\n" for k in sorted(머리)), 서명머리, 해시])
    범위 = f"{날}/auto/s3/aws4_request"
    글 = "\n".join(["AWS4-HMAC-SHA256", amz, 범위, hashlib.sha256(정규.encode()).hexdigest()])
    k = ("AWS4" + e["R2_SECRET_ACCESS_KEY"]).encode()
    for x in (날, "auto", "s3", "aws4_request"):
        k = hmac.new(k, x.encode(), hashlib.sha256).digest()
    서명 = hmac.new(k, 글.encode(), hashlib.sha256).hexdigest()
    머리["Authorization"] = (f"AWS4-HMAC-SHA256 Credential={e['R2_ACCESS_KEY_ID']}/{범위}, "
                           f"SignedHeaders={서명머리}, Signature={서명}")
    r = requests.request(방법, f"https://{호스트}{경로}" + (f"?{qs}" if qs else ""), headers=머리, data=몸, timeout=R2_시간)
    if r.status_code >= 300:
        raise RuntimeError(f"R2 {방법} {키 or '/'} → {r.status_code} {r.text[:200]}")
    return r


def r2목록(접두=""):
    import xml.etree.ElementTree as ET
    e = _r2설정()
    if not e:
        raise RuntimeError("R2 설정이 없어요 (.env R2_ACCESS_KEY_ID·R2_SECRET_ACCESS_KEY·R2_BUCKET)")
    out, 토큰 = [], None
    while True:
        q = {"list-type": "2", "prefix": 접두}
        if 토큰:
            q["continuation-token"] = 토큰
        x = ET.fromstring(_r2요청(e, "GET", 쿼리=q).content)
        ns = {"s": x.tag.split("}")[0][1:]} if x.tag.startswith("{") else {"s": ""}
        p = "s:" if ns["s"] else ""
        for c in x.findall(f"{p}Contents", ns):
            out.append((c.find(f"{p}Key", ns).text, int(c.find(f"{p}Size", ns).text)))
        if (x.findtext(f"{p}IsTruncated", "false", ns)) != "true":
            return out
        토큰 = x.findtext(f"{p}NextContinuationToken", None, ns)


def _r2올리기(폴더, 이름, 지금):
    """daily(+weekly/monthly) 에 올리고 오래된 날짜 지움. 요약 한 줄."""
    e = _r2설정()
    if not e:
        return None
    키 = _잠금키()
    칸들 = ["daily"] + (["weekly"] if 지금.weekday() == 6 else []) + (["monthly"] if 지금.day == 1 else [])
    합 = 0
    for f in sorted(os.listdir(폴더)):
        with open(os.path.join(폴더, f), "rb") as h:
            몸 = 잠그기(h.read(), 키)
        합 += len(몸)
        for 칸 in 칸들:
            _r2요청(e, "PUT", f"{칸}/{이름}/{f}.enc", 몸=몸)
    지움 = 0
    for 칸, 남길 in (("daily", 남길_매일), ("weekly", 남길_매주), ("monthly", 남길_매달)):
        모음 = r2목록(칸 + "/")
        날짜들 = sorted({k.split("/")[1] for k, _ in 모음})
        버릴 = set(날짜들[:-남길]) if len(날짜들) > 남길 else set()
        for k, _ in 모음:
            if k.split("/")[1] in 버릴:
                _r2요청(e, "DELETE", k); 지움 += 1
    return f"R2 올림 {_크기(합)} ({', '.join(칸들)})" + (f" · 옛것 {지움}개 지움" if 지움 else "")


def _크기(n):
    return f"{n / 1048576:.1f}MB"


def _db백업(원본, 목적gz):
    """WAL 켜진 DB 도 안전하게: sqlite backup API 로 한 시점 사본 → 검사 → gzip"""
    임시 = 목적gz[:-3] + ".tmp"
    src = sqlite3.connect(f"file:{원본}?mode=ro", uri=True, timeout=60)
    dst = sqlite3.connect(임시)
    try:
        src.backup(dst, pages=4096, sleep=0.05)    # 조금씩 복사해서 봇 쓰기를 오래 안 막음
        결과 = dst.execute("PRAGMA quick_check").fetchone()[0]
        if 결과 != "ok":
            raise RuntimeError(f"{os.path.basename(원본)} 사본 검사 실패: {결과}")
        표수 = dst.execute("SELECT count(*) FROM sqlite_master WHERE type = 'table'").fetchone()[0]
    finally:
        dst.close(); src.close()
    with open(임시, "rb") as f, gzip.open(목적gz, "wb", compresslevel=6) as g:
        shutil.copyfileobj(f, g, 1 << 20)
    os.remove(임시)
    return 표수


def _정리(폴더, 남길):
    if not os.path.isdir(폴더):
        return
    모음 = sorted(d for d in os.listdir(폴더) if os.path.isdir(os.path.join(폴더, d)))
    for d in 모음[:-남길] if len(모음) > 남길 else []:
        shutil.rmtree(os.path.join(폴더, d), ignore_errors=True)


def _상태쓰기(**값):
    상태 = 상태읽기()
    상태.update(값)
    임시 = 상태_파일 + ".tmp"
    with open(임시, "w") as f:
        json.dump(상태, f, ensure_ascii=False, indent=1)
    os.replace(임시, 상태_파일)


def 상태읽기():
    try:
        with open(상태_파일) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def 백업하기():
    """백업 하나 만들고 오래된 것 정리. (요약 글) 을 돌려주고, 실패하면 상태에 적고 예외를 다시 던진다."""
    os.makedirs(백업_폴더, mode=0o700, exist_ok=True)
    os.chmod(백업_폴더, 0o700)                       # .env 가 들어가서 나만 읽게
    지금 = datetime.now()
    이름 = 지금.strftime("%Y-%m-%d")
    매일 = os.path.join(백업_폴더, "daily")
    목적 = os.path.join(매일, 이름)
    임시폴더 = 목적 + ".part"
    시작 = time.time()
    try:
        shutil.rmtree(임시폴더, ignore_errors=True)
        os.makedirs(임시폴더)
        줄 = []
        for db in 백업_DB:
            원본 = os.path.join(봇폴더, db)
            if not os.path.exists(원본):
                continue
            gz = os.path.join(임시폴더, db + ".gz")
            표수 = _db백업(원본, gz)
            줄.append(f"{db} {_크기(os.path.getsize(원본))} → {_크기(os.path.getsize(gz))} (표 {표수}개)")
        with tarfile.open(os.path.join(임시폴더, "files.tar.gz"), "w:gz") as t:
            for p in 백업_파일:
                if os.path.exists(os.path.join(봇폴더, p)):
                    t.add(os.path.join(봇폴더, p), arcname=p)
        줄.append(f"files.tar.gz {_크기(os.path.getsize(os.path.join(임시폴더, 'files.tar.gz')))}")
        shutil.rmtree(목적, ignore_errors=True)       # 같은 날 다시 돌리면 덮어씀
        os.replace(임시폴더, 목적)
        # 일요일·1일 것은 따로 복사(하드링크라 공간 거의 안 씀)
        for 조건, 칸 in ((지금.weekday() == 6, "weekly"), (지금.day == 1, "monthly")):
            if 조건:
                대상 = os.path.join(백업_폴더, 칸, 이름)
                shutil.rmtree(대상, ignore_errors=True)
                shutil.copytree(목적, 대상, copy_function=os.link)
        _정리(매일, 남길_매일)
        _정리(os.path.join(백업_폴더, "weekly"), 남길_매주)
        _정리(os.path.join(백업_폴더, "monthly"), 남길_매달)
        합 = sum(os.path.getsize(os.path.join(d, f)) for d, _, fs in os.walk(백업_폴더) for f in fs)
        try:
            r2글 = _r2올리기(목적, 이름, 지금)
            _상태쓰기(r2_error=None, **({"r2_ok": 지금.isoformat(timespec="seconds")} if r2글 else {}))
        except Exception as e:
            r2글 = f"⚠️ R2 실패: {type(e).__name__}: {str(e)[:200]}"
            _상태쓰기(r2_error=f"{지금.isoformat(timespec='seconds')} {type(e).__name__}: {str(e)[:300]}")
        요약 = (f"{이름} 백업 완료 ({time.time() - 시작:.0f}초)\n" + "\n".join(줄) + f"\n백업 폴더 전체 {_크기(합)}"
                + (f"\n{r2글}" if r2글 else "\nR2: 설정 안 됨"))
        _상태쓰기(last_ok=지금.isoformat(timespec="seconds"), last_ok_text=요약, last_error=None)
        return 요약
    except Exception as e:
        shutil.rmtree(임시폴더, ignore_errors=True)
        _상태쓰기(last_error=f"{지금.isoformat(timespec='seconds')} {type(e).__name__}: {e}")
        raise


def 목록():
    out = []
    for 칸 in ("daily", "weekly", "monthly"):
        p = os.path.join(백업_폴더, 칸)
        if not os.path.isdir(p):
            continue
        for d in sorted(os.listdir(p)):
            q = os.path.join(p, d)
            if os.path.isdir(q) and not d.endswith(".part"):
                크기 = sum(os.path.getsize(os.path.join(q, f)) for f in os.listdir(q))
                out.append(f"{칸}/{d}  {_크기(크기)}")
    return out


if __name__ == "__main__":
    if sys.argv[1:] == ["목록"]:
        print("\n".join(목록()) or "백업 없음")
    elif sys.argv[1:2] == ["r2목록"]:
        for k, n in r2목록(sys.argv[2] if len(sys.argv) > 2 else ""):
            print(f"{k}  {_크기(n)}")
    elif sys.argv[1:2] == ["r2받기"] and len(sys.argv) == 4:
        몸 = _r2요청(_r2설정(), "GET", sys.argv[2]).content
        with open(sys.argv[3], "wb") as f:
            f.write(풀기(몸, _잠금키()))
        print("받음:", sys.argv[3])
    elif sys.argv[1:2] == ["풀기"] and len(sys.argv) == 4:
        with open(sys.argv[2], "rb") as f, open(sys.argv[3] + ".tmp", "wb") as g:
            g.write(풀기(f.read(), _잠금키()))
        os.replace(sys.argv[3] + ".tmp", sys.argv[3])
        print("풀었음:", sys.argv[3])
    else:
        print(datetime.now().isoformat(timespec="seconds"), 백업하기(), flush=True)
