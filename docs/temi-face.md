# Temi 얼굴 화면 (`/face/`)

Temi 화면을 얼굴처럼 보이게 하는 웹 페이지. 위쪽은 표정, 아래쪽은 버튼 줄(어르신 a·b, 게임 두더지·스트룹)이다.
서버가 그대로 제공하므로(`https://temi.hylink.kr/face/`) Temi 앱은 WebView로 열기만 하면 된다. Pi는 건드리지 않는다.

```
┌──────────────────────────────────────┐
│                                      │
│         ●            ●               │  ← 표정 (서버 메시지에 따라 바뀜)
│              ‿                       │
│        "시작선에 서 주세요."          │  ← Temi가 말하는 문장
└──────────────────────────────────────┘
[    a    ][    b    ]  [두더지][스트룹]    ← 버튼 → 앱으로 알림
```

## 미리 보기

- `https://temi.hylink.kr/face/?demo=1` : 위에 시험 버튼이 뜬다. 윗줄은 실제 서버 문장을 흉내 낸 것(인사·출발·다시 걷기·통증·게임·검사 끝), 아랫줄은 표정 18개를 하나씩 3초씩 보여 준다.
- `?names=김할머니,이할아버지` : a·b 버튼 글자를 바꾼다.

## Temi 앱(temi-robot-app)에서 할 일

1. 메인 화면에 전체 크기 WebView를 두고 `/face/`를 연다. JavaScript를 켠다.
2. 버튼 받기: `webView.addJavascriptInterface(Bridge(), "TemiBridge")`, `Bridge.onButton(id: String)`에 `@JavascriptInterface`.
   - `resident:0`, `resident:1` → 어르신 선택(카드 번호를 `tag`로 쓰는 자리)
   - `game:whack`, `game:stroop` → 지금처럼 `game.request {game_type}` 보내기
3. 서버에서 받은 메시지를 그대로 넘긴다: `webView.evaluateJavascript("onServerMessage(" + json + ")", null)`
4. TTS가 끝날 때(`temi.say_done` 보낼 때) `evaluateJavascript("sayDone()", null)`
5. 어르신 이름을 알면 `setResidents(["김할머니","이할아버지"])`
6. 스트룹·그림카드 게임 화면은 지금처럼 앱의 네이티브 화면으로 띄우고, 끝나면 WebView로 돌아온다.
7. 화면 아래 작은 디버그 글씨(연결 상태 등)는 숨긴다.

## 표정이 바뀌는 때

| 언제 | 표정 |
|---|---|
| 아무 일 없음 | idle: 눈 깜빡임, 가끔 두리번 |
| 1분 넘게 아무 일 없음 | sleepy: 반쯤 감은 눈 + zzz |
| 얼굴을 톡 | tickle: 간지러워 웃음 |
| 2초 안에 다섯 번 톡 | dizzy: 빙글빙글 눈 |
| `temi.say` 인사 ("안녕", "반가") | surprised → happy |
| `temi.say` 말하는 동안 | talking: 입이 움직임 |
| "출발하세요", `temi.ask` 뒤 | listening: 옆을 보며 소리 막대 |
| "확인하고 있어요", "잠시만" | thinking: 위를 보며 점 세 개 |
| "다시", "한 번 더" | retry: 고개 갸웃 |
| "아프", "어디가" | worried: 걱정 눈썹 + 땀 |
| "미안", "못했", "실패" | sorry: 처진 눈 |
| "잘하", "좋아요", "대단" | cheer: 윙크 |
| "점수", "기록", "성공" | celebrate: 별 눈 + 색종이 |
| "수고", "마쳤", "끝났" | proud: 웃는 눈 + 반짝 |
| `temi.show game` | focus: 집중 눈 |
| `temi.video_call` | call: 하트 눈 |
| `temi.show idle` | idle |

문장 속 낱말로 고르기 때문에 서버 문구를 바꾸면 표정도 따라 바뀐다. 직접 고르고 싶으면 `setFace("cheer", {say: "잘하셨어요", ms: 2000})`.
`sayDone()`이 15초 안에 안 오면 말하기 표정을 스스로 끝낸다.
