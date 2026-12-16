"""
LLM 接口层 — 统一调用 OpenAI-compatible API

使用 http.client 而非 httpx，因为 Istio 网关与 httpx 的
HTTP/2 协商存在兼容性问题导致 502（与 doc-checker 保持一致）。
"""
import http.client
import json
import os
import re
import ssl
from typing import List, Dict, Any, Optional
from urllib.parse import urlparse

from backend.config import LLMConfig


class LLMClient:
    """OpenAI 兼容 API 客户端 (基于 http.client)"""

    def __init__(self, config: LLMConfig):
        self.config = config

    def chat(self, messages: List[Dict[str, str]], **kwargs) -> str:
        """发送对话请求，返回模型回复文本"""
        # Qwen-MT 等模型不支持 system 角色，将 system 内容前置到 user 消息
        if not getattr(self.config, "supports_system_role", True):
            system_texts = [m["content"] for m in messages if m.get("role") == "system"]
            user_messages = [m for m in messages if m.get("role") != "system"]
            if system_texts and user_messages:
                user_messages[0]["content"] = (
                    "\n\n".join(system_texts) + "\n\n" + user_messages[0]["content"]
                )
            messages = user_messages

        payload = {
            "model": self.config.model_name,
            "messages": messages,
            "temperature": kwargs.get("temperature", self.config.temperature),
            "max_tokens": kwargs.get("max_tokens", self.config.max_tokens),
        }

        # Qwen3 推理模型：通过 chat_template_kwargs 关闭思考过程
        thinking = getattr(self.config, "enable_thinking", None)
        if thinking is not None:
            payload["chat_template_kwargs"] = {"enable_thinking": thinking}

        timeout = kwargs.get("timeout", 120)
        return self._call_api(payload, timeout)

    def _call_api(self, payload: dict, timeout: int = 120) -> str:
        """使用 http.client 调用 OpenAI-compatible API (支持 HTTPS)"""
        base = self.config.base_url.rstrip("/")
        parsed = urlparse(base)
        host = parsed.hostname
        scheme = parsed.scheme or "http"
        is_https = scheme == "https"
        port = parsed.port or (443 if is_https else 80)

        path = f"{parsed.path}/chat/completions"
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")

        # Host 头：标准端口不显示端口号，避免部分云网关报错
        if (is_https and port == 443) or (not is_https and port == 80):
            host_header = host
        else:
            host_header = f"{host}:{port}"

        headers = {
            "Content-Type": "application/json",
            "Host": host_header,
        }
        if self.config.api_key:
            headers["Authorization"] = f"Bearer {self.config.api_key}"

        try:
            if is_https:
                # 允许通过环境变量关闭证书校验（仅用于测试/特殊内网环境）
                if os.environ.get("LLM_API_VERIFY_SSL", "1").lower() in ("0", "false", "no"):
                    context = ssl._create_unverified_context()
                else:
                    context = ssl.create_default_context()
                conn = http.client.HTTPSConnection(host, port, timeout=timeout, context=context)
            else:
                conn = http.client.HTTPConnection(host, port, timeout=timeout)

            conn.request("POST", path, body=body, headers=headers)
            resp = conn.getresponse()
            data = json.loads(resp.read().decode("utf-8"))
            conn.close()

            if resp.status != 200:
                error_msg = data.get("error", {}).get("message", str(data))
                raise RuntimeError(f"LLM API 返回错误 (HTTP {resp.status}): {error_msg}")

            content = data["choices"][0]["message"].get("content")
            # 兼容推理模型: content 为空时使用 reasoning_content 或 reasoning
            if not content:
                content = (
                    data["choices"][0]["message"].get("reasoning_content", "")
                    or data["choices"][0]["message"].get("reasoning", "")
                )
            return content or ""
        except (json.JSONDecodeError, KeyError) as e:
            raise RuntimeError(f"LLM API 响应解析失败: {e}")
        except Exception as e:
            if "RuntimeError" in type(e).__name__:
                raise
            raise RuntimeError(f"LLM API 调用失败: {e}")


def create_llm(config: LLMConfig) -> LLMClient:
    """创建 LLM 客户端实例"""
    return LLMClient(config)
