"""配置管理模块"""
import os
import yaml
from pathlib import Path
from dataclasses import dataclass, field
from typing import Optional


@dataclass
class LLMConfig:
    base_url: str = "http://localhost:8000/v1"
    model_name: str = "gpt-oss-120b"
    api_key: str = ""
    max_tokens: int = 4096
    temperature: float = 0.1
    # 部分模型（如 Qwen-MT）不支持 system 角色，需将 system 提示合并到 user
    supports_system_role: bool = True
    # Qwen3 推理模型可通过 chat_template_kwargs 关闭思考过程，
    # 关闭后速度提升 5-10 倍，token 消耗减少 90%+
    enable_thinking: Optional[bool] = None


@dataclass
class TranslationConfig:
    glossary_file: str = "data/glossary.xlsx"
    german_glossary_file: str = "data/glossary_de.xlsx"
    batch_size: int = 25
    max_segment_chars: int = 2000
    timeout: int = 90
    skip_numeric: bool = True
    max_workers: int = 4


@dataclass
class OutputConfig:
    suffix: str = "_translated"
    output_dir: str = ""


@dataclass
class ConcurrencyConfig:
    """多文件并发翻译的资源控制参数。"""
    max_concurrent_tasks: int = 3       # 同时运行任务上限
    llm_max_concurrency: int = 12       # 全局 LLM 请求并发上限
    big_file_threshold_mb: int = 50     # 大文件阈值（MB）
    big_file_max_concurrent: int = 1    # 大文件同时翻译槽位


@dataclass
class AppConfig:
    """应用总配置"""
    model_mode: str = "local"  # local | api
    local_llm: LLMConfig = field(default_factory=LLMConfig)
    local_llm_qwen38: LLMConfig = field(default_factory=LLMConfig)
    local_llm_qwen3827b: LLMConfig = field(default_factory=LLMConfig)
    api_llm: LLMConfig = field(default_factory=LLMConfig)
    qwen_mt_lite: LLMConfig = field(default_factory=LLMConfig)
    translation: TranslationConfig = field(default_factory=TranslationConfig)
    output: OutputConfig = field(default_factory=OutputConfig)
    concurrency: ConcurrencyConfig = field(default_factory=ConcurrencyConfig)
    # 本地模型选择: "glm" | "qwen38" | "qwen3827b"
    local_model_choice: str = "glm"
    # API 模型选择: "openai" | "qwen_mt_lite"
    api_model_choice: str = "openai"

    @property
    def active_llm(self) -> LLMConfig:
        if self.model_mode == "api":
            if self.api_model_choice == "qwen_mt_lite":
                return self.qwen_mt_lite
            return self.api_llm
        if self.local_model_choice == "qwen38":
            return self.local_llm_qwen38
        if self.local_model_choice == "qwen3827b":
            return self.local_llm_qwen3827b
        return self.local_llm


def load_config(config_path: Optional[str] = None) -> AppConfig:
    """从 YAML 文件加载配置"""
    if config_path is None:
        config_path = Path(__file__).parent.parent / "config.yaml"

    with open(config_path, "r", encoding="utf-8") as f:
        raw = yaml.safe_load(f)

    cfg = AppConfig()
    cfg.model_mode = raw.get("model_mode", "local")
    cfg.api_model_choice = raw.get("api_model_choice", "openai")

    # 本地模型
    local = raw.get("local", {})
    if "llm" in local:
        cfg.local_llm = LLMConfig(**local["llm"])
    if "llm_qwen38" in local:
        cfg.local_llm_qwen38 = LLMConfig(**local["llm_qwen38"])
    if "llm_qwen3827b" in local:
        cfg.local_llm_qwen3827b = LLMConfig(**local["llm_qwen3827b"])
    cfg.local_model_choice = raw.get("local_model_choice", "glm")

    # API 模型
    api = raw.get("api", {})
    if "llm" in api:
        cfg.api_llm = LLMConfig(**api["llm"])
    if "qwen_mt_lite" in api:
        cfg.qwen_mt_lite = LLMConfig(**api["qwen_mt_lite"])
    else:
        cfg.qwen_mt_lite = LLMConfig(
            base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
            model_name="qwen-mt-lite",
            supports_system_role=False,
        )

    # 翻译配置
    if "translation" in raw:
        cfg.translation = TranslationConfig(**raw["translation"])

    # 输出配置
    if "output" in raw:
        cfg.output = OutputConfig(**raw["output"])

    # 并发配置
    if "concurrency" in raw:
        cfg.concurrency = ConcurrencyConfig(**raw["concurrency"])

    return cfg
