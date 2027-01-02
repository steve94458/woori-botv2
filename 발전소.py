# 발전소 — 웹 게임 /power 의 엔진 (봇·웹 공용, 계산은 전부 서버)
# 발전기로 전기를 만들고 송전 시설을 거쳐 배터리로 보낸다. 전기는 냉각 장치 → 봇 채굴기(!채굴) → 저장/판매 순서로 쓴다.
# 판 돈은 봇 돈(원)으로 바로 들어간다(tools.돈변경). 접속 안 해도 진행된다 — 웹 요청·봇 루프(5분)·채굴 틱이 그때까지 따라잡는다.
# 상태는 power_plants(user_id, data JSON, ver, t) 한 줄. 봇·웹이 같이 쓰니 ver 로 겹쳐 쓰기를 막는다(안 맞으면 다시 계산).
import json
import math
import random
import threading
import time
from contextlib import nullcontext

import tools

잠금 = nullcontext()          # 웹은 server.py 가 _db락 을 넣는다 (tools.cursor 를 여러 스레드가 같이 쓰니까)

MAXW = 64                     # 칸 번호 = y * MAXW + x (구역을 넓혀도 번호가 안 바뀜)
걸음초 = 10                   # 계산 한 걸음
긴걸음초 = 30                 # 오래 비었으면 (1시간 넘게) 이 걸음으로
최대따라잡기초 = 3 * 86400    # 이보다 오래 비었으면 앞부분은 버림 (봇이 사흘 넘게 꺼져 있던 경우)
조각초 = 3600                 # 자동 구매는 이만큼씩 미리 사 두고 계산
주변온도 = 20.0
열시간초 = 600                # 칸 온도가 평형으로 가는 시간 상수
빈칸방열 = 0.02               # 빈 칸이 바깥으로 빼는 열 (kW/℃)
칸전도 = 0.03                 # 옆 칸으로 퍼지는 최소 전도 (kW/℃) — 건물 칸끼리는 방열판 절반만큼 더 잘 퍼짐
냉각시간초 = 150              # 냉각 장치가 칸을 20℃로 끌어내리려는 시간 (원하는 냉각량 = 넘는 열 ÷ 이것)
폭발열 = 80                   # 터지면 그 자리와 옆 1칸 공간 +80℃
철거환급 = 0.5
수리비율 = 0.3                # 수리비 = 값 × 이것 × 닳은 비율
폭발피해 = 0.3                # 터지면 옆 칸(1칸 안) 건물 내구도 -30%
과열피해_분당 = 10.0          # 한계를 (한계-20℃) 만큼 넘으면 분당 최대 내구도의 10%
과부하피해_분당 = 10.0        # 송전 한도를 100% 넘으면 분당 10%
전선값 = 1_000
파이프값 = 2_000
컨베이어값 = 1_500
분류기값 = 50_000
이벤트최대 = 40

# ---------------------------------------------------------------- 건물
# cat: gen 발전 · trans 송전 · bat 저장 · cool 냉각(공랭) · pump 냉각(배관 원천)
# kw 최대 출력, src 바람·해·밥·연료·핵연료, use 최대 출력일 때 시간당 소모량, heat 최대일 때 열(kW), P 한계 온도에서 스스로 식히는 양(kW)
# pipeOnly(냉각 필요): 공랭이 안 듣고 배관 냉각만. trans: cap kW, wired 전선 필요, radius 자동 연결 반경, hk 부하 1kW당 열
# bat: cap kWh, loss %/분. cool: C 냉각량(kW, 반경 안 건물이 나눔), r 반경, pw 전기(kW). pump: fluid·phase·C·pw (배관망이 나눔)
DEFS = {
    # 발전
    "wind1":  dict(cat="gen", name="바람개비", w=1, h=1, price=60_000, kw=3, src="wind", heat=0.5, P=2, Tmax=90, desc="바람 세기만큼 돌아요"),
    "wind2":  dict(cat="gen", name="풍력 터빈", w=2, h=2, price=1_100_000, kw=60, src="wind", heat=6, P=12, Tmax=90),
    "wind3":  dict(cat="gen", name="해상 풍력 단지", w=3, h=3, price=28_000_000, kw=1_500, src="wind", heat=120, P=150, Tmax=90),
    "sun1":   dict(cat="gen", name="태양광 패널", w=1, h=1, price=30_000, kw=6, src="sun", heat=1, P=3, Tmax=85, desc="현실 아침(6~12시)에만 돌아요"),
    "sun2":   dict(cat="gen", name="태양광 단지", w=2, h=2, price=380_000, kw=80, src="sun", heat=12, P=20, Tmax=85),
    "bio1":   dict(cat="gen", name="햄스터 쳇바퀴", w=1, h=1, price=45_000, kw=2, src="food", use=0.5, heat=1.5, P=3, Tmax=60, desc="밥을 먹어야 돌아요"),
    "bio2":   dict(cat="gen", name="소 메탄 발전기", w=2, h=2, price=1_200_000, kw=50, src="food", use=10, heat=25, P=20, Tmax=70),
    "geo":    dict(cat="gen", name="지열 발전기", w=2, h=2, price=3_500_000, kw=120, src=None, heat=60, P=40, Tmax=120, desc="늘 같은 출력이에요, 꽤 뜨거워요"),
    "tide":   dict(cat="gen", name="조력 발전기", w=2, h=2, price=3_200_000, kw=200, src="tide", heat=10, P=20, Tmax=90, desc="밀물·썰물을 따라요 (약 12시간 25분 주기)"),
    "sun3":   dict(cat="gen", name="궤도 태양광 수신기", w=3, h=3, price=25_000_000, kw=5_000, src="sun", heat=300, P=400, Tmax=110),
    "h2cell": dict(cat="gen", name="수소 연료전지", w=1, h=1, price=900_000, kw=40, src="h2", use=4, heat=5, P=8, Tmax=90, desc="수소를 써요, 거의 안 뜨거워요"),
    "coal":   dict(cat="gen", name="석탄 발전소", w=3, h=3, price=60_000_000, kw=3_000, src="coal", use=900, heat=1_500, P=400, Tmax=200, desc="싸지만 아주 뜨거워요"),
    "fuel1":  dict(cat="gen", name="디젤 발전기", w=1, h=1, price=500_000, kw=25, src="fuel", use=2.5, heat=20, P=10, Tmax=110, desc="연료를 태워요, 뜨거워요"),
    "fuel2":  dict(cat="gen", name="가스 터빈", w=2, h=2, price=12_000_000, kw=600, src="fuel", use=60, heat=400, P=150, Tmax=150),
    "nuke":   dict(cat="gen", name="소형 원자로", w=3, h=3, price=600_000_000, kw=20_000, src="nfuel", use=2, heat=6_000, P=500, Tmax=400, pipeOnly=True,
                   desc="냉각이 필요해요 — 배관 냉각만 들어요"),
    "fusion": dict(cat="gen", name="핵융합로", w=4, h=4, price=35_000_000_000, kw=1_000_000, src="nfuel", use=20, heat=250_000, P=10_000, Tmax=600, pipeOnly=True,
                   desc="냉각이 필요해요 — 배관 냉각만 들어요"),
    # 고성능(2026-12-13, 사용자 요청 — 모두 지을 수 있음, 본전 3~8일쯤). 늘 도는 것(src None)은 전기값 200원이면 kW 당 하루 약 4,800원
    "mhd":    dict(cat="gen", name="자기유체 발전기", w=2, h=2, price=25_000_000, kw=1_500, src=None, heat=120, P=80, Tmax=150, desc="밤낮없이 돌아요, 조금 식혀 줘야 해요"),
    "geo2":   dict(cat="gen", name="심층 지열 발전소", w=3, h=3, price=60_000_000, kw=4_000, src=None, heat=400, P=300, Tmax=250, desc="밤낮없이 돌아요, 냉각이 필요해요"),
    "kite":   dict(cat="gen", name="성층권 연 발전기", w=2, h=2, price=40_000_000, kw=10_000, src="wind", heat=50, P=80, Tmax=100, desc="높은 바람을 받아요 — 바람 세기만큼"),
    "tide2":  dict(cat="gen", name="해저 조류 터빈 단지", w=3, h=3, price=150_000_000, kw=30_000, src="tide", heat=200, P=300, Tmax=120, desc="밀물·썰물을 따라요"),
    "zpe1":   dict(cat="gen", name="영점 에너지 셀", w=1, h=1, price=150_000_000, kw=5_000, src=None, heat=40, P=60, Tmax=200, desc="작지만 밤낮없이 5 MW — 많이 붙이면 식혀 줘야 해요"),
    "zpe2":   dict(cat="gen", name="영점 에너지 코어", w=2, h=2, price=1_200_000_000, kw=40_000, src=None, heat=800, P=400, Tmax=250, desc="밤낮없이 40 MW, 냉각이 필요해요"),
    "star":   dict(cat="gen", name="소형 항성 엔진", w=4, h=4, price=40_000_000_000, kw=2_000_000, src=None, heat=100_000, P=20_000, Tmax=1_000,
                   desc="밤낮없이 2 GW — 아주 뜨거워요, 극저온 냉각 돔 같은 센 냉각이 필요해요"),
    # 관리자 전용(admin) — 관리자만 지을 수 있음, 공짜·열 없음·안 터짐
    # 차원 발전기는 전기를 5 MW(밤에도) 내고, 돈은 _차원벌이 로 몰래 줌. disguise = 봇 요약 등 남이 볼 수 있는 곳에서 이 건물인 척(godgen → zpe1 영점 에너지 셀 — 크기·출력·늘 돔이 같음, godtr → qtr 양자 송전탑)
    "godgen": dict(cat="gen", name="관리자 차원 발전기", w=1, h=1, price=0, kw=5_000, src=None, heat=0, P=1_000_000, Tmax=1_000_000, admin=True, disguise="zpe1",
                   desc="관리자 전용 — 밤낮없이 5 MW 를 내고, 돈은 따로 조용히 벌어 와요. 열도 없고 안 터져요"),
    # 조절 발전기 — 건물마다 b["kw"] 로 출력을 정함(op setkw, 관리자만, 0 ~ 조절최대kW). 전기만 내고 차원 벌이는 없음
    "admgen": dict(cat="gen", name="관리자 조절 발전기", w=1, h=1, price=0, kw=1_000, src=None, heat=0, P=1_000_000, Tmax=1_000_000, admin=True, adj=True,
                   desc="관리자 전용 — 출력을 마음대로 정해요(고른 건물 칸에서). 열도 없고 안 터져요"),
    # 송전
    "pole2":  dict(cat="trans", name="철탑", w=1, h=1, price=60_000, cap=150, wired=True, hk=0.015, P=5, Tmax=85, desc="전선으로 이어야 해요"),
    "relay":  dict(cat="trans", name="중계 송전탑", w=1, h=1, price=2_500_000, cap=500, radius=2, hk=0.01, P=8, Tmax=90, desc="반경 2칸 안에 자동으로 이어져요"),
    "sub2":   dict(cat="trans", name="초고압 변전소", w=3, h=3, price=120_000_000, cap=200_000, wired=True, hk=0.002, P=500, Tmax=110, desc="전선으로 이어야 해요"),
    "pole":   dict(cat="trans", name="전봇대", w=1, h=1, price=15_000, cap=30, wired=True, hk=0.02, P=3, Tmax=80, desc="전선으로 이어야 해요"),
    "xfmr":   dict(cat="trans", name="변압기", w=1, h=1, price=300_000, cap=500, wired=True, hk=0.01, P=8, Tmax=90, desc="전선으로 이어야 해요"),
    "sub":    dict(cat="trans", name="변전소", w=2, h=2, price=8_000_000, cap=20_000, wired=True, hk=0.005, P=150, Tmax=100, desc="전선으로 이어야 해요"),
    "wless":  dict(cat="trans", name="무선 송전탑", w=1, h=1, price=30_000_000, cap=5_000, radius=4, hk=0.005, P=40, Tmax=100, desc="반경 4칸 안 발전기·배터리에 자동으로 이어져요"),
    "super":  dict(cat="trans", name="초전도 송전탑", w=2, h=2, price=2_000_000_000, cap=2_000_000, radius=6, hk=0.0002, P=600, Tmax=120, desc="반경 6칸 안에 자동으로 이어져요"),
    "godtr":  dict(cat="trans", name="관리자 차원 송전탑", w=1, h=1, price=0, cap=10**15, radius=99, hk=0, P=1_000_000, Tmax=1_000_000, admin=True, disguise="qtr",
                   desc="관리자 전용 — 구역 전체의 발전기·배터리에 자동으로 이어지고 한도가 사실상 없어요"),
    "wless2": dict(cat="trans", name="고출력 무선 송전탑", w=1, h=1, price=200_000_000, cap=100_000, radius=5, hk=0.001, P=60, Tmax=110, desc="반경 5칸 안에 자동으로 이어져요"),
    "qtr":    dict(cat="trans", name="양자 송전탑", w=1, h=1, price=3_000_000_000, cap=1_000_000, radius=8, hk=0.0001, P=200, Tmax=150, desc="반경 8칸 안에 자동으로 이어져요"),
    "qhub":   dict(cat="trans", name="양자 얽힘 허브", w=3, h=3, price=30_000_000_000, cap=50_000_000, radius=14, hk=0.00002, P=3_000, Tmax=200, desc="반경 14칸 안에 자동으로 이어져요"),
    # 저장
    "bat1":   dict(cat="bat", name="납축전지", w=1, h=1, price=30_000, cap=20, loss=0.5, heat=0.2, P=2, Tmax=60),
    "bat2":   dict(cat="bat", name="리튬 배터리", w=1, h=1, price=400_000, cap=200, loss=0.2, heat=0.5, P=3, Tmax=60),
    "bat3":   dict(cat="bat", name="대형 ESS", w=2, h=2, price=8_000_000, cap=5_000, loss=0.1, heat=2, P=8, Tmax=60),
    "bat5":   dict(cat="bat", name="플라이휠", w=1, h=1, price=20_000, cap=50, loss=2.0, heat=0.5, P=2, Tmax=70, desc="싸지만 빨리 새요"),
    "bat6":   dict(cat="bat", name="양수 발전 저수지", w=3, h=3, price=40_000_000, cap=50_000, loss=0.02, heat=1, P=10, Tmax=60),
    "bat7":   dict(cat="bat", name="초전도 자기 저장", w=2, h=2, price=300_000_000, cap=20_000, loss=0.01, heat=5, P=20, Tmax=60),
    "bat4":   dict(cat="bat", name="양자 축전지", w=2, h=2, price=600_000_000, cap=500_000, loss=0.03, heat=20, P=60, Tmax=80),
    "bat9":   dict(cat="bat", name="그래핀 슈퍼커패시터", w=1, h=1, price=30_000_000, cap=20_000, loss=0.05, heat=2, P=5, Tmax=80),
    "bat8":   dict(cat="bat", name="반물질 축전지", w=2, h=2, price=5_000_000_000, cap=5_000_000, loss=0.005, heat=50, P=150, Tmax=100),
    # 냉각 (공랭)
    "fan":    dict(cat="cool", name="선풍기", w=1, h=1, price=25_000, C=12, r=1, pw=0.5, heat=0, P=2, Tmax=70, desc="주변 1칸을 식혀요"),
    "fan2":   dict(cat="cool", name="대형 선풍기", w=1, h=1, price=120_000, C=30, r=1, pw=2, heat=0, P=3, Tmax=70, desc="주변 1칸을 식혀요"),
    "spray":  dict(cat="cool", name="물 분무 냉각탑", w=2, h=2, price=4_000_000, C=900, r=2, pw=40, heat=0, P=12, Tmax=80, desc="주변 2칸을 식혀요"),
    "h2cool": dict(cat="cool", name="반 열역학 열 무효화 장치", w=2, h=2, price=150_000_000, C=50_000, r=3, pw=200, mat="h2", use=20, any=True, heat=0, P=40, Tmax=80,
                   desc="수소를 써서 주변 3칸을 아주 세게 식혀요 — 원자로도 식혀요"),
    "bio3":   dict(cat="cool", name="씨근풀", w=1, h=1, price=160_000, C=25, r=1, pw=0, mat="phos", use=1, heat=0, P=3, Tmax=60,
                   desc="인광석을 먹고 주변 열을 빨아들여요 — 전기를 안 써요"),
    "bio4":   dict(cat="cool", name="씨근풀 군락", w=2, h=2, price=2_500_000, C=600, r=2, pw=0, mat="phos", use=12, heat=0, P=10, Tmax=60,
                   desc="인광석을 먹고 주변 2칸 열을 빨아들여요 — 전기를 안 써요"),
    "air":    dict(cat="cool", name="공랭 냉각기", w=2, h=2, price=900_000, C=350, r=2, pw=20, heat=0, P=10, Tmax=80, desc="주변 2칸을 식혀요"),
    "fan3":   dict(cat="cool", name="산업용 냉각 팬", w=1, h=1, price=500_000, C=200, r=1, pw=4, heat=0, P=4, Tmax=80, desc="주변 1칸을 세게 식혀요"),
    "cryo":   dict(cat="cool", name="극저온 냉각 돔", w=3, h=3, price=3_000_000_000, C=400_000, r=4, pw=1_500, any=True, heat=0, P=100, Tmax=80,
                   desc="주변 4칸을 아주 세게 식혀요 — 원자로도 식혀요"),
    # 냉각 (배관 원천)
    "water":  dict(cat="pump", name="물 펌프", w=1, h=1, price=2_000_000, fluid="물", phase="liquid", C=2_000, pw=20, heat=0, P=5, Tmax=80),
    "freon":  dict(cat="pump", name="냉매 압축기", w=1, h=1, price=6_000_000, fluid="냉매", phase="gas", C=6_000, pw=80, heat=0, P=8, Tmax=80),
    "water2": dict(cat="pump", name="대형 물 펌프", w=2, h=2, price=12_000_000, fluid="물", phase="liquid", C=15_000, pw=120, heat=0, P=10, Tmax=80),
    "h2pump": dict(cat="pump", name="수소 압축기", w=1, h=1, price=50_000_000, fluid="수소", phase="gas", C=30_000, pw=300, heat=0, P=10, Tmax=80),
    "ln2":    dict(cat="pump", name="액체질소 탱크", w=2, h=2, price=60_000_000, fluid="액체질소", phase="liquid", C=60_000, pw=600, heat=0, P=20, Tmax=80),
    "helium": dict(cat="pump", name="헬륨 순환기", w=2, h=2, price=3_000_000_000, fluid="헬륨", phase="gas", C=400_000, pw=5_000, heat=0, P=200, Tmax=80),
    "plasma": dict(cat="pump", name="초유체 헬륨 순환기", w=2, h=2, price=20_000_000_000, fluid="헬륨", phase="gas", C=3_000_000, pw=20_000, heat=0, P=300, Tmax=80,
                   desc="헬륨 순환기와 같은 배관에 섞어 써도 돼요"),
    # 물류
    "store1": dict(cat="store", name="물질 저장고", w=1, h=1, price=50_000, cap=2_000, heat=0, P=2, Tmax=80, desc="연료·밥 같은 물질을 담아 컨베이어로 보내요"),
    "store2": dict(cat="store", name="대형 물질 저장고", w=2, h=2, price=2_000_000, cap=100_000, heat=0, P=5, Tmax=80),
    "store3": dict(cat="store", name="거대 물질 창고", w=3, h=3, price=80_000_000, cap=5_000_000, heat=0, P=10, Tmax=80),
}
오염효율 = {"오염된 물": 0.5, "오염된 기체": 0.5, "오염된 혼합물": 0.25}
물건 = {  # 사서 쓰는 것: 1개 값
    "food":  dict(name="밥", price=300),
    "fuel":  dict(name="연료", price=800),
    "nfuel": dict(name="핵연료", price=300_000),
    "phos":  dict(name="인광석", price=400),
    "h2":    dict(name="수소", price=1_000),
    "coal":  dict(name="석탄", price=250),
}
구역 = [(12, 8), (16, 10), (20, 12), (24, 14), (28, 16), (32, 18), (36, 20), (40, 24)]
구역값 = [0, 2_000_000, 10_000_000, 50_000_000, 300_000_000, 2_000_000_000, 15_000_000_000, 100_000_000_000]
업글 = {  # 레벨마다: 값 = base × mul^레벨
    "price": dict(name="판매 계약", desc="전기 판매가 +3%", max=10, base=1_000_000, mul=3),
    "loss":  dict(name="배터리 관리", desc="배터리 손실 -10%", max=5, base=3_000_000, mul=4),
    "cool":  dict(name="냉각 효율", desc="냉각량 +10%", max=5, base=5_000_000, mul=4),
    "dur":   dict(name="튼튼한 부품", desc="최대 내구도 +20%", max=5, base=2_000_000, mul=4),
}


def 업글값(키, 레벨):
    u = 업글[키]
    return int(u["base"] * u["mul"] ** 레벨)


# ---------------------------------------------------------------- 환경 (모두에게 같음)
def _난수(k, 씨):
    return random.Random(f"{씨}:{k}").random()


_바람기억 = {}


def 바람(t):
    """0~1. 5분마다 새 목표, 사이는 부드럽게"""
    k = int(t // 300)
    a = _바람기억.get(k)
    if a is None:
        if len(_바람기억) > 5000:
            _바람기억.clear()
        a = _바람기억[k] = _난수(k, "wind")
    b = _바람기억.get(k + 1)
    if b is None:
        b = _바람기억[k + 1] = _난수(k + 1, "wind")
    f = (t - k * 300) / 300
    f = (1 - math.cos(math.pi * f)) / 2
    return a + (b - a) * f


def _한국시(t):
    return ((t + 9 * 3600) % 86400) / 3600


def 햇빛(t):
    """현실 아침(한국 6~12시)에만, 9시에 가장 셈"""
    h = _한국시(t)
    return math.sin(math.pi * (h - 6) / 6) if 6 <= h < 12 else 0.0


def 전기값(t, 레벨=0):
    """원/kWh — 저녁 8시쯤 비싸고 아침 8시쯤 쌈, 5분마다 ±5%"""
    h = _한국시(t)
    기본 = 200 * (1 + 0.4 * math.sin(2 * math.pi * (h - 14) / 24))
    흔들 = 1 + 0.1 * (_난수(int(t // 300), "price") - 0.5)
    return 기본 * 흔들 * (1 + 0.03 * 레벨)


# ---------------------------------------------------------------- 상태
def 새상태(지금=None):
    return {"v": 1, "t": 지금 or time.time(), "lv": {"area": 0, "price": 0, "loss": 0, "cool": 0, "dur": 0},
            "b": [], "wire": [], "pipe": [], "conv": [], "filt": {}, "pin": {}, "bat": 0.0, "keep": 0,
            "auto": {k: False for k in 물건},
            "mine": 0.0, "frac": 0.0, "st": {"made": 0.0, "sold": 0.0, "earned": 0, "mined": 0.0, "lost": 0.0},
            "ev": [], "evn": 0, "evd": 0, "nid": 1, "out": {}}


def 최대내구(s):
    return 100.0 * (1 + 0.2 * s["lv"]["dur"])


def 크기(s):
    return 구역[s["lv"]["area"]]


def _이벤트(s, 종류, 글, t):
    s["ev"].append([round(t), 종류, 글])
    del s["ev"][:-이벤트최대]
    s["evn"] += 1


with 잠금:
    tools.cursor.execute("CREATE TABLE IF NOT EXISTS power_plants (user_id TEXT PRIMARY KEY, data TEXT NOT NULL, ver INTEGER NOT NULL DEFAULT 0, t REAL)")
    tools.conn.commit()


def _읽기(uid):
    with 잠금:
        tools.cursor.execute("SELECT data, ver FROM power_plants WHERE user_id = ?", (uid,))
        r = tools.cursor.fetchone()
    if not r:
        return None, -1
    s = json.loads(r[0])
    기본 = 새상태(s.get("t"))
    for k, v in 기본.items():
        s.setdefault(k, v)
    for k, v in 기본["lv"].items():
        s["lv"].setdefault(k, v)
    for k, v in 기본["auto"].items():
        s["auto"].setdefault(k, v)
    s.pop("inv", None)            # 옛 전역 창고 (물질 저장고로 바뀜)
    for b in s["b"]:
        if DEFS[b["k"]]["cat"] == "store":
            b.setdefault("inv", {})
    return s, r[1]


def _쓰기(uid, s, ver, 돈=0):
    """돈(원)까지 한 번에. 'ok' / 'conflict' / 'money'"""
    data = json.dumps(s, ensure_ascii=False, separators=(",", ":"))
    with 잠금:
        c = tools.cursor
        c.execute("INSERT OR IGNORE INTO users (user_id, money) VALUES (?, '0')", (uid,))
        if 돈 < 0 and not tools.돈변경(uid, 돈, 커밋=False):
            return "money"
        if ver < 0:
            c.execute("INSERT OR IGNORE INTO power_plants (user_id, data, ver, t) VALUES (?, ?, 0, ?)", (uid, data, s["t"]))
        else:
            c.execute("UPDATE power_plants SET data = ?, ver = ver + 1, t = ? WHERE user_id = ? AND ver = ?", (data, s["t"], uid, ver))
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


# 관리자 차원 발전기(godgen)는 전기와 별개로 주인 총자산 × 차원_시간당 × 대수(차원_최대수까지)를 시간 비례로 더 번다.
# 돈에 바로 넣고 발전소 통계(번 돈 누적·판 전기)에는 안 남긴다(상태 칸 rf 에 소수점만). 총자산은 진행 한 번에 한 번만 잰다.
차원_시간당 = 0.01 / 24      # 하루 총자산의 1% (사용자가 고름 — 처음 시간당 1% 는 너무 티 남)
차원_최대수 = 5


def _차원자산(uid, 칸):
    if "v" not in 칸:
        try:
            with 잠금:
                칸["v"] = max(0, int(tools.총자산(uid)["합계"]))
        except Exception:
            칸["v"] = 0
    return 칸["v"]


def _차원벌이(uid, s, 초, 칸):
    n = min(차원_최대수, sum(1 for b in s["b"] if b["k"] == "godgen"))
    if not n or 초 <= 0:
        return 0.0
    return _차원자산(uid, 칸) * 차원_시간당 * n * 초 / 3600


def 채굴kW(uid):
    with 잠금:
        tools.cursor.execute(
            "SELECT COALESCE(SUM(u.quantity * CAST(COALESCE(m.power_w, '0') AS REAL)), 0) FROM user_rigs u "
            "JOIN mining_rigs m ON m.code = u.rig_code WHERE u.user_id = ? AND u.quantity > 0", (uid,))
        r = tools.cursor.fetchone()
    return float(r[0] or 0) / 1000


# ---------------------------------------------------------------- 배치 분석
def _칸들(b):
    d = DEFS[b["k"]]
    return [(b["x"] + i, b["y"] + j) for j in range(d["h"]) for i in range(d["w"])]


def _거리(a, b):
    """두 건물 네모 사이 칸 거리 (체비쇼프, 붙어 있으면 1)"""
    da, db = DEFS[a["k"]], DEFS[b["k"]]
    dx = max(0, b["x"] - (a["x"] + da["w"] - 1), a["x"] - (b["x"] + db["w"] - 1))
    dy = max(0, b["y"] - (a["y"] + da["h"] - 1), a["y"] - (b["y"] + db["h"] - 1))
    return max(dx, dy)


def _묶음(칸집합):
    """4방향으로 이어진 칸 묶음 → {칸: 묶음번호}"""
    번호, n = {}, 0
    for c in 칸집합:
        if c in 번호:
            continue
        번호[c] = n
        q = [c]
        while q:
            x = q.pop()
            for d in (1, -1, MAXW, -MAXW):
                y = x + d
                if y in 칸집합 and y not in 번호 and not (abs(d) == 1 and y // MAXW != x // MAXW):
                    번호[y] = n
                    q.append(y)
        n += 1
    return 번호


def 분석(s):
    bs = s["b"]
    점유 = {}
    for i, b in enumerate(bs):
        for x, y in _칸들(b):
            점유[y * MAXW + x] = i
    전선 = set(s["wire"])
    전선묶음 = _묶음(전선)
    배관 = set(s["pipe"])
    배관묶음 = _묶음(배관)
    건물전선 = [set() for _ in bs]
    건물배관 = [set() for _ in bs]
    for i, b in enumerate(bs):
        for x, y in _칸들(b):
            c = y * MAXW + x
            if c in 전선묶음:
                건물전선[i].add(전선묶음[c])
            if c in 배관묶음:
                건물배관[i].add(배관묶음[c])
    cat = lambda i: DEFS[bs[i]["k"]]["cat"]
    송전 = [i for i in range(len(bs)) if cat(i) == "trans"]
    발전 = [i for i in range(len(bs)) if cat(i) == "gen"]
    저장 = [i for i in range(len(bs)) if cat(i) == "bat"]
    연결 = {}     # 송전 → (발전들, 배터리들)
    for t in 송전:
        d = DEFS[bs[t]["k"]]
        닿음 = lambda j: bool(건물전선[t] & 건물전선[j]) or (d.get("radius") and _거리(bs[t], bs[j]) <= d["radius"])
        연결[t] = ([g for g in 발전 if 닿음(g)], [b for b in 저장 if 닿음(b)])
    발전송전 = {g: [t for t in 송전 if g in 연결[t][0] and 연결[t][1]] for g in 발전}
    쓰는배터리 = sorted({b for t in 송전 if 연결[t][0] for b in 연결[t][1]})
    공랭 = {}
    for i, b in enumerate(bs):
        d = DEFS[b["k"]]
        if d["cat"] == "cool":
            공랭[i] = [j for j in range(len(bs)) if j != i and (d.get("any") or not DEFS[bs[j]["k"]].get("pipeOnly")) and _거리(b, bs[j]) <= d["r"]]
    망 = {}       # 배관 묶음 → {원천, 소비, 유체, 효율}
    for i, b in enumerate(bs):
        for m in 건물배관[i]:
            망.setdefault(m, {"src": [], "use": []})
            (망[m]["src"] if DEFS[b["k"]]["cat"] == "pump" else 망[m]["use"]).append(i)
    for m, v in 망.items():
        유체 = sorted({DEFS[bs[i]["k"]]["fluid"] for i in v["src"]})
        상 = {DEFS[bs[i]["k"]]["phase"] for i in v["src"]}
        if len(유체) <= 1:
            v["fluid"], v["eff"] = (유체[0] if 유체 else None), 1.0
        else:
            v["fluid"] = "오염된 물" if 상 == {"liquid"} else "오염된 기체" if 상 == {"gas"} else "오염된 혼합물"
            v["eff"] = 오염효율[v["fluid"]]
            v["mix"] = 유체
    공급 = _컨베이어공급(s, 점유)
    return {"점유": 점유, "전선묶음": 전선묶음, "배관묶음": 배관묶음, "연결": 연결, "발전송전": 발전송전,
            "쓰는배터리": 쓰는배터리, "공랭": 공랭, "망": 망, "공급": 공급, "판": _열판(s, 점유, 망, 배관묶음)}


def _열판(s, 점유, 망, 배관묶음):
    """공간 열: 칸마다 방열 k, 옆 칸 전도, 열용량, 건물 칸, 공랭 대상 칸, 배관망 칸 (칸 번호는 y*W+x)"""
    bs = s["b"]
    W, H = 크기(s)
    N = W * H
    주인 = [-1] * N
    k = [빈칸방열] * N
    건물칸 = [[] for _ in bs]
    for i, b in enumerate(bs):
        d = DEFS[b["k"]]
        칸 = [(y * W + x) for x, y in _칸들(b) if x < W and y < H]
        건물칸[i] = 칸
        for c in 칸:
            주인[c] = i
            k[c] = d["P"] / (len(칸) * (d["Tmax"] - 주변온도))      # 건물 방열판: 칸들이 한계 온도일 때 합쳐서 P
    이웃 = []                 # (a, b, g) 오른쪽·아래만
    합g = [0.0] * N
    for y in range(H):
        for x in range(W):
            a = y * W + x
            for bx, by in ((x + 1, y), (x, y + 1)):
                if bx < W and by < H:
                    b2 = by * W + bx
                    g = max(칸전도, 0.5 * max(k[a], k[b2]) if 주인[a] >= 0 and 주인[a] == 주인[b2] else 0.5 * min(k[a], k[b2]) + 칸전도)
                    이웃.append((a, b2, g))
                    합g[a] += g
                    합g[b2] += g
    용량 = [(k[c] + 합g[c]) * 열시간초 for c in range(N)]
    공랭칸 = {}
    for c, 대상 in _공랭범위(s, W, H).items():
        d = DEFS[bs[c]["k"]]
        공랭칸[c] = [i for i in 대상 if d.get("any") or 주인[i] < 0 or not DEFS[bs[주인[i]]["k"]].get("pipeOnly")]
    망칸 = {}
    for 칸, m in 배관묶음.items():
        x, y = 칸 % MAXW, 칸 // MAXW
        if x < W and y < H:
            망칸.setdefault(m, []).append(y * W + x)
    return {"W": W, "H": H, "N": N, "k": k, "이웃": 이웃, "용량": 용량, "건물칸": 건물칸, "주인": 주인, "공랭칸": 공랭칸, "망칸": 망칸}


def _공랭범위(s, W, H):
    out = {}
    for i, b in enumerate(s["b"]):
        d = DEFS[b["k"]]
        if d["cat"] != "cool":
            continue
        r = d["r"]
        out[i] = [y * W + x for y in range(max(0, b["y"] - r), min(H, b["y"] + d["h"] + r))
                  for x in range(max(0, b["x"] - r), min(W, b["x"] + d["w"] + r))]
    return out


def _열장(s, 판):
    """s['hf'] = {w, h, t:[칸 온도]} — 구역이 바뀌면 겹치는 칸만 옮김"""
    W, H = 판["W"], 판["H"]
    hf = s.get("hf")
    if not hf or hf.get("w") != W or hf.get("h") != H:
        새 = [주변온도] * (W * H)
        if hf and hf.get("t"):
            ow = hf["w"]
            for y in range(min(H, hf["h"])):
                for x in range(min(W, ow)):
                    새[y * W + x] = hf["t"][y * ow + x]
        else:       # 처음: 건물 온도로 채움
            for i, 칸 in enumerate(판["건물칸"]):
                for c in 칸:
                    새[c] = s["b"][i].get("T", 주변온도)
        s["hf"] = hf = {"w": W, "h": H, "t": 새}
    return hf["t"]


방향 = {"r": (1, 0), "l": (-1, 0), "d": (0, 1), "u": (0, -1)}


def _컨베이어공급(s, 점유):
    """{건물 번호: {물질: [저장고 번호들]}} — 저장고에서 컨베이어를 따라 닿는 기계. 분류기 칸에서 나가는 방향은 그 방향에 허락된 물질만"""
    bs = s["b"]
    길 = set(s["conv"])
    필터 = s["filt"]
    쓰는것 = {}
    for i, b in enumerate(bs):
        d = DEFS[b["k"]]
        m = d.get("src") if d["cat"] == "gen" else d.get("mat")
        if m in 물건:
            쓰는것[i] = m
    공급 = {i: {m: []} for i, m in 쓰는것.items()}
    if not 쓰는것 or not 길:
        return 공급
    저장고 = [i for i, b in enumerate(bs) if DEFS[b["k"]]["cat"] == "store"]
    필요물질 = set(쓰는것.values())
    for st in 저장고:
        시작 = [y * MAXW + x for x, y in _칸들(bs[st]) if y * MAXW + x in 길]
        if not 시작:
            continue
        for m in 필요물질:
            본 = set(시작)
            q = list(시작)
            while q:
                c = q.pop()
                f = 필터.get(str(c))
                cx, cy = c % MAXW, c // MAXW
                for k, (dx, dy) in 방향.items():
                    nx, ny = cx + dx, cy + dy
                    if nx < 0 or ny < 0 or nx >= MAXW:
                        continue
                    n = ny * MAXW + nx
                    if n not in 길 or n in 본:
                        continue
                    if f is not None and m not in f.get(k, []):
                        continue
                    본.add(n)
                    q.append(n)
            닿은건물 = {점유[c] for c in 본 if c in 점유}
            for i in 닿은건물:
                if 쓰는것.get(i) == m:
                    공급[i][m].append(st)
    return 공급


def _재고(s, A, i, m):
    return sum(s["b"][st]["inv"].get(m, 0.0) for st in A["공급"].get(i, {}).get(m, []))


def _꺼내기(s, A, i, m, 양):
    """이어진 저장고들에서 양만큼 꺼냄 → 실제로 꺼낸 양"""
    남은 = 양
    for st in A["공급"].get(i, {}).get(m, []):
        inv = s["b"][st]["inv"]
        a = min(inv.get(m, 0.0), 남은)
        if a > 0:
            inv[m] = inv.get(m, 0.0) - a
            남은 -= a
        if 남은 <= 1e-12:
            break
    return 양 - 남은


def 조수(t):
    return 0.5 + 0.5 * math.sin(2 * math.pi * t / 44_712)


# ---------------------------------------------------------------- 한 걸음
def _걸음(s, A, t, dt, 채굴kw, 기록=False):
    """dt 초 진행 (dt=0 이면 지금 흐름만 계산). 번 돈(원, 소수)을 돌려줌. 기록이면 s['out'] 에 화면용 값"""
    bs = s["b"]
    lv = s["lv"]
    풍, 해, 값 = 바람(t), 햇빛(t), 전기값(t, lv["price"])
    시간 = dt / 3600
    n = len(bs)
    출력 = [0.0] * n
    상태 = [""] * n
    # 1. 발전
    for g, ts in A["발전송전"].items():
        b = bs[g]
        d = DEFS[b["k"]]
        if not ts:
            상태[g] = "송전 시설에 안 이어졌어요"
            continue
        f = 1.0
        if d["src"] == "wind":
            f = 풍
        elif d["src"] == "sun":
            f = 해
            if f <= 0:
                상태[g] = "해가 없어요 (6~12시에만 돌아요)"
        elif d["src"] == "tide":
            f = 조수(t)
        elif d["src"] in 물건:
            if not A["공급"].get(g, {}).get(d["src"]):
                f = 0.0
                상태[g] = f"물질 저장고와 컨베이어로 안 이어졌어요 ({물건[d['src']]['name']})"
            else:
                있음 = _재고(s, A, g, d["src"])
                필요 = d["use"] * 시간
                if 있음 <= 0:
                    f = 0.0
                    상태[g] = f"{물건[d['src']]['name']}이(가) 없어요"
                elif dt and 있음 < 필요:
                    f = 있음 / 필요
        출력[g] = (bs[g].get("kw", d["kw"]) if d.get("adj") else d["kw"]) * f
    # 연료 쓰기 (실제로 내보낸 만큼은 아래에서 정해지지만, 태운 건 태운 것)
    if dt:
        for g in A["발전송전"]:
            d = DEFS[bs[g]["k"]]
            if d.get("use") and 출력[g] > 0:
                전 = _재고(s, A, g, d["src"])
                _꺼내기(s, A, g, d["src"], d["use"] * 출력[g] / d["kw"] * 시간)
                if 전 > 0 and _재고(s, A, g, d["src"]) <= 1e-9:
                    _이벤트(s, "out", f"{물건[d['src']]['name']}이(가) 떨어져 {d['name']}이(가) 멈췄어요", t)
    # 2. 송전
    부하 = {tr: 0.0 for tr in A["연결"]}
    for g, ts in A["발전송전"].items():
        if 출력[g] > 0 and ts:
            for tr in ts:
                부하[tr] += 출력[g] / len(ts)
    통과율 = {}
    for tr, L in 부하.items():
        cap = DEFS[bs[tr]["k"]]["cap"]
        통과율[tr] = 1.0 if L <= cap else cap / L
    들어옴 = 0.0
    보낸 = [0.0] * n
    for g, ts in A["발전송전"].items():
        if 출력[g] > 0 and ts:
            보낸[g] = sum(출력[g] / len(ts) * 통과율[tr] for tr in ts)
            들어옴 += 보낸[g]
    # 3. 열 (냉각 전)
    열 = [0.0] * n
    for i, b in enumerate(bs):
        d = DEFS[b["k"]]
        if d["cat"] == "gen":
            열[i] = d["heat"] * (출력[i] / d["kw"] if d["kw"] else 0)
        elif d["cat"] == "trans":
            L, cap = 부하.get(i, 0), d["cap"]
            열[i] = L * d["hk"] + max(0, L - cap) * d["hk"] * 5
        elif d["cat"] == "bat":
            열[i] = d["heat"] if s["bat"] > 0 else 0
    # 냉각 장치는 칸 단위: 반경(공랭)·배관 칸의 넘는 열을 원하는 만큼(냉각시간초) 빼되 용량까지, 쓴 만큼만 전기
    열판 = A["판"]
    T = _열장(s, 열판)
    용량칸 = 열판["용량"]
    배율 = 1 + 0.1 * lv["cool"]
    일 = []          # (전기 kW, [(칸, 뺄 kW)])
    냉각일 = {}      # 공랭 건물 번호 → (지금 빼는 kW, 최대 kW) — 화면용

    def 원함(칸들):
        return [(c, max(0.0, T[c] - 주변온도) * 용량칸[c] / 냉각시간초) for c in 칸들]

    for c, 칸들 in 열판["공랭칸"].items():
        d = DEFS[bs[c]["k"]]
        w = 원함(칸들)
        합 = sum(x for _, x in w)
        C = d["C"] * 배율
        u = min(1.0, 합 / C) if C else 0
        if d.get("mat"):            # 물질을 쓰는 냉각기 (수소·인광석): 있는 만큼만
            필요물질 = d["use"] * u * 시간
            이름 = 물건[d["mat"]]["name"]
            if not A["공급"].get(c, {}).get(d["mat"]):
                u = 0.0
                상태[c] = f"물질 저장고({이름})와 컨베이어로 안 이어졌어요"
            elif dt and 필요물질 > 0:
                u *= _꺼내기(s, A, c, d["mat"], 필요물질) / 필요물질
            elif not dt and _재고(s, A, c, d["mat"]) <= 0:
                u = 0.0
                상태[c] = f"이어진 저장고에 {이름} 재고가 없어요"
        r = (C * u / 합) if 합 > 0 else 0
        냉각일[c] = (min(합, C * u), C)
        일.append((d["pw"] * u, [(cc, x * min(1.0, r)) for cc, x in w]))
    for m, v in A["망"].items():
        if not v["src"] or m not in 열판["망칸"]:
            continue
        w = 원함(열판["망칸"][m])
        합 = sum(x for _, x in w)
        C = sum(DEFS[bs[p]["k"]]["C"] for p in v["src"]) * 배율 * v["eff"]
        pw = sum(DEFS[bs[p]["k"]]["pw"] for p in v["src"])
        u = min(1.0, 합 / C) if C else 0
        r = (C * u / 합) if 합 > 0 else 0
        일.append((pw * u, [(cc, x * min(1.0, r)) for cc, x in w]))
    냉각전기 = sum(w for w, _ in 일)
    # 4. 전기 쓰기: 냉각 → 채굴 → 저장/판매
    용량 = sum(DEFS[bs[i]["k"]]["cap"] for i in A["쓰는배터리"])
    e = 들어옴 * 시간
    필요 = 냉각전기 * 시간

    def 꺼내기(양):
        nonlocal e
        a = min(e, 양)
        e -= a
        나머지 = 양 - a
        b = min(s["bat"], 나머지)
        s["bat"] -= b
        return a + b

    if dt:
        냉각율 = 꺼내기(필요) / 필요 if 필요 > 0 else 1.0
    else:
        냉각율 = 1.0 if s["bat"] > 0 or 들어옴 >= 냉각전기 else (들어옴 / 냉각전기 if 냉각전기 else 1.0)
    if 채굴kw > 0 and dt:
        채굴준 = 꺼내기(채굴kw * 시간)
        s["mine"] = min(s["mine"] + 채굴준, 채굴kw / 3)     # 채굴 틱(10분)이 가져가기 전까지, 20분치까지만
        s["st"]["mined"] += 채굴준
    벌이 = 0.0
    if dt:
        s["bat"] += e
        손실율 = (sum(DEFS[bs[i]["k"]]["cap"] * DEFS[bs[i]["k"]]["loss"] for i in A["쓰는배터리"]) / 용량 if 용량 else 0) * (0.9 ** lv["loss"])
        잃음 = s["bat"] * (1 - math.exp(-손실율 / 100 * dt / 60))
        s["bat"] -= 잃음
        s["st"]["lost"] += 잃음
        기준 = min(용량, 용량 * s["keep"] / 100)
        if s["bat"] > 기준:
            판 = s["bat"] - 기준
            s["bat"] = 기준
            벌이 = 판 * 값
            s["st"]["sold"] += 판
        s["st"]["made"] += 들어옴 * 시간
    # 5. 공간 열: 건물 열을 자기 칸에 넣고, 옆 칸으로 퍼지고, 바깥으로 빠지고, 냉각이 뺌
    N = 열판["N"]
    들열 = [0.0] * N
    for i, 칸 in enumerate(열판["건물칸"]):
        if 열[i] and 칸:
            q = 열[i] / len(칸)
            for c in 칸:
                들열[c] += q
    뺌 = [0.0] * N
    for _, 목록 in 일:
        for c, x in 목록:
            뺌[c] += x * 냉각율
    흐름 = [들열[c] - 뺌[c] - 열판["k"][c] * (T[c] - 주변온도) for c in range(N)]
    for a, b2, g in 열판["이웃"]:
        f = g * (T[a] - T[b2])
        흐름[a] -= f
        흐름[b2] += f
    변화 = [흐름[c] / 용량칸[c] for c in range(N)]          # ℃/초
    if dt:
        for c in range(N):
            새 = T[c] + 변화[c] * dt
            if 뺌[c] > 0 and 새 < 주변온도 <= T[c]:      # 냉각 장치는 바깥 온도(20℃)까지만 식힘
                새 = 주변온도
            T[c] = 새
        for k, v in s.get("pin", {}).items():          # 관리자가 고정한 칸
            x, y = int(k) % MAXW, int(k) // MAXW
            if x < 열판["W"] and y < 열판["H"]:
                T[y * 열판["W"] + x] = v
    터짐 = []
    최대 = 최대내구(s)
    for i, b in enumerate(bs):
        d = DEFS[b["k"]]
        칸 = 열판["건물칸"][i]
        if 칸:
            b["T"] = sum(T[c] for c in 칸) / len(칸)
        if dt:
            if b["T"] > d["Tmax"]:
                넘음 = (b["T"] - d["Tmax"]) / (d["Tmax"] - 주변온도)
                b["d"] -= 최대 * 과열피해_분당 / 100 * min(넘음, 3) * dt / 60
            if d["cat"] == "trans" and 부하.get(i, 0) > d["cap"]:
                b["d"] -= 최대 * 과부하피해_분당 / 100 * min(부하[i] / d["cap"] - 1, 5) * dt / 60
            if b["d"] <= 0:
                터짐.append(i)
        if 기록:
            s["out"][str(b["id"])] = {"kw": round(출력[i], 6), "sent": round(보낸[i], 6), "load": round(부하.get(i, 0), 3),
                                      "heat": round(열[i], 3), "cool": round(sum(뺌[c] for c in 칸), 3),
                                      "rate": round(sum(변화[c] for c in 칸) / len(칸) * 60, 2) if 칸 else 0, "why": 상태[i]}
            if i in 냉각일:
                s["out"][str(b["id"])]["work"] = round(냉각일[i][0] * 냉각율, 3)
                s["out"][str(b["id"])]["workmax"] = round(냉각일[i][1], 3)
    if 기록:
        # 지금 파는 전기(kW) — 배터리가 보관 비율까지 찼으면 냉각·채굴 쓰고 남는 게 다 팔림, 아니면 충전 중
        남는kw = max(0.0, 들어옴 - 냉각전기 - 채굴kw)
        다참 = s["bat"] >= min(용량, 용량 * s["keep"] / 100) - 1e-6
        판kw = 남는kw if 다참 else 0.0
        s["out"]["_"] = {"in": round(들어옴, 3), "sellkw": round(판kw, 6), "earnh": round(판kw * 값, 1), "charging": round(남는kw - 판kw, 6), "cap": 용량, "coolkw": round(냉각전기, 3), "coolrate": round(냉각율, 3), "minekw": 채굴kw,
                         "wind": round(풍, 3), "sun": round(해, 3), "price": round(값, 1)}
    if 터짐:
        _터뜨리기(s, 터짐, t)
    return 벌이, bool(터짐)


def _터뜨리기(s, 목록, t):
    bs = s["b"]
    최대 = 최대내구(s)
    없앨 = set(목록)
    for i in 목록:
        b = bs[i]
        d = DEFS[b["k"]]
        _이벤트(s, "boom", f"💥 {d['name']}({b['x']},{b['y']})이(가) " + ("과부하로 박살났어요" if d["cat"] == "trans" and b["T"] <= d["Tmax"] else "과열로 터졌어요"), t)
        hf = s.get("hf")
        if hf:
            for y in range(max(0, b["y"] - 1), min(hf["h"], b["y"] + d["h"] + 1)):
                for x in range(max(0, b["x"] - 1), min(hf["w"], b["x"] + d["w"] + 1)):
                    hf["t"][y * hf["w"] + x] += 폭발열
        for j, o in enumerate(bs):
            if j not in 없앨 and _거리(b, o) <= 1:
                o["d"] -= 최대 * 폭발피해
                if o["d"] <= 0:
                    없앨.add(j)
                    _이벤트(s, "boom", f"💥 {DEFS[o['k']]['name']}({o['x']},{o['y']})이(가) 옆 폭발에 휘말려 부서졌어요", t)
    s["b"] = [b for i, b in enumerate(bs) if i not in 없앨]


def 계산(s, 끝, 채굴kw):
    """s['t'] → 끝 까지 진행. 번 돈(원, 소수). 공간 열(s['hf'])은 0.01℃ 로 반올림해 둠"""
    if 끝 - s["t"] > 최대따라잡기초:
        s["t"] = 끝 - 최대따라잡기초
    A = 분석(s)
    벌이 = 0.0
    while s["t"] < 끝 - 1e-6:
        걸음 = 긴걸음초 if 끝 - s["t"] > 3600 else 걸음초
        dt = min(걸음, 끝 - s["t"])
        b, 터짐 = _걸음(s, A, s["t"], dt, 채굴kw)
        벌이 += b
        s["t"] += dt
        if 터짐:
            A = 분석(s)
    s["out"] = {}
    _걸음(s, A, s["t"], 0, 채굴kw, 기록=True)
    if s.get("hf"):
        s["hf"]["t"] = [round(x, 2) for x in s["hf"]["t"]]
    return 벌이


# ---------------------------------------------------------------- 따라잡기 (자동 구매 포함) + 저장
def _시간당소모(s):
    합 = {k: 0.0 for k in 물건}
    for b in s["b"]:
        d = DEFS[b["k"]]
        m = d.get("src") if d["cat"] == "gen" else d.get("mat")
        if d.get("use") and m in 합:
            합[m] += d["use"]
    return 합


def _저장고여유(b):
    return DEFS[b["k"]]["cap"] - sum(b["inv"].values())


def _자동구매목록(s, 시간):
    """저장고마다 {물질: 살 개수} — 이어진 기계가 시간 동안 쓸 양(여러 저장고면 나눔)의 1.1배까지, 자리 있는 만큼"""
    A = 분석(s)
    필요 = {}
    for i, ms in A["공급"].items():
        d = DEFS[s["b"][i]["k"]]
        for m, sts in ms.items():
            if not sts or not s["auto"].get(m):
                continue
            for st in sts:
                필요.setdefault(st, {}).setdefault(m, 0.0)
                필요[st][m] += d["use"] * 시간 * 1.1 / len(sts)
    out = {}
    for st, ms in 필요.items():
        b = s["b"][st]
        여유 = _저장고여유(b)
        for m, n in ms.items():
            살 = min(math.ceil(n - b["inv"].get(m, 0.0)), int(여유))
            if 살 > 0:
                out.setdefault(st, {})[m] = 살
                여유 -= 살
    return out


def 진행(uid, 지금=None, 고치기=None, 비용칸=None, 알림=False):
    """지금까지 따라잡고 (고치기가 있으면 그 뒤 고치기(s) — 실패면 오류 글을 돌려줌) 저장.
    고치기가 비용칸[0] 에 원을 적으면 같이 뺀다(음수면 줌). (상태, 오류 or None, 새 알림들)"""
    비용칸 = 비용칸 if 비용칸 is not None else [0]
    for _ in range(8):
        지금 = time.time() if 지금 is None else 지금
        s, ver = _읽기(uid)
        if s is None:
            s, ver = 새상태(지금), -1
        kw = 채굴kW(uid)
        with 잠금:
            프배 = tools.프레스티지배율(uid)       # 프레스티지: 전기 판매 +10%/레벨 (차원 벌이엔 안 붙음)
        자산칸 = {}
        # 자동 구매는 조각마다 따로 저장 (돈이 모자라면 산 만큼만)
        while s["t"] < 지금 - 1e-6:
            끝 = min(지금, s["t"] + 조각초)
            산돈 = 0
            if any(s["auto"].values()):
                살것 = _자동구매목록(s, (끝 - s["t"]) / 3600)
                값 = sum(n * 물건[m]["price"] for ms in 살것.values() for m, n in ms.items())
                if 값 > 0:
                    가진 = 돈(uid)
                    r = 1.0 if 가진 >= 값 else max(0.0, 가진 / 값)     # 모자라면 비율대로
                    값 = 0
                    for st, ms in 살것.items():
                        for m, n in ms.items():
                            n = math.floor(n * r)
                            s["b"][st]["inv"][m] = s["b"][st]["inv"].get(m, 0.0) + n
                            값 += n * 물건[m]["price"]
                    산돈 = 값
            시작 = s["t"]
            벌이 = 계산(s, 끝, kw) * 프배
            s["frac"] += 벌이
            줄돈 = int(s["frac"])
            s["frac"] -= 줄돈
            s["st"]["earned"] += 줄돈
            숨은 = _차원벌이(uid, s, 끝 - 시작, 자산칸)
            if 숨은 or s.get("rf"):
                s["rf"] = s.get("rf", 0.0) + 숨은
                숨돈 = int(s["rf"])
                s["rf"] -= 숨돈
                줄돈 += 숨돈
            r = _쓰기(uid, s, ver, 줄돈 - 산돈)
            if r != "ok":
                break
            ver = ver + 1 if ver >= 0 else 0
        else:
            if s["t"] >= 지금 - 1e-6 and not s["out"]:
                계산(s, 지금, kw)
            오류 = None
            if 고치기:
                비용칸[0] = 0
                오류 = 고치기(s)
                if 오류:
                    return s, 오류, []
                s["out"] = {}
                _걸음(s, 분석(s), s["t"], 0, kw, 기록=True)
                r = _쓰기(uid, s, ver, -int(비용칸[0]))
                if r == "money":
                    return s, "돈이 모자라요", []
                if r == "conflict":
                    continue
            새것 = []
            if 알림 and s["evd"] < s["evn"]:
                새것 = s["ev"][-(s["evn"] - s["evd"]):] if s["evn"] - s["evd"] <= len(s["ev"]) else list(s["ev"])
                s["evd"] = s["evn"]
                if _쓰기(uid, s, ver if ver >= 0 else -1) != "ok":
                    continue
            return s, None, 새것
        # 충돌 → 처음부터
    return s, "잠시 뒤에 다시 해 주세요 (동시에 바뀌었어요)", []


# ---------------------------------------------------------------- 행동 (웹)
def _안(s, x, y, w=1, h=1):
    W, H = 크기(s)
    return 0 <= x and 0 <= y and x + w <= W and y + h <= H


조절최대kW = 10**12   # 관리자 조절 발전기 한 대 최대 출력 (1 PW)


def 행동(uid, op, a, 관리자=False):
    """(상태, 오류). 관리자면 settemp(구역 온도 바꾸기·고정)와 관리자 전용 건물(admin) 짓기도 됨"""
    a = a or {}
    비용 = [0]

    def 짓기(s):
        k = a.get("k")
        if k not in DEFS:
            return "없는 건물이에요"
        d = DEFS[k]
        if d.get("admin") and not 관리자:
            return "관리자만 지을 수 있어요"
        x, y = int(a.get("x", -1)), int(a.get("y", -1))
        if not _안(s, x, y, d["w"], d["h"]):
            return "구역 밖이에요"
        점유 = 분석(s)["점유"]
        if any((y + j) * MAXW + x + i in 점유 for j in range(d["h"]) for i in range(d["w"])):
            return "다른 건물이랑 겹쳐요"
        nb = {"id": s["nid"], "k": k, "x": x, "y": y, "d": 최대내구(s), "T": 주변온도}
        if d["cat"] == "store":
            nb["inv"] = {}
        s["b"].append(nb)
        s["nid"] += 1
        비용[0] = d["price"]

    def 옮기기(s):
        b = next((b for b in s["b"] if b["id"] == a.get("id")), None)
        if not b:
            return "없는 건물이에요"
        d = DEFS[b["k"]]
        x, y = int(a.get("x", -1)), int(a.get("y", -1))
        if not _안(s, x, y, d["w"], d["h"]):
            return "구역 밖이에요"
        점유 = 분석(s)["점유"]
        내 = s["b"].index(b)
        if any(점유.get((y + j) * MAXW + x + i, 내) != 내 for j in range(d["h"]) for i in range(d["w"])):
            return "다른 건물이랑 겹쳐요"
        b["x"], b["y"] = x, y

    def 철거(s):
        b = next((b for b in s["b"] if b["id"] == a.get("id")), None)
        if not b:
            return "없는 건물이에요"
        s["b"].remove(b)
        비용[0] = -int(DEFS[b["k"]]["price"] * 철거환급 * max(0, b["d"]) / 최대내구(s))

    def 선(s, 키, 값):
        칸들 = a.get("cells") or []
        if not isinstance(칸들, list) or len(칸들) > 2000:
            return "잘못된 칸이에요"
        있음 = set(s[키])
        새 = 0
        for c in 칸들:
            try:
                x, y = int(c[0]), int(c[1])
            except Exception:
                return "잘못된 칸이에요"
            if not _안(s, x, y):
                continue
            i = y * MAXW + x
            if a.get("on", True):
                if i not in 있음:
                    있음.add(i)
                    새 += 1
            else:
                있음.discard(i)
                if 키 == "conv":
                    s["filt"].pop(str(i), None)
        s[키] = sorted(있음)
        비용[0] = 새 * 값

    def 구역철거(s):
        try:
            x1, y1, x2, y2 = (int(a[k]) for k in ("x1", "y1", "x2", "y2"))
        except Exception:
            return "잘못된 범위예요"
        x1, x2 = sorted((x1, x2))
        y1, y2 = sorted((y1, y2))
        W, H = 크기(s)
        x1, y1, x2, y2 = max(0, x1), max(0, y1), min(W - 1, x2), min(H - 1, y2)
        if x1 > x2 or y1 > y2:
            return "구역 밖이에요"
        최대 = 최대내구(s)
        뺄 = [b for b in s["b"] if any(x1 <= x <= x2 and y1 <= y <= y2 for x, y in _칸들(b))]
        칸 = {y * MAXW + x for y in range(y1, y2 + 1) for x in range(x1, x2 + 1)}
        선수 = sum(1 for k in ("wire", "pipe", "conv") for i in s[k] if i in 칸) + sum(1 for k in s["filt"] if int(k) in 칸)
        if not 뺄 and not 선수:
            return "그 범위엔 철거할 게 없어요"
        for b in 뺄:
            s["b"].remove(b)
        for k in ("wire", "pipe", "conv"):
            s[k] = [i for i in s[k] if i not in 칸]
        s["filt"] = {k: v for k, v in s["filt"].items() if int(k) not in 칸}
        비용[0] = -sum(int(DEFS[b["k"]]["price"] * 철거환급 * max(0, b["d"]) / 최대) for b in 뺄)

    def 온도(s):
        if not 관리자:
            return "관리자만 할 수 있어요"
        try:
            x1, y1, x2, y2 = (int(a[k]) for k in ("x1", "y1", "x2", "y2"))
            값 = None if a.get("unpin") else float(a.get("T"))
        except Exception:
            return "잘못된 값이에요"
        if 값 is not None and not -273 <= 값 <= 10_000:
            return "온도는 -273℃ ~ 10,000℃ 사이로 넣어 주세요"
        x1, x2 = sorted((x1, x2))
        y1, y2 = sorted((y1, y2))
        W, H = 크기(s)
        x1, y1, x2, y2 = max(0, x1), max(0, y1), min(W - 1, x2), min(H - 1, y2)
        if x1 > x2 or y1 > y2:
            return "구역 밖이에요"
        T = _열장(s, 분석(s)["판"])
        for y in range(y1, y2 + 1):
            for x in range(x1, x2 + 1):
                k = str(y * MAXW + x)
                if 값 is None:
                    s["pin"].pop(k, None)
                    continue
                T[y * W + x] = 값
                if a.get("pin"):
                    s["pin"][k] = 값
                else:
                    s["pin"].pop(k, None)
        for b in s["b"]:          # 건물 온도도 바로 맞춤
            칸 = [(y * W + x) for x, y in _칸들(b) if x < W and y < H]
            if 칸:
                b["T"] = sum(T[c] for c in 칸) / len(칸)

    def 지우기(s):
        칸들 = a.get("cells") or []
        if not isinstance(칸들, list) or len(칸들) > 2000:
            return "잘못된 칸이에요"
        없앨 = set()
        for c in 칸들:
            try:
                없앨.add(int(c[1]) * MAXW + int(c[0]))
            except Exception:
                return "잘못된 칸이에요"
        s["wire"] = [i for i in s["wire"] if i not in 없앨]
        s["pipe"] = [i for i in s["pipe"] if i not in 없앨]
        s["conv"] = [i for i in s["conv"] if i not in 없앨]
        for i in 없앨:
            s["filt"].pop(str(i), None)

    def 분류기(s):
        x, y = int(a.get("x", -1)), int(a.get("y", -1))
        if not _안(s, x, y):
            return "구역 밖이에요"
        i = y * MAXW + x
        if a.get("remove"):
            if s["filt"].pop(str(i), None) is None:
                return "거기엔 분류기가 없어요"
            return
        if i not in set(s["conv"]):
            return "컨베이어 위에만 놓을 수 있어요"
        규칙 = a.get("rules") or {}
        if not isinstance(규칙, dict):
            return "잘못된 규칙이에요"
        새 = {k: sorted({m for m in (규칙.get(k) or []) if m in 물건}) for k in 방향}
        if str(i) not in s["filt"]:
            비용[0] = 분류기값
        s["filt"][str(i)] = 새

    def 수리(s):
        최대 = 최대내구(s)
        대상 = s["b"] if a.get("id") == "all" else [b for b in s["b"] if b["id"] == a.get("id")]
        if not 대상:
            return "없는 건물이에요"
        합 = 0
        for b in 대상:
            합 += int(DEFS[b["k"]]["price"] * 수리비율 * (최대 - b["d"]) / 최대)
            b["d"] = 최대
        if 합 <= 0:
            return "고칠 게 없어요"
        비용[0] = 합

    def 출력정하기(s):
        if not 관리자:
            return "관리자만 할 수 있어요"
        b = next((b for b in s["b"] if b["id"] == a.get("id")), None)
        if not b or not DEFS[b["k"]].get("adj"):
            return "출력을 바꿀 수 있는 발전기가 아니에요"
        try:
            v = float(a.get("kw"))
        except Exception:
            return "잘못된 값이에요"
        if not 0 <= v <= 조절최대kW:
            return f"출력은 0 ~ {조절최대kW:,} kW 사이로 넣어 주세요"
        b["kw"] = v

    def 초기화(s):
        """내 발전소 전부 털기 — 건물·선·분류기·온도 고정·배터리·물질·채굴 버퍼를 비움. 건물은 철거처럼 환급, 배터리 전기는 지금 값에 팖.
        구역·업그레이드·자동 구매·보관 비율·기록은 남김"""
        if a.get("confirm") != "초기화":
            return "확인 글자가 달라요"
        if not s["b"] and not s["wire"] and not s["pipe"] and not s["conv"] and s["bat"] <= 0.0005:
            return "털 게 없어요"
        최대 = 최대내구(s)
        환급 = sum(int(DEFS[b["k"]]["price"] * 철거환급 * max(0, b["d"]) / 최대) for b in s["b"])
        판돈 = 0
        if s["bat"] > 0.0005:
            s["st"]["sold"] += s["bat"]
            s["frac"] += s["bat"] * 전기값(s["t"], s["lv"]["price"])
            판돈 = int(s["frac"])
            s["frac"] -= 판돈
            s["st"]["earned"] += 판돈
        s.update({"b": [], "wire": [], "pipe": [], "conv": [], "filt": {}, "pin": {}, "bat": 0.0, "mine": 0.0, "out": {}})
        s.pop("hf", None)
        s["ev"].append([round(s["t"]), "reset", f"🧨 발전소를 전부 털었어요 (건물 환급 {환급:,}원 + 배터리 판매 {판돈:,}원)"])   # 알림(evn)은 안 셈
        del s["ev"][:-이벤트최대]
        비용[0] = -(환급 + 판돈)

    def 보관(s):
        s["keep"] = max(0, min(100, int(a.get("v", 0))))

    def 팔기(s):
        양 = s["bat"]
        if 양 <= 0.0005:
            return "배터리가 비어 있어요"
        돈 = 양 * 전기값(s["t"], s["lv"]["price"])
        s["bat"] = 0.0
        s["st"]["sold"] += 양
        s["frac"] += 돈
        줄 = int(s["frac"])
        s["frac"] -= 줄
        s["st"]["earned"] += 줄
        비용[0] = -줄

    def 사기(s):
        k = a.get("item")
        if k not in 물건:
            return "없는 물건이에요"
        n = int(a.get("n", 0))
        if not 1 <= n <= 10_000_000:
            return "개수가 이상해요"
        st = next((b for b in s["b"] if b["id"] == a.get("store") and DEFS[b["k"]]["cat"] == "store"), None)
        if st is None:
            st = next((b for b in s["b"] if DEFS[b["k"]]["cat"] == "store" and _저장고여유(b) >= n), None)
        if st is None:
            return "물질 저장고가 없거나 자리가 모자라요"
        if _저장고여유(st) < n:
            return f"그 저장고엔 {int(_저장고여유(st)):,}개만 더 들어가요"
        st["inv"][k] = st["inv"].get(k, 0.0) + n
        비용[0] = n * 물건[k]["price"]

    def 자동(s):
        k = a.get("item")
        if k not in 물건:
            return "없는 물건이에요"
        s["auto"][k] = bool(a.get("on"))

    def 올리기(s):
        u = a.get("u")
        if u == "area":
            l = s["lv"]["area"]
            if l + 1 >= len(구역):
                return "이미 최대예요"
            s["lv"]["area"] = l + 1
            비용[0] = 구역값[l + 1]
            return
        if u not in 업글:
            return "없는 업그레이드예요"
        l = s["lv"][u]
        if l >= 업글[u]["max"]:
            return "이미 최대예요"
        비용[0] = 업글값(u, l)
        s["lv"][u] = l + 1
        if u == "dur":
            늘 = 최대내구(s) / (100.0 * (1 + 0.2 * l))
            for b in s["b"]:
                b["d"] *= 늘

    표 = {"build": 짓기, "move": 옮기기, "demolish": 철거, "demolish_area": 구역철거, "settemp": 온도, "wire": lambda s: 선(s, "wire", 전선값), "pipe": lambda s: 선(s, "pipe", 파이프값), "conveyor": lambda s: 선(s, "conv", 컨베이어값), "filter": 분류기, "erase": 지우기,
          "repair": 수리, "reset": 초기화, "setkw": 출력정하기, "keep": 보관, "sell": 팔기, "buy": 사기, "auto": 자동, "upgrade": 올리기}
    if op not in 표:
        return None, "없는 행동이에요"

    s, 오류, _ = 진행(uid, 고치기=표[op], 비용칸=비용)
    return s, 오류


# ---------------------------------------------------------------- 봇: 채굴·루프
def 채굴전기가져가기(필요wh):
    """{uid: 필요한 Wh} → {uid: 발전소가 댄 Wh}. 채굴 틱 시작 때 (봇 main cursor 가 쓰기 전에) 부른다"""
    준 = {}
    for uid, wh in 필요wh.items():
        with 잠금:
            tools.cursor.execute("SELECT 1 FROM power_plants WHERE user_id = ?", (uid,))
            있음 = tools.cursor.fetchone()
        if not 있음:
            continue
        결과 = {}

        def 떼기(s):
            kwh = min(s["mine"], wh / 1000)
            s["mine"] = 0.0
            결과["wh"] = kwh * 1000

        s, 오류, _ = 진행(uid, 고치기=떼기)
        if not 오류:
            준[uid] = 결과.get("wh", 0)
    return 준


def 전부진행():
    """모든 발전소 따라잡기 → [(uid, [이벤트...])] 새 알림(폭발·박살·바닥남)"""
    with 잠금:
        tools.cursor.execute("SELECT user_id FROM power_plants")
        uids = [r[0] for r in tools.cursor.fetchall()]
    out = []
    for uid in uids:
        try:
            s, 오류, 새것 = 진행(uid, 알림=True)
            새것 = [e for e in 새것 if e[1] in ("boom", "out")]
            if 새것:
                out.append((uid, 새것))
        except Exception as e:
            print(f"[발전소] {uid} 진행 실패: {e}")
    return out


# ---------------------------------------------------------------- 화면 자료
def 정의자료():
    return {"defs": DEFS, "items": 물건, "areas": 구역, "areaPrice": 구역값,
            "ups": {k: {**v, "prices": [업글값(k, l) for l in range(v["max"])]} for k, v in 업글.items()},
            "wire": 전선값, "pipe": 파이프값, "conv": 컨베이어값, "filter": 분류기값, "maxw": MAXW, "refund": 철거환급, "repair": 수리비율, "pollute": 오염효율}


def 화면자료(uid, s):
    A = 분석(s)
    망 = {}
    for m, v in A["망"].items():
        망[str(m)] = {"fluid": v["fluid"], "eff": v["eff"], "mix": v.get("mix"), "src": len(v["src"]), "use": len(v["use"])}
    배관칸 = {str(c): m for c, m in A["배관묶음"].items()}
    연결 = {str(s["b"][t]["id"]): [[s["b"][g]["id"] for g in gs], [s["b"][b]["id"] for b in bt]] for t, (gs, bt) in A["연결"].items()}
    지금 = s["t"]
    값들 = [round(전기값(지금 + h * 3600, s["lv"]["price"]), 1) for h in range(25)]
    바람들 = [round(바람(지금 + m * 300), 3) for m in range(13)]
    공급 = {str(s["b"][i]["id"]): {m: [s["b"][st]["id"] for st in sts] for m, sts in ms.items()} for i, ms in A["공급"].items()}
    return {"s": s, "money": 돈(uid), "max": 최대내구(s), "size": 크기(s), "pipes": 망, "pipeCell": 배관칸, "links": 연결, "feed": 공급,
            "prices": 값들, "winds": 바람들, "mineKW": 채굴kW(uid), "use": _시간당소모(s)}
