"""Non-secret model settings, separate from DPAPI API-key storage."""
import json
from pathlib import Path
import re
import threading

DEFAULT_MODEL = "gpt-6.1-sol"
DEFAULT_OUTPUT_LIMIT = 16384
EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")


def provider_for(model):
    if not isinstance(model, str):
        return 'openai'
    low = model.lower()
    if low.startswith('local/'):
        return 'local'
    if low.startswith('claude-'):
        return 'anthropic'
    return 'openai'


def supports_tool_search(model):
    if not isinstance(model, str):
        return False
    low = model.lower()
    match = re.match(r'^gpt-(\d+)(?:\.(\d+))?(?:[-.]|$)', low)
    if match:
        major, minor = (int(number or 0) for number in match.groups())
        return (major, minor) >= (5, 4)
    match = re.match(r'^claude-(opus|sonnet|haiku|fable|mythos)-(?:preview|(\d+)(?:[-.](\d+))?)(?:[-.]|$)', low)
    if match:
        family, major, minor = match.groups()
        if family in ('fable', 'mythos'):
            return True
        return (int(major), int(minor or 0)) >= (4, 5)
    return False


def reasoning_profile(model):
    """Documented levels (2026-11-02); unknown IDs remain explicitly unverified."""
    model = validate_model(model)
    if provider_for(model) == "local":
        return {"levels": ["none", "low", "medium", "high"], "known": False}
    if provider_for(model)=="anthropic":return {"levels":[],"known":False}
    base = model.split(":")[1] if model.startswith("ft:") and ":" in model[3:] else model
    base = re.sub(r"-\d{4}-\d{2}-\d{2}$", "", base)
    profiles = {
        "gpt-6.3-astra": ["low", "medium", "high", "xhigh", "max"],
        "gpt-6.2-astra": ["low", "medium", "high", "xhigh", "max"],
        "gpt-6.2-sol": ["low", "medium", "high", "xhigh", "max"],
        "gpt-6-astra": ["low", "medium", "high", "xhigh", "max"],
        "gpt-6.1-sol": ["low", "medium", "high", "xhigh", "max"],
        "gpt-6.1-terra": ["none", "low", "medium", "high", "xhigh", "max"],
        "gpt-6-sol": ["none", "low", "medium", "high", "xhigh", "max"],
        "gpt-6-luna": ["none", "low", "medium", "high", "xhigh", "max"],
        "gpt-5.5": ["none", "low", "medium", "high", "xhigh"],
        "gpt-5.2": ["none", "low", "medium", "high", "xhigh"],
        "gpt-5.1": ["none", "low", "medium", "high"],
        "gpt-5": ["minimal", "low", "medium", "high"],
        "o3": ["low", "medium", "high"],
        "o3-mini": ["low", "medium", "high"],
        "o4-mini": ["low", "medium", "high"],
    }
    if base in profiles:
        return {"levels": profiles[base], "known": True}
    if re.match(r"^(gpt-4(?:[.o-]|$)|gpt-3[.]5|text-embedding-|.*(?:image|audio|realtime|transcribe|tts|moderation))", base):
        return {"levels": [], "known": True}
    return {"levels": list(EFFORTS), "known": False}


def validate_effort(value, model=None):
    if not isinstance(value, str) or value not in ("default", *EFFORTS):
        raise ValueError("추론 수준을 확인하세요.")
    if model is not None and value != "default":
        profile = reasoning_profile(model)
        if profile["known"] and value not in profile["levels"]:
            raise ValueError("선택한 모델이 지원하지 않는 추론 수준입니다. 모델 기본값 또는 지원 수준을 선택하세요.")
    return value


def validate_model(value):
    if (not isinstance(value, str)
            or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,127}", value)
            or ".." in value or "//" in value or value.endswith("/")):
        raise ValueError("모델 ID를 확인하세요. 예: gpt-6.1-sol")
    return value


class Settings:
    def __init__(self, directory):
        self.path = Path(directory) / "settings.json"
        self.lock = threading.RLock()

    @staticmethod
    def checked(value):
        if not isinstance(value, dict):
            raise ValueError("모델 설정을 확인하세요.")
        model = validate_model(value.get("model", DEFAULT_MODEL))
        limit = value.get("max_output_tokens", DEFAULT_OUTPUT_LIMIT)
        if type(limit) is not int or not 1024 <= limit <= 128000:
            raise ValueError("최대 출력 토큰은 1024~128000 사이의 정수로 입력하세요.")
        efforts = value.get("reasoning_by_model", {})
        if not isinstance(efforts, dict) or len(efforts) > 1000:
            raise ValueError("모델별 추론 설정을 확인하세요.")
        efforts = {validate_model(name): validate_effort(effort) for name, effort in efforts.items()}
        show_thinking = value.get("show_thinking", False)
        if type(show_thinking) is not bool:
            raise ValueError("추론 요약 표시 설정을 확인하세요.")
        return {"model": model, "provider": provider_for(model), "max_output_tokens": limit, "reasoning_by_model": efforts,
                "reasoning_effort": efforts.get(model, "default"), "show_thinking": show_thinking}

    def load(self):
        with self.lock:
            if not self.path.exists():
                return self.checked({})
            return self.checked(json.loads(self.path.read_text(encoding="utf-8")))

    def save(self, value):
        from knowledge import atomic_text
        with self.lock:
            if not isinstance(value, dict):
                raise ValueError("모델 설정을 확인하세요.")
            old = self.load()
            model = validate_model(value.get("model", old["model"]))
            efforts = dict(old["reasoning_by_model"])
            if "reasoning_effort" in value:
                efforts[model] = validate_effort(value["reasoning_effort"], model)
            merged = {**old, **value, "model": model, "reasoning_by_model": efforts}
            value = self.checked(merged)
            atomic_text(self.path, json.dumps(value, indent=2) + "\n")
            return value
