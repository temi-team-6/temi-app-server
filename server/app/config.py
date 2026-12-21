from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql+asyncpg://temi:temi@db:5432/temi"
    jwt_secret: str = "dev-secret-change-me"
    jwt_ttl_hours: int = 24 * 7
    # 기기 토큰. 토큰으로 어떤 기기인지 구분한다.
    temi_token: str = "dev-temi-token"
    pi_token: str = "dev-pi-token"
    cors_origins: str = "*"
    timezone: str = "Asia/Seoul"
    say_done_timeout_s: float = 20.0
    ready_timeout_s: float = 10.0
    # 카드를 찍은 뒤 이 시간 안이면 Temi의 게임 버튼을 그 어르신의 게임으로 받는다
    game_card_window_s: float = 300.0
    ready_prompts: int = 2
    lead_in_s: float = 2.0
    # 검사를 시작하면 Temi를 이 저장 위치로 보내고 도착한 뒤 첫 걸기를 시작한다. 비우면 이동하지 않는다.
    walk_location: str = "보행_측정"
    goto_timeout_s: float = 90.0
    # 배포 시 docker build 인자로 넣는다(scripts/deploy.sh). /api/health에서 어떤 커밋이 돌고 있는지 확인한다.
    git_commit: str = "unknown"
    # 비어 있으면 LLM을 부르지 않고 규칙 응답만 쓴다(app/llm.py).
    anthropic_api_key: str = ""
    llm_model_fast: str = "claude-haiku-5-5"
    llm_model_smart: str = "claude-sonnet-5-5"
    llm_timeout_s: float = 10.0
    # 검사 진행 AI(app/agent/ai.py): 검사 중 판단과 Temi 대사를 Claude가 맡는다. false면 규칙 에이전트만 쓴다.
    agent_ai_enabled: bool = True
    # 판단 한 번을 기다리는 시간. 넘기면 그 판단은 규칙대로 한다(참가자가 기다리는 시간이다).
    agent_ai_timeout_s: float = 6.0
    # 음성 받아 적기(app/stt.py). 비어 있으면 받아 적지 않고 Pi가 보낸 word_count만 쓴다.
    gemini_api_key: str = ""
    # 짧은 말(질문·통증 호소)과, 이중과제 받아 적기가 실패했을 때의 예비. 빠르다.
    gemini_stt_model: str = "gemini-transcribe-1"
    stt_timeout_s: float = 30.0
    # 이중과제 걷기 녹음은 과제별 모델로 받아 적는다. 참가자가 마이크를 등지고 멀어지며 말해 소리가 작고 울리는데,
    # 받아 적기 전용 모델은 그 말을 버리거나 지어냈다. gemini-flash-latest는 동물 녹음에서 27~40초 넘게 걸려 시간
    # 초과가 났고, gemini-3.6-flash(기본 생각하기)는 5~10초에 숫자는 정확, 동물은 1~2개 덜 잡았다(검사 168~173).
    gemini_animals_model: str = "gemini-3.6-flash"
    gemini_countdown_model: str = "gemini-3.6-flash"
    # 과제 모델 한 번의 시간. 넘기면 예비(gemini_stt_model)로 받아 적는다. 둘을 더해도 stt_wait_s 안에 끝난다.
    task_stt_timeout_s: float = 25.0
    # 이중과제 trial.completed에 word_count가 없으면 녹음 업로드·받아 적기를 이만큼 기다린 뒤 판정한다.
    stt_wait_s: float = 60.0
    # 그동안 이만큼 지나도 결과가 없으면 Temi가 잠시 기다려 달라고 말한다.
    stt_wait_say_s: float = 4.0
    # 먼저 찾아가는 방문(app/agent/visit.py). 재방문 간격과 자동 방문 켜기는 트윈에서 바꾼다(DB agent_settings).
    # 예약된 방문과 자동 판단을 이만큼마다 확인한다.
    visit_check_s: float = 30.0
    # 자동 방문을 켜면 예약이 없어도 이만큼마다 찾아갈지 판단한다.
    visit_judge_min: float = 30.0
    # 이 시각(시, timezone 기준) 안에서만 찾아간다. 밤에는 가지 않는다.
    visit_hours: str = "9-20"
    # 어르신 한 분을 하루에 찾아가는 최대 횟수(재방문 포함).
    visit_max_per_day: int = 6
    # Temi가 묻기를 끝낸 뒤 대답을 기다리는 시간(이때만 Pi 마이크를 연다). 넘기면 다시 묻고, 세 번 물어도 없으면 재방문을 예약한다.
    visit_reply_s: float = 15.0
    # 도착한 뒤 Pi 카메라가 자리에 사람이 있는지 알려 주길 기다리는 시간. 답이 없으면 확인 없이 말을 건다.
    presence_timeout_s: float = 8.0
    # 트윈의 가상 기기·시나리오 제어(/api/twin). 상태판 보기(/ws/monitor)는 꺼도 된다. 시연 당일에는 끈다.
    twin_enabled: bool = False


settings = Settings()
