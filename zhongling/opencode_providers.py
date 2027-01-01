"""OpenCode Custom OpenAI-Compatible API Provider Wizard & Runtime Injection.

Provides:
1. Code-whitelisted official provider presets (Grok/xAI, OpenRouter, OpenAI,
   DeepSeek, Qwen/DashScope, GLM/Zhipu, Kimi/Moonshot, MiniMax, local keyless
   Ollama & LM Studio, and Custom OpenAI-Compatible).
2. Strict anti-SSRF & input validation on `base_url`, `provider_id`, `model_id`,
   whitelisted SDK adapter (`@ai-sdk/openai-compatible`), and atomic rejection
   of `FORBIDDEN_COMMAND_OVERRIDE_KEYS`.
3. Strict secret isolation: API keys are persisted ONLY in `EngineSecretStore`
   (`data/engine_secrets.json`, POSIX 0o600), never written to
   `data/engine_settings.json`, never returned in plaintext from any API, and
   injected into OpenCode subprocesses strictly via `env` using OpenCode's
   native `OPENCODE_CONFIG_CONTENT` + `{env:SWARMUNITY_PROVIDER_...}` syntax
   (never via CLI `argv`, and never modifying `~/.config/opencode/`).
4. Safe short-timeout connectivity probe (`GET {base_url}/models`, redirects
   disabled, API key scrubbed from all error outputs).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import ipaddress
import json
import os
import re
import socket
import time
from typing import Any, Callable, Iterable
from urllib.parse import urlsplit

import httpx

from .config import DAEMON_PORT, DEFAULT_PORT
from .engine_base import FORBIDDEN_COMMAND_OVERRIDE_KEYS
from .engine_settings import EngineSecretStore, EngineSettingsManager

ALLOWED_PROVIDER_NPMS: frozenset[str] = frozenset({"@ai-sdk/openai-compatible"})
DEFAULT_PROVIDER_NPM = "@ai-sdk/openai-compatible"

_PROVIDER_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@/+-]{0,127}$")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_SHELL_UNSAFE_RE = re.compile(r"[|&;`$<>\\]")
_MAX_MODELS_PER_PROVIDER = 64
_MAX_PROVIDERS = 64

# Cloud instance metadata hostnames blocked unconditionally (anti-SSRF)
_BLOCKED_METADATA_HOSTS: frozenset[str] = frozenset(
    {
        "metadata.google.internal",
        "metadata.goog",
        "metadata.azure.com",
        "metadata.aws.internal",
        "instance-data",
        "metadata",
    }
)

# Cloud metadata IP literals / networks blocked unconditionally (anti-SSRF)
_BLOCKED_METADATA_NETWORKS: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = (
    ipaddress.ip_network("169.254.0.0/16"),  # AWS/GCP/Azure IMDS + ECS 169.254.170.2 + IPv4 link-local
    ipaddress.ip_network("100.100.100.200/32"),  # Alibaba Cloud metadata
    ipaddress.ip_network("192.0.0.192/32"),  # Oracle Cloud metadata
    ipaddress.ip_network("fe80::/10"),  # IPv6 link-local
    ipaddress.ip_network("fd00:ec2::254/128"),  # AWS IPv6 IMDS
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class OpenCodeProviderPreset:
    id: str
    name: str
    name_zh: str
    name_en: str
    category: str  # "overseas" | "domestic" | "local" | "custom"
    base_url: str
    default_models: tuple[str, ...]
    requires_api_key: bool = True
    npm: str = DEFAULT_PROVIDER_NPM
    docs_url: str = ""
    placeholder_key: str = "sk-..."
    is_custom_template: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "name_zh": self.name_zh,
            "name_en": self.name_en,
            "category": self.category,
            "base_url": self.base_url,
            "default_models": list(self.default_models),
            "requires_api_key": self.requires_api_key,
            "npm": self.npm,
            "docs_url": self.docs_url,
            "placeholder_key": self.placeholder_key,
            "is_custom_template": self.is_custom_template,
        }


OPENCODE_PROVIDER_PRESETS: tuple[OpenCodeProviderPreset, ...] = (
    # Overseas
    OpenCodeProviderPreset(
        id="xai",
        name="Grok (xAI)",
        name_zh="Grok (xAI)",
        name_en="Grok (xAI)",
        category="overseas",
        base_url="https://api.x.ai/v1",
        default_models=("grok-4", "grok-3", "grok-3-mini", "grok-code-fast-1"),
        requires_api_key=True,
        docs_url="https://docs.x.ai/docs/api-reference",
        placeholder_key="xai-...",
    ),
    OpenCodeProviderPreset(
        id="openrouter",
        name="OpenRouter",
        name_zh="OpenRouter",
        name_en="OpenRouter",
        category="overseas",
        base_url="https://openrouter.ai/api/v1",
        default_models=(
            "anthropic/claude-sonnet-4",
            "openai/gpt-4.1",
            "google/gemini-2.5-pro",
            "deepseek/deepseek-r1",
        ),
        requires_api_key=True,
        docs_url="https://openrouter.ai/docs/quickstart",
        placeholder_key="sk-or-v1-...",
    ),
    OpenCodeProviderPreset(
        id="openai",
        name="OpenAI",
        name_zh="OpenAI",
        name_en="OpenAI",
        category="overseas",
        base_url="https://api.openai.com/v1",
        default_models=("gpt-4.1", "gpt-4o", "o3", "o4-mini"),
        requires_api_key=True,
        docs_url="https://platform.openai.com/docs/api-reference",
        placeholder_key="sk-proj-...",
    ),
    # Domestic
    OpenCodeProviderPreset(
        id="deepseek",
        name="DeepSeek",
        name_zh="DeepSeek",
        name_en="DeepSeek",
        category="domestic",
        base_url="https://api.deepseek.com/v1",
        default_models=("deepseek-chat", "deepseek-reasoner"),
        requires_api_key=True,
        docs_url="https://api-docs.deepseek.com/",
        placeholder_key="sk-...",
    ),
    OpenCodeProviderPreset(
        id="qwen",
        name="Qwen (通义千问 / DashScope)",
        name_zh="Qwen (通义千问 / DashScope)",
        name_en="Qwen (DashScope)",
        category="domestic",
        base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        default_models=("qwen-max", "qwen-plus", "qwen3-coder-plus", "qwq-plus"),
        requires_api_key=True,
        docs_url="https://help.aliyun.com/zh/model-studio/",
        placeholder_key="sk-...",
    ),
    OpenCodeProviderPreset(
        id="zhipu",
        name="GLM (智谱)",
        name_zh="GLM (智谱)",
        name_en="GLM (Zhipu AI)",
        category="domestic",
        base_url="https://open.bigmodel.cn/api/paas/v4",
        default_models=("glm-4.5", "glm-4-plus", "glm-4-air"),
        requires_api_key=True,
        docs_url="https://docs.bigmodel.cn/",
        placeholder_key="...",
    ),
    OpenCodeProviderPreset(
        id="moonshot",
        name="Kimi (Moonshot)",
        name_zh="Kimi (Moonshot)",
        name_en="Kimi (Moonshot)",
        category="domestic",
        base_url="https://api.moonshot.cn/v1",
        default_models=("kimi-k2-0711-preview", "moonshot-v1-128k", "moonshot-v1-32k"),
        requires_api_key=True,
        docs_url="https://platform.moonshot.cn/docs",
        placeholder_key="sk-...",
    ),
    OpenCodeProviderPreset(
        id="minimax",
        name="MiniMax",
        name_zh="MiniMax",
        name_en="MiniMax",
        category="domestic",
        base_url="https://api.minimax.chat/v1",
        default_models=("MiniMax-M1", "MiniMax-Text-01"),
        requires_api_key=True,
        docs_url="https://platform.minimaxi.com/document",
        placeholder_key="eyJ...",
    ),
    # Local keyless
    OpenCodeProviderPreset(
        id="ollama",
        name="Ollama",
        name_zh="Ollama（本地免 Key）",
        name_en="Ollama (Local Keyless)",
        category="local",
        base_url="http://127.0.0.1:11434/v1",
        default_models=("qwen2.5-coder:14b", "deepseek-r1:14b", "llama3.1:8b"),
        requires_api_key=False,
        docs_url="https://ollama.com/docs",
        placeholder_key="本地免 Key（可留空）",
    ),
    OpenCodeProviderPreset(
        id="lmstudio",
        name="LM Studio",
        name_zh="LM Studio（本地免 Key）",
        name_en="LM Studio (Local Keyless)",
        category="local",
        base_url="http://127.0.0.1:1234/v1",
        default_models=("local-model",),
        requires_api_key=False,
        docs_url="https://lmstudio.ai/docs/api",
        placeholder_key="本地免 Key（可留空）",
    ),
    # Custom template
    OpenCodeProviderPreset(
        id="custom",
        name="Custom OpenAI-Compatible",
        name_zh="自定义兼容接口",
        name_en="Custom OpenAI-Compatible",
        category="custom",
        base_url="",
        default_models=(),
        requires_api_key=False,
        docs_url="https://opencode.ai/docs/providers/",
        placeholder_key="可选 API Key（免密接口可留空）",
        is_custom_template=True,
    ),
)

_PRESET_BY_ID: dict[str, OpenCodeProviderPreset] = {p.id: p for p in OPENCODE_PROVIDER_PRESETS}


def get_provider_preset(preset_id: str) -> OpenCodeProviderPreset | None:
    return _PRESET_BY_ID.get(str(preset_id or "").strip().lower())


def list_provider_presets() -> list[dict[str, Any]]:
    return [p.to_dict() for p in OPENCODE_PROVIDER_PRESETS]


def reject_forbidden_provider_keys(payload: dict[str, Any]) -> None:
    """Atomically reject any forbidden command-override key before any state mutation."""
    if not isinstance(payload, dict):
        raise ValueError("请求体格式无效")
    bad = [
        str(k)
        for k in payload.keys()
        if str(k or "").strip().lower() in FORBIDDEN_COMMAND_OVERRIDE_KEYS
    ]
    if bad:
        raise ValueError(
            f"安全限制：不允许通过厂商配置覆盖可执行命令字段（{', '.join(bad)}）"
        )


def validate_provider_id(provider_id: str) -> str:
    raw = str(provider_id or "").strip()
    if not raw or not _PROVIDER_ID_RE.fullmatch(raw):
        raise ValueError(
            "厂商 ID 格式无效：仅允许小写字母、数字、连字符(-)与下划线(_)，长度 1-32 位且需以字母或数字开头"
        )
    return raw


def validate_provider_name(name: str, *, fallback_id: str = "") -> str:
    raw = str(name or "").strip()
    if not raw:
        raw = fallback_id
    if not raw:
        raise ValueError("厂商显示名称不能为空")
    if _CONTROL_CHARS_RE.search(raw):
        raise ValueError("厂商显示名称不能包含控制字符")
    if len(raw) > 64:
        raise ValueError("厂商显示名称过长（最多 64 个字符）")
    return raw


def validate_provider_npm(npm: str | None) -> str:
    val = str(npm or DEFAULT_PROVIDER_NPM).strip() or DEFAULT_PROVIDER_NPM
    if val not in ALLOWED_PROVIDER_NPMS:
        raise ValueError(f"安全限制：仅允许白名单适配器 {sorted(ALLOWED_PROVIDER_NPMS)}，拒绝 {val!r}")
    return val


def validate_model_id(model_id: str) -> str:
    raw = str(model_id or "").strip()
    if not raw:
        raise ValueError("模型 ID 不能为空")
    if _CONTROL_CHARS_RE.search(raw) or _SHELL_UNSAFE_RE.search(raw) or " " in raw:
        raise ValueError(f"模型 ID 包含非法字符：{raw!r}")
    if ".." in raw or raw.startswith("/") or raw.endswith("/") or "//" in raw:
        raise ValueError(f"模型 ID 格式非法：{raw!r}")
    if not _MODEL_ID_RE.fullmatch(raw):
        raise ValueError(f"模型 ID 不符合安全字符白名单：{raw!r}")
    return raw


def validate_model_list(models: Any) -> list[str]:
    if models is None:
        return []
    if isinstance(models, str):
        raw_items = [x.strip() for x in re.split(r"[\r\n,]+", models) if x.strip()]
    elif isinstance(models, (list, tuple)):
        raw_items = list(models)
    else:
        raise ValueError("models 必须是字符串列表")

    out: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        if isinstance(item, dict):
            mid = validate_model_id(str(item.get("id") or ""))
        else:
            mid = validate_model_id(str(item or ""))
        if mid not in seen:
            seen.add(mid)
            out.append(mid)
        if len(out) > _MAX_MODELS_PER_PROVIDER:
            raise ValueError(f"单个厂商最多配置 {_MAX_MODELS_PER_PROVIDER} 个模型")
    return out


def _swarmunity_blocked_ports(extra_ports: Iterable[int] | None = None) -> set[int]:
    ports: set[int] = {3721, 3722, int(DEFAULT_PORT), int(DAEMON_PORT)}
    for env_name in ("ZHONGLING_PORT", "ZHONGLING_DAEMON_PORT"):
        raw = str(os.environ.get(env_name) or "").strip()
        if raw.isdigit():
            p = int(raw)
            if 1 <= p <= 65535:
                ports.add(p)
    if extra_ports:
        for p in extra_ports:
            try:
                pi = int(p)
                if 1 <= pi <= 65535:
                    ports.add(pi)
            except (TypeError, ValueError):
                continue
    return ports


def _unwrap_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        return ip_obj.ipv4_mapped
    return ip_obj


def _is_blocked_metadata_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    ip = _unwrap_ip(ip_obj)
    if ip.is_link_local or ip.is_multicast:
        return True
    for net in _BLOCKED_METADATA_NETWORKS:
        if ip.version == net.version and ip in net:
            return True
    return False


def _is_loopback_hostname(host: str) -> bool:
    h = host.strip().lower().rstrip(".")
    if h == "localhost" or h.endswith(".localhost"):
        return True
    try:
        ip = _unwrap_ip(ipaddress.ip_address(h))
        return ip.is_loopback
    except ValueError:
        return False


# Expected local/LAN model-serving ports allowed on loopback/private IPs (anti-SSRF port whitelist)
ALLOWED_LOCAL_MODEL_PORTS: frozenset[int] = frozenset(
    {11434, 11435, 1234, 3000, 4000, 5000, 5001, 8000, 8001, 8080, 8081, 8888, 30000}
)
# Hard cap on `/models` probe response body to prevent memory exhaustion on 3721
MAX_TEST_RESPONSE_BYTES: int = 2 * 1024 * 1024


def _is_obfuscated_numeric_ip(hostname: str) -> bool:
    """Detect decimal/hex/octal IPv4 encodings like `2130706433`, `0x7f000001`, or `0177.0.0.1`."""
    parts = hostname.split(".")
    if not parts or len(parts) > 4:
        return False
    for p in parts:
        if not p:
            return False
        if p.isdigit():
            continue
        if p.startswith(("0x", "0X")) and len(p) > 2 and all(c in "0123456789abcdefABCDEF" for c in p[2:]):
            continue
        return False
    return True


# True RFC1918 / IPv6-ULA private LAN ranges (explicitly excludes 198.18.0.0/15 Fake-IP TUN & 100.64.0.0/10 Tailscale,
# while 100.100.100.200/32 Alibaba Cloud metadata stays unconditionally blocked in _BLOCKED_METADATA_NETWORKS).
_PRIVATE_LAN_NETWORKS: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("fc00::/7"),
)


def _is_private_lan_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    ip = _unwrap_ip(ip_obj)
    for net in _PRIVATE_LAN_NETWORKS:
        if ip.version == net.version and ip in net:
            return True
    return False


def validate_provider_base_url(
    base_url: str,
    *,
    blocked_ports: Iterable[int] | None = None,
) -> str:
    """Strictly validate an OpenAI-compatible provider `base_url` against SSRF & injection.

    Rules:
    - Only `http` and `https` schemes allowed (rejects `file://`, `ftp://`, etc.).
    - Rejects control characters, whitespace, embedded credentials, query strings, fragments.
    - Blocks cloud instance metadata hosts & link-local ranges (`169.254.169.254`,
      `169.254.170.2`, `metadata.google.internal`, `100.100.100.200`, `fd00:ec2::254`, etc.)
      and unspecified addresses (`0.0.0.0`, `::`).
    - Blocks loopback requests targeting Swarmunity's own UI/Daemon ports (`3721`, `3722`,
      and current `ZHONGLING_PORT` / `ZHONGLING_DAEMON_PORT`).
    - Explicitly allows loopback local model ports (`11434` Ollama, `1234` LM Studio,
      `8000`, `8080`, `8081`, `3000`, etc.).
    """
    raw = str(base_url or "").strip()
    if not raw:
        raise ValueError("Base URL 不能为空")
    if len(raw) > 512:
        raise ValueError("Base URL 过长（最多 512 字符）")
    if _CONTROL_CHARS_RE.search(raw) or any(ch.isspace() for ch in raw):
        raise ValueError("Base URL 包含非法控制字符或空白字符")

    try:
        parsed = urlsplit(raw)
    except ValueError as exc:
        raise ValueError(f"Base URL 格式非法：{exc}") from exc

    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"安全拦截：Base URL 仅允许 http 或 https 协议（收到 {scheme or '空'}）")

    if parsed.username is not None or parsed.password is not None:
        raise ValueError("安全拦截：Base URL 不允许内嵌用户名或密码")
    if parsed.query or parsed.fragment:
        raise ValueError("Base URL 不允许包含查询参数 (?) 或锚点 (#)")

    hostname = (parsed.hostname or "").strip().lower().rstrip(".")
    if not hostname:
        raise ValueError("Base URL 缺少有效主机名")

    try:
        explicit_port = parsed.port
    except ValueError as exc:
        raise ValueError("Base URL 端口号非法") from exc

    effective_port = explicit_port if explicit_port is not None else (443 if scheme == "https" else 80)
    if not (1 <= effective_port <= 65535):
        raise ValueError("Base URL 端口号超出合法范围（1-65535）")

    # Block cloud metadata hostnames
    if (
        hostname in _BLOCKED_METADATA_HOSTS
        or hostname.endswith(".metadata.google.internal")
        or hostname.endswith(".metadata.azure.com")
    ):
        raise ValueError(f"安全拦截：禁止访问云元数据内网地址（{hostname}）")

    local_blocked_ports = _swarmunity_blocked_ports(blocked_ports)
    allowed_local_ports = ALLOWED_LOCAL_MODEL_PORTS - local_blocked_ports

    # Check IP literals (including IPv4-mapped IPv6 like ::ffff:169.254.169.254 or ::ffff:127.0.0.1)
    ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address | None = None
    try:
        ip_obj = _unwrap_ip(ipaddress.ip_address(hostname))
    except ValueError:
        ip_obj = None

    if ip_obj is not None:
        if ip_obj.is_unspecified:
            raise ValueError(f"安全拦截：禁止使用未指定监听地址（{hostname}），本地服务请使用 127.0.0.1")
        if _is_blocked_metadata_ip(ip_obj) or ip_obj.is_reserved:
            raise ValueError(f"安全拦截：禁止访问云元数据或链路本地地址（{hostname}）")
        if ip_obj.is_loopback:
            if effective_port in local_blocked_ports:
                raise ValueError(
                    f"安全拦截：禁止回打 Swarmunity 本机服务端口（{hostname}:{effective_port}）"
                )
            if effective_port not in allowed_local_ports:
                raise ValueError(
                    f"安全拦截：本机回环地址仅允许本地模型服务白名单端口（如 11434 / 1234 / 8000 / 8080），已拦截端口 {effective_port}"
                )
        elif _is_private_lan_ip(ip_obj):
            if effective_port in local_blocked_ports or effective_port not in allowed_local_ports:
                raise ValueError(
                    f"安全拦截：内网私有 IP 仅允许本地模型服务白名单端口（如 11434 / 1234 / 8000 / 8080），已拦截 {hostname}:{effective_port}"
                )
    else:
        if _is_obfuscated_numeric_ip(hostname):
            raise ValueError(f"安全拦截：禁止使用非规范整数/进制编码 IP 主机名（{hostname}）")
        if _is_loopback_hostname(hostname):
            if effective_port in local_blocked_ports:
                raise ValueError(
                    f"安全拦截：禁止回打 Swarmunity 本机服务端口（{hostname}:{effective_port}）"
                )
            if effective_port not in allowed_local_ports:
                raise ValueError(
                    f"安全拦截：本机回环地址仅允许本地模型服务白名单端口（如 11434 / 1234 / 8000 / 8080），已拦截端口 {effective_port}"
                )

    # Rebuild clean normalized URL without trailing slash
    netloc_host = f"[{hostname}]" if (":" in hostname and not hostname.startswith("[")) else hostname
    netloc = f"{netloc_host}:{explicit_port}" if explicit_port is not None else netloc_host
    path = (parsed.path or "").rstrip("/")
    return f"{scheme}://{netloc}{path}"


def _check_resolved_ips_safe(
    base_url: str,
    *,
    blocked_ports: Iterable[int] | None = None,
) -> None:
    """Defense-in-depth DNS check before outbound HTTP test requests (prevents DNS rebinding SSRF)."""
    parsed = urlsplit(base_url)
    hostname = (parsed.hostname or "").strip().lower().rstrip(".")
    if not hostname:
        return
    try:
        ipaddress.ip_address(hostname)
        return  # Already validated as literal IP in validate_provider_base_url
    except ValueError:
        pass
    if hostname == "localhost" or hostname.endswith(".localhost"):
        return  # Loopback port already checked in validate_provider_base_url

    port = parsed.port if parsed.port is not None else (443 if parsed.scheme == "https" else 80)
    try:
        infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except OSError:
        # Offline/test/unreachable DNS: let the outbound HTTP client report connection failure
        return
    for info in infos:
        addr = info[4][0] if info and len(info) >= 5 and info[4] else ""
        if not addr:
            continue
        try:
            ip = _unwrap_ip(ipaddress.ip_address(addr))
        except ValueError:
            continue
        if ip.is_unspecified or ip.is_reserved or _is_blocked_metadata_ip(ip):
            raise ValueError(f"安全拦截：域名 {hostname} 解析到了受限元数据/链路本地地址")
        if ip.is_loopback:
            raise ValueError(f"安全拦截：外部域名 {hostname} 解析到了本机回环地址（防 DNS Rebinding）")
        if _is_private_lan_ip(ip):
            raise ValueError(f"安全拦截：外部域名 {hostname} 解析到了私有内网地址（防 DNS Rebinding / 内网探测）")


def sanitize_secret_text(text: str, secrets: Iterable[str | None]) -> str:
    """Scrub any API key (or significant substring) from error messages and diagnostics."""
    out = str(text or "")
    if not out:
        return ""
    for sec in secrets:
        s = str(sec or "").strip()
        if not s:
            continue
        out = out.replace(s, "[REDACTED]")
        if len(s) >= 12:
            # Also scrub prefix/suffix slices if an upstream server echoed part of the token
            for piece in (s[:10], s[-8:]):
                if len(piece) >= 6:
                    out = out.replace(piece, "[REDACTED]")
    return out


def provider_secret_env_var(provider_id: str, existing_providers: dict[str, dict[str, Any]] | None = None) -> str:
    """Compute a deterministic, valid uppercase env var name for a provider's API key."""
    pid = validate_provider_id(provider_id)
    if existing_providers and pid in existing_providers:
        existing_var = str(existing_providers[pid].get("env_var") or "").strip()
        if re.fullmatch(r"^[A-Z][A-Z0-9_]{1,63}$", existing_var):
            return existing_var

    norm = re.sub(r"[^A-Z0-9_]", "_", pid.upper())
    candidate = f"SWARMUNITY_PROVIDER_{norm}_API_KEY"
    # Collision check if another provider ID (e.g. `my-api` vs `my_api`) maps to the same env var
    used_by_other = {
        str(v.get("env_var") or "").strip()
        for k, v in (existing_providers or {}).items()
        if k != pid and isinstance(v, dict)
    }
    if candidate in used_by_other or len(candidate) > 64:
        suffix = hashlib.sha256(pid.encode("utf-8")).hexdigest()[:6].upper()
        stem = norm[:24]
        candidate = f"SWARMUNITY_PROV_{stem}_{suffix}_KEY"
    return candidate


class OpenCodeProviderManager:
    """Manages custom OpenAI-compatible API providers for OpenCode with strict secret isolation."""

    def __init__(
        self,
        settings_mgr: EngineSettingsManager | None = None,
        secret_store: EngineSecretStore | None = None,
    ) -> None:
        self._settings = settings_mgr or EngineSettingsManager()
        self._secrets = secret_store or EngineSecretStore()

    @property
    def settings_mgr(self) -> EngineSettingsManager:
        return self._settings

    @property
    def secret_store(self) -> EngineSecretStore:
        return self._secrets

    def list_presets(self) -> list[dict[str, Any]]:
        return list_provider_presets()

    def _hydrate_public_entry(self, pid: str, raw: dict[str, Any]) -> dict[str, Any]:
        env_var = str(raw.get("env_var") or provider_secret_env_var(pid)).strip()
        sec_status = self._secrets.get_secret_status("opencode", env_var)
        preset = get_provider_preset(str(raw.get("preset_id") or pid))
        models = [str(m).strip() for m in (raw.get("models") or []) if str(m).strip()]
        return {
            "id": pid,
            "name": str(raw.get("name") or (preset.name if preset else pid)).strip(),
            "preset_id": str(raw.get("preset_id") or (preset.id if preset else "custom")).strip().lower(),
            "base_url": str(raw.get("base_url") or "").strip(),
            "models": models,
            "enabled": bool(raw.get("enabled", True)),
            "requires_api_key": bool(
                raw["requires_api_key"]
                if "requires_api_key" in raw
                else (preset.requires_api_key if preset else False)
            ),
            "npm": str(raw.get("npm") or DEFAULT_PROVIDER_NPM).strip() or DEFAULT_PROVIDER_NPM,
            "env_var": env_var,
            "has_key": bool(sec_status["has_key"]),
            "masked_key": str(sec_status["masked_key"]),
            "updated_at": str(raw.get("updated_at") or ""),
        }

    def list_providers(self) -> list[dict[str, Any]]:
        raw_map, _ = self._settings.get_opencode_providers_raw()
        out: list[dict[str, Any]] = []
        for pid in sorted(raw_map.keys()):
            entry = raw_map.get(pid)
            if not isinstance(entry, dict):
                continue
            out.append(self._hydrate_public_entry(pid, entry))
        return out

    def get_provider(self, provider_id: str) -> dict[str, Any] | None:
        pid = validate_provider_id(provider_id)
        raw_map, _ = self._settings.get_opencode_providers_raw()
        entry = raw_map.get(pid)
        if not isinstance(entry, dict):
            return None
        return self._hydrate_public_entry(pid, entry)

    def upsert_provider(
        self,
        payload: dict[str, Any],
        *,
        provider_id_override: str | None = None,
        blocked_ports: Iterable[int] | None = None,
    ) -> dict[str, Any]:
        """Create or update a custom OpenCode API provider atomically."""
        reject_forbidden_provider_keys(payload)
        raw_id = provider_id_override if provider_id_override is not None else payload.get("id")
        pid = validate_provider_id(str(raw_id or ""))

        raw_map, _ = self._settings.get_opencode_providers_raw()
        existing = raw_map.get(pid) if isinstance(raw_map.get(pid), dict) else None
        if existing is None and len(raw_map) >= _MAX_PROVIDERS:
            raise ValueError(f"自定义厂商数量已达上限（最多 {_MAX_PROVIDERS} 个）")

        preset_id_raw = str(payload.get("preset_id") or (existing.get("preset_id") if existing else "") or pid).strip().lower()
        preset = get_provider_preset(preset_id_raw)
        preset_id = preset.id if preset is not None else "custom"

        name = validate_provider_name(
            str(payload.get("name") or (existing.get("name") if existing else "") or (preset.name if preset else pid)),
            fallback_id=pid,
        )
        base_url = validate_provider_base_url(
            str(payload.get("base_url") or (existing.get("base_url") if existing else "")),
            blocked_ports=blocked_ports,
        )
        if "models" in payload:
            models = validate_model_list(payload.get("models"))
        elif existing is not None:
            models = validate_model_list(existing.get("models"))
        elif preset is not None:
            models = list(preset.default_models)
        else:
            models = []

        npm = validate_provider_npm(payload.get("npm") if "npm" in payload else (existing.get("npm") if existing else None))
        enabled = bool(payload["enabled"]) if "enabled" in payload and payload["enabled"] is not None else bool(existing.get("enabled", True) if existing else True)
        requires_api_key = (
            bool(payload["requires_api_key"])
            if "requires_api_key" in payload and payload["requires_api_key"] is not None
            else bool(
                existing["requires_api_key"]
                if existing and "requires_api_key" in existing
                else (preset.requires_api_key if preset else False)
            )
        )

        env_var = provider_secret_env_var(pid, raw_map)

        # Validate api_key field cleanly BEFORE mutating anything
        clear_api_key = bool(payload.get("clear_api_key", False))
        new_api_key: str | None = None
        if "api_key" in payload and payload["api_key"] is not None:
            if not isinstance(payload["api_key"], str):
                raise ValueError("api_key 必须为字符串")
            stripped_key = payload["api_key"].strip()
            if _CONTROL_CHARS_RE.search(stripped_key):
                raise ValueError("API Key 不能包含换行或控制字符")
            if len(stripped_key) > 512:
                raise ValueError("API Key 长度超出上限")
            if stripped_key:
                new_api_key = stripped_key

        # Persist secret strictly in EngineSecretStore (0o600), NEVER in engine_settings.json
        if clear_api_key:
            self._secrets.delete_secret("opencode", env_var)
        elif new_api_key is not None:
            self._secrets.set_secret("opencode", env_var, new_api_key)
        # else: preserve existing secret untouched

        now_iso = _utc_now_iso()
        updated_map = dict(raw_map)
        updated_map[pid] = {
            "id": pid,
            "name": name,
            "preset_id": preset_id,
            "base_url": base_url,
            "models": models,
            "enabled": enabled,
            "requires_api_key": requires_api_key,
            "npm": npm,
            "env_var": env_var,
            "updated_at": now_iso,
        }
        self._settings.save_opencode_providers_raw(updated_map)
        return self._hydrate_public_entry(pid, updated_map[pid])

    def patch_provider(
        self,
        provider_id: str,
        payload: dict[str, Any],
        *,
        blocked_ports: Iterable[int] | None = None,
    ) -> dict[str, Any]:
        """Partially update an existing provider (e.g., toggle enabled, edit URL/models/key)."""
        reject_forbidden_provider_keys(payload)
        pid = validate_provider_id(provider_id)
        raw_map, _ = self._settings.get_opencode_providers_raw()
        existing = raw_map.get(pid)
        if not isinstance(existing, dict):
            raise KeyError(f"未找到 OpenCode 自定义厂商：{pid}")
        merged = dict(existing)
        for field in ("name", "preset_id", "base_url", "models", "enabled", "requires_api_key", "npm", "api_key", "clear_api_key"):
            if field in payload:
                merged[field] = payload[field]
        return self.upsert_provider(merged, provider_id_override=pid, blocked_ports=blocked_ports)

    def delete_provider(self, provider_id: str) -> bool:
        pid = validate_provider_id(provider_id)
        raw_map, _ = self._settings.get_opencode_providers_raw()
        existing = raw_map.get(pid)
        if not isinstance(existing, dict):
            return False
        env_var = str(existing.get("env_var") or provider_secret_env_var(pid, raw_map)).strip()
        updated_map = {k: v for k, v in raw_map.items() if k != pid}
        self._settings.save_opencode_providers_raw(updated_map)
        self._secrets.delete_secret("opencode", env_var)
        return True

    def build_opencode_config_dict(self) -> dict[str, Any]:
        """Build OpenCode's `OPENCODE_CONFIG_CONTENT` JSON structure for enabled providers.

        Security invariant:
        - NEVER embeds plaintext API keys in `OPENCODE_CONFIG_CONTENT`.
        - References secrets exclusively via OpenCode's native `{env:VAR_NAME}` syntax.
        """
        providers_cfg: dict[str, Any] = {}
        for item in self.list_providers():
            if not item.get("enabled", True):
                continue
            pid = item["id"]
            base_url = str(item.get("base_url") or "").strip()
            if not base_url:
                continue
            try:
                safe_url = validate_provider_base_url(base_url)
            except ValueError:
                continue
            options: dict[str, Any] = {"baseURL": safe_url}
            if item.get("has_key") and item.get("env_var"):
                options["apiKey"] = f"{{env:{item['env_var']}}}"
            models_dict: dict[str, Any] = {}
            for mid in item.get("models") or []:
                models_dict[mid] = {"name": mid}
            entry: dict[str, Any] = {
                "npm": validate_provider_npm(item.get("npm")),
                "name": item.get("name") or pid,
                "options": options,
            }
            if models_dict:
                entry["models"] = models_dict
            providers_cfg[pid] = entry
        if not providers_cfg:
            return {}
        return {"provider": providers_cfg}

    def build_subprocess_env(self, base_env: dict[str, str] | None = None) -> dict[str, str] | None:
        """Build subprocess `env` injecting provider secrets + `OPENCODE_CONFIG_CONTENT`.

        Returns `None` when neither secrets nor enabled providers exist (zero overhead).
        Non-destructively merges into any pre-existing `OPENCODE_CONFIG_CONTENT` JSON.
        """
        cfg_dict = self.build_opencode_config_dict()
        has_secrets = self._secrets.has_secrets("opencode")
        if not cfg_dict and not has_secrets:
            return None

        env = self._secrets.build_subprocess_env("opencode", base_env=base_env)
        if cfg_dict:
            merged_cfg: dict[str, Any] = {}
            existing_raw = str(env.get("OPENCODE_CONFIG_CONTENT") or "").strip()
            if existing_raw:
                try:
                    parsed = json.loads(existing_raw)
                    if isinstance(parsed, dict):
                        merged_cfg = dict(parsed)
                except Exception:
                    merged_cfg = {}
            existing_providers = merged_cfg.get("provider")
            merged_providers = dict(existing_providers) if isinstance(existing_providers, dict) else {}
            merged_providers.update(cfg_dict["provider"])
            merged_cfg["provider"] = merged_providers
            env["OPENCODE_CONFIG_CONTENT"] = json.dumps(merged_cfg, ensure_ascii=False)
        return env

    def configured_model_entries(self) -> list[dict[str, str]]:
        """Return `{id, name}` catalog entries for all enabled custom providers."""
        out: list[dict[str, str]] = []
        seen: set[str] = set()
        for item in self.list_providers():
            if not item.get("enabled", True):
                continue
            pid = item["id"]
            label = item.get("name") or pid
            for mid in item.get("models") or []:
                full_id = f"{pid}/{mid}"
                if full_id in seen:
                    continue
                seen.add(full_id)
                out.append({"id": full_id, "name": f"{label} · {mid}"})
        return out

    def test_connection(
        self,
        payload: dict[str, Any],
        *,
        timeout: float = 6.0,
        blocked_ports: Iterable[int] | None = None,
        http_get: Callable[..., Any] | None = None,
    ) -> dict[str, Any]:
        """Safely probe `{base_url}/models` with short timeout, anti-SSRF, and key scrubbing."""
        reject_forbidden_provider_keys(payload)
        raw_base_url = str(payload.get("base_url") or "").strip()
        raw_pid = str(payload.get("provider_id") or payload.get("id") or "").strip().lower()
        existing_entry: dict[str, Any] | None = None
        if raw_pid:
            pid = validate_provider_id(raw_pid)
            raw_map, _ = self._settings.get_opencode_providers_raw()
            existing_entry = raw_map.get(pid) if isinstance(raw_map.get(pid), dict) else None
            if not raw_base_url and existing_entry:
                raw_base_url = str(existing_entry.get("base_url") or "").strip()

        safe_base_url = validate_provider_base_url(raw_base_url, blocked_ports=blocked_ports)
        _check_resolved_ips_safe(safe_base_url, blocked_ports=blocked_ports)

        api_key = ""
        if isinstance(payload.get("api_key"), str) and payload["api_key"].strip():
            api_key = payload["api_key"].strip()
            if _CONTROL_CHARS_RE.search(api_key):
                raise ValueError("API Key 不能包含控制字符")
        elif existing_entry and payload.get("use_stored_key", True) is not False and not payload.get("clear_api_key"):
            env_var = str(existing_entry.get("env_var") or "").strip()
            if env_var:
                api_key = self._secrets.get_secret_value("opencode", env_var) or ""

        models_url = f"{safe_base_url}/models"
        headers: dict[str, str] = {"Accept": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        t0 = time.monotonic()
        status_code = 0
        raw_body_bytes: bytes | None = None
        resp_obj: Any = None
        parsed_target = urlsplit(safe_base_url)
        is_loopback_target = _is_loopback_hostname(str(parsed_target.hostname or ""))
        eff_timeout = max(1.0, min(float(timeout), 15.0))
        try:
            if http_get is not None:
                resp_obj = http_get(models_url, headers=headers, timeout=eff_timeout)
                status_code = int(getattr(resp_obj, "status_code", 0) or 0)
                raw_content = getattr(resp_obj, "content", None)
                if isinstance(raw_content, (bytes, bytearray)):
                    if len(raw_content) > MAX_TEST_RESPONSE_BYTES:
                        raise ValueError("响应体超过 2 MB 安全上限")
                    raw_body_bytes = bytes(raw_content)
                else:
                    raw_text = str(getattr(resp_obj, "text", "") or "")
                    if len(raw_text.encode("utf-8", errors="ignore")) > MAX_TEST_RESPONSE_BYTES:
                        raise ValueError("响应体超过 2 MB 安全上限")
            else:
                with httpx.Client(
                    timeout=eff_timeout,
                    follow_redirects=False,  # Prevent redirect-based SSRF bypass
                    trust_env=not is_loopback_target,
                ) as client:
                    with client.stream("GET", models_url, headers=headers) as stream_resp:
                        status_code = int(getattr(stream_resp, "status_code", 0) or 0)
                        if not (300 <= status_code < 400):
                            cl_hdr = str(stream_resp.headers.get("content-length") or "").strip()
                            if cl_hdr.isdigit() and int(cl_hdr) > MAX_TEST_RESPONSE_BYTES:
                                raise ValueError("响应体超过 2 MB 安全上限")
                            chunks: list[bytes] = []
                            total_read = 0
                            for chunk in stream_resp.iter_bytes(chunk_size=16384):
                                total_read += len(chunk)
                                if total_read > MAX_TEST_RESPONSE_BYTES:
                                    raise ValueError("响应体超过 2 MB 安全上限")
                                chunks.append(chunk)
                            raw_body_bytes = b"".join(chunks)
        except Exception as exc:
            latency_ms = int((time.monotonic() - t0) * 1000)
            clean_err = sanitize_secret_text(str(exc), [api_key])[:240]
            return {
                "ok": False,
                "base_url": safe_base_url,
                "status_code": status_code,
                "latency_ms": latency_ms,
                "models": [],
                "models_preview": [],
                "models_count": 0,
                "error": f"连接失败：{clean_err or '网络不可达或超时'}",
            }

        latency_ms = int((time.monotonic() - t0) * 1000)
        if 300 <= status_code < 400:
            return {
                "ok": False,
                "base_url": safe_base_url,
                "status_code": status_code,
                "latency_ms": latency_ms,
                "models": [],
                "models_preview": [],
                "models_count": 0,
                "error": f"接口返回重定向（HTTP {status_code}），为防 SSRF 已拒绝自动跟随，请填写最终规范 Base URL",
            }

        def _read_resp_json_and_text() -> tuple[Any, str]:
            if raw_body_bytes is not None:
                txt = raw_body_bytes.decode("utf-8", errors="replace")
                try:
                    return json.loads(txt), txt
                except Exception:
                    return None, txt
            if resp_obj is not None:
                txt = str(getattr(resp_obj, "text", "") or "")
                try:
                    return resp_obj.json(), txt
                except Exception:
                    return None, txt
            return None, ""

        parsed_json, raw_resp_text = _read_resp_json_and_text()

        if status_code >= 400:
            body_preview = ""
            if isinstance(parsed_json, dict):
                err_obj = parsed_json.get("error")
                if isinstance(err_obj, dict) and err_obj.get("message"):
                    body_preview = str(err_obj["message"])
                elif isinstance(err_obj, str):
                    body_preview = err_obj
                elif parsed_json.get("message"):
                    body_preview = str(parsed_json["message"])
            if not body_preview:
                body_preview = raw_resp_text
            body_preview = sanitize_secret_text(body_preview, [api_key]).strip()[:200]
            hint = f"：{body_preview}" if body_preview else ""
            return {
                "ok": False,
                "base_url": safe_base_url,
                "status_code": status_code,
                "latency_ms": latency_ms,
                "models": [],
                "models_preview": [],
                "models_count": 0,
                "error": f"接口返回 HTTP {status_code}{hint}",
            }

        discovered: list[str] = []
        try:
            data = parsed_json
            raw_list: list[Any] = []
            if isinstance(data, dict):
                if isinstance(data.get("data"), list):
                    raw_list = data["data"]
                elif isinstance(data.get("models"), list):
                    raw_list = data["models"]
            elif isinstance(data, list):
                raw_list = data
            seen: set[str] = set()
            for item in raw_list:
                mid = ""
                if isinstance(item, dict):
                    mid = str(item.get("id") or item.get("name") or "").strip()
                elif isinstance(item, str):
                    mid = item.strip()
                if mid and mid not in seen:
                    try:
                        mid = validate_model_id(mid)
                    except ValueError:
                        continue
                    seen.add(mid)
                    discovered.append(mid)
        except Exception:
            discovered = []

        return {
            "ok": True,
            "base_url": safe_base_url,
            "status_code": status_code,
            "latency_ms": latency_ms,
            "models": discovered[:200],
            "models_preview": discovered[:20],
            "models_count": len(discovered),
            "message": (
                f"连通成功（HTTP {status_code} · {latency_ms}ms · 发现 {len(discovered)} 个模型）"
                if discovered
                else f"连通成功（HTTP {status_code} · {latency_ms}ms）"
            ),
        }
