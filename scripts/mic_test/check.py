"""녹음한 파일을 서버와 같은 받아 적기(app/stt.py, 실제 Gemini)와 채점으로 돌려 본다.

run_mic_check.bat 가 서버 Docker 이미지 안에서 실행한다(이 폴더가 /rec 로 붙는다).
truth.csv: file,task,truth  (task 는 animals 또는 countdown, truth 는 실제로 말한 내용)
"""

import asyncio
import csv
from pathlib import Path

from app import stt
from app.models import Condition

REC = Path("/rec")
MIME = {
    ".m4a": "audio/mp4",
    ".mp4": "audio/mp4",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
}


async def main() -> None:
    rows = list(
        csv.DictReader((REC / "truth.csv").read_text(encoding="utf-8-sig").splitlines())
    )
    for r in rows:
        cond = Condition.ANIMALS if r["task"] == "animals" else Condition.COUNTDOWN
        path = REC / r["file"]
        if not path.exists():
            print(f"{r['file']}: 파일 없음, 건너뜀")
            continue
        try:
            text, model = await stt.transcribe(
                path.read_bytes(), MIME.get(path.suffix.lower(), "audio/wav"), cond
            )
        except stt.SttError as e:
            print(f"{r['file']}: 실패 {e}")
            continue
        words, errors = stt.score(cond, text)
        print(f"{r['file']} [{model}]")
        print(f"  받아 적은 글: {text}")
        if r.get("truth", "").strip():
            truth_words, truth_errors = stt.score(cond, r["truth"])
            print(f"  실제로 말한 것: {r['truth']}")
            print(
                f"  단어 수 {words} (정답 {truth_words}), 오류 수 {errors} (정답 {truth_errors})"
            )
        else:
            print(f"  단어 수 {words}, 오류 수 {errors}")


asyncio.run(main())
