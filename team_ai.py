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

pickle_team.json 에 "report_url" 이 있으면 4AI 팀(Gemini · ChatGPT · Claude ·
PickleAI)에게 문제를 알리고 답을 평가할 수 있다.

  - 협업팀 연결이 실패하면 오류 내용만(질문·기억 없이) 자동으로 신고한다.
    4AI 팀이 함께 원인을 찾고, 검증된 해결법은 교훈으로 저장해 다음에 쓴다.
    ("auto_report": false 면 자동 신고를 하지 않는다.)
  - 👍 / 👎 로 마지막 협업팀 답을 평가하면, 그 답에 쓰인 교훈의 점수가
    오르내린다. 👎 는 4AI 팀이 무엇이 부족했는지 함께 찾는다.
  - '/신고 내용' 으로 직접 문제를 알리고, '/진단' 으로 결과를 본다.

협업팀 서버는 대화 번호로 이전 내용을 기억한다. 대화를 지우면 그 번호에 새 이름표를
붙여 pickle_team_sessions.json 에 남기므로, 같은 번호의 새 대화는 처음부터 시작한다.
"""

import contextlib
import json
import math
import os
import re
import threading
import time
import uuid
from urllib.parse import urlsplit

import requests

if os.name == "nt":
    import msvcrt
else:
    import fcntl


BASE_DIR = os.path.dirname(
    os.path.abspath(__file__)
)

CONFIG_FILE = os.path.join(
    BASE_DIR,
    "pickle_team.json"
)

# 지운 대화 번호에 붙인 새 이름표 (대화 번호 -> 임의 값). 비밀 값은 들어 있지 않다.
SESSIONS_FILE = os.path.join(
    BASE_DIR,
    "pickle_team_sessions.json"
)

SESSION_TAG = re.compile(r"[0-9a-f]{12}")

# 이름표 파일을 바꾸는 동안 다른 PickleAI 를 기다리는 시간 (초)
TAGS_LOCK_WAIT_SECONDS = 5

REQUEST_TIMEOUT = 30

# 데스크톱 화면(gui/index.html)은 프로필 이름이 있으면 메시지 첫 줄에
# '[User name: 이름]' 을 붙인다. 이름은 share_memory 일 때만 context 로 보내므로
# 협업팀·4AI 팀에 보내는 질문에서는 이 줄을 뗀다.
PROFILE_LINE = re.compile(r"\[User name: [^\r\n]*\]\r?\n")

# 마감 시각에 하는 마지막 결과 조회는 이 시간(초)만큼만 더 기다린다.
FINAL_POLL_GRACE = 3

# 웹훅 응답은 이 크기(바이트)까지만 받는다. 답은 보통 몇 KB 이다.
MAX_RESPONSE_BYTES = 1_000_000

# 자동 오류 신고는 신고 한 건마다 4AI 팀이 함께 진단하므로(유료 AI 호출) 횟수를 묶는다.
AUTO_REPORT_SAME_KIND_SECONDS = 1800   # 같은 종류 오류는 30분에 한 번
AUTO_REPORT_MIN_GAP_SECONDS = 600      # 어떤 오류든 10분에 한 번
AUTO_REPORT_DAILY_LIMIT = 10           # 24시간에 최대 10번

# 👍/👎 와 '/진단' 을 위해 마지막 협업팀 답·신고 번호를 기억하는 대화 수
MAX_REMEMBERED_ANSWERS = 20

# 4AI 팀이 주는 신고 번호 형식 (예: case-20261206071530-ab12)
CASE_ID = re.compile(r"case-\d{14}-[a-z0-9]{1,8}")


class TeamAIError(Exception):
    """AI 협업팀에서 답을 받지 못했을 때."""


class RequestFailed(Exception):
    """웹훅 요청 하나가 실패했을 때. 메시지는 원래 오류 이름 (예: TimeoutError)."""


def https_url(value, name):

    # 토큰과 대화 내용이 그대로 보이지 않도록 https 주소만 받는다
    # (http 주소면 load() 가 팀 연동을 끄고 PickleAI 는 로컬로 답한다).
    url = str(value).strip()
    parts = urlsplit(url)

    if parts.scheme.lower() != "https" or not parts.hostname:
        raise ValueError(f"{name} 은(는) https:// 로 시작하는 주소여야 합니다")

    return url


def positive_seconds(value, name):

    # 0 이하·무한대·NaN 이면 설정을 읽을 때 거절한다 (load() 가 팀 연동을 끈다).
    # 그대로 두면 질문을 보낸 뒤 time.sleep() 에서 오류가 나 Ollama 대체도 못 한다.
    seconds = float(value)

    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError(f"{name} 은(는) 0보다 큰 숫자여야 합니다: {value!r}")

    return seconds


class TeamAI:

    def __init__(self, config):

        self.ask_url = https_url(config["ask_url"], "ask_url")
        self.result_url = https_url(config["result_url"], "result_url")
        self.header_name = config.get("header_name", "X-Pickle-Token")
        self.token = config["token"]
        self.session_prefix = config.get("session_prefix", "pickleai")
        self.timeout_seconds = positive_seconds(config.get("timeout_seconds", 300), "timeout_seconds")
        self.poll_interval = positive_seconds(config.get("poll_interval_seconds", 5), "poll_interval_seconds")

        # 실명·저장된 기억은 기본으로 PC 밖에 보내지 않는다.
        # pickle_team.json 에 "share_memory": true 가 있을 때만 함께 보낸다.
        self.share_memory = config.get("share_memory", False) is True

        # 4AI 팀 문제 신고·평가 주소 (없으면 신고·평가 기능을 쓰지 않는다).
        # 이 주소가 잘못돼도 질문·답 연동은 그대로 쓰고, 신고·평가만 끈다.
        self.report_url = None
        report_url = config.get("report_url")

        if report_url:

            try:
                self.report_url = https_url(report_url, "report_url")
            except ValueError as error:
                print("4AI 팀 신고·평가를 쓰지 않습니다:", error)

        self.auto_report = config.get("auto_report", True) is not False

        # 대화마다 평가(👍/👎)할 마지막 협업팀 답, 결과를 확인할 마지막 신고 번호
        self.last_answers = {}
        self.last_cases = {}

        # 대화마다 가장 최근에 시작해 아직 끝나지 않은 질문·신고의 표시. 늦게 끝난 이전
        # 요청이나 지운 대화의 요청은 표시가 달라 평가 대상·신고 번호를 덮어쓰지 못한다.
        # 끝나거나, 더 새 요청이 생기거나, 대화를 지울 때까지 둔다 (개수 제한 없음).
        self._chat_lock = threading.Lock()
        self._latest = {}

        # 대화마다 마지막 답·신고 번호를 기록할 때의 서버 쪽 대화 이름. 같은 폴더의 다른
        # PickleAI 가 그 대화를 지워 이름표가 바뀌었으면, 쓰기 전에 그 기록을 버린다.
        self._chat_sessions = {}

        # 지우는 중인 대화 번호. 이름표를 바꾼 뒤 DB 에서 지울 때까지 그 대화로 새 질문을
        # 보내지 않는다 (보내면 새 이름표, 곧 같은 번호의 새 대화 몫으로 서버에 남는다).
        self._retiring = set()

        # 협업팀 서버는 '접두어-대화번호' 로 대화 내용을 기억한다. SQLite 는 지운 대화의
        # 번호를 새 대화에 다시 쓸 수 있으므로, 지운 번호에는 새 이름표를 붙여 파일에 남긴다.
        # 그러면 새 대화가 지운 대화의 서버 쪽 기억을 이어받지 않는다.
        # 같은 폴더의 다른 PickleAI 가 지운 대화도 반영되도록 메모리에 두지 않고 매번 파일을 읽는다.
        self.sessions_file = SESSIONS_FILE

        self._report_lock = threading.Lock()
        self._auto_reports = []        # (시각, 오류 종류)

        self.headers = {
            self.header_name: self.token,
            "Content-Type": "application/json"
        }

    def _new_session(self):

        http = requests.Session()
        http.headers.update(self.headers)

        return http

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
        """협업팀의 답을 돌려준다. 실패하면 언제나 TeamAIError 만 낸다.

        ActionAgent 는 TeamAIError 를 받으면 로컬 Ollama 로 대신 답하므로,
        예상하지 못한 오류도 여기서 TeamAIError 로 바꿔 그 대체 경로가 꼭 돌게 한다.
        """

        # 이번 질문에 실패하면 👍/👎 가 이전 답에 잘못 붙지 않도록 먼저 비운다.
        # 요청 표시와 서버 쪽 대화 이름은 한 번에 정한다. 그 사이 대화가 지워져도
        # 이 질문은 지운 대화의 이름으로 가고, 새 대화의 이름으로 가지 않는다.
        chat_key = str(session_id)

        with self._chat_lock:

            if chat_key in self._retiring:
                raise TeamAIError("지우고 있는 대화라 협업팀에 묻지 않았습니다")

            self.last_answers.pop(chat_key, None)
            server_session = self._server_session(chat_key)
            token = self._begin(chat_key, "answer")

        message = without_profile_line(message)

        try:

            request_id = uuid.uuid4().hex

            self._submit({
                "requestId": request_id,
                "sessionId": server_session,
                "message": message,
                "context": (context or "") if self.share_memory else ""
            })

            answer = self._wait_for_answer(request_id)

            self._finish(self.last_answers, chat_key, "answer", token, server_session, {
                "requestId": request_id,
                "question": str(message),
                "answer": answer
            })

            return answer

        except TeamAIError:

            raise

        except Exception as error:

            raise TeamAIError(f"예상하지 못한 오류 ({error.__class__.__name__})") from error

        finally:

            # 실패한 요청의 표시도 지운다 (더 새 요청의 표시는 그대로 둔다).
            self._abandon(chat_key, "answer", token)

    # ========================================================
    # HTTP
    # ========================================================

    def _post(self, url, payload, timeout):
        """url 에 JSON 을 보내고 (상태 코드, 응답 본문) 을 돌려준다.

        연결부터 본문을 다 받을 때까지 전체를 시계 기준 timeout 초 안에 끝낸다.
        requests 의 timeout 은 소켓을 한 번 읽을 때마다의 대기 시간이라, 서버가
        조금씩 계속 보내거나 주소 찾기(DNS)가 늦으면 훨씬 오래 걸릴 수 있다.
        그래서 요청은 따로 만든 세션으로 별도 스레드에서 하고, 시간이 지나면
        기다리지 않는다 (늦게 끝난 요청의 결과는 버린다).

        어떤 이유로든 실패하면 RequestFailed 하나로 알린다.
        """

        deadline = time.monotonic() + timeout
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        outcome = []

        def run():

            try:
                outcome.append((True, self._post_blocking(url, data, timeout, deadline)))
            except Exception as error:
                outcome.append((False, error))

        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        worker.join(timeout)

        if not outcome:
            raise RequestFailed("TimeoutError")

        ok, value = outcome[0]

        if not ok:
            raise RequestFailed(value.__class__.__name__) from value

        return value

    def _post_blocking(self, url, data, timeout, deadline):

        with self._new_session() as http:

            # 다른 주소로 넘어가면 토큰 헤더와 대화 내용이 그쪽으로 가므로 따라가지 않는다.
            # http.post(allow_redirects=False) 도 Location 이 있으면 다음 요청을 준비하려고
            # 리디렉션 본문을 제한 없이 다 읽으므로, 리디렉션을 다루지 않는 전송
            # 어댑터로 바로 보낸다. 프록시·인증서 설정은 세션과 똑같이 적용한다.
            request = http.prepare_request(requests.Request("POST", url, data=data))
            settings = http.merge_environment_settings(request.url, {}, True, None, None)

            response = http.get_adapter(request.url).send(
                request,
                stream=True,
                timeout=timeout,
                verify=settings["verify"],
                cert=settings["cert"],
                proxies=settings["proxies"]
            )

            with response:

                body = bytearray()

                if response.status_code < 300:

                    # 들어온 만큼씩 받으면서 시간과 크기를 확인한다 (늦게 끝난 스레드도 곧 멈춘다).
                    for chunk in read_as_it_arrives(response):

                        body += chunk

                        if time.monotonic() > deadline:
                            raise TimeoutError("응답 본문을 제한 시간 안에 다 받지 못함")

                        if len(body) > MAX_RESPONSE_BYTES:
                            raise ValueError("응답이 너무 큼")

                return response.status_code, bytes(body)

    # ========================================================
    # SUBMIT / POLL
    # ========================================================

    def _submit(self, payload):

        try:

            status, _ = self._post(self.ask_url, payload, REQUEST_TIMEOUT)

        except RequestFailed as error:

            raise TeamAIError(f"질문을 보내지 못했습니다 ({error})")

        if 300 <= status < 400:
            raise TeamAIError(
                f"질문 접수 실패 (HTTP {status}: 다른 주소로 이동하라는 응답은 따르지 않습니다)"
            )

        if status in (401, 403):
            raise TeamAIError("토큰이 맞지 않습니다 (pickle_team.json 의 token 확인)")

        # Activepieces 는 토큰이 틀리거나 흐름이 꺼져 있으면 500 을 돌려준다.
        if status == 500:
            raise TeamAIError(
                "질문 접수 실패 (HTTP 500: 토큰이 틀렸거나 Activepieces 흐름이 꺼져 있을 수 있습니다)"
            )

        if status >= 400:
            raise TeamAIError(f"질문 접수 실패 (HTTP {status})")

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

            status, body = self._post(self.result_url, {"requestId": request_id}, timeout)

        except RequestFailed as error:

            return None, str(error)

        # 3xx(다른 주소로 이동)도 따르지 않고 조회 오류로 본다.
        if status >= 300:
            return None, f"HTTP {status}"

        try:

            data = json.loads(body)

        # 너무 깊게 겹친 JSON 은 ValueError 가 아니라 RecursionError 를 낸다.
        except (ValueError, RecursionError) as error:

            return None, error.__class__.__name__

        # null, 배열 같은 응답은 조회 오류로 보고 계속 기다린다
        # (여기서 예외가 나면 Ollama 대체 경로로 넘어가지 못한다).
        if not isinstance(data, dict):
            return None, f"응답 형식 오류 ({type(data).__name__})"

        answer = data.get("answer")

        if data.get("status") == "done" and isinstance(answer, str) and answer.strip():

            text = to_plain_text(answer)

            # '---' 처럼 기호만 있던 답은 정리하면 빈 글이 된다. 다시 조회해도 같으므로
            # 바로 TeamAIError 를 내서 로컬 AI 가 대신 답하게 한다.
            if not text.strip():
                raise TeamAIError("협업팀 답이 비어 있습니다")

            return text, None

        return None, None

    # ========================================================
    # 4AI 팀 문제 신고 · 평가 (장기 기억 강화 학습)
    # ========================================================

    def can_report(self):

        return self.report_url is not None

    def _send_report(self, payload):
        """신고·평가를 보낸다. 신고 번호(caseId)를 돌려주고, 실패하면 TeamAIError 를 낸다."""

        if not self.report_url:
            raise TeamAIError("pickle_team.json 에 report_url 이 없습니다")

        try:

            status, body = self._post(self.report_url, payload, REQUEST_TIMEOUT)

        except RequestFailed as error:

            raise TeamAIError(f"4AI 팀에 보내지 못했습니다 ({error})")

        if 300 <= status < 400:
            raise TeamAIError(f"4AI 팀 접수 실패 (HTTP {status}: 다른 주소로 이동하라는 응답은 따르지 않습니다)")

        if status in (401, 403, 500):
            raise TeamAIError(
                f"4AI 팀 접수 실패 (HTTP {status}: 토큰이 틀렸거나 신고 흐름이 꺼져 있을 수 있습니다)"
            )

        # 오류 응답의 본문은 읽지 않는다 (_post_blocking 참고). 상태 코드만 알린다.
        if status >= 400:
            raise TeamAIError(f"4AI 팀 접수 실패 (HTTP {status})")

        try:
            data = json.loads(body) if body else {}
        except (ValueError, RecursionError):
            data = {}

        if not isinstance(data, dict):
            return ""

        # '/진단' 이 확인하는 형식과 똑같을 때만 신고 번호로 쓴다 (고쳐 쓰지 않는다).
        # 형식이 다르면 접수는 됐지만 번호는 알리지도 기억하지도 않는다.
        case_id = data.get("caseId")

        if isinstance(case_id, str) and CASE_ID.fullmatch(case_id):
            return case_id

        return ""

    def report_problem(self, problem, session_id, comment=""):
        """대화 session_id 에서 사용자가 직접 문제를 알린다. 4AI 팀이 함께 원인을 찾는다.
        신고 번호를 돌려준다 (그 대화의 '/진단' 이 이 번호를 확인한다)."""

        problem = str(problem or "").strip()

        if not problem:
            raise TeamAIError("신고할 내용이 비어 있습니다")

        key = str(session_id)

        with self._chat_lock:
            token = self._begin(key, "case")

            # 이름표 파일을 읽지 못해도 신고는 보낸다 (그때는 '/진단' 이 이 신고를 찾지 못한다).
            try:
                session = self._server_session(key)
            except TeamAIError:
                session = None

        try:

            case_id = self._send_report({
                "type": "problem",
                "source": "pickle",
                "problem": problem[:3000],
                "comment": str(comment or "")[:1000]
            })

            # 번호가 없어도 기록한다. 그래야 '/진단' 이 이전 신고의 결과를 이번 것처럼 보여 주지 않는다.
            self._finish(self.last_cases, key, "case", token, session, case_id)

        finally:

            self._abandon(key, "case", token)

        return case_id

    def send_feedback(self, rating, session_id, comment=""):
        """대화 session_id 의 마지막 협업팀 답을 평가한다 (1 = 👍, -1 = 👎). 신고 번호를 돌려준다.

        👍/👎 는 그 답에 쓰인 교훈의 점수에 반영된다 (사람 평가는 AI 검토의 두 배).
        👎 일 때만 4AI 팀이 무엇이 부족했는지 찾을 수 있도록 질문과 답을 함께 보낸다
        (둘 다 이미 협업팀이 주고받은 내용이다).
        """

        if rating not in (1, -1):
            raise ValueError("rating 은 1 또는 -1 이어야 합니다")

        # 다른 대화의 답을 평가하거나 그 내용을 보내지 않도록 이 대화의 답만 쓴다.
        key = str(session_id)

        # 답을 읽는 것과 요청 표시는 한 번에 한다. 그 사이 대화가 지워지면 둘 다 무효가 된다.
        # 다른 PickleAI 가 이 대화를 지웠다면(이름표가 바뀌었으면) 남은 답은 쓰지 않는다.
        with self._chat_lock:
            session = self._server_session(key)
            self._drop_if_replaced(key, session)
            last = self.last_answers.get(key)
            token = self._begin(key, "case") if last and rating == -1 else None

        if not last:
            raise TeamAIError("이 대화에는 평가할 협업팀 답이 아직 없습니다")

        payload = {
            "type": "feedback",
            "source": "pickle",
            "requestId": last["requestId"],
            "rating": rating,
            "comment": str(comment or "")[:1000]
        }

        if rating == -1:
            payload["question"] = last["question"][:1000]
            payload["answer"] = last["answer"][:2000]

        try:

            case_id = self._send_report(payload)

            if rating == -1:
                self._finish(self.last_cases, key, "case", token, session, case_id)

        finally:

            if token is not None:
                self._abandon(key, "case", token)

        return case_id

    def report_error_async(self, error):
        """협업팀 연결 오류를 4AI 팀에 자동으로 알린다 (백그라운드, 실패해도 조용히 넘어감).

        오류 내용과 연결 설정(시간 제한·조회 간격)만 보낸다. 질문·실명·기억은 보내지 않는다.
        신고마다 4AI 팀이 진단하므로 횟수를 묶는다. 보냈으면 True.
        """

        if not (self.report_url and self.auto_report):
            return False

        text = str(error).strip()[:500]

        if not text:
            return False

        kind = re.sub(r"\d+", "#", text)
        now = time.monotonic()

        with self._report_lock:

            self._auto_reports = [
                (at, k) for at, k in self._auto_reports if now - at < 24 * 3600
            ]

            if len(self._auto_reports) >= AUTO_REPORT_DAILY_LIMIT:
                return False

            for at, k in self._auto_reports:

                if now - at < AUTO_REPORT_MIN_GAP_SECONDS:
                    return False

                if k == kind and now - at < AUTO_REPORT_SAME_KIND_SECONDS:
                    return False

            self._auto_reports.append((now, kind))

        problem = (
            "PickleAI 데스크톱 앱이 AI 협업팀에서 답을 받지 못해 로컬 AI 로 대신 답했습니다.\n"
            f"오류: {text}\n"
            "앱은 질문을 접수 웹훅에 보낸 뒤 결과 웹훅을 requestId 로 몇 초마다 조회합니다 "
            f"(제한 시간 {self.timeout_seconds:g}초, 조회 간격 {self.poll_interval:g}초)."
        )

        def run():

            try:
                self._send_report({"type": "problem", "source": "pickle-auto", "problem": problem})
            except Exception:
                pass

        threading.Thread(target=run, daemon=True).start()

        return True

    def forget_chat(self, session_id):
        """지울 대화의 마지막 답과 신고 번호를 잊고, 서버 쪽 대화 이름표를 바꿔 파일에 남긴다.
        대화를 DB 에서 지우기 전에 부른다. 이름표를 파일에 남겼으면 True.

        대화 번호는 지운 뒤 새 대화에 다시 쓰일 수 있다. 잊지 않으면 새 대화에서
        👎 가 지운 대화의 질문·답을 보내거나 '/진단' 이 그 신고 결과를 보여 준다.
        """

        key = str(session_id)

        with self._chat_lock:

            # 파일을 새로 읽어 이 번호의 이름표만 바꾼다 (다른 PickleAI 가 남긴 이름표는 그대로).
            # 파일에 남기지 못하면 아무것도 바꾸지 않는다. 그러면 새 대화가 지운 대화의
            # 서버 쪽 기억을 이어받을 수 있으므로, ActionAgent 는 이때 대화를 지우지 않는다.
            if not rotate_session_tag(self.sessions_file, key):
                return False

            self._latest.pop((key, "answer"), None)
            self._latest.pop((key, "case"), None)
            self.last_answers.pop(key, None)
            self.last_cases.pop(key, None)
            self._chat_sessions.pop(key, None)
            self._retiring.add(key)

            return True

    def chat_deleted(self, session_id):
        """forget_chat 뒤 대화를 DB 에서 지웠으면(또는 지우다 그만뒀으면) 부른다.
        이제 그 번호는 새 대화의 것이므로 다시 질문을 받는다."""

        with self._chat_lock:
            self._retiring.discard(str(session_id))

    def _drop_if_replaced(self, key, session):
        """기록할 때와 서버 쪽 대화 이름이 다르면 (다른 PickleAI 가 이 대화를 지웠으면)
        이 대화의 답·신고 번호를 버린다 (_chat_lock 을 잡은 채 부른다)."""

        if key in self._chat_sessions and self._chat_sessions[key] != session:
            self.last_answers.pop(key, None)
            self.last_cases.pop(key, None)
            del self._chat_sessions[key]

    def _server_session(self, key):
        """협업팀 서버가 대화 내용을 묶는 이름 (_chat_lock 을 잡은 채 부른다).
        지운 적 있는 번호면 이름표를 붙인다."""

        tags = read_session_tags(self.sessions_file)

        # 파일이 있는데 읽지 못하면 묻지 않는다. 이름표 없이 물으면 지운 대화의
        # 서버 쪽 기억이 같은 번호의 새 대화로 이어질 수 있다.
        if tags is None:
            raise TeamAIError(
                "pickle_team_sessions.json 을 읽지 못했습니다 (파일을 확인하세요)"
            )

        tag = tags.get(key)

        return f"{self.session_prefix}-{key}" + (f"-{tag}" if tag else "")

    def _begin(self, key, kind):
        """대화 key 에서 kind('answer' 또는 'case') 요청을 시작한다 (_chat_lock 을 잡은 채 부른다).
        이 요청의 표시를 돌려준다."""

        token = object()
        self._latest[(key, kind)] = token

        return token

    def _abandon(self, key, kind, token):
        """끝난 요청의 표시를 지운다. 더 새 요청이 생겼으면 그 표시는 두고 넘어간다."""

        with self._chat_lock:

            if self._latest.get((key, kind)) is token:
                del self._latest[(key, kind)]

    def _finish(self, store, key, kind, token, session, value):
        """이 대화에서 가장 최근에 시작한 요청이고 그사이 대화가 지워지지 않았을 때만 기록한다.
        기록할 때의 서버 쪽 대화 이름(session)도 함께 남긴다."""

        with self._chat_lock:

            if self._latest.get((key, kind)) is token:
                del self._latest[(key, kind)]
                self._drop_if_replaced(key, session)
                remember(store, key, value)
                self._chat_sessions[key] = session

                # 두 기록 어디에도 없는 대화의 이름은 버린다 (기록과 같이 개수가 묶이도록).
                for old in [k for k in self._chat_sessions
                            if k not in self.last_answers and k not in self.last_cases]:
                    del self._chat_sessions[old]

    def check_diagnosis(self, session_id, case_id=None):
        """신고에 대한 4AI 팀 진단을 한 번 확인한다. (진단 글, 문제) 를 돌려준다.

        case_id 가 없으면 대화 session_id 에서 마지막으로 보낸 신고(👎 포함)를 확인한다.
        진단이 아직 없으면 (None, None), 확인하지 못하면 (None, 이유).
        """

        if case_id:

            case_id = str(case_id).strip()

            if not CASE_ID.fullmatch(case_id):
                return None, "신고 번호 형식이 아닙니다 (예: case-20261206071530-ab12)"

        else:

            # 대화 삭제와 겹쳐도 한 번에 읽는다. None = 신고 없음, "" = 번호 없이 접수된 신고.
            # 다른 PickleAI 가 이 대화를 지웠다면(이름표가 바뀌었으면) 남은 신고 번호는 쓰지 않는다.
            key = str(session_id)

            with self._chat_lock:

                try:
                    self._drop_if_replaced(key, self._server_session(key))
                except TeamAIError as error:
                    return None, str(error)

                case_id = self.last_cases.get(key)

            if case_id == "":
                return None, (
                    "이 대화의 마지막 신고는 접수됐지만 신고 번호를 받지 못해 확인할 수 없습니다. "
                    "이전 신고는 '/진단 신고 번호' 처럼 번호를 함께 적어 확인하세요"
                )

        if not case_id:
            return None, (
                "이 대화에서 보낸 신고가 없습니다. "
                "다른 대화의 신고는 '/진단 신고 번호' 처럼 번호를 함께 적어 확인하세요"
            )

        try:
            return self._poll_once(case_id, REQUEST_TIMEOUT)
        except TeamAIError as error:
            return None, str(error)


def read_session_tags(path):
    """지운 대화 번호의 이름표를 읽는다. 파일이 없으면 빈 dict, 있는데 읽지 못하면 None."""

    try:

        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)

    except FileNotFoundError:
        return {}

    except (OSError, ValueError, RecursionError) as error:
        print("pickle_team_sessions.json 을 읽지 못했습니다:", error)
        return None

    # 이름표 하나라도 형식이 틀리면 파일 전체를 읽지 못한 것으로 본다. 틀린 이름표를
    # 건너뛰면 그 번호의 새 대화가 지운 대화의 서버 쪽 기억을 이어받을 수 있다.
    if not (
        isinstance(data, dict)
        and all(isinstance(tag, str) and SESSION_TAG.fullmatch(tag) for tag in data.values())
    ):
        print("pickle_team_sessions.json 형식이 잘못됐습니다")
        return None

    return {str(key): tag for key, tag in data.items()}


def write_session_tags(path, tags):
    """이름표를 파일에 남긴다 (임시 파일에 쓰고 디스크에 내린 뒤 바꿔 넣는다). 남겼으면 True."""

    # 임시 파일 이름은 프로세스마다 다르게 해서 다른 PickleAI 의 임시 파일과 섞이지 않게 한다.
    temp = f"{path}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"

    try:

        with open(temp, "w", encoding="utf-8") as f:
            json.dump(tags, f)
            f.flush()
            os.fsync(f.fileno())

        os.replace(temp, path)

        return True

    except OSError as error:

        print("pickle_team_sessions.json 을 저장하지 못했습니다:", error)

        with contextlib.suppress(OSError):
            os.remove(temp)

        return False


def lock_file_now(handle):
    """열린 잠금 파일을 운영체제 잠금으로 잠근다. 이미 잠겨 있으면 OSError."""

    if os.name == "nt":
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def unlock_file(handle):

    if os.name == "nt":
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


@contextlib.contextmanager
def tags_file_lock(path):
    """이름표 파일을 읽고 바꾸는 동안 다른 PickleAI 와 겹치지 않게 잠근다.

    운영체제 잠금(Windows msvcrt, 그 밖 flock)이라 잠근 프로그램이 살아 있는 동안은
    다른 쪽이 빼앗을 수 없고, 프로그램이 끝나면 저절로 풀린다. 잠금 파일은 남겨 둔다.
    TAGS_LOCK_WAIT_SECONDS 안에 잠그지 못하면 TimeoutError.
    """

    deadline = time.monotonic() + TAGS_LOCK_WAIT_SECONDS

    with open(path + ".lock", "a+b") as handle:

        while True:

            try:
                lock_file_now(handle)
                break

            except OSError:

                if time.monotonic() >= deadline:
                    raise TimeoutError("다른 PickleAI 가 이름표 파일을 쓰고 있습니다")

                time.sleep(0.05)

        try:
            yield

        finally:
            unlock_file(handle)


def rotate_session_tag(path, session_id):
    """path 에서 대화 session_id 의 이름표를 새로 바꿔 남긴다. 남겼으면 True.
    파일이 있는데 읽지 못하면 덮어쓰지 않고 False."""

    try:

        with tags_file_lock(path):

            tags = read_session_tags(path)

            if tags is None:
                return False

            tags[str(session_id)] = uuid.uuid4().hex[:12]

            return write_session_tags(path, tags)

    except OSError as error:

        print("pickle_team_sessions.json 을 잠그지 못했습니다:", error)

        return False


def retire_chat_session(session_id):
    """협업팀이 꺼져 있을 때(TeamAI 를 불러오지 않았을 때) 대화를 지우기 전에 부른다.

    나중에 협업팀을 켜도 같은 번호의 새 대화가 지운 대화의 서버 쪽 기억을
    이어받지 않도록 언제나 이름표를 바꿔 남긴다 (pickle_team.json 을 잠시 치워 둔 경우 포함).
    협업팀 설정 파일이나 이름표 파일이 있으면 남기지 못했을 때 False (대화를 지우지 않음).
    둘 다 없으면 협업팀을 쓴 적이 없을 가능성이 크므로, 남기지 못해도 True (대화는 지움).
    """

    configured = os.path.exists(CONFIG_FILE) or os.path.exists(SESSIONS_FILE)
    saved = rotate_session_tag(SESSIONS_FILE, session_id)

    return saved or not configured


def without_profile_line(text):
    """데스크톱 화면이 붙인 프로필 이름 줄을 뗀 메시지를 돌려준다."""

    text = str(text or "").strip()
    match = PROFILE_LINE.match(text)

    return text[match.end():].strip() if match else text


def remember(store, key, value):
    """대화별 기록을 남기되 최근 MAX_REMEMBERED_ANSWERS 개 대화만 둔다."""

    store.pop(key, None)
    store[key] = value

    while len(store) > MAX_REMEMBERED_ANSWERS:
        store.pop(next(iter(store)))


def read_as_it_arrives(response):
    """응답 본문을 도착하는 대로 조금씩 돌려준다.

    iter_content(1024) 는 1024 바이트가 찰 때까지 기다리므로, 서버가 조금씩
    보내면 그사이 시간을 확인할 수 없다. urllib3 2.3 이상은 read1 로 한 번
    읽은 만큼 바로 받고, 그보다 오래된 버전에서는 1 바이트씩 받는다.
    """

    raw = response.raw

    if hasattr(raw, "read1"):

        while True:

            chunk = raw.read1(1024, decode_content=True)

            if not chunk:
                return

            yield chunk

    else:

        yield from response.iter_content(chunk_size=1)


# ============================================================
# 채팅 창은 일반 텍스트만 보여 주므로 마크다운 기호를 정리한다
# ============================================================

# ```언어\n코드``` 와 `코드`. 여는 ``` 뒤의 글자는 python, c++, c# 처럼
# 언어 이름으로 보일 때만 떼어 낸다 (```print(1) 같은 코드는 남긴다).
CODE_BLOCK = re.compile(r"```(?:[A-Za-z0-9_+#.\-]*[ \t]*\n)?(.*?)```", re.DOTALL)
# 여는 백틱과 닫는 백틱 개수가 같아야 한 덩어리 (``a`b`` 처럼 안에 백틱이 있어도 된다).
# 코드 블록(떼어 둔 자리 표시 \x00) 을 건너서 짝을 짓지 않는다.
INLINE_CODE = re.compile(r"(?<!`)(`+)(?!`)([^\n\x00]+?)(?<!`)\1(?!`)")
KEPT_MARK = re.compile(r"\x00(\d+)\x00")


def inline_code_text(content):

    # `` `a` `` 처럼 백틱 옆에 띄운 한 칸은 감싸기 위한 것이므로 뺀다.
    if len(content) >= 2 and content[0] == " " and content[-1] == " " and content.strip():
        return content[1:-1]

    return content


def to_plain_text(text):

    text = str(text).replace("\r\n", "\n").replace("\x00", "")

    # 코드는 손대지 않는다: 먼저 떼어 두었다가 마지막에 기호 없이 되돌린다.
    # (그러지 않으면 #include 가 include 로, __init__ 이 init 으로 바뀐다.)
    kept = []

    def keep(content):
        kept.append(content)
        return f"\x00{len(kept) - 1}\x00"

    text = CODE_BLOCK.sub(lambda m: keep(m.group(1).rstrip("\n")), text)
    text = INLINE_CODE.sub(lambda m: keep(inline_code_text(m.group(2))), text)

    # [글자](주소) -> 글자 (주소)
    # 정규식은 모두 선형 시간이어야 한다 (긴 답에서 채팅이 멈추지 않도록):
    # 글자 부분은 다음 '[' 에서, 주소 부분은 다음 괄호·대괄호·공백에서 멈춘다.
    text = re.sub(r"\[([^\[\]\n]{1,500})\]\((https?://[^()\[\]\s]{1,2048})\)", r"\1 (\2)", text)

    # 굵게/기울임, 짝이 맞지 않는 코드 기호
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    text = re.sub(r"__(.+?)__", r"\1", text)
    text = text.replace("```", "")

    # 제목(#), 구분선(---)
    # 제목은 '#' 뒤에 띄어쓰기가 있을 때만 (#Python, #include 같은 글자는 그대로).
    text = re.sub(r"^[ \t]{0,3}#{1,6}(?:[ \t]+|$)", "", text, flags=re.MULTILINE)
    # [ \t] 만 쓴다: \s 는 줄바꿈까지 넘어가 빈 줄이 많으면 제곱 시간이 걸린다.
    text = re.sub(r"^[ \t]*([-*_])\1{2,}[ \t]*$", "", text, flags=re.MULTILINE)

    # '* 항목' -> '- 항목'
    text = re.sub(r"^([ \t]*)\*[ \t]+", r"\1- ", text, flags=re.MULTILINE)

    text = re.sub(r"\n{3,}", "\n\n", text).strip()

    return KEPT_MARK.sub(lambda m: kept[int(m.group(1))], text)
