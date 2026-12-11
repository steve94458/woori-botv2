# 오류 페이지(400·403·404·…·504)를 web/static/errors/코드.html 로 만든다. 글·모양을 바꾸면 이걸 고치고 다시 돌린다:
#   venv/bin/python web/오류페이지.py
# nginx 가 자기 오류(없는 주소·업로드 너무 큼·웹 꺼짐 502 등)에 `error_page … /_err/코드.html`로 보여 주고,
# server.py 는 API 아닌 없는 주소 404 에 404.html 을 준다. 어느 주소에서든 보이니 링크·자원은 전부 절대 경로·안에 넣기.
import os

여기 = os.path.dirname(os.path.abspath(__file__))
폴더 = os.path.join(여기, "static", "errors")

# 코드: (이모지, 제목, 설명, 자동 새로고침 초 — 0 이면 안 함)
페이지 = {
    400: ("🧩", "요청이 이상해요", "주소나 보낸 내용이 올바르지 않아요. 링크를 다시 확인해 주세요.", 0),
    401: ("🔑", "로그인이 필요해요", "디스코드로 로그인한 뒤 다시 시도해 주세요.", 0),
    403: ("🚫", "들어갈 수 없는 곳이에요", "이 페이지를 볼 권한이 없어요.", 0),
    404: ("🧭", "페이지를 찾을 수 없어요", "주소가 바뀌었거나 없어진 페이지예요.", 0),
    405: ("✋", "이 방식으로는 안 돼요", "허용되지 않은 요청 방식이에요.", 0),
    413: ("📦", "파일이 너무 커요", "올리려는 파일 크기를 줄여서 다시 시도해 주세요.", 0),
    429: ("🐢", "요청이 너무 많아요", "잠깐 쉬었다가 다시 시도해 주세요.", 0),
    500: ("🛠️", "서버에서 문제가 생겼어요", "잠시 뒤 다시 시도해 주세요. 계속되면 관리자에게 알려 주세요.", 0),
    502: ("🔄", "서버가 다시 켜지는 중이에요", "업데이트로 잠깐 재시작하는 중일 수 있어요. 곧 저절로 다시 불러올게요.", 10),
    503: ("🧰", "점검 중이에요", "잠시 뒤 다시 들어와 주세요. 곧 저절로 다시 불러올게요.", 20),
    504: ("⏳", "응답이 너무 늦어요", "서버가 바빠서 제때 답하지 못했어요. 곧 저절로 다시 불러올게요.", 15),
}

틀 = """<!doctype html>
<html lang="ko">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<title>{코드} · {제목}</title>
<link rel="icon" href="data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 100 100'><text y='.9em' font-size='90'>{이모지}</text></svg>">
<style>
:root {{
  --bg: #EDF0F4; --surface: #FFFFFF; --ink: #18202E; --ink-2: #4A5465; --muted: #8A93A3; --line: #E1E5EB;
  --accent: #2767D9; --accent-ink: #FFFFFF; --soft: #E9F0FC; --code: #C9D0DB;
}}
@media (prefers-color-scheme: dark) {{
  :root {{
    --bg: #0F141C; --surface: #171E29; --ink: #E8ECF2; --ink-2: #AEB6C3; --muted: #7A8494; --line: #263040;
    --accent: #5B8EF0; --accent-ink: #0F141C; --soft: #1C2A44; --code: #2A3546;
  }}
}}
* {{ box-sizing: border-box; }}
html, body {{ height: 100%; }}
body {{
  margin: 0; background: var(--bg); color: var(--ink);
  font-family: "Pretendard Variable", Pretendard, -apple-system, "Apple SD Gothic Neo", "Malgun Gothic", sans-serif;
  -webkit-font-smoothing: antialiased; display: grid; place-items: center; padding: 24px 16px;
}}
main {{
  width: 100%; max-width: 440px; background: var(--surface); border: 1px solid var(--line);
  border-radius: 20px; padding: 36px 28px 28px; text-align: center;
}}
.code {{
  font-size: 88px; font-weight: 800; line-height: 1; letter-spacing: -0.04em; color: var(--code);
  font-variant-numeric: tabular-nums; position: relative; margin: 0 0 4px;
}}
.emoji {{ font-size: 44px; display: block; margin: -30px auto 14px; position: relative; }}
h1 {{ font-size: 21px; margin: 0 0 8px; letter-spacing: -0.02em; }}
p {{ margin: 0; color: var(--ink-2); font-size: 15px; line-height: 1.6; word-break: keep-all; }}
.retry {{ margin-top: 14px; font-size: 13px; color: var(--muted); font-variant-numeric: tabular-nums; }}
.bar {{ height: 4px; background: var(--line); border-radius: 4px; overflow: hidden; margin: 8px auto 0; max-width: 200px; }}
.bar i {{ display: block; height: 100%; width: 0; background: var(--accent); transition: width 1s linear; }}
nav {{ display: flex; gap: 8px; justify-content: center; flex-wrap: wrap; margin-top: 24px; }}
a, button {{
  font: inherit; font-size: 14px; font-weight: 600; text-decoration: none; cursor: pointer;
  padding: 10px 16px; border-radius: 10px; border: 1px solid var(--line); background: var(--surface); color: var(--ink);
}}
a.main, button.main {{ background: var(--accent); border-color: var(--accent); color: var(--accent-ink); }}
a:hover, button:hover {{ background: var(--soft); }}
a.main:hover, button.main:hover {{ filter: brightness(1.08); background: var(--accent); }}
a:focus-visible, button:focus-visible {{ outline: 2px solid var(--accent); outline-offset: 2px; }}
small {{ display: block; margin-top: 20px; color: var(--muted); font-size: 12px; }}
</style>
</head>
<body>
<main>
  <div class="code">{코드}</div>
  <span class="emoji" aria-hidden="true">{이모지}</span>
  <h1>{제목}</h1>
  <p>{설명}</p>
  {재시도}
  <nav>
    {버튼}
    <a href="/stock/">우리거래소</a>
    <a href="/">홈</a>
  </nav>
  <small>example.com</small>
</main>
{스크립트}
</body>
</html>
"""

재시도틀 = """<div class="retry" id="retry">{초}초 뒤 다시 불러와요</div>
  <div class="bar"><i id="bar"></i></div>"""

재시도스크립트 = """<script>
(function () {{
  var n = {초}, total = {초}, el = document.getElementById("retry"), bar = document.getElementById("bar");
  var tick = setInterval(function () {{
    n -= 1;
    bar.style.width = ((total - n) / total * 100) + "%";
    if (n <= 0) {{ clearInterval(tick); el.textContent = "다시 불러오는 중…"; location.reload(); return; }}
    el.textContent = n + "초 뒤 다시 불러와요";
  }}, 1000);
}})();
</script>"""


def 만들기():
    os.makedirs(폴더, exist_ok=True)
    for 코드, (이모지, 제목, 설명, 초) in 페이지.items():
        if 초:
            버튼 = '<button class="main" type="button" onclick="location.reload()">지금 다시 시도</button>'
        elif 코드 in (404, 403, 401):
            버튼 = '<button class="main" type="button" onclick="history.length > 1 ? history.back() : location.assign(\'/stock/\')">뒤로 가기</button>'
        else:
            버튼 = '<button class="main" type="button" onclick="location.reload()">다시 시도</button>'
        글 = 틀.format(코드=코드, 이모지=이모지, 제목=제목, 설명=설명, 버튼=버튼,
                     재시도=재시도틀.format(초=초) if 초 else "",
                     스크립트=재시도스크립트.format(초=초) if 초 else "")
        with open(os.path.join(폴더, f"{코드}.html"), "w", encoding="utf-8") as f:
            f.write(글)
    print(f"{len(페이지)}개 → {폴더}")


if __name__ == "__main__":
    만들기()
