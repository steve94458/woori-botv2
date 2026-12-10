# 일순(시즌 초기화). 봇 `!일순`(관리자, 버튼 + 입력 확인)이 이 파일을 봇과 따로 떨어진 프로세스로 돌린다:
#   pm2 stop bot web → 백업(백업.py + ~/backups/woori-bot/reset/시각/ 하드링크) → 초기화 → pm2 start bot web → 결과를 `결과_파일`에.
#   봇이 켜지면 on_ready 가 결과를 그 채널에 올린다.
# 지우는 것: 돈·주식 보유·대출·채굴·레버리지·주문·세금·배당·블랙잭·홀덤·복권·허세·칭호, RPG 전부, 로켓 전부.
#   주식·ETF 가격은 `시작가`로, 차트·엔진 상태는 처음부터 (코인은 업비트 시세라 그대로).
# 남기는 것: AI 대화·기억·프롬프트, 라노벨, TRPG, 소개글, 마크 연동, 경고, 채널 설정, 이름, 상장된 종목 목록, 채굴기 목록.
# 손으로: venv/bin/python 일순.py 미리보기 / venv/bin/python 일순.py 실행 [채널id] [실행자id]
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import datetime

봇폴더 = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(봇폴더, "bot.db")
결과_파일 = os.path.join(봇폴더, "일순결과.json")
로그_파일 = os.path.join(봇폴더, "일순.log")
시작가 = 10_000                     # 일반 유저 상장 시초가(메인 `일반유저_시초가`)와 같게

# 표를 통째로 비운다
비울_경제 = ["portfolio", "loans", "mining_balance", "user_rigs", "leverage_positions", "leverage_history",
          "stock_orders", "stock_tax", "stock_dividend_pay", "stock_dividend_days", "stock_dividends",
          "blackjack_games", "blackjack_stats", "holdem_seats", "holdem_stats", "lottery_tickets", "lottery_draws",
          "flex_items", "flex_spent", "user_titles", "user_title_now"]
비울_RPG = ["rpg_characters", "rpg_inventory", "rpg_accessories", "rpg_pets", "rpg_stands", "rpg_stand_requests",
          "rpg_achievements", "rpg_counters", "rpg_history", "rpg_battles", "rpg_duels", "rpg_dungeon_records",
          "rpg_dungeon_tries", "rpg_raids", "rpg_raid_damage", "rpg_raid_tries"]      # rpg_admins·rpg_meta 는 설정이라 남김
비울_로켓 = ["rocket_saves", "rocket_wallet", "rocket_credits", "rocket_planets", "rocket_tf", "rocket_challenge",
          "rocket_gift_parts", "rocket_gift_designs", "rocket_shared", "rocket_pockets", "rocket_cannons"]


def _있는표(c):
    return {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def _개수(c, 표, 조건=""):
    try:
        return c.execute(f"SELECT COUNT(*) FROM {표} {조건}").fetchone()[0]
    except sqlite3.Error:
        return 0


def 시즌(c):
    """로켓 웹이 옛 저장을 막는 데 쓰는 번호 — 일순마다 +1 (bot_settings 'season')"""
    try:
        r = c.execute("SELECT value FROM bot_settings WHERE key = 'season'").fetchone()
        return int(r[0]) if r else 0
    except (sqlite3.Error, ValueError):
        return 0


def 미리보기(c):
    """무엇이 지워지는지 줄 목록"""
    돈조건 = "WHERE CAST(money AS REAL) != 0"
    return [
        f"💰 돈 가진 유저 {_개수(c, 'users', 돈조건)}명 → 0원 (출석도 처음부터)",
        f"📈 주식 보유 {_개수(c, 'portfolio')}줄 · 대출 {_개수(c, 'loans')} · 레버리지 {_개수(c, 'leverage_positions')}개(기록 {_개수(c, 'leverage_history')}) · 예약 주문 {_개수(c, 'stock_orders')}",
        f"⛏️ 채굴 {_개수(c, 'mining_balance')}명 · 채굴기 보유 {_개수(c, 'user_rigs')}줄",
        f"🎰 블랙잭·홀덤 기록, 복권 {_개수(c, 'lottery_tickets')}장, 허세 물건·칭호 {_개수(c, 'user_titles')}개, 세금·배당 기록",
        f"⚔️ RPG 전부 — 캐릭터 {_개수(c, 'rpg_characters')} · 스탠드 {_개수(c, 'rpg_stands')} · 펫 {_개수(c, 'rpg_pets')} · 업적 {_개수(c, 'rpg_achievements')} · 기록·레이드",
        f"🚀 로켓 전부 — 저장 {_개수(c, 'rocket_saves')} · 행성 소유 {_개수(c, 'rocket_planets')} · 공유 설계 {_개수(c, 'rocket_shared')}",
        f"📊 주식·ETF {_개수(c, 'stocks', 'WHERE is_premium IN (0, 1)')}종목 → 전부 {시작가:,}원, 차트·엔진 상태 처음부터 (코인 그대로)",
    ]


def 초기화(conn):
    c = conn.cursor()
    있는 = _있는표(c)
    c.execute("BEGIN IMMEDIATE")
    try:
        c.execute("UPDATE users SET money = '0', balance = '0', last_daily = NULL")
        for 표 in 비울_경제 + 비울_RPG + 비울_로켓:
            if 표 in 있는:
                c.execute(f"DELETE FROM {표}")
        c.execute("DELETE FROM stock_candles WHERE symbol NOT IN (SELECT symbol FROM stocks WHERE is_premium = 2)")
        c.execute("DELETE FROM stock_sim")
        c.execute("UPDATE stocks SET price = ?, base_price = ?, net_flow = '0' WHERE is_premium IN (0, 1)",
                  (str(시작가), f"{시작가:.6f}"))
        if "stock_etfs" in 있는:
            c.execute("UPDATE stock_etfs SET state = NULL")
        새시즌 = 시즌(c) + 1
        c.execute("CREATE TABLE IF NOT EXISTS bot_settings (key TEXT PRIMARY KEY, value TEXT)")
        c.execute("INSERT OR REPLACE INTO bot_settings (key, value) VALUES ('season', ?)", (str(새시즌),))
        c.execute("INSERT OR REPLACE INTO bot_settings (key, value) VALUES ('reset_at', ?)",
                  (datetime.now().isoformat(timespec="seconds"),))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return 새시즌


def _pm2(*인자):
    pm2 = shutil.which("pm2") or "/usr/bin/pm2"
    return subprocess.run([pm2, *인자], capture_output=True, text=True, timeout=120)


def 실행(채널, 실행자):
    시작 = time.time()
    결과 = {"channel": 채널, "user": 실행자, "at": datetime.now().isoformat(timespec="seconds")}
    try:
        _pm2("stop", "bot", "web")
        time.sleep(2)
        sys.path.insert(0, 봇폴더)
        import 백업
        요약 = 백업.백업하기()
        오늘 = os.path.join(백업.백업_폴더, "daily", datetime.now().strftime("%Y-%m-%d"))
        보관 = os.path.join(백업.백업_폴더, "reset", datetime.now().strftime("%Y-%m-%d_%H%M%S"))
        shutil.copytree(오늘, 보관, copy_function=os.link)
        conn = sqlite3.connect(DB, timeout=60)
        새시즌 = 초기화(conn)
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.close()
        결과.update(ok=True, season=새시즌, backup=보관, text=요약, sec=round(time.time() - 시작))
    except Exception as e:
        결과.update(ok=False, error=f"{type(e).__name__}: {e}")
    finally:
        with open(결과_파일, "w", encoding="utf-8") as f:
            json.dump(결과, f, ensure_ascii=False, indent=1)
        _pm2("start", "bot", "web")
    print(datetime.now().isoformat(timespec="seconds"), json.dumps(결과, ensure_ascii=False), flush=True)
    return 결과


def 따로실행(채널, 실행자):
    """봇에서 부른다 — pm2 가 bot 을 멈출 때 같이 죽지 않게 sh 로 한 번 더 떼어 낸다(부모가 바로 끝나 init 밑으로 감)"""
    p = subprocess.Popen(["/bin/sh", "-c", 'nohup setsid "$0" "$@" >> "$LOG" 2>&1 &',
                          sys.executable, os.path.abspath(__file__), "실행", str(채널), str(실행자)],
                         env={**os.environ, "LOG": 로그_파일}, cwd=봇폴더)
    p.wait(timeout=10)


if __name__ == "__main__":
    if sys.argv[1:2] == ["실행"]:
        실행(sys.argv[2] if len(sys.argv) > 2 else None, sys.argv[3] if len(sys.argv) > 3 else None)
    else:
        c = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
        print("\n".join(미리보기(c)))
