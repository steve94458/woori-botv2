# 봇 데이터 백업. cron 이 매일 새벽에 `venv/bin/python 백업.py` 로 돌리고, 봇 `!백업`이 상태를 보거나 바로 돌린다.
# 백업 폴더(`백업_폴더`) 아래 daily/날짜/ 에 DB 마다 .db.gz(SQLite 백업 API → quick_check → gzip) + 기타 파일 묶음 files.tar.gz.
# 남기는 개수: 매일 `남길_매일`개, 일요일 것은 weekly/ 에 `남길_매주`개, 매달 1일 것은 monthly/ 에 `남길_매달`개.
# 결과는 `상태_파일`(마지막 성공·실패) — 봇이 보고 실패하면 관리자 DM.
# 쓰기: python 백업.py (지금 백업) / python 백업.py 목록
import gzip, json, os, shutil, sqlite3, sys, tarfile, time
from datetime import datetime

봇폴더 = os.path.dirname(os.path.abspath(__file__))
백업_폴더 = os.path.expanduser("~/backups/woori-bot")
상태_파일 = os.path.join(백업_폴더, "상태.json")
백업_DB = ["bot.db", "서버채팅.db"]
백업_파일 = [".env", "web/.env", "서버요약.json", "음악상태.json", "web/novel_covers", "말투학습/이름.json", "말투학습/빼기.txt"]
남길_매일 = 14
남길_매주 = 8
남길_매달 = 6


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
        요약 = f"{이름} 백업 완료 ({time.time() - 시작:.0f}초)\n" + "\n".join(줄) + f"\n백업 폴더 전체 {_크기(합)}"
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
    else:
        print(datetime.now().isoformat(timespec="seconds"), 백업하기(), flush=True)
