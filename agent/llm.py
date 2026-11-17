"""大模型 API 客户端：调用 OpenAI 兼容 /chat/completions 接口辅助判定。

职责：
- 依据交易/用户特征、当前规则摘要与历史反馈统计生成判定提示词；
- 调用大模型返回结构化的五列判定结果（模型风险分/模拟风险等级/命中规则数/
  模拟处置建议/模拟标签）与三类结论（电诈风险/正常/人工复核）；
- 支持单笔与批量（多条用户信息），支持按模型名切换后端模型；
- 未配置 API Key 或调用失败时自动降级：返回 None 由调用方回退到本地规则引擎。

配置来源（固定配置，页面不再提供 Base URL / API Key 输入）：
工程目录 `config/llm_config.json`，支持一次配置多个模型，页面「模型选择」下拉
的选项即为 `models` 的键：

    {
      "default_model": "deepseek-chat",
      "models": {
        "deepseek-chat": {
          "label": "DeepSeek Chat",
          "base_url": "https://api.deepseek.com",
          "model": "deepseek-chat",
          "api_key": "sk-xxxx",
          "timeout": 60
        },
        "本地模型": {"label": "本地 Ollama", "base_url": "http://127.0.0.1:11434/v1",
                     "model": "qwen2.5:7b", "api_key": "ollama", "timeout": 120}
      },
      "llm_batch_workers": 4
    }

兼容读取（仅在配置文件缺失/格式老旧时生效）：
1. 旧版「模型名 -> 配置」平铺格式（如 {"deepseek-flash": {...}}）；
2. 旧版单模型扁平格式（顶层 base_url / api_key / model）；
3. 用户主目录历史私有文件 ~/.credit-card-fraud-agent/llm_config.json；
4. 模型未配置 api_key 时，回退环境变量 LLM_API_KEY 与系统凭据库（keyring）。
"""

from __future__ import annotations

import json
import math
import os
import re
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .context_management import prepare_context
from .live_context import CURRENT_RUN

# 大模型输出的五个判定列（与样本验证依据列一致）
FIVE_COLS = ["模型风险分", "模拟风险等级", "规则命中数", "模拟处置建议", "模拟标签"]
# 三类业务结论
CONCLUSIONS = ["电诈风险", "正常", "人工复核"]

DEFAULT_MODEL = "gpt-4o-mini"
DEFAULT_TIMEOUT = 60
DEFAULT_BATCH_WORKERS = 4
# 固定配置文件（工程根/config/llm_config.json）：多模型配置的唯一来源
CONFIG_REL = "config/llm_config.json"
# 「默认（原始规则引擎）」伪模型：页面下拉的第一项，选中后不调用任何大模型，
# 直接用工程原始规则集（config/rules_config.json）的规则引擎判定。
ENGINE_MODEL = "__engine__"
ENGINE_LABEL = "默认（样本参考评分 + 规则引擎，不调用大模型）"
# 历史版本用户主目录私有文件（仅兼容读取，不再写入）
LEGACY_DIR_NAME = ".credit-card-fraud-agent"
LEGACY_CFG_FILE = "llm_config.json"
# 系统凭据库兜底：模型未配置 api_key 时读取历史版本保存的密钥
KEYRING_SERVICE = "credit-card-fraud-agent"
KEYRING_USERNAME = "llm_api_key"
# 非模型条目的保留键（旧版扁平格式解析时用于区分模型条目）
_RESERVED_KEYS = {
    "default_model", "active_model", "models", "llm_batch_workers",
    "name", "label", "base_url", "api_key", "model", "timeout",
}

_CFG_CACHE: dict[str, "LLMConfig"] = {}
_ACTIVE_MODEL = ""
# 最近一次读取配置的结果：配置文件路径、实际生效来源、解析错误信息
_CONFIG_SOURCE = ""
_CONFIG_ERROR = ""


def llm_config_path() -> Path:
    """固定配置文件路径：<工程根>/config/llm_config.json。"""
    return Path(__file__).resolve().parent.parent / CONFIG_REL


def _legacy_config_path() -> Path:
    """历史版本配置路径：用户主目录私有文件（仅兼容读取）。"""
    return Path.home() / LEGACY_DIR_NAME / LEGACY_CFG_FILE


def _load_key_from_keyring() -> str:
    """读系统凭据库中历史版本保存的 api_key（读不到返回空串）。"""
    try:
        import keyring

        return (keyring.get_password(KEYRING_SERVICE, KEYRING_USERNAME) or "").strip()
    except Exception:
        return ""


def _legacy_private_api_key() -> str:
    """读历史版本私有文件中保存的 api_key（仅密钥字段，不取 base_url/model）。"""
    p = _legacy_config_path()
    try:
        data = json.loads(p.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return ""
    if isinstance(data, dict):
        return str(data.get("api_key") or "").strip()
    return ""


def _read_raw_config() -> dict[str, Any]:
    """读取配置文件原始字典：优先工程固定配置，缺失时回退历史私有文件。

    同时记录本次读取的实际情况（_CONFIG_SOURCE / _CONFIG_ERROR），供页面区分
    「没有模型」与「配置文件写坏了」两种状态，避免解析失败时静默回退到旧配置，
    让人误以为配置里原有的模型都丢了。
    """
    global _CONFIG_SOURCE, _CONFIG_ERROR
    _CONFIG_SOURCE = ""
    _CONFIG_ERROR = ""
    for p in (llm_config_path(), _legacy_config_path()):
        if not p.exists():
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8-sig"))
        except (json.JSONDecodeError, OSError) as exc:
            _CONFIG_ERROR = f"{p} 读取失败：{exc}"
            print(f"[llm] 配置文件格式错误（{p}）: {exc}", file=sys.stderr)
            continue
        if isinstance(data, dict):
            _CONFIG_SOURCE = str(p)
            return data
        _CONFIG_ERROR = f"{p} 顶层必须是 JSON 对象"
    return {}


def config_info() -> dict[str, Any]:
    """配置文件诊断信息：路径、是否存在、实际生效来源、解析错误、模型数量。"""
    raw = _read_raw_config()
    p = llm_config_path()
    return {
        "path": str(p),
        "exists": p.exists(),
        "source": _CONFIG_SOURCE,
        "error": _CONFIG_ERROR,
        "model_count": len(_models_of(raw)),
        "legacy_path": str(_legacy_config_path()),
    }


def _models_of(raw: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """把配置字典归一为 {模型名: 配置}，兼容新旧三种格式。"""
    models = raw.get("models")
    if isinstance(models, dict) and models:
        return {
            str(k): (dict(v) if isinstance(v, dict) else {})
            for k, v in models.items()
        }
    # 旧版「模型名 -> 配置」平铺格式（如 {"deepseek-flash": {...}, "本地模型": {}}）
    flat = {
        str(k): dict(v)
        for k, v in raw.items()
        if isinstance(v, dict) and str(k) not in _RESERVED_KEYS
    }
    if flat:
        return flat
    # 旧版单模型扁平格式（顶层 base_url / api_key / model）
    if raw.get("base_url") or raw.get("api_key") or raw.get("model"):
        name = str(raw.get("name") or raw.get("model") or "默认模型")
        return {name: {k: raw[k] for k in ("base_url", "api_key", "model", "timeout") if k in raw}}
    return {}


def default_model_name() -> str:
    """配置文件中指定的默认模型名；未指定时取第一个模型。"""
    raw = _read_raw_config()
    models = _models_of(raw)
    if not models:
        return ""
    default = str(raw.get("default_model") or "").strip()
    if default in models:
        return default
    return next(iter(models))


def resolve_model_name(name: str | None = None) -> str:
    """把请求的模型名解析为配置文件中真实存在的模型名（不存在则回落默认）。

    「默认（原始规则引擎）」是伪模型（ENGINE_MODEL），不要求出现在 models 里，
    原样返回即可；调用方据此跳过一切大模型调用。
    """
    name = str(name or "").strip()
    if name == ENGINE_MODEL:
        return ENGINE_MODEL
    models = _models_of(_read_raw_config())
    if not models:
        return ""
    if name and name in models:
        return name
    return default_model_name()


def is_engine_model(name: str | None) -> bool:
    """是否选择了「默认（原始规则引擎）」（不调用大模型）。"""
    return resolve_model_name(name) == ENGINE_MODEL


def engine_config() -> "LLMConfig":
    """「默认（原始规则引擎）」对应的配置对象：无 api_key/base_url，ready=False。"""
    return LLMConfig(
        api_key="",
        base_url="",
        model=ENGINE_MODEL,
        timeout=DEFAULT_TIMEOUT,
        llm_batch_workers=DEFAULT_BATCH_WORKERS,
        name=ENGINE_MODEL,
        label=ENGINE_LABEL,
    )


@dataclass
class LLMConfig:
    """单个大模型后端的连接配置（对应配置文件 models 下的一项）。"""

    api_key: str = ""
    base_url: str = ""
    model: str = DEFAULT_MODEL
    timeout: int = DEFAULT_TIMEOUT
    llm_batch_workers: int = DEFAULT_BATCH_WORKERS
    name: str = ""
    label: str = ""

    @property
    def ready(self) -> bool:
        """是否具备真实调用大模型的条件。

        除 Key/URL 非空外，还校验 Key 形态：OpenAI 兼容 Key 应为可打印的
        ASCII 且长度足够（>=8，本地模型常用 ollama-local 这类短占位 Key）。
        防止误存了占位文本（如全角中文"（填写你的API Key）"）时对无效 Key
        反复发起网络请求、抛编码错误后再降级。
        """
        if not (self.api_key and self.base_url):
            return False
        k = str(self.api_key).strip()
        if len(k) < 8 or not all(32 <= ord(c) < 127 for c in k):
            return False
        return True

    def chat_url(self) -> str:
        url = self.base_url.rstrip("/")
        if url.endswith("/chat/completions"):
            return url
        return f"{url}/chat/completions"

    @property
    def display(self) -> str:
        """页面展示名：label · model（label 为空时用模型名）；规则引擎模式只显示名称。"""
        if self.name == ENGINE_MODEL:
            return self.label or ENGINE_LABEL
        return f"{self.label or self.name} · {self.model}"


def _build_config(
    name: str,
    profile: dict[str, Any],
    raw: dict[str, Any],
    env_key: str = "",
    env_url: str = "",
    env_model: str = "",
    with_env_fallback: bool = True,
) -> LLMConfig:
    """按模型条目构造 LLMConfig。

    with_env_fallback=True 时，配置文件缺失的字段才回退环境变量/凭据库；
    环境变量不会覆盖配置文件里已写明的模型与地址，避免切换模型时被全局
    环境变量强制改回同一条后端。
    """
    base_url = str(profile.get("base_url") or "").strip() or (env_url if with_env_fallback else "")
    model = str(profile.get("model") or "").strip() or (env_model if with_env_fallback else "") or DEFAULT_MODEL
    key = str(profile.get("api_key") or "").strip()
    if not key:
        env_name = str(profile.get("api_key_env") or "").strip()
        key = (os.environ.get(env_name, "").strip() if env_name else "") or _local_model_key(name)
    if not key:
        # 顶层共享 api_key（多个模型同一把 Key 时只填一处）
        shared = raw.get("api_key")
        key = shared.strip() if isinstance(shared, str) else ""
    if not key and with_env_fallback:
        # 兜底顺序：环境变量 → 历史私有文件中保存的 Key → 系统凭据库
        key = env_key or _legacy_private_api_key() or _load_key_from_keyring()
    try:
        timeout = int(profile.get("timeout") or DEFAULT_TIMEOUT)
    except (TypeError, ValueError):
        timeout = DEFAULT_TIMEOUT
    try:
        workers = int(raw.get("llm_batch_workers") or DEFAULT_BATCH_WORKERS)
    except (TypeError, ValueError):
        workers = DEFAULT_BATCH_WORKERS
    return LLMConfig(
        api_key=key,
        base_url=base_url,
        model=model,
        timeout=timeout,
        llm_batch_workers=workers,
        name=name,
        label=str(profile.get("label") or name).strip(),
    )


def _local_model_key(name: str) -> str:
    """Read a model-specific key from the Git-ignored local secrets file."""
    path = llm_config_path().with_name("llm_secrets.local.json")
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return ""
    value = data.get(name) if isinstance(data, dict) else None
    return value.strip() if isinstance(value, str) else ""


def load_llm_config(name: str | None = None) -> LLMConfig:
    """按模型名加载配置：配置文件优先，缺失字段回退环境变量/系统凭据库。

    name 为空或不在配置文件中时，使用 default_model（或第一个模型）。
    配置文件里没有任何模型条目时，退化为纯环境变量配置（兼容旧用法）。
    """
    raw = _read_raw_config()
    models = _models_of(raw)
    env_key = os.environ.get("LLM_API_KEY", "").strip()
    env_url = os.environ.get("LLM_BASE_URL", "").strip()
    env_model = os.environ.get("LLM_MODEL", "").strip()

    if is_engine_model(name):
        return engine_config()

    if not models:
        return LLMConfig(
            api_key=env_key or _legacy_private_api_key() or _load_key_from_keyring(),
            base_url=env_url,
            model=env_model or DEFAULT_MODEL,
            timeout=DEFAULT_TIMEOUT,
            llm_batch_workers=DEFAULT_BATCH_WORKERS,
            name="环境变量",
            label="环境变量配置",
        )

    target = resolve_model_name(name)
    return _build_config(target, models.get(target, {}), raw, env_key, env_url, env_model)


def list_llm_models() -> list[dict[str, Any]]:
    """列出配置文件中的全部模型（供页面「模型选择」下拉）。"""
    raw = _read_raw_config()
    models = _models_of(raw)
    items: list[dict[str, Any]] = []
    for name, profile in models.items():
        cfg = _build_config(name, profile, raw,
                            os.environ.get("LLM_API_KEY", "").strip(),
                            os.environ.get("LLM_BASE_URL", "").strip(),
                            os.environ.get("LLM_MODEL", "").strip())
        items.append(
            {
                "name": name,
                "label": cfg.label,
                "model": cfg.model,
                "base_url": cfg.base_url,
                "timeout": cfg.timeout,
                "ready": cfg.ready,
            }
        )
    return items


def _persist_active_model(name: str) -> None:
    """把页面所选的当前模型写回工程配置文件（active_model），重启后仍是它。

    只写入 <工程根>/config/llm_config.json（不写历史私有文件）；文件不存在或
    不可写时静默跳过 —— 选择只在本次进程内生效，不影响判定链路。
    """
    p = llm_config_path()
    if not name or not p.exists():
        return
    try:
        data = json.loads(p.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict) or str(data.get("active_model") or "") == name:
            return
        data["active_model"] = name
        p.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        reload_llm_config()
    except (OSError, json.JSONDecodeError) as exc:
        print(f"[llm] 保存当前模型失败（不影响本次使用）: {exc}", file=sys.stderr)


def set_active_model(name: str) -> str:
    """设置进程级当前模型（页面「模型选择」切换后生效），返回解析后的模型名。"""
    global _ACTIVE_MODEL
    resolved = resolve_model_name(name)
    _ACTIVE_MODEL = resolved
    _persist_active_model(resolved)
    return resolved


def get_active_model() -> str:
    """当前生效的模型名：页面所选（已持久化）> 配置文件 default_model。"""
    global _ACTIVE_MODEL
    if not _ACTIVE_MODEL:
        raw = _read_raw_config()
        models = _models_of(raw)
        saved = str(raw.get("active_model") or "").strip()
        if saved == ENGINE_MODEL or (saved and saved in models):
            _ACTIVE_MODEL = saved
    return resolve_model_name(_ACTIVE_MODEL or None)


def reload_llm_config() -> None:
    """清空配置缓存（配置文件被手工修改后，刷新页面即可重新加载）。"""
    _CFG_CACHE.clear()


def get_llm_config(name: str | None = None) -> LLMConfig:
    """取（并缓存）指定模型的配置；name 为空时用当前生效模型。

    选择「默认（原始规则引擎）」时返回 engine_config()（ready=False），
    调用方据此跳过全部大模型调用。
    """
    target = resolve_model_name(name or _ACTIVE_MODEL or None)
    if target == ENGINE_MODEL:
        return engine_config()
    cache_key = target or "__env__"
    if cache_key not in _CFG_CACHE:
        _CFG_CACHE[cache_key] = load_llm_config(target or None)
    return _CFG_CACHE[cache_key]


# ---------------------------------------------------------------------------
# 判定列 → 三类结论映射（保证大模型输出与业务口径一致）
# ---------------------------------------------------------------------------
def conclusion_of_risk_level(risk_level: str) -> str:
    """按风险等级映射三类业务结论：高→电诈风险；中/数据不完整→人工复核；低→正常。"""
    if risk_level == "高":
        return "电诈风险"
    if risk_level == "低":
        return "正常"
    return "人工复核"


def conclusion_of_label(label: str) -> str:
    """按输出标签映射三类结论：疑似欺诈→电诈风险；正常→正常；其余→人工复核。"""
    if label == "疑似欺诈":
        return "电诈风险"
    if label == "正常":
        return "正常"
    return "人工复核"


# ---------------------------------------------------------------------------
# 提示词构造
# ---------------------------------------------------------------------------
def _rule_summary(rules: list[dict[str, Any]] | None) -> str:
    """把规则引擎当前规则压缩为提示词可用的摘要。"""
    if not rules:
        return "（无规则摘要）"
    lines = []
    for r in rules:
        status = "启用" if r.get("enabled", True) else "停用"
        lines.append(
            f"- [{r.get('priority')}] {r.get('rule_id')} {r.get('name')}（{status}）"
            f" 参数: {json.dumps(r.get('params'), ensure_ascii=False)}"
        )
    return "\n".join(lines)


def _history_summary(pool: list[dict[str, Any]] | None, limit: int = 12) -> str:
    """把历史反馈样本压缩为提示词可用的分布统计。"""
    if not pool:
        return "（暂无历史反馈样本）"
    pool = pool[-limit:]
    lines = []
    for i, p in enumerate(pool, 1):
        fid = p.get("txn_id") or p.get("交易ID") or f"样本{i}"
        lines.append(
            f"{i}. {fid}: "
            f"风险分={p.get('模型风险分')}, 等级={p.get('模拟风险等级')}, "
            f"命中数={p.get('规则命中数')}, 建议={p.get('模拟处置建议')}, "
            f"标签={p.get('模拟标签')}, 结论={p.get('结论')}"
        )
    return "\n".join(lines)


def build_assess_prompt(
    records: list[dict[str, Any]],
    rules_summary: str | None = None,
    history: list[dict[str, Any]] | None = None,
    single: bool = False,
    known_samples: dict[str, Any] | None = None,
    live_context: bool = False,
) -> str:
    """构造单笔/批量判定提示词。

    records: 每个元素为用户/交易字段字典；single=True 时也可直接传单字段字典。
    """
    if single and isinstance(records, dict):
        records = [records]
    items = []
    for i, rec in enumerate(records, 1):
        items.append(f"--- 用户/交易 {i} ---\n{json.dumps(rec, ensure_ascii=False, indent=2)}")
    user_block = "\n".join(items)
    reference_block = (json.dumps(known_samples, ensure_ascii=False, indent=2) if known_samples
                       else '未加载已知样本，不能编造已学习样本的依据')
    if live_context:
        reference_block = '已知样本见后续 Live Context 消息；仅据其中现有案例评分，不得编造参考依据。'

    return f"""你是一名信用卡欺诈风控专家，负责基于业务规则和历史数据，对信用卡用户/交易进行欺诈风险判定。

## 当前生效的业务规则摘要
{rules_summary or _rule_summary(None)}

## 已知样本参考库（有明确参考评分及标签，供学习评分规律）
{reference_block}

## 待判定的用户/交易信息
{user_block}

## 输出要求
你的任务是根据已知样本的输入特征、评分和标签规律，为新交易生成风险分与独立参考结论。
“模型风险分”是本次要生成的输出，不是用户必填输入。输入没有模型风险分不属于数据缺失。
参考库已经排除当前查询交易及相同特征的案例，不得按交易ID查找答案或直接套用标签。
根据相似案例的风险分及特征差异进行评分，说明参考案例和关键差异；不得因未输入评分而填0。
不要把自动预测反馈当成已知标签。独立参考等级必须来自已知案例的特征与标签比较，不能简单照抄当前规则引擎。
最终规则命中、风险等级与处置建议由系统规则引擎计算，与你的参考意见分别保存。
对每一条用户/交易，严格输出一个 JSON 对象，仅包含以下字段：
- "交易ID": 原样返回输入中的交易ID（没有则写"手工输入"）
- "模型风险分": 0-1 之间的小数，两位小数
- "参考风险等级": 高、中、低三选一，基于已知样本规律给出独立参考判断
- "参考结论": 电诈风险、人工复核、正常三选一，分别对应高、中、低参考等级
- "依据": 简短说明相似已知案例、分数参考及新交易特征差异；无法评分时明确原因并将分数返回null，不能以0占位。

输出格式：只输出一个 JSON 数组，不要输出任何其他文字、注释或 markdown 代码块围栏。
请只把规则摘要作为业务背景，评分必须有上面已知样本的参考依据。"""


# ---------------------------------------------------------------------------
# API 调用与响应解析
# ---------------------------------------------------------------------------
def call_chat_completions(
    config: LLMConfig,
    messages: list[dict[str, str]],
    temperature: float = 0.1,
) -> str | None:
    """调用 OpenAI 兼容 /chat/completions，返回 content 文本；失败返回 None。"""
    payload = {
        "model": config.model,
        "messages": messages,
        "temperature": temperature,
    }
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        config.chat_url(),
        data=data,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {config.api_key}",
        },
    )
    # 禁用系统代理/环境代理直连：DeepSeek 为国内直连服务，若 urllib 默认
    # 走系统代理（Windows 注册表代理或 HTTP(S)_PROXY 环境变量）转发请求，
    # 代理端可能不转发或长期挂起等待，导致判定卡住。直连后由 timeout 兜底。
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=config.timeout) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        return str(body["choices"][0]["message"]["content"])
    except (urllib.error.URLError, KeyError, IndexError, TimeoutError, ValueError, OSError) as exc:
        print(f"[llm] 大模型调用失败，降级处理: {exc}", file=sys.stderr)
        return None


def _extract_json_array(text: str) -> list[dict[str, Any]] | None:
    """从模型输出文本中提取 JSON 数组。"""
    text = text.strip()
    # 去掉可能的 markdown 代码块围栏
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        obj = json.loads(text)
        if isinstance(obj, list):
            return obj
    except json.JSONDecodeError:
        pass
    # 尝试定位首个 '[' 到 ']'
    start = text.find("[")
    end = text.rfind("]")
    if start != -1 and end > start:
        try:
            obj = json.loads(text[start : end + 1])
            if isinstance(obj, list):
                return obj
        except json.JSONDecodeError:
            return None
    return None


def reference_opinion(item: dict[str, Any] | None) -> tuple[str | None, str | None]:
    """仅接收模型显式参考意见，不能从分数或最终规则结论虚构参考标签。"""
    if not item:
        return None, None
    explicit = any(k in item for k in ("参考风险等级", "参考结论", "大模型参考风险等级", "大模型参考结论"))
    if explicit:
        level = item.get("大模型参考风险等级") or item.get("参考风险等级")
        conclusion = item.get("大模型参考结论") or item.get("参考结论")
    else:
        # 兼容确实来自模型的旧格式；调用方不能把规则结果传入此分支作为教师标签。
        level, conclusion = item.get("模拟风险等级"), item.get("结论")
    level = str(level or "").strip()
    conclusion = str(conclusion or "").strip()
    mapping = {"高": "电诈风险", "中": "人工复核", "低": "正常"}
    if level in mapping:
        if conclusion and conclusion != mapping[level]:
            return None, None
        return level, mapping[level]
    if conclusion in mapping.values() and not level:
        return next(k for k, v in mapping.items() if v == conclusion), conclusion
    return None, None


def _normalize_result(item: dict[str, Any], fallback_txn_id: str = "") -> dict[str, Any]:
    """规整单条大模型判定结果：字段对齐、类型收敛、三类结论兜底。"""
    txn = str(item.get("交易ID") or fallback_txn_id or "手工输入")
    try:
        if isinstance(item.get("模型风险分"), bool):
            raise ValueError
        score = float(item.get("模型风险分"))
        if not math.isfinite(score) or not 0 <= score <= 1:
            raise ValueError
        score = round(score, 2)
    except (TypeError, ValueError):
        score = None
    if any(item.get(k) == "数据不完整" for k in ("模拟风险等级", "参考风险等级", "大模型参考风险等级")):
        score = None
    reference_level, reference_conclusion = reference_opinion(item)

    level = str(item.get("模拟风险等级") or "").strip()
    if level not in {"高", "中", "低", "数据不完整"}:
        level = "数据不完整"

    try:
        hit = int(float(item.get("规则命中数")))
        hit = max(hit, 0)
    except (TypeError, ValueError, OverflowError):
        hit = item.get("规则命中数")

    suggestion = str(item.get("模拟处置建议") or "").strip()
    label = str(item.get("模拟标签") or "").strip()
    conclusion = str(item.get("结论") or "").strip()
    if conclusion not in CONCLUSION_NAMES:
        conclusion = conclusion_of_risk_level(level)

    return {
        "交易ID": txn,
        "模型风险分": score,
        "大模型参考风险等级": reference_level,
        "大模型参考结论": reference_conclusion,
        "模拟风险等级": level,
        "规则命中数": hit,
        "模拟处置建议": suggestion or _default_suggestion(level),
        "模拟标签": label or _default_label(level),
        "结论": conclusion,
        "依据": str(item.get("依据") or "").strip(),
    }


CONCLUSION_NAMES = set(CONCLUSIONS)


def _default_suggestion(level: str) -> str:
    return {
        "高": "人工复核并维持管控",
        "中": "加强认证并复核",
        "低": "正常放行",
        "数据不完整": "补齐数据或转人工核验",
    }.get(level, "补齐数据或转人工核验")


def _default_label(level: str) -> str:
    return {
        "高": "疑似欺诈",
        "中": "待复核",
        "低": "正常",
        "数据不完整": "数据不完整",
    }.get(level, "数据不完整")


def parse_assess_response(
    text: str, expected_ids: list[str] | None = None
) -> list[dict[str, Any]] | None:
    """解析大模型批量判定响应为规整后的结果列表。"""
    arr = _extract_json_array(text)
    if arr is None:
        return None
    results = []
    for i, item in enumerate(arr):
        if not isinstance(item, dict):
            return None
        fallback = expected_ids[i] if expected_ids and i < len(expected_ids) else ""
        result = _normalize_result(item, fallback_txn_id=fallback)
        if result["模型风险分"] is None or (fallback and result["交易ID"] != fallback):
            return None
        results.append(result)
    if expected_ids and len(results) != len(expected_ids):
        return None
    return results


# ---------------------------------------------------------------------------
# 对外统一入口
# ---------------------------------------------------------------------------
def llm_assess(
    records: list[dict[str, Any]],
    rules: list[dict[str, Any]] | None = None,
    history: list[dict[str, Any]] | None = None,
    model_name: str | None = None,
    known_samples: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]] | None, str]:
    """调用大模型对一条或多条用户/交易信息做五列判定与三类结论。

    records: 单条时可为 dict，多条时为 list[dict]（每个元素一个用户）。
    rules: 当前规则引擎规则摘要列表（用于提示词）。
    history: 历史反馈池样本（用于提示词参考规律）。
    model_name: 指定使用配置文件中的哪个模型（为空则用当前生效模型）。

    返回 (结果列表 | None, 状态说明)。结果列表为空代表降级，调用方需回退到本地引擎。
    """
    cfg = get_llm_config(model_name)
    if cfg.name == ENGINE_MODEL:
        return None, "当前选择「默认（原始规则引擎）」，不调用大模型"
    if not cfg.ready:
        return (
            None,
            f"模型「{cfg.name or '默认'}」未配置可用的 api_key"
            f"（请在 {CONFIG_REL} 中补齐），降级到本地规则引擎",
        )

    if isinstance(records, dict):
        records = [records]

    if known_samples is None:
        from .known_samples import default_library
        known_samples = default_library().context(records)
    # 旧配置可能仍列出输出列；不能把它传成用户输入必填条件。
    prompt_rules = []
    for rule in rules or []:
        copied = {**rule, "params": dict(rule.get("params") or {})}
        if "required_fields" in copied["params"]:
            copied["params"]["required_fields"] = [k for k in copied["params"]["required_fields"] if k not in FIVE_COLS]
        prompt_rules.append(copied)
    # Keep the exact scoring contract, current rules and query inputs pinned.
    # Only the separate reference-case region is editable through the CLM adapter.
    prompt = build_assess_prompt(records, _rule_summary(prompt_rules), live_context=True)
    protected = [
        {
            "role": "system",
            "content": "你是信用卡反欺诈风控专家，严格按用户要求的 JSON 数组格式输出判定结果。",
        },
        {"role": "user", "content": prompt},
    ]
    run = CURRENT_RUN.get()
    try:
        messages, _, batch = prepare_context(protected, known_samples,
                                             lambda items: call_chat_completions(cfg, items))
    except (ValueError, OSError, TypeError) as exc:
        if run:
            run.publish("context_error", "上下文配置或文件读写失败，本批使用本地规则引擎")
        print(f"[context] 上下文管理失败: {exc}", file=sys.stderr)
        return None, "上下文管理不可用，降级到本地规则引擎"
    if messages is None:
        return None, "上下文超过预算，降级到本地规则引擎"
    if run:
        run.count_call()
        run.snapshot_batch(batch, stage="scoring", sent_messages=messages)
        run.publish("scoring", "已发送此批上下文，等待模型评分", batch=batch)
    text = call_chat_completions(cfg, messages)
    if run:
        run.snapshot_batch(batch, stage="model_response" if text is not None else "model_failed", response=text)
        run.publish("model_response" if text is not None else "model_failed",
                    "模型评分已返回，正在校验结构" if text is not None else "模型调用失败，回退本地规则引擎", batch=batch)
    if text is None:
        return None, "大模型调用失败，降级到本地规则引擎"

    expected = [str(r.get("交易ID") or "") for r in records]
    results = parse_assess_response(text, expected_ids=expected)
    if results is None or not results:
        return None, "大模型输出解析失败，降级到本地规则引擎"
    if any(reference_opinion(result)[1] is None for result in results):
        return None, "大模型未返回有效的独立参考结论，降级到本地规则引擎，本批兜底结果不参与自适配"

    return results, "ok"
