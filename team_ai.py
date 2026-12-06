"""
PickleAI <-> AI 협업팀 (Gemini · ChatGPT · Claude) 연결

pickle_team.json 이 PickleAI 폴더에 있으면, PickleAI 가 직접 처리하지 않는
일반 대화를 AI 협업팀에 맡긴다.

  1. Gemini  : Google 검색으로 조사 (공용 기억 근거 참고)
  2. ChatGPT : 조사 결과로 답변 초안 작성
  3. Gemini · Claude : 서로의 의견을 보지 않고 초안을 각각 검토
     (Gemini 는 사실 확인, Claude 는 논리·빠진 내용 확인)
  4. ChatGPT : 두 검토를 합쳐 최종 답변 정리 (끝에 "[팀 검토] ..." 한 줄)

협업팀은 Activepieces 클라우드에서 돈다. 답이 나오기까지 1분 안팎이 걸리는데
Activepieces 웹훅은 30초 안에 응답해야 하므로, 질문은 "접수" 주소로 보내고
답은 "조회" 주소를 몇 초마다 확인해서 가져온다.

설정 파일이 없거나 enabled 가 false 이면 TeamAI.load() 가 None 을 돌려주고,
PickleAI 는 원래대로 로컬 Ollama 로만 답한다.

기본으로는 질문만 보낸다. 사용자 실명과 PickleAI 에 저장된 기억은
pickle_team.json 에 "share_memory": true 가 있을 때만 함께 보낸다.
"""

import json
import math
import os
import re
import time
import uuid

import requests


BASE_DIR = os.path.dirname(
    os.path.abspath(__file__)
)

CONFIG_FILE = os.path.join(
    BASE_DIR,
    "pickle_team.json"
)

REQUEST_TIMEOUT = 30

# 마감 시각에 하는 마지막 결과 조회는 이 시간(초)만큼만 더 기다린다.
FINAL_POLL_GRACE = 3


class TeamAIError(Exception):
    """AI 협업팀에서 답을 받지 못했을 때."""


def positive_seconds(value, name):

    # 0 이하·무한대·NaN 이면 설정을 읽을 때 거절한다 (load() 가 팀 연동을 끈다).
    # 그대로 두면 질문을 보낸 뒤 time.sleep() 에서 오류가 나 Ollama 대체도 못 한다.
    seconds = float(value)

    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError(f"{name} 은(는) 0보다 큰 숫자여야 합니다: {value!r}")

    return seconds


class TeamAI:

    def __init__(self, config):

        self.ask_url = config["ask_url"]
        self.result_url = config["result_url"]
        self.header_name = config.get("header_name", "X-Pickle-Token")
        self.token = config["token"]
        self.session_prefix = config.get("session_prefix", "pickleai")
        self.timeout_seconds = positive_seconds(config.get("timeout_seconds", 300), "timeout_seconds")
        self.poll_interval = positive_seconds(config.get("poll_interval_seconds", 5), "poll_interval_seconds")

        # 실명·저장된 기억은 기본으로 PC 밖에 보내지 않는다.
        # pickle_team.json 에 "share_memory": true 가 있을 때만 함께 보낸다.
        self.share_memory = config.get("share_memory", False) is True

        self.http = requests.Session()
        self.http.headers.update({
            self.header_name: self.token,
            "Content-Type": "application/json"
        })

    # ========================================================
    # LOAD
    # ========================================================

    @classmethod
    def load(cls, path=CONFIG_FILE):

        if not os.path.exists(path):
            return None

        try:

            with open(path, "r", encoding="utf-8") as f:
                config = json.load(f)

            if not config.get("enabled", True):
                return None

            return cls(config)

        except Exception as error:

            print("pickle_team.json 을 읽지 못했습니다:", error)
            return None

    # ========================================================
    # ASK
    # ========================================================

    def ask(self, message, session_id, context=""):

        request_id = uuid.uuid4().hex

        self._submit({
            "requestId": request_id,
            "sessionId": f"{self.session_prefix}-{session_id}",
            "message": message,
            "context": (context or "") if self.share_memory else ""
        })

        return self._wait_for_answer(request_id)

    def _submit(self, payload):

        try:

            response = self.http.post(
                self.ask_url,
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                timeout=REQUEST_TIMEOUT,
                # 다른 주소로 넘어가면 토큰 헤더와 대화 내용이 그쪽으로 간다.
                allow_redirects=False
            )

        except requests.RequestException as error:

            raise TeamAIError(f"질문을 보내지 못했습니다 ({error.__class__.__name__})")

        if 300 <= response.status_code < 400:
            raise TeamAIError(
                f"질문 접수 실패 (HTTP {response.status_code}: 다른 주소로 이동하라는 응답은 따르지 않습니다)"
            )

        if response.status_code in (401, 403):
            raise TeamAIError("토큰이 맞지 않습니다 (pickle_team.json 의 token 확인)")

        # Activepieces 는 토큰이 틀리거나 흐름이 꺼져 있으면 500 을 돌려준다.
        if response.status_code == 500:
            raise TeamAIError(
                "질문 접수 실패 (HTTP 500: 토큰이 틀렸거나 Activepieces 흐름이 꺼져 있을 수 있습니다)"
            )

        if response.status_code >= 400:
            raise TeamAIError(f"질문 접수 실패 (HTTP {response.status_code})")

    def _wait_for_answer(self, request_id):

        deadline = time.monotonic() + self.timeout_seconds
        last_problem = None

        while True:

            # 마감 시각을 넘겨 쉬지 않고, 쉰 뒤에는 항상 한 번 조회한다
            # (poll_interval 이 timeout 보다 길어도 마감 시각에 한 번은 확인한다).
            # 요청 시간도 남은 시간으로 묶고, 마감 시각의 마지막 조회만
            # FINAL_POLL_GRACE 초까지 기다린다.
            time.sleep(max(0.0, min(self.poll_interval, deadline - time.monotonic())))

            remaining = deadline - time.monotonic()

            answer, problem = self._poll_once(
                request_id,
                min(REQUEST_TIMEOUT, max(remaining, FINAL_POLL_GRACE))
            )

            if answer is not None:
                return answer

            if problem:
                last_problem = problem

            if deadline - time.monotonic() <= 0:
                break

        detail = f", 마지막 오류: {last_problem}" if last_problem else ""

        raise TeamAIError(
            f"{int(self.timeout_seconds)}초 안에 답이 오지 않았습니다{detail}"
        )

    def _poll_once(self, request_id, timeout):
        """결과를 한 번 조회한다. (답, 문제) 를 돌려준다. 답이 아직 없으면 답은 None."""

        try:

            response = self.http.post(
                self.result_url,
                data=json.dumps({"requestId": request_id}).encode("utf-8"),
                timeout=timeout,
                allow_redirects=False
            )

        except requests.RequestException as error:

            return None, error.__class__.__name__

        # 3xx(다른 주소로 이동)도 따르지 않고 조회 오류로 본다.
        if response.status_code >= 300:
            return None, f"HTTP {response.status_code}"

        try:

            data = response.json()

        except ValueError as error:

            return None, error.__class__.__name__

        # null, 배열 같은 응답은 조회 오류로 보고 계속 기다린다
        # (여기서 예외가 나면 Ollama 대체 경로로 넘어가지 못한다).
        if not isinstance(data, dict):
            return None, f"응답 형식 오류 ({type(data).__name__})"

        answer = data.get("answer")

        if data.get("status") == "done" and isinstance(answer, str) and answer.strip():
            return to_plain_text(answer), None

        return None, None


# ============================================================
# 채팅 창은 일반 텍스트만 보여 주므로 마크다운 기호를 정리한다
# ============================================================

# ```언어\n코드``` 와 `코드`. 여는 ``` 뒤의 글자는 python, c++, c# 처럼
# 언어 이름으로 보일 때만 떼어 낸다 (```print(1) 같은 코드는 남긴다).
CODE_BLOCK = re.compile(r"```(?:[A-Za-z0-9_+#.\-]*[ \t]*\n)?(.*?)```", re.DOTALL)
INLINE_CODE = re.compile(r"`([^`\n]+)`")
KEPT_MARK = re.compile(r"\x00(\d+)\x00")


def to_plain_text(text):

    text = str(text).replace("\r\n", "\n").replace("\x00", "")

    # 코드는 손대지 않는다: 먼저 떼어 두었다가 마지막에 기호 없이 되돌린다.
    # (그러지 않으면 #include 가 include 로, __init__ 이 init 으로 바뀐다.)
    kept = []

    def keep(content):
        kept.append(content)
        return f"\x00{len(kept) - 1}\x00"

    text = CODE_BLOCK.sub(lambda m: keep(m.group(1).rstrip("\n")), text)
    text = INLINE_CODE.sub(lambda m: keep(m.group(1)), text)

    # [글자](주소) -> 글자 (주소)
    text = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", r"\1 (\2)", text)

    # 굵게/기울임, 짝이 맞지 않는 코드 기호
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    text = re.sub(r"__(.+?)__", r"\1", text)
    text = text.replace("```", "")

    # 제목(#), 구분선(---)
    # 제목은 '#' 뒤에 띄어쓰기가 있을 때만 (#Python, #include 같은 글자는 그대로).
    text = re.sub(r"^[ \t]{0,3}#{1,6}(?:[ \t]+|$)", "", text, flags=re.MULTILINE)
    text = re.sub(r"^\s*([-*_])\1{2,}\s*$", "", text, flags=re.MULTILINE)

    # '* 항목' -> '- 항목'
    text = re.sub(r"^(\s*)\*\s+", r"\1- ", text, flags=re.MULTILINE)

    text = re.sub(r"\n{3,}", "\n\n", text).strip()

    return KEPT_MARK.sub(lambda m: kept[int(m.group(1))], text)
