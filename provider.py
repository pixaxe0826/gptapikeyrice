"""Direct OpenAI Responses API transport. No browser credentials or SDK required."""
import json
from urllib import error, request
from urllib.parse import urlencode
from config import DEFAULT_MODEL, DEFAULT_OUTPUT_LIMIT, validate_model, validate_effort
from runtime_paths import tls_context

API_URL = "https://api.openai.com/v1/responses"
MAX_RESPONSE_CHARS = 1_000_000


class APIError(Exception):
    def __init__(self, message, status=400):
        self.message, self.status = message, status


def openai_get(key, path, params=None):
    """Read-only account APIs; credentials never follow a redirect or a proxy."""
    if path not in ("/models", "/organization/usage/completions", "/organization/costs"):
        raise APIError("허용되지 않은 조회 경로입니다.")
    url = "https://api.openai.com/v1" + path
    if params:
        url += "?" + urlencode(params)
    req = request.Request(url, headers={"Authorization": "Bearer " + key,
        "Accept": "application/json", "User-Agent": "OpenAILocalChat/1.1"})

    class NoRedirect(request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None

    opener = request.build_opener(request.ProxyHandler({}), NoRedirect(),request.HTTPSHandler(context=tls_context()))
    try:
        with opener.open(req, timeout=25) as response:
            raw = response.read(4_000_001)
        if len(raw) > 4_000_000:
            raise APIError("OpenAI 조회 결과가 너무 큽니다.", 502)
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError()
        return data
    except error.HTTPError as exc:
        status = exc.code
        exc.close()
        admin = path.startswith("/organization/")
        message = {
            401: "관리자 키 인증에 실패했습니다." if admin else "API 키 인증에 실패했습니다. 키를 확인하세요.",
            403: "관리자 키의 사용량·비용 읽기 권한을 확인하세요." if admin else "API 키의 모델 목록 읽기 권한을 확인하세요.",
            429: "조회 요청 한도에 도달했습니다. 잠시 후 새로고침하세요.",
        }.get(status, f"OpenAI 조회 오류(HTTP {status})입니다. 다시 시도하세요.")
        raise APIError(message, status if status in (401, 403, 429) else 502) from None
    except (error.URLError, OSError, TimeoutError):
        raise APIError("OpenAI에 연결하지 못했습니다. 인터넷 연결을 확인하세요.", 502) from None
    except (ValueError, UnicodeError):
        raise APIError("OpenAI 조회 결과의 형식을 읽지 못했습니다.", 502) from None


def openai_request(key, messages, streaming, model=DEFAULT_MODEL, max_output_tokens=DEFAULT_OUTPUT_LIMIT, reasoning_effort="default"):
    try:
        validate_model(model)
        validate_effort(reasoning_effort, model)
    except ValueError as exc:
        raise APIError(str(exc)) from None
    body = {"model": model, "input": messages, "stream": streaming,
            "store": False, "max_output_tokens": max_output_tokens}
    if reasoning_effort != "default":
        body["reasoning"] = {"effort": reasoning_effort}
    req = request.Request(API_URL, data=json.dumps(body, ensure_ascii=False).encode("utf-8"), method="POST", headers={
        "Authorization": "Bearer " + key, "Content-Type": "application/json",
        "Accept": "text/event-stream" if streaming else "application/json", "User-Agent": "OpenAILocalChat/1.0"})

    class NoRedirect(request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None

    # API keys must only reach the fixed HTTPS endpoint, with certificate verification.
    opener = request.build_opener(request.ProxyHandler({}), NoRedirect(),request.HTTPSHandler(context=tls_context()))
    try:
        return opener.open(req, timeout=180)
    except error.HTTPError as exc:
        status = exc.code
        exc.close()
        messages_by_status = {
            400: "OpenAI가 요청을 거절했습니다. 모델·추론 수준·출력 한도·대화 길이를 확인하세요.",
            401: "OpenAI API 키 인증에 실패했습니다. 설정에서 키를 확인하세요.",
            403: "OpenAI 모델 또는 프로젝트 접근 권한이 없습니다.",
            404: "선택한 모델을 사용할 수 없습니다. 모델 ID와 계정 권한을 확인하세요.",
            429: "OpenAI 요청 한도 또는 API 크레딧을 확인한 뒤 다시 시도하세요.",
        }
        raise APIError(messages_by_status.get(status, f"OpenAI 응답 오류(HTTP {status})입니다. 잠시 후 다시 시도하세요."),
                       status if status in (401, 403, 429) else 502) from None
    except (error.URLError, OSError, TimeoutError):
        raise APIError("OpenAI에 연결하지 못했습니다. 인터넷 연결을 확인하고 다시 시도하세요.", 502) from None


def read_events(upstream):
    parts = []
    while True:
        raw = upstream.readline(2_000_001)
        if len(raw) > 2_000_000:
            raise APIError("모델 응답 크기 제한을 초과했습니다.", 502)
        if not raw:
            if parts:
                yield "\n".join(parts)
            return
        line = raw.decode("utf-8").rstrip("\r\n")
        if not line:
            if parts:
                yield "\n".join(parts)
                parts = []
        elif line.startswith("data:"):
            parts.append(line[5:].removeprefix(" "))


def output_text(response):
    messages = []
    for item in response.get("output", []):
        if item.get("type") != "message" or item.get("role", "assistant") != "assistant":
            continue
        parts = []
        for part in item.get("content", []):
            if part.get("type") == "output_text":
                parts.append(part.get("text", ""))
            elif part.get("type") == "refusal":
                parts.append(part.get("refusal", ""))
        if any(not isinstance(text, str) for text in parts):
            raise APIError("지원하지 않는 모델 응답 형식입니다.", 502)
        messages.append("".join(parts))
    return "\n\n".join(messages)


TOKEN_FIELDS = ('input_tokens', 'output_tokens', 'total_tokens')


def token_usage(value):
    if not isinstance(value, dict):
        return {}
    usage = {key: value[key] for key in TOKEN_FIELDS
             if type(value.get(key)) is int and value[key] >= 0}
    details = value.get('input_tokens_details')
    cached = details.get('cached_tokens') if isinstance(details, dict) else None
    if type(cached) is int and 0 <= cached <= usage.get('input_tokens', -1):
        usage['input_tokens_details'] = {'cached_tokens': cached}
    return usage


def cache_counts(usage):
    """Cache reads and writes are subsets of normalized input tokens."""
    reads = usage.get('cache_read_input_tokens')
    if reads is None:
        details = usage.get('input_tokens_details')
        reads = details.get('cached_tokens') if isinstance(details, dict) else None
    writes = usage.get('cache_creation_input_tokens')
    total = usage.get('input_tokens', -1)
    if type(total) is not int:
        return None, None
    reads = reads if type(reads) is int and 0 <= reads <= total else None
    writes = writes if type(writes) is int and 0 <= writes <= total else None
    return reads, writes


def terminal(response):
    status = response.get("status")
    reason = (response.get("incomplete_details") or {}).get("reason")
    if status == "completed":
        finish = "stop"
    elif status == "incomplete" and reason in ("max_output_tokens", "content_filter"):
        finish = "length" if reason == "max_output_tokens" else "content_filter"
    else:
        raise APIError("OpenAI가 응답을 완성하지 못했습니다. 모델 설정과 대화 길이를 확인하고 다시 시도하세요.", 502)
    usage = token_usage(response.get("usage"))
    model = response.get("model", "")
    if not isinstance(model, str) or len(model) > 128:
        model = ""
    return {"type": "done", "finish_reason": finish, "model": model, "usage": usage}


def response_events(upstream, streaming):
    """Normalize only visible answer text; ignore reasoning summaries and tool items."""
    chars = 0
    if streaming and "text/event-stream" in upstream.headers.get("Content-Type", ""):
        for event in read_events(upstream):
            if event == "[DONE]":
                break  # A sentinel alone is not proof that a Responses request completed.
            item = json.loads(event)
            kind = item.get("type")
            if kind in ("response.output_text.delta", "response.refusal.delta"):
                text = item.get("delta", "")
                if not isinstance(text, str):
                    raise APIError("모델의 텍스트 응답 형식이 올바르지 않습니다.", 502)
                chars += len(text)
                if chars > MAX_RESPONSE_CHARS:
                    raise APIError("모델 응답이 너무 깁니다. 질문을 나누어 요청하세요.", 502)
                if text:
                    yield {"type": "delta", "content": text}
            elif kind in ("response.completed", "response.incomplete"):
                response = item.get("response", {})
                done = terminal(response)
                if not chars:
                    text = output_text(response)
                    chars = len(text)
                    if chars > MAX_RESPONSE_CHARS:
                        raise APIError("모델 응답이 너무 깁니다.", 502)
                    if text:
                        yield {"type": "delta", "content": text}
                if not chars:
                    raise APIError("모델이 표시할 답변을 반환하지 않았습니다. 최대 출력 토큰을 늘리거나 다시 질문하세요.", 502)
                yield done
                return
            elif kind in ("error", "response.failed"):
                raise APIError("OpenAI가 응답 생성 중 오류를 반환했습니다. API 한도와 모델 권한을 확인하세요.", 502)
        raise APIError("연결이 끊겨 응답이 완성되지 않았습니다. 다시 시도하세요.", 502)
    else:
        raw = upstream.read(4_000_001)
        if len(raw) > 4_000_000:
            raise APIError("모델 응답이 너무 깁니다.", 502)
        response = json.loads(raw)
        done = terminal(response)
        text = output_text(response)
        if not text:
            raise APIError("모델이 표시할 답변을 반환하지 않았습니다. 최대 출력 토큰을 늘리거나 다시 질문하세요.", 502)
        if len(text) > MAX_RESPONSE_CHARS:
            raise APIError("모델 응답이 너무 깁니다.", 502)
        yield {"type": "delta", "content": text}
        yield done
