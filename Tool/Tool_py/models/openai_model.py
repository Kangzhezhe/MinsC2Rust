import os
import math
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import requests


def _retry_after_seconds(value):
    if not isinstance(value,str) or not value.strip():
        return None
    try:
        delay=float(value)
    except ValueError:
        try:
            timestamp=parsedate_to_datetime(value)
            if timestamp.tzinfo is None:
                timestamp=timestamp.replace(tzinfo=timezone.utc)
            delay=(timestamp-datetime.now(timezone.utc)).total_seconds()
        except (ValueError,TypeError,OverflowError):
            return None
    return max(0.0,delay) if math.isfinite(delay) else None


def _error_result(content, return_usage, **error):
    if not return_usage:
        return content
    return {"content":content,"usage":{"prompt_tokens":0,"completion_tokens":0,"total_tokens":0},"error":error}


def _extract_chat_content(data):
    if not isinstance(data, dict):
        raise ValueError(f"模型返回的 JSON 顶层不是对象: {type(data).__name__}")

    error = data.get("error")
    if isinstance(error, dict):
        error_type = str(error.get("type", "") or "unknown")
        message = str(error.get("message", "") or "未提供错误信息")
        raise ValueError(f"模型 API 返回错误: type={error_type}, message={message}")

    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        fields = ",".join(sorted(str(key) for key in data))
        raise ValueError(f"模型响应缺少 choices[0]: response_fields={fields or '<none>'}")

    choice = choices[0]
    if not isinstance(choice, dict):
        raise ValueError(f"模型响应 choices[0] 不是对象: {type(choice).__name__}")

    message = choice.get("message")
    if not isinstance(message, dict):
        fields = ",".join(sorted(str(key) for key in choice))
        raise ValueError(f"模型响应缺少 message: choice_fields={fields or '<none>'}")

    content = message.get("content")
    if isinstance(content, str):
        return content

    finish_reason = str(choice.get("finish_reason", "") or "unknown")
    message_fields = ",".join(sorted(str(key) for key in message))
    raise ValueError(
        "模型响应缺少文本 content: "
        f"finish_reason={finish_reason}, message_fields={message_fields or '<none>'}"
    )


def get_response_openai(prompt, temperature=0, response_format='text', return_usage=False, timeout_seconds=None):
    api_url = os.getenv("OPENAI_API_BASE", "https://apis.iflow.cn/v1")
    api_key = os.getenv("OPENAI_API_KEY")
    model_name = os.getenv("OPENAI_MODEL_NAME", "deepseek-v3.2")
    http_timeout = timeout_seconds if timeout_seconds is not None else int(os.getenv("OPENAI_HTTP_TIMEOUT_SECONDS", "180"))
    
    if not api_key:
        return "Error: OPENAI_API_KEY is not set"
        
    if not api_url.endswith("/chat/completions"):
        if api_url.endswith("/"):
            api_url += "chat/completions"
        else:
            api_url += "/chat/completions"

    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}"
    }

    payload = {
        "model": model_name,
        "messages": [
            {"role": "system", "content": "You are a helpful assistant."},
            {"role": "user", "content": prompt}
        ],
        "temperature": temperature
    }
    
    # if response_format == 'json_object':
    #     payload["response_format"] = { "type": "json_object" }

    try:
        response = requests.post(api_url, headers=headers, json=payload, timeout=http_timeout)
        response.raise_for_status()
        data = response.json()
        content = _extract_chat_content(data)
        usage = data.get('usage', {}) if isinstance(data, dict) else {}
        if return_usage:
            return {
                "content": content,
                "usage": {
                    "prompt_tokens": int(usage.get("prompt_tokens", 0) or 0),
                    "completion_tokens": int(usage.get("completion_tokens", 0) or 0),
                    "total_tokens": int(usage.get("total_tokens", 0) or 0),
                },
            }
        return content
    except requests.exceptions.HTTPError as exc:
        failed=exc.response if exc.response is not None else response
        try:
            payload_error=failed.json().get("error",{})
            if not isinstance(payload_error,dict):
                payload_error={}
        except (ValueError,AttributeError):
            payload_error={}
        code=str(payload_error.get("code","") or "")
        status=failed.status_code
        # 仅重试明确拒绝、尚未生成的本地入场失败；上游限频/认证/已发送超时不重放。
        retryable=status==429 and code!="upstream_rate_limit"
        content=f"请求出错: HTTP {status}, code={code or 'http_error'}, message={payload_error.get('message',str(exc))}"
        return _error_result(content,return_usage,type="http_error",code=code,
            http_status=status,retryable=retryable,
            retry_after_seconds=_retry_after_seconds(failed.headers.get("Retry-After")),
            request_id=failed.headers.get("X-Request-ID"))
    except requests.exceptions.Timeout:
        return _error_result(f"请求超时: HTTP 请求超过 {http_timeout:g} 秒未返回",return_usage,
            type="transport_timeout",retryable=False)
    except requests.exceptions.RequestException as exc:
        return _error_result(f"请求出错:\n{exc}",return_usage,type="transport_error",retryable=False)
    except Exception as exc:
        return _error_result(f"请求出错:\n{exc}",return_usage,type="invalid_response",retryable=False)
