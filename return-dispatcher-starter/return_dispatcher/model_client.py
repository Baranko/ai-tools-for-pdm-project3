"""Synchronous Yandex AI Studio Chat Completions client using standard HTTP."""

from dataclasses import dataclass, field
import json
import math
import socket
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, build_opener, HTTPRedirectHandler

from .errors import AnalysisError


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@dataclass(frozen=True)
class ModelSettings:
    api_key: str = field(repr=False)
    folder_id: str
    model_uri: str
    base_url: str
    temperature: float
    max_tokens: int
    timeout: float

    @classmethod
    def from_config(cls, config):
        try:
            key = config["YANDEX_API_KEY"].strip()
            folder = config["YANDEX_FOLDER_ID"].strip()
            model = config["YANDEX_MODEL_URI"].strip() or f"gpt://{folder}/yandexgpt-5.1/latest"
            base = config["YANDEX_BASE_URL"].rstrip("/")
            temperature = float(config["YANDEX_TEMPERATURE"])
            tokens = int(config["YANDEX_MAX_TOKENS"])
            timeout = float(config["YANDEX_TIMEOUT"])
            if (not key or not folder or any(char in key + folder + model for char in "\r\n")
                    or not model.startswith(f"gpt://{folder}/yandexgpt-5.1")
                    or base != "https://ai.api.cloud.yandex.net/v1"
                    or not math.isfinite(temperature) or not 0 <= temperature <= 1
                    or not 1 <= tokens <= 32000 or not math.isfinite(timeout) or not 0 < timeout <= 300):
                raise ValueError("Invalid model settings")
        except (KeyError, TypeError, AttributeError, ValueError):
            raise AnalysisError("MODEL_CONFIGURATION_ERROR", "Проверьте серверные настройки Yandex AI Studio.", 503) from None
        return cls(key, folder, model, base, temperature, tokens, timeout)


def complete(messages, settings):
    body = json.dumps({
        "model": settings.model_uri,
        "messages": messages,
        "temperature": settings.temperature,
        "max_tokens": settings.max_tokens,
        "stream": False,
        "response_format": {"type": "json_object"},
    }, ensure_ascii=False).encode("utf-8")
    request = Request(settings.base_url + "/chat/completions", data=body, method="POST", headers={
        "Content-Type": "application/json",
        "Authorization": "Api-Key " + settings.api_key,
        "OpenAI-Project": settings.folder_id,
    })
    opener = build_opener(_NoRedirect())
    for attempt in range(3):
        retry = False
        try:
            with opener.open(request, timeout=settings.timeout) as response:
                raw = response.read(2_000_001)
            if len(raw) > 2_000_000:
                raise AnalysisError("MODEL_RESPONSE_INVALID", "Ответ API модели превышает допустимый размер.", 502)
            try:
                envelope = json.loads(raw)
                choices = envelope["choices"]
                if not isinstance(choices, list) or len(choices) != 1:
                    raise ValueError("Unexpected alternatives")
                choice = choices[0]
                if choice.get("finish_reason") == "length":
                    raise AnalysisError("MODEL_OUTPUT_TRUNCATED", "Ответ модели обрезан. Увеличьте YANDEX_MAX_TOKENS и повторите анализ.", 502)
                message = choice["message"]
                if (choice.get("finish_reason") != "stop" or message.get("role") != "assistant"
                        or message.get("tool_calls") or message.get("function_call") or message.get("refusal")):
                    raise ValueError("Incomplete or unsupported model response")
                text = message["content"]
                if not isinstance(text, str) or not text.strip():
                    raise ValueError("Empty model response")
            except (ValueError, KeyError, TypeError, AttributeError, UnicodeError, RecursionError):
                raise AnalysisError("MODEL_RESPONSE_INVALID", "API модели вернул некорректный или незавершённый ответ.", 502) from None
            return text
        except HTTPError as error:
            status = error.code
            error.close()
            retry = status in (500, 502, 503, 504)
            failure = AnalysisError("MODEL_API_ERROR", f"API модели вернул HTTP {status}.", 502)
        except (TimeoutError, socket.timeout):
            retry = True
            failure = AnalysisError("MODEL_TIMEOUT", "Истекло время ожидания ответа модели.", 504)
        except URLError as error:
            retry = isinstance(error.reason, (TimeoutError, socket.timeout))
            failure = AnalysisError(
                "MODEL_TIMEOUT" if retry else "MODEL_CONNECTION_ERROR",
                "Истекло время ожидания ответа модели." if retry else "Не удалось подключиться к API модели.",
                504 if retry else 502,
            )
        except OSError:
            failure = AnalysisError("MODEL_CONNECTION_ERROR", "Не удалось подключиться к API модели.", 502)
        if not retry or attempt == 2:
            raise failure from None
        time.sleep(0.5 * (2 ** attempt))
