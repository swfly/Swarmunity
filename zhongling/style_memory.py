"""Long-Term Cognitive Style Memory, Pyramidal Rollup & Silent Next-Move Predictor for Zhongling (钟灵).

4-Tier Non-Truncating Persistent Memory under `data/style_memory/`:
1. `feedback.jsonl`       — Append-only full ground-truth behavioral log (never truncated).
2. `reviews.jsonl`        — Append-only full log of every incremental & deep review cycle.
3. `session_digests.json` — Unlimited per-session/project rolling decision chronicles.
4. `profile.json`         — Curated Decision Playbook:
                            - `identity_summary` + `long_term_chronicle`
                            - `rules` (up to 60 active) + `archived_rules` (merged/dormant, never hard-dropped!)
                            - `exemplars` (up to 30 active) + `archived_exemplars`
                            - `milestone_reviews` (pyramidal stage rollups consolidating older reviews)
5. `predictions.json`     — Persistent per-session pre-computed suggestions.
6. `snapshots/`           — Rolling versioned backups (`profile_v{N}.json`).
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from .agentic import _has_agy_exe, _try_parse_json_str, _unwrap_payload, run_structured_llm
from .config import DAEMON_URL, DATA_DIR, DEFAULT_AGENTIC_MODEL, ensure_data_dirs
from .engine_base import ALL_ENGINE_NAMES
from .lang import get_effective_lang, is_english

STYLE_DIR = DATA_DIR / "style_memory"
PROFILE_FILE = STYLE_DIR / "profile.json"
FEEDBACK_FILE = STYLE_DIR / "feedback.jsonl"
REVIEWS_FILE = STYLE_DIR / "reviews.jsonl"
SESSION_DIGESTS_FILE = STYLE_DIR / "session_digests.json"
PREDICTIONS_FILE = STYLE_DIR / "predictions.json"
INJECTED_TURNS_FILE = STYLE_DIR / "injected_turns.json"
SNAPSHOTS_DIR = STYLE_DIR / "snapshots"

MAX_ACTIVE_RULES = 60
MAX_ACTIVE_EXEMPLARS = 30
MAX_INJECTED_REGISTRY = 2000
MAX_FEEDBACK_ALIGNMENTS = 1500
AUTO_MILESTONE_EVERY_REVIEWS = 12
AUTO_LEARN_MIN_FEEDBACK = 25
AUTO_LEARN_MIN_SURPRISE_BITS = 22.0
AUTO_LEARN_MAX_SURPRISE_BITS = 150.0
AUTO_LEARN_MAX_COOLDOWN_SEC = 24 * 3600.0
BETA_MAX_EFFECTIVE_N = 30.0


def compute_auto_learn_thresholds(version: int, active_rules: int = 0) -> tuple[float, float]:
    """Return `(min_surprise_bits, min_cooldown_sec)` with progressive maturity damping.

    Cold-start profiles learn quickly; mature profiles require both a longer cooldown
    and substantially higher accumulated surprise before triggering auto-learning.
    """
    v = max(0, int(version or 0))
    r = max(0, int(active_rules or 0))
    if v == 0:
        return 0.0, 0.0

    if v <= 15:
        ratio = (v - 1) / 14.0
        bits = 24.0 + ratio * 16.0          # 24 -> 40 bits
        cooldown_h = 2.0 + ratio * 2.0      # 2h -> 4h
    elif v <= 50:
        ratio = (v - 15) / 35.0
        bits = 40.0 + ratio * 30.0          # 40 -> 70 bits
        cooldown_h = 4.0 + ratio * 6.0      # 4h -> 10h
    else:
        bits = min(AUTO_LEARN_MAX_SURPRISE_BITS, 70.0 + (v - 50) * 0.4)
        cooldown_h = min(24.0, 12.0 + (v - 50) * 0.12)  # 12h -> 24h by v150

    # Saturated rulebook also enforces a mature floor regardless of version number
    if r >= 45:
        bits = max(bits, 70.0)
        cooldown_h = max(cooldown_h, 12.0)

    return round(bits, 1), min(AUTO_LEARN_MAX_COOLDOWN_SEC, round(cooldown_h * 3600.0, 1))
AUTO_PREDICT_STALE_HOURS = 18
AUTO_PREDICT_DISMISS_STREAK_LIMIT = 2
DEFAULT_PREDICT_MODEL = "gemini-4-neon-low"

_ROUTINE_ACK_RE = re.compile(
    r"^(?:好|好的|行|可以|嗯|对|是的|收到|继续|ok|okay|yes|yep|sure|go|done|继续吧|好吧|行吧|就这样|没问题)[。！!.,，~～]*$",
    re.IGNORECASE,
)
_PIVOT_SIGNAL_TOKENS = (
    "不要",
    "别",
    "换",
    "砍掉",
    "删掉",
    "重新",
    "太慢",
    "太丑",
    "不对",
    "为什么",
    "必须",
    "严禁",
    "直接",
    "先别",
    "不行",
    "没用",
    "太贵",
    "太重",
    "改成",
    "改用",
)

DEFAULT_STYLE_CONFIG: dict[str, Any] = {
    "auto_predict": True,
    "auto_learn": True,
    "learn_interval_hours": 24,
    "predict_model": "",
}

LEARN_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "identity_summary": {
            "type": "string",
            "description": "可选：仅在档案当前无总体风格时填写；已有总体风格时请留空字符串（避免单批增量覆写导致金鱼记忆）",
        },
        "learn_summary": {
            "type": "string",
            "description": "一句话说明本轮从新对话和预测偏差中学到了什么核心升级",
        },
        "hits_analysis": {
            "type": "string",
            "description": "本轮复盘：猜中或高价值推进的共性规律（<=120字，无则简述）",
        },
        "misses_analysis": {
            "type": "string",
            "description": "本轮复盘：猜歪或过于保守的根因剖析（<=140字，重点反思是否低估用户推进力度）",
        },
        "session_updates": {
            "type": "array",
            "description": "为本轮涉及的每个会话提炼的滚动长期记忆要点（写入永久会话档案，避免遗忘历史会话）",
            "items": {
                "type": "object",
                "properties": {
                    "work_id": {"type": "string", "description": "会话 work_id"},
                    "key_decisions": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "本轮该会话里用户做出的1-4条关键拍板/否决/换路/目标定调",
                    },
                    "lessons": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "本轮该会话里纠偏出的0-3条教训或避坑要点",
                    },
                },
                "required": ["work_id", "key_decisions"],
            },
        },
        "upsert_rules": {
            "type": "array",
            "description": "新增或强化更新的决策规则（trigger -> pattern）；强化已有规则请填 rule_id，新增留空",
            "items": {
                "type": "object",
                "properties": {
                    "rule_id": {"type": "string", "description": "已有规则 ID；新增则留空字符串"},
                    "category": {
                        "type": "string",
                        "enum": ["产品与交互", "工程与实验", "沟通风格", "优先级与止损", "个人偏好"],
                    },
                    "trigger": {"type": "string", "description": "具体触发场景（<=50字）"},
                    "pattern": {"type": "string", "description": "用户的典型判断、反驳方式或高杠杆动作（<=100字）"},
                    "confidence_delta": {"type": "number"},
                },
                "required": ["rule_id", "category", "trigger", "pattern"],
            },
        },
        "merge_rules": {
            "type": "array",
            "description": "可选：将2条以上高度重叠的细碎非铁律规则归并升维为1条更精炼的高杠杆元规则（旧规则自动归档而非删除）",
            "items": {
                "type": "object",
                "properties": {
                    "source_rule_ids": {"type": "array", "items": {"type": "string"}},
                    "category": {
                        "type": "string",
                        "enum": ["产品与交互", "工程与实验", "沟通风格", "优先级与止损", "个人偏好"],
                    },
                    "trigger": {"type": "string"},
                    "pattern": {"type": "string"},
                },
                "required": ["source_rule_ids", "category", "trigger", "pattern"],
            },
        },
        "weaken_rule_ids": {
            "type": "array",
            "description": "被新行为明显证伪或过于保守的非锁定规则 ID 列表",
            "items": {"type": "string"},
        },
        "new_exemplars": {
            "type": "array",
            "description": "最多 4 条最能体现用户真实语感、决策魄力的黄金原话范例（严禁摘录标注为助理代发/系统注入的内容）",
            "items": {
                "type": "object",
                "properties": {
                    "context": {"type": "string", "description": "当时发生了什么（<=40字）"},
                    "user_quote": {"type": "string", "description": "用户真实原话（<=100字）"},
                    "takeaway": {"type": "string", "description": "反映出的风格要点（<=40字）"},
                },
                "required": ["context", "user_quote", "takeaway"],
            },
        },
        "manual_alignments": {
            "type": "array",
            "description": "可选：对本批 [✍️用户手打] / [◐手打部分认同] 反馈做语义对齐标注，区分「懒得点填但意思一致」与「真正偏离」",
            "items": {
                "type": "object",
                "properties": {
                    "fb_id": {"type": "string", "description": "反馈记录 ID（如 fb-xxxxxxxx）"},
                    "alignment": {
                        "type": "string",
                        "enum": ["aligned", "partial", "diverged"],
                        "description": "aligned=语义与某条预测大面积一致；partial=认同主方向但补充/调整了局部；diverged=真正否决或另选方向",
                    },
                },
                "required": ["fb_id", "alignment"],
            },
        },
    },
    "required": [
        "learn_summary",
        "hits_analysis",
        "misses_analysis",
        "upsert_rules",
        "weaken_rule_ids",
        "new_exemplars",
    ],
}

DEEP_ROLLUP_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "milestone_title": {"type": "string", "description": "本阶段长期汇总复盘标题（<=24字）"},
        "long_term_chronicle": {
            "type": "string",
            "description": "3-5句长期演进年鉴：跨越多个会话与周期，总结用户的决策演进轨迹、最稳定的核心思维模型以及跨项目共性",
        },
        "identity_summary": {
            "type": "string",
            "description": "默认留空字符串 \"\" 保持原总体风格不变！仅当档案尚无总体风格，或跨越>=3个项目且被高Beta后验反复验证出现了全新稳定的底层特质时，才做最小增量补充（3-4句、160-240字）。严禁删掉已沉淀的旧特质，严禁写入近几天单一项目/偶发事件细节。",
        },
        "core_insights": {
            "type": "array",
            "items": {"type": "string"},
            "description": "4-7条跨多个会话反复印证的高杠杆决策规律（不写空泛废话）",
        },
        "anti_patterns": {
            "type": "array",
            "items": {"type": "string"},
            "description": "3-5条复盘出的常见预测误区/反面教训（如太保守、顺着Agent菜单、堆安全垫等）",
        },
        "project_patterns": {
            "type": "array",
            "description": "跨会话总结出的各主要项目/领域专属工作法",
            "items": {
                "type": "object",
                "properties": {
                    "project": {"type": "string"},
                    "pattern": {"type": "string"},
                },
                "required": ["project", "pattern"],
            },
        },
        "merge_rules": {
            "type": "array",
            "description": "将冗余或细碎的非铁律规则归并升维为更凝练的元规则（原规则自动归档保存）",
            "items": {
                "type": "object",
                "properties": {
                    "source_rule_ids": {"type": "array", "items": {"type": "string"}},
                    "category": {
                        "type": "string",
                        "enum": ["产品与交互", "工程与实验", "沟通风格", "优先级与止损", "个人偏好"],
                    },
                    "trigger": {"type": "string"},
                    "pattern": {"type": "string"},
                },
                "required": ["source_rule_ids", "category", "trigger", "pattern"],
            },
        },
        "archive_rule_ids": {
            "type": "array",
            "items": {"type": "string"},
            "description": "已过时、过于保守或已被上位规则覆盖的非铁律规则 ID（移入归档，随时可恢复）",
        },
    },
    "required": [
        "milestone_title",
        "long_term_chronicle",
        "core_insights",
        "anti_patterns",
    ],
}

PREDICT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "recap_one_line": {
            "type": "string",
            "description": "一句话外层卡片战报（<=24字）：写清「刚完成/推进到哪 + 当前卡在哪或等你拍板啥」（如：CI 已修通，等实测 benchmark 帧率），不要空话",
        },
        "recap_paragraph": {
            "type": "string",
            "description": "2-3句高密度进展备忘（<=140字）：具体目标、关键改动/结论（带文件名或指标）与当前停顿点",
        },
        "decision": {
            "type": "string",
            "enum": ["reply", "park", "skip"],
            "description": "reply=存在能有效推进任务、拉高产出的下一步（不怕大胆猜）；park=仅限整件事已彻底完结封版或被外部长时间阻塞（较长时间不会再用），才建议休眠；skip=静默不打扰（保留在活跃区），包括刚产出结果正等用户检查/试用验收、或开放闲聊暂无抓手",
        },
        "park_reason": {
            "type": "string",
            "description": "仅当 decision=park 时填写一句简短理由（<=32字）；否则留空字符串",
        },
        "suggestions": {
            "type": "array",
            "description": "仅当 decision=reply 时输出 1-2 条贴合用户真实打字习惯、顺手可直接点击发送的简短指令（第1条=最自然直接的回应/拍板，该短就极短；第2条=有区分度的另一条路或关键追问，绝不凑字数或硬捆未要求的后续动作）；park/skip 必须返回 []",
            "items": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "直接可发给 Agent 的自然简短指令（通常 2~32 字，严禁捆绑多个未要求的后续动作或硬塞防坑套话）"},
                    "reason": {"type": "string", "description": "一句话说明为什么这步最贴切（<=26字）"},
                    "confidence": {"type": "number", "description": "把握度 0.0-1.0（>=0.55 即可给）"},
                },
                "required": ["text", "reason", "confidence"],
            },
        },
    },
    "required": ["recap_one_line", "recap_paragraph", "decision", "park_reason", "suggestions"],
}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _local_now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M")


def _stratified_sample(items: list[Any], limit: int) -> list[Any]:
    """Pick up to `limit` evenly spaced items across the full timeline (eliminates tail-only recency bias)."""
    n = len(items)
    if limit <= 0 or n == 0:
        return []
    if n <= limit:
        return list(items)
    if limit == 1:
        return [items[-1]]
    step = (n - 1) / (limit - 1)
    idxs = [int(round(k * step)) for k in range(limit)]
    seen: set[int] = set()
    out: list[Any] = []
    for idx in idxs:
        clamped = max(0, min(n - 1, idx))
        if clamped not in seen:
            seen.add(clamped)
            out.append(items[clamped])
    return out


def _char_similarity(a: str, b: str) -> float:
    sa = "".join((a or "").lower().split())
    sb = "".join((b or "").lower().split())
    if not sa or not sb:
        return 0.0
    if sa == sb:
        return 1.0
    if len(sa) < 2 or len(sb) < 2:
        return 1.0 if sa in sb or sb in sa else 0.0
    ba = {sa[i : i + 2] for i in range(len(sa) - 1)}
    bb = {sb[i : i + 2] for i in range(len(sb) - 1)}
    return round((2.0 * len(ba & bb)) / max(1, len(ba) + len(bb)), 3)


def _overlap_score(query: str, text: str) -> float:
    """Fast Chinese/English bigram relevance score for context-aware memory retrieval."""
    q = "".join((query or "").lower().split())
    t = "".join((text or "").lower().split())
    if len(q) < 2 or len(t) < 2:
        return 0.0
    bq = {q[i : i + 2] for i in range(len(q) - 1)}
    bt = {t[i : i + 2] for i in range(len(t) - 1)}
    if not bq:
        return 0.0
    return len(bq & bt) / max(1.0, min(len(bq), 40))


def _ensure_rule_beta(rule: dict[str, Any]) -> tuple[float, float]:
    """Ensure conjugate Beta(alpha, beta) posterior parameters exist on a rule (backward-compatible)."""
    try:
        a = float(rule.get("alpha") or 0.0)
        b = float(rule.get("beta") or 0.0)
    except Exception:
        a, b = 0.0, 0.0
    if a > 0.0 and b > 0.0:
        return a, b
    conf = min(0.95, max(0.1, float(rule.get("confidence") or 0.65)))
    ev = max(1, int(rule.get("evidence_count") or 1))
    eff_n = min(BETA_MAX_EFFECTIVE_N, max(3.0, float(ev) + 2.0))
    a = round(conf * eff_n, 3)
    b = round((1.0 - conf) * eff_n, 3)
    rule["alpha"] = a
    rule["beta"] = b
    return a, b


def _bayesian_update_rule(
    rule: dict[str, Any],
    *,
    pos_weight: float = 0.0,
    neg_weight: float = 0.0,
) -> float:
    """Apply Beta-Binomial conjugate update with soft forgetting cap (natural diminishing returns for routine hits)."""
    a, b = _ensure_rule_beta(rule)
    a = max(0.25, a + max(0.0, float(pos_weight)))
    b = max(0.25, b + max(0.0, float(neg_weight)))
    total = a + b
    if total > BETA_MAX_EFFECTIVE_N:
        scale = BETA_MAX_EFFECTIVE_N / total
        a = max(0.25, a * scale)
        b = max(0.25, b * scale)
    rule["alpha"] = round(a, 3)
    rule["beta"] = round(b, 3)
    post_mean = a / (a + b)
    rule["confidence"] = round(min(0.98, max(0.05, post_mean)), 2)
    return rule["confidence"]


def _prior_match_against_profile(
    text: str,
    rules: list[dict[str, Any]],
    exemplars: list[dict[str, Any]],
) -> tuple[float, str]:
    """Estimate how strongly `text` is already explained by existing prior rules/exemplars."""
    clean = str(text or "").strip()
    if not clean:
        return 0.0, ""
    best_score = 0.0
    best_rule_id = ""
    for r in rules or []:
        blob = f"{r.get('trigger', '')} {r.get('pattern', '')}"
        sc = max(_overlap_score(clean, blob), _char_similarity(clean, blob))
        # Weight slightly by rule confidence so uncertain rules don't suppress novelty
        weighted = sc * (0.55 + 0.45 * float(r.get("confidence") or 0.6))
        if weighted > best_score:
            best_score = weighted
            best_rule_id = str(r.get("id") or "")
    for ex in exemplars or []:
        blob = f"{ex.get('context', '')} {ex.get('user_quote', '')} {ex.get('takeaway', '')}"
        sc = max(_overlap_score(clean, blob), _char_similarity(clean, blob)) * 0.85
        if sc > best_score:
            best_score = sc
    return round(min(1.0, best_score), 3), best_rule_id


_COLLAB_SPEAKER_PREFIX_RE = re.compile(r"^(?:发言人|Speaker)\s*[:：]\s*([^\n]{1,40})\n+", re.I)
_CJK_FILLER_CHARS = set("的了呢吧吗啊呀着过就也都很在把被让给和跟与对从向个一这那")
_ASCII_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9_.-]*")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
_SHORT_CHOICE_RE = re.compile(r"^(?:选|方案|选项)?\s*([A-Da-d]|[1-6])(?:\s*(?:吧|号|即可|就行))?$")
_SHORT_ACTION_STEMS = (
    ("好", ("好", "行", "可以", "直接", "按这个", "按你说", "开工", "继续")),
    ("行", ("好", "行", "可以", "直接", "按这个", "继续")),
    ("可以", ("好", "行", "可以", "直接", "按这个", "继续")),
    ("修", ("修", "补", "改", "治", "解决")),
    ("改", ("改", "修", "调", "换", "更新")),
    ("推", ("推", "提交", "push", "发版", "ota")),
    ("发", ("发", "推", "回信", "回复", "ota")),
    ("合", ("合", "合入", "merge", "并入")),
    ("开工", ("开工", "直接做", "开始", "开干", "先做")),
    ("继续", ("继续", "接着", "下一步", "跑")),
    ("做", ("做", "开工", "改", "修", "实现")),
)
_NEGATION_FLIP_TOKENS = ("不是", "不要", "别", "先别", "砍掉", "删掉", "不行", "暂停", "不用", "放弃", "否决", "不改", "别推", "别发")

_ASSISTANT_INJECT_STRONG_MARKERS = (
    "### 严格边界",
    "### 现场快速线索",
    "### 备用：站内信回信能力说明",
    "python -m zhongling.ctl a2a-send",
    "### 建议你先核查并和",
    "### 请重点分析并给",
    "### 具体开发与验收要求",
)
_HANDOFF_MARKERS = (
    "[Swarmunity 标准会话交接（Handoff）]",
    "[Swarmunity Standard Session Handoff]",
    "交接过来的新会话",
    "This is a new session handed off from",
)
_WATCHER_PREFIXES = ("[后台联动]", "[自动盯盘]", "【后台联动】", "【自动盯盘】", "[Watcher]")
_SYSTEM_PREFIXES = ("[ZHONGLING_", "[系统提醒]", "[定时例程]", "【定时", "[Routine]", "[System]")


def _normalize_turn_fingerprint(text: str) -> str:
    s = _COLLAB_SPEAKER_PREFIX_RE.sub("", str(text or "").strip())
    norm = re.sub(r"\s+", "", s).lower()[:240]
    if not norm:
        return ""
    return hashlib.sha1(norm.encode("utf-8", errors="ignore")).hexdigest()[:16]


def detect_non_user_turn_origin(text: str) -> str | None:
    """Detect assistant/handoff/watcher/system-injected prompts from message text."""
    s = str(text or "").strip()
    if not s:
        return None
    low = s.lower()
    if low in ("/compact", "/clear", "/reset"):
        return "system"
    for pref in _SYSTEM_PREFIXES:
        if s.startswith(pref):
            return "system"
    for pref in _WATCHER_PREFIXES:
        if s.startswith(pref):
            return "watcher"
    if any(m in s for m in _HANDOFF_MARKERS):
        return "handoff"
    if any(m in s for m in _ASSISTANT_INJECT_STRONG_MARKERS):
        return "assistant"
    if (
        s.startswith(("用户刚才在助理对话框里", "用户交代：", "【转交"))
        or bool(re.match(r"^[\u4e00-\u9fff]{1,3}(?:刚才在助理对话框里|交代：)", s))
        or (bool(re.search(r"[\u4e00-\u9fff]{1,3}交代：", s)) and ("来信" in s or "补丁" in s or "附件路径" in s))
    ):
        return "assistant"
    return None


def classify_turn_origin(
    work_id: str,
    msg: dict[str, Any],
    item: dict[str, Any] | None,
    injected_map: dict[str, str] | None = None,
) -> str:
    """Classify who actually authored a `role='user'` turn in a managed session."""
    mem = (item or {}).get("memory") or {}
    if mem.get("guest_mirror"):
        return "collab_guest"
    explicit = str(msg.get("origin") or "").strip().lower()
    if explicit and explicit != "user":
        return explicit
    text = str(msg.get("text") or "").strip()
    if not text:
        return "system"
    speaker = str(msg.get("speaker") or "").strip()
    if speaker:
        host_name = str(mem.get("collab_host_name") or "").strip()
        if speaker == "访客" or (host_name and speaker != host_name):
            return "collab_guest"
    if injected_map:
        fp = _normalize_turn_fingerprint(text)
        if fp:
            rec_origin = injected_map.get(f"{work_id}:{fp}")
            if rec_origin and rec_origin != "user":
                return rec_origin
    detected = detect_non_user_turn_origin(text)
    if detected:
        return detected
    return "user"


def _extract_alignment_tokens(text: str) -> set[str]:
    """Extract whole ASCII/numeric tokens + CJK bigrams (with unigram fallback for short phrases)."""
    raw = str(text or "").lower().strip()
    if not raw:
        return set()
    tokens: set[str] = set()
    for m in _ASCII_TOKEN_RE.findall(raw):
        tokens.add(f"w:{m}")
    cjk_all = "".join(_CJK_RUN_RE.findall(raw))
    for run in _CJK_RUN_RE.findall(raw):
        if len(run) >= 2:
            for i in range(len(run) - 1):
                tokens.add(f"c2:{run[i : i + 2]}")
    # Include non-filler CJK unigrams for short utterances so concise replies match longer predictions
    if len(cjk_all) <= 12:
        for ch in cjk_all:
            if ch not in _CJK_FILLER_CHARS:
                tokens.add(f"c1:{ch}")
    return tokens


def _analyze_manual_alignment(actual: str, pred_opts: list[str]) -> tuple[float, str, str]:
    """Estimate whether a manual-typed reply actually agrees with or partially matches predictions.

    Returns `(score, tier, matched_option)` where `tier` is `"aligned" | "partial" | "diverged"`.
    Guards against single-digit substring false positives (`"3"` vs `"3090"`) and negation flips.
    """
    clean = re.sub(r"[\s，。！？!?,、；;：:…~～\"'“”‘’()（）\[\]【】]+", "", str(actual or "").strip())
    opts = [str(o or "").strip() for o in (pred_opts or []) if str(o or "").strip()]
    if not clean or not opts:
        return 0.0, "diverged", ""

    # 1. Explicit short option choice ("B", "方案B", "选2") matched strictly as whole option token
    m_choice = _SHORT_CHOICE_RE.fullmatch(clean)
    if m_choice:
        tok = m_choice.group(1).upper()
        if tok.isalpha():
            pat = re.compile(rf"(?:方案|选项|选)?\s*{re.escape(tok)}(?![A-Za-z0-9])", re.I)
            for opt in opts:
                if pat.search(opt):
                    return 0.85, "aligned", opt
        else:
            pat = re.compile(rf"(?:方案|选项|选|第)\s*{re.escape(tok)}(?![0-9])")
            for opt in opts:
                if pat.search(opt):
                    return 0.85, "aligned", opt
        return 0.0, "diverged", ""

    # 2. Short affirmative action ("好", "修吧", "推吧", "开工", "好，直接做")
    low_clean = clean.lower()
    if len(clean) <= 6:
        for stem, cues in _SHORT_ACTION_STEMS:
            if low_clean == stem or low_clean in (f"{stem}吧", f"{stem}的", f"直接{stem}", f"先{stem}"):
                for opt in opts:
                    opt_low = opt.lower()
                    if any(cue in opt_low for cue in cues):
                        return 0.80, "aligned", opt

    # 3. Asymmetric directional coverage + symmetric Dice on whole tokens & CJK bigrams
    a_toks = _extract_alignment_tokens(actual)
    if not a_toks:
        return 0.0, "diverged", ""
    actual_negs = {n for n in _NEGATION_FLIP_TOKENS if n in actual}

    best_score = 0.0
    best_inter = 0
    best_opt = ""
    for opt in opts:
        b_toks = _extract_alignment_tokens(opt)
        if not b_toks:
            continue
        inter = len(a_toks & b_toks)
        if inter == 0:
            continue
        dice = (2.0 * inter) / max(1, len(a_toks) + len(b_toks))
        contain_a = inter / max(1, len(a_toks))
        # Favor directional coverage when user typed a concise version of a longer prediction
        score = (0.58 * contain_a + 0.42 * dice) if len(a_toks) >= 2 else dice
        # Negation flip guard: user added a negative/pivot word that wasn't in the prediction
        new_negs = {n for n in actual_negs if n not in opt}
        if new_negs:
            score = min(score * 0.55, 0.34)
        if score > best_score:
            best_score = score
            best_inter = inter
            best_opt = opt

    score_r = round(min(1.0, best_score), 3)
    if score_r >= 0.62:
        return score_r, "aligned", best_opt
    if score_r >= 0.30 or (best_inter >= 4 and score_r >= 0.22):
        return score_r, "partial", best_opt
    return score_r, "diverged", best_opt


def _effective_manual_alignment(
    fb: dict[str, Any],
    calibrated_map: dict[str, str] | None = None,
) -> tuple[str, float]:
    """Resolve effective alignment (`aligned` | `partial` | `diverged`) for an `ignored_overridden` record."""
    if str(fb.get("outcome") or "") != "ignored_overridden":
        return "", float(fb.get("similarity") or 0.0)
    fb_id = str(fb.get("id") or "")
    if calibrated_map and fb_id in calibrated_map:
        cal = str(calibrated_map[fb_id] or "").strip().lower()
        if cal in ("aligned", "partial", "diverged"):
            sim = float(fb.get("similarity") or 0.0)
            if cal == "aligned":
                sim = max(sim, 0.78)
            elif cal == "partial":
                sim = max(sim, 0.45)
            return cal, sim
    stored = str(fb.get("manual_alignment") or "").strip().lower()
    if stored in ("aligned", "partial", "diverged"):
        return stored, float(fb.get("similarity") or 0.0)
    score, tier, _ = _analyze_manual_alignment(
        str(fb.get("actual_user_text") or ""),
        list(fb.get("predicted_options") or []),
    )
    return tier, score


def _feedback_surprise_bits(
    fb: dict[str, Any],
    rules: list[dict[str, Any]],
    exemplars: list[dict[str, Any]],
    calibrated_map: dict[str, str] | None = None,
) -> tuple[float, float, str]:
    """Compute Bayesian self-information I = -log2(P(event | prior)) in bits for a feedback event."""
    outc = str(fb.get("outcome") or "")
    sim = min(1.0, max(0.0, float(fb.get("similarity") or 0.0)))
    actual = str(fb.get("actual_user_text") or fb.get("chosen_text") or "").strip()
    prior_match, matched_rid = _prior_match_against_profile(actual, rules, exemplars)

    if outc == "accepted_direct":
        # Prior already predicted this verbatim -> high P(e|prior), low surprise!
        p = min(0.94, 0.78 + 0.16 * prior_match)
    elif outc == "accepted_edited":
        # Direction matched, wording/scope edited -> moderate surprise scaled by edit distance
        p = max(0.16, min(0.76, 0.24 + 0.42 * sim + 0.14 * prior_match))
    elif outc == "dismissed":
        # Explicit negative signal against prediction -> consistently high information
        p = 0.25
    else:
        # ignored_overridden: distinguish manual-typed agreement / partial agreement from true divergence!
        align_tier, align_score = _effective_manual_alignment(fb, calibrated_map)
        eff_sim = max(sim, align_score)
        if align_tier == "aligned":
            # User typed it manually out of habit/speed, but intent matched the prediction -> soft hit!
            p = min(0.88, 0.70 + 0.18 * prior_match)
        elif align_tier == "partial":
            # User partially agreed with prediction and typed extra/adjusted constraints -> like accepted_edited
            p = max(0.20, min(0.72, 0.28 + 0.38 * eff_sim + 0.14 * prior_match))
        else:
            p = max(0.06, min(0.70, 0.45 * eff_sim + 0.22 * prior_match))
            if any(tok in actual for tok in _PIVOT_SIGNAL_TOKENS):
                p = max(0.05, p * 0.72)

    bits = round(-math.log2(max(0.04, min(0.98, p))), 2)
    return bits, round(p, 3), matched_rid


def _turn_surprise_bits(
    user_text: str,
    rules: list[dict[str, Any]],
    exemplars: list[dict[str, Any]],
) -> tuple[float, str]:
    """Compute Bayesian self-information I = -log2(P(turn | prior)) for a raw conversation user turn."""
    clean = str(user_text or "").strip()
    if not clean:
        return 0.0, ""
    has_pivot = any(tok in clean for tok in _PIVOT_SIGNAL_TOKENS)
    if len(clean) <= 8 and _ROUTINE_ACK_RE.match(clean) and not has_pivot:
        return 0.15, ""
    prior_match, matched_rid = _prior_match_against_profile(clean, rules, exemplars)
    p = max(0.08, min(0.86, 0.18 + 0.72 * prior_match))
    if has_pivot:
        p = max(0.06, p * 0.62)
    return round(-math.log2(p), 2), matched_rid


def _turn_key_for_item(item: dict[str, Any]) -> str:
    mem = item.get("memory") or {}
    drafts = "|".join(
        str(i.get("text") or "").strip()[:80]
        for i in (mem.get("ideas") or [])
        if i.get("status") == "draft"
    )
    # Intentionally exclude auto-updated `recap_one_line` so writing back card recaps never triggers a re-predict loop!
    notes_blob = "|".join(
        [
            str(mem.get("current_status_note") or "").strip(),
            str(mem.get("suggested_next") or "").strip(),
            drafts,
        ]
    )
    notes_hash = hashlib.sha1(notes_blob.encode("utf-8", errors="ignore")).hexdigest()[:8]
    last_prev = str(item.get("last_agent_preview") or item.get("last_user_preview") or "").strip()[:140]
    prev_hash = hashlib.sha1(last_prev.encode("utf-8", errors="ignore")).hexdigest()[:8]
    return f"{int(item.get('message_count') or 0)}:{prev_hash}:{notes_hash}"


class _InternalIdRecorder:
    def __init__(self, daemon_url_fn) -> None:
        self._daemon_url_fn = daemon_url_fn

    def add_internal_id(self, conv_id: str) -> None:
        try:
            with httpx.Client(trust_env=False, timeout=5.0) as c:
                c.post(f"{self._daemon_url_fn()}/daemon/internal-id", json={"conv_id": conv_id})
        except Exception:
            pass


def _dedup_append_str(existing: list[str], additions: list[str], limit: int = 30) -> list[str]:
    out = [str(x).strip() for x in (existing or []) if str(x).strip()]
    for item in additions or []:
        s = str(item or "").strip()[:160]
        if not s:
            continue
        if any(_char_similarity(ex, s) > 0.78 for ex in out):
            continue
        out.append(s)
    return out[-limit:]


_AUTO_NOTE_PREFIXES = (
    "🔁 接棒自",
    "🔁 已交接至",
    "🔀 跨引擎接棒",
    "🔀 已跨引擎交接",
    "🌐 跨环境接棒",
    "🌐 已跨环境交接",
    "交接启动报错：",
)


def _is_style_memory_engine(source_type: Any) -> bool:
    """Return True for any managed agent engine (driven by engine_base.ALL_ENGINE_NAMES)."""
    return str(source_type or "").strip().lower() in ALL_ENGINE_NAMES


def _has_user_notes(mem: dict[str, Any] | None) -> bool:
    """Return True only when the session has genuine user-authored notes or draft ideas.

    Excludes system-generated recaps (`recap_one_line` / `recap_paragraph`) and
    auto-populated Handoff status banners in `current_status_note`.
    """
    if not isinstance(mem, dict):
        return False
    drafts = [str(i.get("text") or "").strip() for i in (mem.get("ideas") or []) if isinstance(i, dict) and i.get("status") == "draft"]
    if any(drafts):
        return True
    if str(mem.get("suggested_next") or "").strip():
        return True
    status_note = str(mem.get("current_status_note") or "").strip()
    if status_note and not status_note.startswith(_AUTO_NOTE_PREFIXES):
        return True
    return False


class StyleMemoryManager:
    def __init__(self, daemon_url_fn=None, engine_cfg_fn=None, acp_predict_fn=None) -> None:
        ensure_data_dirs()
        STYLE_DIR.mkdir(parents=True, exist_ok=True)
        SNAPSHOTS_DIR.mkdir(parents=True, exist_ok=True)
        self._daemon_url_fn = daemon_url_fn or (lambda: DAEMON_URL)
        self._engine_cfg_fn = engine_cfg_fn
        self._acp_predict_fn = acp_predict_fn
        self._id_recorder = _InternalIdRecorder(self._daemon_url_fn)
        self._lock = threading.RLock()
        self._profile: dict[str, Any] = self._load_profile()
        self._session_digests: dict[str, dict[str, Any]] = self._load_session_digests()
        self._predictions: dict[str, dict[str, Any]] = self._load_predictions()
        self._known_managed_ids: set[str] = set()
        self._injected_turns: dict[str, str] = self._load_injected_turns()
        self._learning: bool = False
        self._learn_status: str = ""
        self._predicting_ids: set[str] = set()
        self._predict_fail_until: dict[str, float] = {}
        self._stop_evt = threading.Event()
        self._bg_thread = threading.Thread(target=self._background_loop, name="zl-style-bg", daemon=True)
        self._bg_thread.start()

    # --- Persistence ---

    def _default_profile(self) -> dict[str, Any]:
        return {
            "version": 0,
            "identity_summary": "",
            "identity_summary_locked": False,
            "long_term_chronicle": "",
            "rules": [],
            "archived_rules": [],
            "exemplars": [],
            "archived_exemplars": [],
            "milestone_reviews": [],
            "project_patterns": [],
            "watermarks": {},
            "feedback_alignments": {},
            "learned_feedback_cursor": 0,
            "last_milestone_review_count": 0,
            "config": dict(DEFAULT_STYLE_CONFIG),
            "stats": {
                "total_sessions_analyzed": 0,
                "total_turns_analyzed": 0,
                "total_reviews_count": 0,
                "last_learned_at": "",
                "last_learned_local": "",
                "last_learn_summary": "",
                "last_rollup_local": "",
            },
            "updated_at": _utc_now_iso(),
        }

    def _load_profile(self) -> dict[str, Any]:
        base = self._default_profile()
        if not PROFILE_FILE.is_file():
            return base
        try:
            raw = json.loads(PROFILE_FILE.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                cfg = dict(DEFAULT_STYLE_CONFIG)
                if isinstance(raw.get("config"), dict):
                    cfg.update(raw["config"])
                # One-time migration: relax old aggressive 6h auto-learn default to 24h
                if not raw.get("config_cadence_v2"):
                    if int(cfg.get("learn_interval_hours") or 6) == 6:
                        cfg["learn_interval_hours"] = 24
                    raw["config_cadence_v2"] = True
                stats = dict(base["stats"])
                if isinstance(raw.get("stats"), dict):
                    stats.update(raw["stats"])
                base.update(raw)
                base["config"] = cfg
                base["stats"] = stats
                # Ensure new long-term fields exist on migrated v1..v9 profiles
                for list_k in ("rules", "archived_rules", "exemplars", "archived_exemplars", "milestone_reviews", "project_patterns"):
                    if not isinstance(base.get(list_k), list):
                        base[list_k] = []
                if not isinstance(base.get("long_term_chronicle"), str):
                    base["long_term_chronicle"] = ""
        except Exception:
            pass
        return base

    def _save_profile(self, snapshot_version: bool = False) -> None:
        self._profile["updated_at"] = _utc_now_iso()
        tmp = PROFILE_FILE.with_suffix(".tmp")
        content = json.dumps(self._profile, ensure_ascii=False, indent=2)
        tmp.write_text(content, encoding="utf-8")
        tmp.replace(PROFILE_FILE)
        if snapshot_version and int(self._profile.get("version") or 0) > 0:
            try:
                v = int(self._profile["version"])
                snap_path = SNAPSHOTS_DIR / f"profile_v{v:04d}.json"
                snap_path.write_text(content, encoding="utf-8")
                snaps = sorted(SNAPSHOTS_DIR.glob("profile_v*.json"))
                for old in snaps[:-40]:
                    old.unlink(missing_ok=True)
            except Exception:
                pass

    def _load_session_digests(self) -> dict[str, dict[str, Any]]:
        if not SESSION_DIGESTS_FILE.is_file():
            return {}
        try:
            raw = json.loads(SESSION_DIGESTS_FILE.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return raw
        except Exception:
            pass
        return {}

    def _save_session_digests(self) -> None:
        tmp = SESSION_DIGESTS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._session_digests, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(SESSION_DIGESTS_FILE)

    def _load_predictions(self) -> dict[str, dict[str, Any]]:
        if not PREDICTIONS_FILE.is_file():
            return {}
        try:
            raw = json.loads(PREDICTIONS_FILE.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return raw
        except Exception:
            pass
        return {}

    def _save_predictions(self) -> None:
        tmp = PREDICTIONS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._predictions, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(PREDICTIONS_FILE)

    def _load_injected_turns(self) -> dict[str, str]:
        if not INJECTED_TURNS_FILE.is_file():
            return {}
        try:
            raw = json.loads(INJECTED_TURNS_FILE.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return {str(k): str(v) for k, v in raw.items() if k and v}
        except Exception:
            pass
        return {}

    def _save_injected_turns(self) -> None:
        try:
            tmp = INJECTED_TURNS_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._injected_turns, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(INJECTED_TURNS_FILE)
        except Exception:
            pass

    def record_injected_turn(self, work_id: str, prompt_text: str, *, origin: str = "assistant") -> None:
        """Record a non-user prompt injected into a managed session so training separates it from user speech."""
        wid = str(work_id or "").strip()
        orig = str(origin or "").strip().lower()
        if not wid or not orig or orig == "user":
            return
        fp = _normalize_turn_fingerprint(prompt_text)
        if not fp:
            return
        key = f"{wid}:{fp}"
        with self._lock:
            self._injected_turns[key] = orig
            if len(self._injected_turns) > MAX_INJECTED_REGISTRY:
                excess = len(self._injected_turns) - MAX_INJECTED_REGISTRY
                for old_k in list(self._injected_turns.keys())[:excess]:
                    self._injected_turns.pop(old_k, None)
            self._save_injected_turns()

    def _read_jsonl(self, path: Path) -> list[dict[str, Any]]:
        if not path.is_file():
            return []
        out: list[dict[str, Any]] = []
        try:
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                s = line.strip()
                if not s:
                    continue
                try:
                    obj = json.loads(s)
                    if isinstance(obj, dict):
                        out.append(obj)
                except Exception:
                    continue
        except Exception:
            pass
        return out

    def _append_jsonl(self, path: Path, entry: dict[str, Any]) -> None:
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def _read_feedback_lines(self) -> list[dict[str, Any]]:
        return self._read_jsonl(FEEDBACK_FILE)

    def _append_feedback(self, entry: dict[str, Any]) -> None:
        self._append_jsonl(FEEDBACK_FILE, entry)

    def _read_review_lines(self) -> list[dict[str, Any]]:
        return self._read_jsonl(REVIEWS_FILE)

    def _append_review(self, entry: dict[str, Any]) -> None:
        self._append_jsonl(REVIEWS_FILE, entry)

    def shutdown(self) -> None:
        self._stop_evt.set()

    # --- Model & Engine Resolution ---

    def _resolve_engine_and_models(self, *, for_predict: bool = False) -> tuple[bool, str, str]:
        """Return (prefer_codex, agy_model, codex_model)."""
        agy_model = self._resolve_model(for_predict=for_predict)
        prefer_codex = not _has_agy_exe()
        codex_model = ""
        if self._engine_cfg_fn is not None:
            try:
                cfg = self._engine_cfg_fn() or {}
                if cfg.get("effective_engine") == "codex":
                    prefer_codex = True
                codex_model = str(cfg.get("codex_model") or "").strip()
            except Exception:
                pass
        return prefer_codex, agy_model, codex_model

    def _resolve_model(self, *, for_predict: bool = False) -> str:
        with self._lock:
            pm = str((self._profile.get("config") or {}).get("predict_model") or "").strip()
        if pm:
            return pm
        if for_predict:
            return DEFAULT_PREDICT_MODEL
        try:
            with httpx.Client(trust_env=False, timeout=5.0) as c:
                r = c.get(f"{self._daemon_url_fn()}/api/preferences")
                if r.status_code == 200:
                    m = str((r.json() or {}).get("agentic_model") or "").strip()
                    if m:
                        return m
        except Exception:
            pass
        return DEFAULT_AGENTIC_MODEL

    # --- Public Snapshot, Paginated Queries & CRUD ---

    def list_feedback(
        self,
        outcome: str = "",
        project: str = "",
        query: str = "",
        limit: int = 40,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Full non-truncated paginated feedback history."""
        with self._lock:
            fb = list(reversed(self._read_feedback_lines()))
            cal_map = dict(self._profile.get("feedback_alignments") or {})
        out_f = (outcome or "").strip()
        proj_f = (project or "").strip().lower()
        q = (query or "").strip().lower()
        filtered: list[dict[str, Any]] = []
        for x in fb:
            align_tier, align_score = _effective_manual_alignment(x, cal_map)
            if out_f == "manual_aligned":
                if x.get("outcome") != "ignored_overridden" or align_tier != "aligned":
                    continue
            elif out_f == "manual_partial":
                if x.get("outcome") != "ignored_overridden" or align_tier != "partial":
                    continue
            elif out_f and x.get("outcome") != out_f:
                continue
            if proj_f and str(x.get("project") or "").lower() != proj_f:
                continue
            if q:
                hay = " ".join(
                    [
                        str(x.get("title") or ""),
                        str(x.get("project") or ""),
                        str(x.get("actual_user_text") or ""),
                        " ".join(x.get("predicted_options") or []),
                    ]
                ).lower()
                if q not in hay:
                    continue
            item_out = dict(x)
            if align_tier:
                item_out["effective_alignment"] = align_tier
                item_out["alignment_score"] = round(align_score, 3)
            filtered.append(item_out)
        lim = max(1, min(200, int(limit or 40)))
        off = max(0, int(offset or 0))
        return {
            "total": len(filtered),
            "offset": off,
            "limit": lim,
            "items": filtered[off : off + lim],
        }

    def list_reviews(self, limit: int = 30, offset: int = 0) -> dict[str, Any]:
        """Full non-truncated review timeline."""
        revs = list(reversed(self._read_review_lines()))
        lim = max(1, min(100, int(limit or 30)))
        off = max(0, int(offset or 0))
        return {
            "total": len(revs),
            "offset": off,
            "limit": lim,
            "items": revs[off : off + lim],
        }

    def get_snapshot(self) -> dict[str, Any]:
        with self._lock:
            fb = self._read_feedback_lines()
            revs = self._read_review_lines()
            cal_map = dict(self._profile.get("feedback_alignments") or {})
            direct = sum(1 for x in fb if x.get("outcome") == "accepted_direct")
            edited = sum(1 for x in fb if x.get("outcome") == "accepted_edited")
            dismissed = sum(1 for x in fb if x.get("outcome") == "dismissed")
            overridden = sum(1 for x in fb if x.get("outcome") == "ignored_overridden")
            manual_aligned = 0
            manual_partial = 0
            for x in fb:
                if x.get("outcome") == "ignored_overridden":
                    tier, _ = _effective_manual_alignment(x, cal_map)
                    if tier == "aligned":
                        manual_aligned += 1
                    elif tier == "partial":
                        manual_partial += 1
            total_fb = len(fb)
            adopted = direct + edited
            intent_hits = adopted + manual_aligned
            adoption_rate = round((adopted / total_fb) * 100, 1) if total_fb > 0 else 0.0
            intent_hit_rate = round((intent_hits / total_fb) * 100, 1) if total_fb > 0 else 0.0
            # Recent 20-turn adoption & intent-hit rates to track real improvement trend!
            tail20 = fb[-20:]
            recent_adopted = sum(1 for x in tail20 if x.get("outcome") in ("accepted_direct", "accepted_edited"))
            recent_manual_aligned = sum(
                1
                for x in tail20
                if x.get("outcome") == "ignored_overridden"
                and _effective_manual_alignment(x, cal_map)[0] == "aligned"
            )
            recent_adoption_rate = round((recent_adopted / len(tail20)) * 100, 1) if tail20 else 0.0
            recent_intent_hit_rate = (
                round(((recent_adopted + recent_manual_aligned) / len(tail20)) * 100, 1) if tail20 else 0.0
            )
            fb_cursor = int(self._profile.get("learned_feedback_cursor") or 0)
            unlearned_fb_items = fb[fb_cursor:]
            unlearned_fb = len(unlearned_fb_items)
            rules_ref = list(self._profile.get("rules") or [])
            exs_ref = list(self._profile.get("exemplars") or [])
            unlearned_surprise_bits = round(
                sum(_feedback_surprise_bits(x, rules_ref, exs_ref, cal_map)[0] for x in unlearned_fb_items),
                1,
            )

            digests_list = sorted(
                self._session_digests.values(),
                key=lambda d: str(d.get("last_updated_at") or ""),
                reverse=True,
            )

            return {
                "profile": {
                    "version": self._profile.get("version", 0),
                    "identity_summary": self._profile.get("identity_summary", ""),
                    "identity_summary_locked": bool(self._profile.get("identity_summary_locked", False)),
                    "long_term_chronicle": self._profile.get("long_term_chronicle", ""),
                    "rules": list(self._profile.get("rules") or []),
                    "archived_rules": list(self._profile.get("archived_rules") or []),
                    "exemplars": list(self._profile.get("exemplars") or []),
                    "archived_exemplars": list(self._profile.get("archived_exemplars") or []),
                    "milestone_reviews": list(reversed(self._profile.get("milestone_reviews") or [])),
                    "project_patterns": list(self._profile.get("project_patterns") or []),
                    "stats": {
                        **dict(self._profile.get("stats") or {}),
                        "total_reviews_count": len(revs),
                        "session_digests_count": len(digests_list),
                        "archived_rules_count": len(self._profile.get("archived_rules") or []),
                    },
                    "updated_at": self._profile.get("updated_at", ""),
                },
                "config": dict(self._profile.get("config") or DEFAULT_STYLE_CONFIG),
                "learning": self._learning,
                "learn_status": self._learn_status,
                "predicting_ids": sorted(self._predicting_ids),
                "predictions": dict(self._predictions),
                "metrics": {
                    "total_feedback": total_fb,
                    "unlearned_feedback": unlearned_fb,
                    "unlearned_surprise_bits": unlearned_surprise_bits,
                    "accepted_direct": direct,
                    "accepted_edited": edited,
                    "dismissed": dismissed,
                    "ignored_overridden": overridden,
                    "manual_aligned": manual_aligned,
                    "manual_partial": manual_partial,
                    "adoption_rate": adoption_rate,
                    "recent_adoption_rate": recent_adoption_rate,
                    "intent_hit_rate": intent_hit_rate,
                    "recent_intent_hit_rate": recent_intent_hit_rate,
                    "total_reviews": len(revs),
                    "session_digests_count": len(digests_list),
                },
                "recent_reviews": list(reversed(revs[-20:])),
                "session_digests": digests_list[:40],
                "recent_feedback": list(reversed(fb[-40:])),
            }

    def get_predictions_map(self) -> dict[str, Any]:
        with self._lock:
            known = self._known_managed_ids
            if known:
                preds = {k: v for k, v in self._predictions.items() if k in known}
            else:
                preds = dict(self._predictions)
            return {
                "predictions": preds,
                "predicting_ids": sorted(self._predicting_ids),
                "learning": self._learning,
                "learn_status": self._learn_status,
                "profile_version": self._profile.get("version", 0),
            }

    def build_prompt_digest(
        self,
        include_ids: bool = False,
        work_id: str = "",
        project: str = "",
        title: str = "",
        context_text: str = "",
    ) -> str:
        """Context-aware memory retrieval across unbounded long-term memory!

        - Always loads: identity_summary + long_term_chronicle + latest milestone insights + ALL locked iron rules.
        - Dynamically prioritizes: same-session & same-project rolling chronicles + top context-relevant unlocked rules & exemplars.
        """
        with self._lock:
            summary = str(self._profile.get("identity_summary") or "").strip()
            chronicle = str(self._profile.get("long_term_chronicle") or "").strip()
            milestones = list(self._profile.get("milestone_reviews") or [])
            proj_pats = list(self._profile.get("project_patterns") or [])
            rules = list(self._profile.get("rules") or [])
            exemplars = list(self._profile.get("exemplars") or [])
            digests = dict(self._session_digests)

        lines: list[str] = []
        if summary:
            lines.append(f"总体风格：{summary}")
        if chronicle:
            lines.append(f"长期演进年鉴：{chronicle}")

        if milestones and not include_ids:
            latest_ms = milestones[-1]
            ins = "；".join((latest_ms.get("core_insights") or [])[:4])
            anti = "；".join((latest_ms.get("anti_patterns") or [])[:3])
            if ins:
                lines.append(f"近期阶段总复盘规律：{ins}")
            if anti:
                lines.append(f"复盘避坑教训：{anti}")

        # Project-specific & session-specific rolling memory recall
        if (work_id or project) and not include_ids:
            p_low = project.strip().lower()
            matched_pp = [pp for pp in proj_pats if str(pp.get("project") or "").strip().lower() == p_low]
            if matched_pp:
                lines.append(f"本项目（{project}）专属工作法：{matched_pp[0].get('pattern', '')}")

            rel_digests: list[dict[str, Any]] = []
            if work_id and work_id in digests:
                rel_digests.append(digests[work_id])
            if p_low:
                for wid_k, dg in digests.items():
                    if wid_k == work_id:
                        continue
                    if str(dg.get("project") or "").strip().lower() == p_low:
                        rel_digests.append(dg)
            if rel_digests:
                lines.append("本会话/同项目长期决策记忆（跨越早期对话，勿忘历史定调）：")
                for dg in rel_digests[:4]:
                    decs = "；".join((dg.get("key_decisions") or [])[-5:])
                    if decs:
                        lines.append(f"- [{dg.get('title') or dg.get('work_id', '')[:8]}] {decs}")

        # Rank rules: locked iron rules always first; unlocked ranked by context relevance + confidence
        query_blob = " ".join(filter(None, [project, title, context_text[:600]]))
        locked_rules = [r for r in rules if r.get("locked")]
        unlocked_rules = [r for r in rules if not r.get("locked")]
        locked_rules.sort(key=lambda r: float(r.get("confidence") or 0.9), reverse=True)
        if query_blob and not include_ids:
            unlocked_rules.sort(
                key=lambda r: (
                    _overlap_score(query_blob, f"{r.get('trigger', '')} {r.get('pattern', '')} {r.get('category', '')}") * 1.4
                    + float(r.get("confidence") or 0.5) * 0.6
                    + min(0.25, int(r.get("evidence_count") or 1) * 0.04)
                ),
                reverse=True,
            )
            chosen_rules = locked_rules + unlocked_rules[:24]
        else:
            unlocked_rules.sort(
                key=lambda r: (float(r.get("confidence") or 0.5), int(r.get("evidence_count") or 1)),
                reverse=True,
            )
            chosen_rules = locked_rules + unlocked_rules[:MAX_ACTIVE_RULES]

        if chosen_rules:
            lines.append("决策与习惯规则：")
            for r in chosen_rules:
                lock_tag = "[铁律]" if r.get("locked") else f"[置信{int(float(r.get('confidence', 0.6)) * 100)}%]"
                id_tag = f"id={r.get('id')} " if include_ids else ""
                lines.append(
                    f"- {id_tag}{lock_tag}[{r.get('category', '个人偏好')}] 当「{r.get('trigger', '')}」→ {r.get('pattern', '')}"
                )

        if exemplars and not include_ids:
            ranked_ex = list(exemplars)
            if query_blob:
                ranked_ex.sort(
                    key=lambda ex: _overlap_score(query_blob, f"{ex.get('context', '')} {ex.get('user_quote', '')} {ex.get('takeaway', '')}"),
                    reverse=True,
                )
            lines.append("用户真实口吻范例（预测回复请模仿这种简洁直接的语感）：")
            for ex in ranked_ex[:10]:
                lines.append(f"- 场景「{ex.get('context', '')}」→ 原话：「{ex.get('user_quote', '')}」")

        return "\n".join(lines) if lines else "（尚在初次建立用户风格档案，先以简洁直接、务实口语风格预判）"

    def build_static_style_prefix(self) -> str:
        """Deterministic global style prefix (100% byte-identical across all sessions for a given profile version).

        Placed at the very front of prediction prompts so consecutive predictions across
        multiple sessions hit server-side implicit Prompt/Prefix Cache!
        """
        with self._lock:
            summary = str(self._profile.get("identity_summary") or "").strip()
            chronicle = str(self._profile.get("long_term_chronicle") or "").strip()
            milestones = list(self._profile.get("milestone_reviews") or [])
            rules = list(self._profile.get("rules") or [])
            exemplars = list(self._profile.get("exemplars") or [])

        lines: list[str] = []
        if summary:
            lines.append(f"总体风格：{summary}")
        if chronicle:
            lines.append(f"长期演进年鉴：{chronicle}")
        if milestones:
            latest_ms = milestones[-1]
            ins = "；".join((latest_ms.get("core_insights") or [])[:4])
            anti = "；".join((latest_ms.get("anti_patterns") or [])[:3])
            if ins:
                lines.append(f"近期阶段总复盘规律：{ins}")
            if anti:
                lines.append(f"复盘避坑教训：{anti}")

        locked_rules = sorted(
            [r for r in rules if r.get("locked")],
            key=lambda r: (-float(r.get("confidence") or 0.9), str(r.get("id") or "")),
        )
        unlocked_rules = sorted(
            [r for r in rules if not r.get("locked")],
            key=lambda r: (-float(r.get("confidence") or 0.5), -int(r.get("evidence_count") or 1), str(r.get("id") or "")),
        )
        chosen_rules = locked_rules + unlocked_rules[:24]
        if chosen_rules:
            lines.append("决策与习惯规则：")
            for r in chosen_rules:
                lock_tag = "[铁律]" if r.get("locked") else f"[置信{int(float(r.get('confidence', 0.6)) * 100)}%]"
                lines.append(
                    f"- {lock_tag}[{r.get('category', '个人偏好')}] 当「{r.get('trigger', '')}」→ {r.get('pattern', '')}"
                )

        if exemplars:
            lines.append("用户真实口吻范例（预测回复请模仿这种简洁直接的语感）：")
            for ex in exemplars[:10]:
                lines.append(f"- 场景「{ex.get('context', '')}」→ 原话：「{ex.get('user_quote', '')}」")

        return "\n".join(lines) if lines else "（尚在初次建立用户风格档案，先以简洁直接、务实口语风格预判）"

    def build_session_context_recall(self, work_id: str = "", project: str = "") -> str:
        """Dynamic per-session / per-project recall appended at the prompt tail (never breaks global prefix cache)."""
        with self._lock:
            proj_pats = list(self._profile.get("project_patterns") or [])
            digests = dict(self._session_digests)

        lines: list[str] = []
        p_low = project.strip().lower()
        if p_low:
            matched_pp = [pp for pp in proj_pats if str(pp.get("project") or "").strip().lower() == p_low]
            if matched_pp:
                lines.append(f"本项目（{project}）专属工作法：{matched_pp[0].get('pattern', '')}")

        rel_digests: list[dict[str, Any]] = []
        if work_id and work_id in digests:
            rel_digests.append(digests[work_id])
        if p_low:
            for wid_k, dg in digests.items():
                if wid_k == work_id:
                    continue
                if str(dg.get("project") or "").strip().lower() == p_low:
                    rel_digests.append(dg)
        if rel_digests:
            lines.append("本会话/同项目长期决策记忆（跨越早期对话，勿忘历史定调）：")
            for dg in rel_digests[:4]:
                decs = "；".join((dg.get("key_decisions") or [])[-5:])
                if decs:
                    lines.append(f"- [{dg.get('title') or dg.get('work_id', '')[:8]}] {decs}")
        return "\n".join(lines)

    def update_config(self, patch: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            cfg = dict(self._profile.get("config") or DEFAULT_STYLE_CONFIG)
            if "auto_predict" in patch and patch["auto_predict"] is not None:
                cfg["auto_predict"] = bool(patch["auto_predict"])
            if "auto_learn" in patch and patch["auto_learn"] is not None:
                cfg["auto_learn"] = bool(patch["auto_learn"])
            if "learn_interval_hours" in patch and patch["learn_interval_hours"] is not None:
                cfg["learn_interval_hours"] = max(1, min(168, int(patch["learn_interval_hours"])))
            if "predict_model" in patch and patch["predict_model"] is not None:
                cfg["predict_model"] = str(patch["predict_model"]).strip()
            self._profile["config"] = cfg
            self._save_profile()
        return self.get_snapshot()

    def update_summary(self, text: str | None = None, locked: bool | None = None) -> dict[str, Any]:
        with self._lock:
            if text is not None:
                self._profile["identity_summary"] = str(text or "").strip()
                # Manual user edit auto-locks summary unless caller explicitly sets locked=False
                self._profile["identity_summary_locked"] = True if locked is None else bool(locked)
            elif locked is not None:
                self._profile["identity_summary_locked"] = bool(locked)
            self._save_profile()
        return self.get_snapshot()

    def add_rule(
        self,
        trigger: str,
        pattern: str,
        category: str = "个人偏好",
        locked: bool = True,
        source: str = "user",
        confidence: float = 0.92,
    ) -> dict[str, Any]:
        t = str(trigger or "").strip()
        p = str(pattern or "").strip()
        if not t or not p:
            raise ValueError("trigger 和 pattern 不能为空")
        now = _utc_now_iso()
        rule = {
            "id": f"r-{uuid.uuid4().hex[:6]}",
            "category": category if category in ("产品与交互", "工程与实验", "沟通风格", "优先级与止损", "个人偏好") else "个人偏好",
            "trigger": t[:90],
            "pattern": p[:200],
            "confidence": round(max(0.1, min(1.0, float(confidence))), 2),
            "evidence_count": 1,
            "source": source,
            "locked": bool(locked),
            "created_at": now,
            "updated_at": now,
        }
        with self._lock:
            rules = list(self._profile.get("rules") or [])
            rules.insert(0, rule)
            active, newly_archived = self._split_active_and_archived_rules(rules)
            self._profile["rules"] = active
            if newly_archived:
                self._append_archived_rules(newly_archived, reason="capacity_rollup")
            self._save_profile()
        return rule

    def update_rule(self, rule_id: str, patch: dict[str, Any]) -> dict[str, Any] | None:
        with self._lock:
            for r in self._profile.get("rules") or []:
                if r.get("id") == rule_id:
                    if patch.get("category"):
                        r["category"] = str(patch["category"]).strip()
                    if patch.get("trigger") is not None and str(patch["trigger"]).strip():
                        r["trigger"] = str(patch["trigger"]).strip()[:90]
                    if patch.get("pattern") is not None and str(patch["pattern"]).strip():
                        r["pattern"] = str(patch["pattern"]).strip()[:200]
                    if "locked" in patch and patch["locked"] is not None:
                        r["locked"] = bool(patch["locked"])
                    if "confidence" in patch and patch["confidence"] is not None:
                        r["confidence"] = round(max(0.1, min(1.0, float(patch["confidence"]))), 2)
                    r["updated_at"] = _utc_now_iso()
                    self._save_profile()
                    return dict(r)
        return None

    def restore_archived_rule(self, rule_id: str) -> dict[str, Any] | None:
        with self._lock:
            arch = list(self._profile.get("archived_rules") or [])
            found = next((r for r in arch if r.get("id") == rule_id), None)
            if not found:
                return None
            self._profile["archived_rules"] = [r for r in arch if r.get("id") != rule_id]
            restored = dict(found)
            restored.pop("archived_at", None)
            restored.pop("archive_reason", None)
            restored["confidence"] = max(0.68, float(restored.get("confidence") or 0.68))
            restored["updated_at"] = _utc_now_iso()
            rules = [restored] + list(self._profile.get("rules") or [])
            self._profile["rules"] = rules
            self._save_profile()
            return restored

    def delete_rule(self, rule_id: str) -> bool:
        with self._lock:
            rules = list(self._profile.get("rules") or [])
            after = [r for r in rules if r.get("id") != rule_id]
            if len(after) != len(rules):
                self._profile["rules"] = after
                self._save_profile()
                return True
            arch = list(self._profile.get("archived_rules") or [])
            after_a = [r for r in arch if r.get("id") != rule_id]
            if len(after_a) != len(arch):
                self._profile["archived_rules"] = after_a
                self._save_profile()
                return True
            return False

    def delete_exemplar(self, ex_id: str) -> bool:
        with self._lock:
            exs = list(self._profile.get("exemplars") or [])
            after = [e for e in exs if e.get("id") != ex_id]
            if len(after) == len(exs):
                return False
            self._profile["exemplars"] = after
            self._save_profile()
            return True

    def _split_active_and_archived_rules(
        self, rules: list[dict[str, Any]]
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Never hard-delete rules! Low-confidence or overflow rules move cleanly to archived_rules."""
        locked = [r for r in rules if r.get("locked")]
        low_unlocked = [r for r in rules if not r.get("locked") and float(r.get("confidence") or 0) < 0.25]
        ok_unlocked = [r for r in rules if not r.get("locked") and float(r.get("confidence") or 0) >= 0.25]
        ok_unlocked.sort(key=lambda r: (float(r.get("confidence") or 0.5), int(r.get("evidence_count") or 1)), reverse=True)
        keep_unlocked = max(0, MAX_ACTIVE_RULES - len(locked))
        active = locked + ok_unlocked[:keep_unlocked]
        overflow = ok_unlocked[keep_unlocked:] + low_unlocked
        return active, overflow

    def _append_archived_rules(self, items: list[dict[str, Any]], reason: str = "archived") -> None:
        if not items:
            return
        now = _utc_now_iso()
        arch = list(self._profile.get("archived_rules") or [])
        existing_ids = {r.get("id") for r in arch}
        for r in items:
            rid = r.get("id")
            if rid in existing_ids:
                continue
            rc = dict(r)
            rc["archived_at"] = now
            rc["archive_reason"] = reason
            arch.insert(0, rc)
            existing_ids.add(rid)
        self._profile["archived_rules"] = arch

    # --- Feedback Recording ---

    def record_feedback(
        self,
        work_id: str,
        outcome: str,
        actual_user_text: str = "",
        chosen_text: str = "",
        title: str = "",
        project: str = "",
        origin: str = "user",
    ) -> dict[str, Any]:
        if outcome not in ("accepted_direct", "accepted_edited", "dismissed", "ignored_overridden"):
            raise ValueError(f"不支持的反馈类型: {outcome}")
        clean_origin = str(origin or "user").strip().lower()
        if clean_origin != "user":
            return {"ok": True, "skipped": True, "reason": f"non_user_origin:{clean_origin}"}
        if actual_user_text and detect_non_user_turn_origin(actual_user_text):
            return {"ok": True, "skipped": True, "reason": "detected_injected_prompt"}
        with self._lock:
            pred = self._predictions.get(work_id)
            pred_opts = [str(s.get("text") or "") for s in (pred.get("suggestions") or [])] if pred else []
            turn_key = str(pred.get("turn_key") or "") if pred else ""

            if pred:
                pred["status"] = "dismissed" if outcome == "dismissed" else "used"
                self._save_predictions()

            manual_alignment = ""
            matched_pred = ""
            if outcome == "ignored_overridden" and actual_user_text and pred_opts:
                sim, manual_alignment, matched_pred = _analyze_manual_alignment(actual_user_text, pred_opts)
            else:
                sim = (
                    max((_char_similarity(actual_user_text, opt) for opt in pred_opts), default=0.0)
                    if actual_user_text
                    else (1.0 if outcome == "accepted_direct" else 0.0)
                )

            entry: dict[str, Any] = {
                "id": f"fb-{uuid.uuid4().hex[:8]}",
                "at": _utc_now_iso(),
                "local": _local_now_str(),
                "work_id": work_id,
                "title": title,
                "project": project,
                "turn_key": turn_key,
                "outcome": outcome,
                "predicted_options": pred_opts,
                "chosen_text": chosen_text[:300],
                "actual_user_text": actual_user_text[:400],
                "similarity": sim,
            }
            if manual_alignment:
                entry["manual_alignment"] = manual_alignment
            if matched_pred:
                entry["matched_prediction"] = matched_pred[:200]
            if pred_opts or actual_user_text:
                self._append_feedback(entry)
            return entry

    # --- Silent Per-Session Next-Move Prediction ---

    def trigger_predict_session(self, work_id: str, force: bool = True) -> dict[str, Any]:
        with self._lock:
            if work_id in self._predicting_ids:
                return self.get_predictions_map()
            self._predicting_ids.add(work_id)
        t = threading.Thread(
            target=self._predict_one_worker,
            args=(work_id, force),
            name=f"zl-pred-{work_id[:6]}",
            daemon=True,
        )
        t.start()
        return self.get_predictions_map()

    def _predict_one_worker(self, work_id: str, force: bool = False) -> None:
        try:
            base = self._daemon_url_fn()
            with httpx.Client(trust_env=False, timeout=15.0) as c:
                snap_r = c.get(f"{base}/api/snapshot")
                if snap_r.status_code != 200:
                    return
                snap = snap_r.json()
                item = next((i for i in (snap.get("items") or []) if i.get("work_id") == work_id), None)
                if not item or not _is_style_memory_engine(item.get("source_type")):
                    return
                tkey = _turn_key_for_item(item)
                with self._lock:
                    existing = self._predictions.get(work_id)
                    if not force and existing and existing.get("turn_key") == tkey:
                        return
                msg_r = c.get(f"{base}/api/managed/{work_id}/messages")
                if msg_r.status_code != 200:
                    return
                detail = msg_r.json()
                messages = detail.get("messages") or []
                if not messages:
                    return

            mem = item.get("memory") or {}
            drafts = [str(i.get("text") or "").strip() for i in (mem.get("ideas") or []) if i.get("status") == "draft"]
            notes_parts: list[str] = []
            if mem.get("recap_one_line"):
                notes_parts.append(f"- 一句话前情：{mem['recap_one_line']}")
            if mem.get("recap_paragraph"):
                notes_parts.append(f"- 详细前情：{str(mem['recap_paragraph'])[:320]}")
            status_note = str(mem.get("current_status_note") or "").strip()
            if status_note:
                note_label = "交接来源" if status_note.startswith(_AUTO_NOTE_PREFIXES) else "用户现状笔记"
                notes_parts.append(f"- {note_label}：{status_note[:240]}")
            if mem.get("suggested_next"):
                notes_parts.append(f"- 用户记录的计划下一步：{str(mem['suggested_next'])[:200]}")
            if drafts:
                notes_parts.append("- 用户未发草稿便签：\n" + "\n".join(f"  * {d[:180]}" for d in drafts[:5]))
            has_notes = _has_user_notes(mem)

            with self._lock:
                injected_snap = dict(self._injected_turns)
            _PRED_ORIGIN_LABELS = {
                "assistant": "助理代发",
                "watcher": "后台联动",
                "routine": "定时例程",
                "handoff": "交接说明",
                "collab_guest": "协作者",
                "system": "系统",
            }
            recent_lines: list[str] = []
            tail_msgs = messages[-8:]
            last_idx = len(tail_msgs) - 1
            for idx, m in enumerate(tail_msgs):
                if m.get("role") == "user":
                    orig = classify_turn_origin(work_id, m, item, injected_snap)
                    role = "用户" if orig == "user" else _PRED_ORIGIN_LABELS.get(orig, "系统注入")
                else:
                    role = "报错" if m.get("role") == "error" else "Agent"
                txt = str(m.get("text") or "").strip()
                if not txt:
                    continue
                if idx == last_idx and m.get("role") == "assistant":
                    if len(txt) > 3600:
                        snippet = txt[:1600] + "\n...（中间略）...\n" + txt[-1800:]
                    else:
                        snippet = txt
                elif m.get("role") == "user":
                    snippet = txt[:500]
                else:
                    snippet = txt[:750]
                recent_lines.append(f"[{role}] {snippet}")

            # Prefix-cache-friendly & project-isolated split:
            # 1) `bootstrap_prompt` (sent ONCE per isolated per-work_id ACP session) holds static rules + style profile + THIS session's recall
            # 2) `turn_prompt` (sent each turn) holds ONLY THIS session's latest notes & recent messages
            with self._lock:
                prof_ver = int(self._profile.get("version") or 0)
            static_style_prefix = self.build_static_style_prefix()
            session_recall = self.build_session_context_recall(
                work_id=work_id,
                project=str(item.get("project") or ""),
            )
            cur_lang = get_effective_lang()
            en = cur_lang == "en"
            if en:
                bootstrap_prompt = f"""[ZHONGLING_PREDICT_BOOTSTRAP]
You are the user's personal multi-agent next-move copilot (strictly scoped to THIS single session — never mix in other projects). On each turn, adopt the user's perspective to do two things in concise, natural English:
1) Distill a one-line card recap (`recap_one_line`, <=60 chars) and a 2-3 sentence factual memo (`recap_paragraph`) stating what was just finished and what is blocked or awaiting the user's call (zero fluff);
2) Decide the highest-leverage next move for THIS session.
Do NOT call any tools! Output ONLY a single valid JSON object (no Markdown fences or extra prose) with exact keys:
{{"recap_one_line":"...","recap_paragraph":"...","decision":"reply|park|skip","park_reason":"...","suggestions":[{{"text":"...","reason":"...","confidence":0.85}}]}}

[Core Philosophy: Sound like what the user would ACTUALLY click "Send" on — concise, natural, zero over-bundling]
1. **Short beats bloated**: If the turn only needs a quick go-ahead or option pick (e.g. "Go ahead", "Option 1", "Replace it"), keep it crisp and short instead of padding a 40-word mini-spec.
2. **Never over-bundle unasked follow-ups**: Bundling 3-4 separate decisions or unsolicited side-requests into one sentence makes it unclickable the moment one clause disagrees with the user. Address ONLY the current focal point — do NOT tack on profile clichés (like blind reviews, external models, or extra refactors) unless directly relevant to this exact turn.
3. Decision routing (`decision`):
   - `reply` (whenever there is a clear next reply to drive progress): output 1-2 genuinely distinct, natural suggestions:
     - Suggestion 1 (most natural direct reply): the exact concise reply the user is most likely to send right now — crisp, direct, zero filler or unasked extras.
     - Suggestion 2 (distinct alternative or key question): NOT a padded rewrite of #1 — either the single sharpest plain-language question worth clarifying first, or a cleaner alternative angle/option (also concise).
   - `park` (strictly for completely finished one-off tasks or long-term external blockers): `suggestions` must be `[]`. NEVER mark "just delivered results/screenshots/features waiting for user inspection" as `park`!
   - `skip` (stay active, don't nag): agent just delivered results awaiting the user's own eyes/testing, or open-ended chat with no actionable handle. `suggestions` must be `[]`.
4. NEVER ask about something the agent already explicitly answered or completed in its last reply.
5. NEVER leak terminology or project-specific habits from unrelated projects into this session.

[User Style Profile]
{static_style_prefix}
{f'{chr(10)}[Project / Session Memory Recall]{chr(10)}{session_recall}' if session_recall else ''}"""

                turn_prompt = f"""---
[Current Session State (scoped to this session only)]
- Title: {item.get('title', '')} | Project: {item.get('project', '')} | Engine: {item.get('source_type', '')} | CWD: {item.get('cwd', '')}
- State: {item.get('state', '')} ({item.get('attention_reason', '')})

[User Notes & Drafts]
{chr(10).join(notes_parts) if notes_parts else '(none)'}

[Recent Conversation (read the last Agent reply carefully)]
{chr(10).join(recent_lines)}

Do NOT call any tools. Output ONLY the strict JSON object in English (recap_one_line / recap_paragraph / decision / park_reason / suggestions)."""
            else:
                bootstrap_prompt = f"""[ZHONGLING_PREDICT_BOOTSTRAP]
你是用户的个人多 Agent 思维预测副驾（仅服务于单一指定会话，绝不混入其他项目）。每轮请站在用户本人的视角完成两件事：
1) 顺手提炼该会话的**一句话外层卡片战报**（`recap_one_line`，<=24字）与 **2~3 句干货备忘**（`recap_paragraph`），写清刚完成什么、现在卡在哪或等你拍板啥（不要空话）；
2) 判断当前这个会话**下一步怎么走最有效**。
严禁调用任何工具！每轮只输出一个合法 JSON 对象（不要 Markdown 围栏或额外解释文字），字段严格为：
{{"recap_one_line":"...","recap_paragraph":"...","decision":"reply|park|skip","park_reason":"...","suggestions":[{{"text":"...","reason":"...","confidence":0.85}}]}}

【核心心法：让用户真能顺手点「直接发」——简短、自然、绝不替用户加戏】
1. **该短就极短，绝不硬凑长段落**：如果当下只需要拍板、选方案或放行（如「做」「1吧」「替换」「继续」「推全网发OTA」），就直接给 **2~25 字的简短人话**，绝不强行扩写成 50~80 字的指令清单！
2. **严禁过度打包、严禁硬塞风格档案口癖**：
   - **单句不捆绑多个未要求的后续动作**：如果你把 3~4 个独立决定打包进一句话（例如动不动替用户加上「改完重编发我看」「顺便开零历史盲审」「拉 Codex 挑刺」「把 XX 也一起改了」），只要其中半句不合用户意，整条就废了。**上一轮没问到的事，别替用户自作主张加戏！**
   - 别把风格档案里的防坑词或历史项目口癖（如盲审、Codex、特定场景/工具名）当口头禅往无关轮次里硬套；也不必为了显得“高明”故意说晦涩术语，该用大白话就用大白话。
   - 同时避免发无意义的保守水词（如“先再确认一下/先别改代码”）。
3. **三选一分流 (`decision`)**：
   - **`reply`（存在清晰下一步可推进或回应时）**：输出 **1~2 条**简短自然、真正有区分度的建议：
     - **建议 1（最顺手能直接发的那句）**：贴合用户平时真实打字的简洁节奏（通常 2~32 字），直接回应当前焦点或干脆拍板推进，不替用户画蛇添足。
     - **建议 2（有区分度的另一条路或关键追问）**：不重复建议 1，也不当保守废话——按当下需要，要么是另一个清晰选项/跳出框架的干脆换招，要么是一句直击要害的大白话追问（同样简短，不凑字数）。
   - **`park`（严格限制：仅限整件事彻底完结或外部长期阻塞，较长时间不会再用）**：只有一次性事务已全部办完、大阶段彻底封版收尾、或被外部审批/他人长周期反馈卡住且较长时间不会再动时，才选 `park`（建议休眠），`suggestions` 为 `[]`。**严禁把「刚产出结果/对比图/新功能，正等用户检查、试用或验收」判为 `park`！** 检查验收只是活跃迭代中的短暂停顿，绝不该催用户休眠。
   - **`skip`（安静不打扰，保持活跃）**：① Agent 刚交付了阶段结果，正等用户自己肉眼检查/试用后再决定下一轮怎么改（此刻无需代猜回复，也不该催休眠）；② 纯开放闲聊且毫无抓手。避免制造客套确认（如“好的谢谢”“不错”）或泛泛追问，选 `skip`，`suggestions` 为 `[]`。
4. **绝不问 Agent 刚刚已经明确写出来或已经做完的事！** 动笔前完整核对最后一条 Agent 回复。
5. **严禁把其他项目的专有名词或特定做法乱塞进当前会话**，风格档案只用于参考语气与取舍偏好。

【用户长期稳定风格档案】
{static_style_prefix}
{f'{chr(10)}【本项目/本会话历史记忆召回】{chr(10)}{session_recall}' if session_recall else ''}"""

                turn_prompt = f"""---
【本轮需要分析的当前会话状态（仅针对本会话）】
- 标题：{item.get('title', '')} | 项目：{item.get('project', '')} | 引擎：{item.get('source_type', '')} | 目录：{item.get('cwd', '')}
- 当前状态：{item.get('state', '')} ({item.get('attention_reason', '')})

【用户为本会话记的笔记与草稿】
{chr(10).join(notes_parts) if notes_parts else '（暂无笔记或草稿）'}

【最近对话记录（请完整阅读最后一条 Agent 回复）】
{chr(10).join(recent_lines)}

请不要调用工具，直接输出严格 JSON 对象（含 recap_one_line / recap_paragraph / decision / park_reason / suggestions）。"""

            prefer_codex, agy_model, codex_model = self._resolve_engine_and_models(for_predict=True)
            res: dict[str, Any] | None = None
            if not prefer_codex and self._acp_predict_fn is not None:
                try:
                    raw_reply = self._acp_predict_fn(
                        work_id,
                        bootstrap_prompt,
                        turn_prompt,
                        model=agy_model,
                        profile_version=prof_ver,
                        profile_delta=static_style_prefix,
                        lang=cur_lang,
                        timeout_sec=55,
                    )
                    parsed_acp = _try_parse_json_str(raw_reply or "")
                    if parsed_acp:
                        res = _unwrap_payload(parsed_acp, expected_keys=("decision", "suggestions"))
                except Exception:
                    res = None

            if res is None:
                res = run_structured_llm(
                    f"{bootstrap_prompt}\n\n{turn_prompt}",
                    PREDICT_SCHEMA,
                    self._id_recorder,
                    model=agy_model,
                    timeout_sec=55,
                    expected_keys=("decision", "suggestions"),
                    prefer_codex=prefer_codex,
                    codex_model=codex_model,
                )
            recap_one = str(res.get("recap_one_line") or "").strip()[:60]
            recap_para = str(res.get("recap_paragraph") or "").strip()[:260]
            decision = str(res.get("decision") or "skip").strip().lower()
            if decision not in ("reply", "park", "skip"):
                decision = "skip"
            park_reason = str(res.get("park_reason") or "").strip()[:80]
            raw_sugs = res.get("suggestions") or []
            cleaned: list[dict[str, Any]] = []
            if decision == "reply":
                for s in raw_sugs[:2]:
                    if not isinstance(s, dict):
                        continue
                    txt = str(s.get("text") or "").strip()
                    conf = round(max(0.1, min(0.99, float(s.get("confidence") or 0.65))), 2)
                    if not txt or conf < 0.55:
                        continue
                    cleaned.append(
                        {
                            "text": txt,
                            "reason": str(s.get("reason") or "").strip()[:60],
                            "confidence": conf,
                        }
                    )
                if not cleaned:
                    decision = "skip"

            now_iso = _utc_now_iso()
            # Piggyback auto-recap back onto the session card (NEVER overwrites a manually authored user memo!)
            # Note: Handoff starter placeholders ("接棒自..."/"已接棒...") are system-generated and must stay auto-updatable.
            existing_recap = str(mem.get("recap_one_line") or "").strip()
            is_auto_handoff_recap = existing_recap.startswith(
                ("接棒自", "已接棒", "已跨环境接棒", "跨引擎接棒", "跨环境接棒", "Handed off from")
            )
            is_manual_memo = (
                bool(existing_recap)
                and not is_auto_handoff_recap
                and not bool(str(mem.get("last_distilled_at") or "").strip())
            )
            if recap_one and not is_manual_memo:
                try:
                    patch_body: dict[str, Any] = {
                        "recap_one_line": recap_one,
                        "last_distilled_at": now_iso,
                    }
                    if recap_para:
                        patch_body["recap_paragraph"] = recap_para
                    with httpx.Client(trust_env=False, timeout=8.0) as c:
                        c.patch(f"{base}/api/managed/{work_id}/memory", json=patch_body)
                except Exception:
                    pass

            used_model_label = (codex_model or "codex") if prefer_codex else (agy_model or "(默认)")
            with self._lock:
                self._predict_fail_until.pop(work_id, None)
                self._predictions[work_id] = {
                    "turn_key": tkey,
                    "generated_at": now_iso,
                    "recap_one_line": recap_one,
                    "recap_paragraph": recap_para,
                    "decision": decision,
                    "park_reason": park_reason if decision == "park" else "",
                    "suggestions": cleaned if decision == "reply" else [],
                    "based_on_notes": has_notes,
                    "status": "ready" if decision in ("reply", "park") else "skipped",
                    "model_used": used_model_label,
                    "error": "",
                }
                self._save_predictions()
        except Exception as exc:
            with self._lock:
                # 10-minute cooldown on failure to prevent continuous retry storms
                self._predict_fail_until[work_id] = time.monotonic() + 600.0
                prev = self._predictions.get(work_id) or {}
                prev["error"] = str(exc)[:140]
                self._predictions[work_id] = prev
        finally:
            with self._lock:
                self._predicting_ids.discard(work_id)

    # --- Long-Term Incremental & Chunked Non-Truncating Evolution ---

    def trigger_learn(self, force_full: bool = False) -> dict[str, Any]:
        with self._lock:
            if self._learning:
                return self.get_snapshot()
            self._learning = True
            self._learn_status = "正在全量增量扫描新增对话与预测复盘样本…"
        t = threading.Thread(target=self._learn_worker, args=(force_full,), name="zl-style-learn", daemon=True)
        t.start()
        return self.get_snapshot()

    def trigger_deep_rollup(self) -> dict[str, Any]:
        """Explicitly run a cross-session, cross-cycle pyramidal deep review & rule consolidation."""
        with self._lock:
            if self._learning:
                return self.get_snapshot()
            self._learning = True
            self._learn_status = "📚 正在汇总全部历史复盘、会话记忆卡与反馈趋势，生成阶段总复盘…"
        t = threading.Thread(target=self._deep_rollup_worker, name="zl-style-rollup", daemon=True)
        t.start()
        return self.get_snapshot()

    def _collect_delta_batches(self, force_full: bool) -> tuple[list[dict[str, Any]], dict[str, int], int]:
        """Collect new user turns from sessions, tagging and separating assistant/system/guest injections."""
        base = self._daemon_url_fn()
        collected: list[dict[str, Any]] = []
        with self._lock:
            watermarks = {} if force_full else dict(self._profile.get("watermarks") or {})
            injected_snapshot = dict(self._injected_turns)
        new_watermarks = dict(watermarks)
        total_turns = 0

        with httpx.Client(trust_env=False, timeout=20.0) as c:
            snap_r = c.get(f"{base}/api/snapshot")
            if snap_r.status_code != 200:
                raise RuntimeError("无法读取 Daemon 快照")
            items = (snap_r.json() or {}).get("items") or []

            for it in items:
                wid = str(it.get("work_id") or "")
                if not wid or not _is_style_memory_engine(it.get("source_type")):
                    continue
                if (it.get("memory") or {}).get("guest_mirror"):
                    continue
                msg_cnt = int(it.get("message_count") or 0)
                prev_cnt = int(watermarks.get(wid) or 0)
                if msg_cnt <= prev_cnt and not force_full:
                    continue
                try:
                    mr = c.get(f"{base}/api/managed/{wid}/messages")
                    if mr.status_code != 200:
                        continue
                    msgs = mr.json().get("messages") or []
                except Exception:
                    continue
                if not msgs:
                    continue
                delta_msgs = msgs[prev_cnt:] if (not force_full and prev_cnt < len(msgs)) else msgs
                pairs: list[dict[str, str]] = []
                for idx, m in enumerate(delta_msgs):
                    if m.get("role") == "user" and str(m.get("text") or "").strip():
                        origin = classify_turn_origin(wid, m, it, injected_snapshot)
                        prev_agent = ""
                        if idx > 0 and delta_msgs[idx - 1].get("role") == "assistant":
                            prev_agent = str(delta_msgs[idx - 1].get("text") or "").strip()[:160].replace("\n", " ")
                        u_txt = str(m.get("text") or "").strip()[:240].replace("\n", " ")
                        pairs.append({"origin": origin, "prev_agent": prev_agent, "text": u_txt})
                new_watermarks[wid] = len(msgs)
                user_turn_cnt = sum(1 for p in pairs if p["origin"] == "user")
                if user_turn_cnt > 0:
                    total_turns += user_turn_cnt
                    mem = it.get("memory") or {}
                    note_snip = str(mem.get("current_status_note") or mem.get("recap_one_line") or "").strip()[:100]
                    collected.append(
                        {
                            "work_id": wid,
                            "title": str(it.get("title") or wid[:8]),
                            "project": str(it.get("project") or ""),
                            "engine": str(it.get("source_type") or "agy"),
                            "note": note_snip,
                            "pairs": pairs,
                        }
                    )
        return collected, new_watermarks, total_turns

    def _chunk_learn_payloads(
        self,
        sessions: list[dict[str, Any]],
        feedback_items: list[dict[str, Any]],
        max_chars_per_batch: int = 11000,
    ) -> list[tuple[list[dict[str, Any]], list[dict[str, Any]]]]:
        """Split arbitrarily large session/feedback deltas into clean non-truncating batches."""
        session_chunks: list[list[dict[str, Any]]] = []
        cur_batch: list[dict[str, Any]] = []
        cur_chars = 0

        for s in sessions:
            # If one session has huge number of pairs, slice it into sequential sub-chunks (preserving every single turn!)
            pairs = s["pairs"]
            sub_start = 0
            while sub_start < len(pairs):
                sub_pairs = pairs[sub_start : sub_start + 20]
                sub_start += 20
                entry = {**s, "pairs": sub_pairs}
                est = sum(len(p) for p in sub_pairs) + 120
                if cur_batch and cur_chars + est > max_chars_per_batch:
                    session_chunks.append(cur_batch)
                    cur_batch = []
                    cur_chars = 0
                cur_batch.append(entry)
                cur_chars += est
        if cur_batch:
            session_chunks.append(cur_batch)

        fb_chunks: list[list[dict[str, Any]]] = [feedback_items[i : i + 30] for i in range(0, len(feedback_items), 30)]
        total_batches = max(len(session_chunks), len(fb_chunks), 1)
        out: list[tuple[list[dict[str, Any]], list[dict[str, Any]]]] = []
        for idx in range(total_batches):
            sc = session_chunks[idx] if idx < len(session_chunks) else []
            fc = fb_chunks[idx] if idx < len(fb_chunks) else []
            if sc or fc:
                out.append((sc, fc))
        return out

    def _apply_merge_rules(
        self,
        rules_by_id: dict[str, dict[str, Any]],
        merges: list[Any],
        now: str,
    ) -> tuple[int, list[dict[str, Any]]]:
        merged_count = 0
        archived_sources: list[dict[str, Any]] = []
        for mg in merges or []:
            if not isinstance(mg, dict):
                continue
            src_ids = [str(x).strip() for x in (mg.get("source_rule_ids") or []) if str(x).strip()]
            valid_srcs = [rules_by_id[sid] for sid in src_ids if sid in rules_by_id and not rules_by_id[sid].get("locked")]
            trig = str(mg.get("trigger") or "").strip()[:90]
            pat = str(mg.get("pattern") or "").strip()[:200]
            cat = str(mg.get("category") or "个人偏好").strip()
            if len(valid_srcs) < 2 or not trig or not pat:
                continue
            max_conf = max(float(r.get("confidence") or 0.65) for r in valid_srcs)
            sum_ev = sum(int(r.get("evidence_count") or 1) for r in valid_srcs)
            for r in valid_srcs:
                archived_sources.append(rules_by_id.pop(r["id"]))
            new_id = f"r-{uuid.uuid4().hex[:6]}"
            rules_by_id[new_id] = {
                "id": new_id,
                "category": cat,
                "trigger": trig,
                "pattern": pat,
                "confidence": round(min(0.96, max_conf + 0.04), 2),
                "evidence_count": sum_ev,
                "source": "rollup",
                "locked": False,
                "created_at": now,
                "updated_at": now,
            }
            merged_count += 1
        return merged_count, archived_sources

    def _learn_worker(self, force_full: bool = False) -> None:
        try:
            sessions, new_watermarks, total_turns = self._collect_delta_batches(force_full=force_full)
            all_fb = self._read_feedback_lines()
            with self._lock:
                fb_cursor = 0 if force_full else int(self._profile.get("learned_feedback_cursor") or 0)
                rules_snapshot = list(self._profile.get("rules") or [])
                exs_snapshot = list(self._profile.get("exemplars") or [])
                cal_snapshot = dict(self._profile.get("feedback_alignments") or {})
            new_fb = all_fb[fb_cursor:]

            if not sessions and not new_fb:
                with self._lock:
                    self._learn_status = "✓ 暂无新增对话或纠偏样本，当前风格档案已是最新"
                    self._learning = False
                return

            # --- Bayesian Surprise / Information-Gain Filtering ---
            # High-probability routine hits (including manual-typed replies that clearly agree with
            # predictions) directly update Beta(alpha, beta) posteriors in Python without burning LLM tokens;
            # LLM learning capacity concentrates on genuine novelty, partial tweaks, and true divergence!
            high_info_fb: list[dict[str, Any]] = []
            routine_fb_by_title: dict[str, int] = {}
            routine_rule_hits: dict[str, float] = {}
            routine_fb_count = 0
            routine_manual_aligned_count = 0
            fb_actual_texts: list[str] = []

            for f in new_fb:
                bits, prior_p, matched_rid = _feedback_surprise_bits(f, rules_snapshot, exs_snapshot, cal_snapshot)
                align_tier, align_score = _effective_manual_alignment(f, cal_snapshot)
                act_txt = str(f.get("actual_user_text") or f.get("chosen_text") or "").strip()
                if act_txt:
                    fb_actual_texts.append(act_txt)
                is_routine_direct = (not force_full) and f.get("outcome") == "accepted_direct" and bits < 0.8
                is_routine_manual_aligned = (
                    (not force_full)
                    and f.get("outcome") == "ignored_overridden"
                    and align_tier == "aligned"
                    and bits < 0.85
                )
                if is_routine_direct or is_routine_manual_aligned:
                    routine_fb_count += 1
                    if is_routine_manual_aligned:
                        routine_manual_aligned_count += 1
                    tname = str(f.get("title") or "未命名")[:20]
                    routine_fb_by_title[tname] = routine_fb_by_title.get(tname, 0) + 1
                    if matched_rid:
                        w_inc = 0.4 if is_routine_manual_aligned else 0.5
                        routine_rule_hits[matched_rid] = routine_rule_hits.get(matched_rid, 0.0) + w_inc
                else:
                    enriched = dict(f)
                    enriched["_surprise_bits"] = bits
                    enriched["_prior_p"] = prior_p
                    enriched["_matched_rid"] = matched_rid
                    if align_tier:
                        enriched["_align_tier"] = align_tier
                        enriched["_align_score"] = align_score
                    high_info_fb.append(enriched)

            high_info_fb.sort(key=lambda x: float(x.get("_surprise_bits") or 0.0), reverse=True)

            _ORIGIN_CTX_LABELS = {
                "assistant": "助理代发·非用户原话",
                "watcher": "后台联动·非用户原话",
                "routine": "定时例程·非用户原话",
                "handoff": "交接注入·非用户原话",
                "collab_guest": "协作者发言·非用户原话",
                "system": "系统指令·非用户原话",
            }
            filtered_sessions: list[dict[str, Any]] = []
            routine_turn_count = 0
            injected_turn_skipped = 0
            for s in sessions:
                raw_pairs = s.get("pairs") or []
                kept_entries: list[tuple[int, float, str]] = []
                for p_idx, p_item in enumerate(raw_pairs):
                    if isinstance(p_item, dict):
                        origin = str(p_item.get("origin") or "user")
                        u_part = str(p_item.get("text") or "").strip()
                        prev_agent = str(p_item.get("prev_agent") or "").strip()
                    else:
                        origin = "user"
                        pair_str = str(p_item)
                        u_part = pair_str.rsplit("用户：「", 1)[-1].rstrip("」") if "用户：「" in pair_str else pair_str
                        prev_agent = ""

                    if origin != "user":
                        injected_turn_skipped += 1
                        continue
                    # Deduplicate genuine user turns already represented in feedback samples
                    if any(_char_similarity(u_part, ft) > 0.82 for ft in fb_actual_texts):
                        continue
                    t_bits, t_rid = _turn_surprise_bits(u_part, rules_snapshot, exs_snapshot)
                    if (not force_full) and t_bits < 0.85:
                        routine_turn_count += 1
                        if t_rid and t_bits >= 0.25:
                            routine_rule_hits[t_rid] = routine_rule_hits.get(t_rid, 0.0) + 0.25
                        continue
                    if t_bits <= 0.2:
                        routine_turn_count += 1
                        continue

                    # Preserve immediate preceding assistant/watcher context (explicitly labeled non-user!)
                    ctx_prefix = ""
                    if p_idx > 0 and isinstance(raw_pairs[p_idx - 1], dict):
                        prev_p = raw_pairs[p_idx - 1]
                        prev_orig = str(prev_p.get("origin") or "user")
                        if prev_orig in ("assistant", "watcher", "routine", "handoff"):
                            lbl = _ORIGIN_CTX_LABELS.get(prev_orig, "系统注入·非用户原话")
                            ctx_snip = str(prev_p.get("text") or "")[:120]
                            if ctx_snip:
                                ctx_prefix = f"[{lbl}，仅作背景：「{ctx_snip}」] → "

                    line = (
                        f"  - [信息量 {t_bits:.1f}bit] {ctx_prefix}Agent：「{prev_agent}」 → 用户亲口说：「{u_part}」"
                        if prev_agent
                        else f"  - [信息量 {t_bits:.1f}bit] {ctx_prefix}用户亲口说：「{u_part}」"
                    )
                    kept_entries.append((p_idx, t_bits, line))
                if kept_entries:
                    kept_entries.sort(key=lambda kv: kv[1], reverse=True)
                    kept_entries = sorted(kept_entries[:24], key=lambda kv: kv[0])
                    filtered_sessions.append({**s, "pairs": [ln for _, _, ln in kept_entries]})

            # Apply zero-token Beta posterior updates for routine high-probability confirmations!
            if routine_rule_hits:
                with self._lock:
                    now_bay = _utc_now_iso()
                    for r in self._profile.get("rules") or []:
                        w_hit = routine_rule_hits.get(str(r.get("id") or ""), 0.0)
                        if w_hit > 0:
                            _bayesian_update_rule(r, pos_weight=w_hit)
                            r["evidence_count"] = int(r.get("evidence_count") or 1) + max(1, int(round(w_hit)))
                            r["updated_at"] = now_bay

            # If EVERY new event was high-probability routine confirmation (zero high-surprise signal),
            # skip the LLM call completely (0 tokens!) and persist the Beta posterior updates + cursors!
            if not filtered_sessions and not high_info_fb:
                with self._lock:
                    self._profile["watermarks"] = new_watermarks
                    self._profile["learned_feedback_cursor"] = len(all_fb)
                    st = dict(self._profile.get("stats") or {})
                    st["last_learned_at"] = _utc_now_iso()
                    st["last_learned_local"] = _local_now_str()
                    st["last_learn_summary"] = (
                        f"贝叶斯过滤跳过大模型：新增 {routine_fb_count} 次常规命中 + {routine_turn_count} 轮常规对话均为高概率已知模式，已直接更新 Beta 后验"
                    )
                    self._profile["stats"] = st
                    self._save_profile(snapshot_version=False)
                    self._learn_status = f"✓ {st['last_learn_summary']}"
                    self._learning = False
                return

            routine_summary_parts: list[str] = []
            if routine_fb_count > 0:
                top_proj = "、".join(f"{k}({v})" for k, v in sorted(routine_fb_by_title.items(), key=lambda kv: -kv[1])[:5])
                extra_ma = f"，含手打意同 {routine_manual_aligned_count} 次" if routine_manual_aligned_count else ""
                routine_summary_parts.append(f"常规高概率命中 {routine_fb_count} 次（{top_proj}{extra_ma}，已直接计入 Beta 后验）")
            if routine_turn_count > 0:
                routine_summary_parts.append(f"常规低信息量对话 {routine_turn_count} 轮（已压缩省略）")
            if injected_turn_skipped > 0:
                routine_summary_parts.append(f"已自动隔离助理代发/系统注入/协作者发言 {injected_turn_skipped} 轮")
            routine_summary_line = "；".join(routine_summary_parts)

            batches = self._chunk_learn_payloads(filtered_sessions, high_info_fb)
            total_batches = len(batches)
            last_summary = ""
            sessions_meta = {s["work_id"]: s for s in filtered_sessions}
            fb_consumed = fb_cursor + routine_fb_count
            any_material_change = False
            version_bumped_this_run = False

            for b_idx, (batch_sessions, batch_fb) in enumerate(batches, 1):
                with self._lock:
                    self._learn_status = (
                        f"🧠 贝叶斯高信息量提炼中（第 {b_idx}/{total_batches} 批 · "
                        f"{len(batch_sessions)} 段高新奇度会话 / {len(batch_fb)} 条高意外反馈，"
                        f"已零开销压缩 {routine_fb_count + routine_turn_count} 条常规样本）…"
                    )
                    current_digest = self.build_prompt_digest(include_ids=True)

                sess_blocks: list[str] = []
                for s in batch_sessions:
                    hdr = f"### 会话「{s['title']}」(work_id={s['work_id']}, 项目:{s['project']}, 引擎:{s['engine']})"
                    if s.get("note"):
                        hdr += f" | 笔记:{s['note']}"
                    sess_blocks.append(hdr + "\n" + "\n".join(s["pairs"]))

                fb_lines: list[str] = []
                for f in batch_fb:
                    outc = f.get("outcome")
                    fid = str(f.get("id") or "")
                    bits_tag = f"id={fid} · 信息量 {float(f.get('_surprise_bits') or 1.0):.1f}bit · "
                    preds = [str(x)[:110] for x in (f.get("predicted_options") or [])[:3] if str(x).strip()]
                    pred_str = " / ".join(preds) if preds else ""
                    act = str(f.get("actual_user_text") or "")[:180]
                    if outc == "accepted_direct":
                        fb_lines.append(f"- [{bits_tag}✓直接采纳] 会话「{f.get('title')}」猜中：「{f.get('chosen_text') or pred_str}」")
                    elif outc == "accepted_edited":
                        fb_lines.append(f"- [{bits_tag}✏️微调采纳] 会话「{f.get('title')}」猜：「{f.get('chosen_text') or pred_str}」→ 用户改成：「{act}」")
                    elif outc == "ignored_overridden":
                        atier = str(f.get("_align_tier") or "diverged")
                        if atier == "aligned":
                            fb_lines.append(f"- [{bits_tag}≈手打意同·懒得点填] 会话「{f.get('title')}」猜：「{pred_str}」→ 用户手打（意思一致）：「{act}」")
                        elif atier == "partial":
                            fb_lines.append(f"- [{bits_tag}◐手打部分认同] 会话「{f.get('title')}」猜：「{pred_str}」→ 用户手打（部分认同+自写）：「{act}」")
                        else:
                            fb_lines.append(f"- [{bits_tag}✍️用户手打·待比对语义] 会话「{f.get('title')}」猜：「{pred_str}」→ 用户手打：「{act}」")
                    elif outc == "dismissed":
                        fb_lines.append(f"- [{bits_tag}×用户否决] 会话「{f.get('title')}」不采纳：「{pred_str}」")

                prompt = f"""你是 Swarmunity 的贝叶斯长效风格记忆与复盘提炼引擎。你的任务是从本批筛选出的**低概率、高信息量（High Surprise）**新增对话与预测样本中，做结构化贝叶斯后验更新、会话决策记录与规则归并。
不要调用任何工具，直接按 JSON Schema 输出。

【核心原则 — 贝叶斯信息增益、作者区分与手打语义校准】
1. **严格区分「用户亲口说」与「助理代发/系统注入」**：
   - 凡标注 `[助理代发·非用户原话]`、`[后台联动·非用户原话]`、`[交接注入·非用户原话]` 的内容，**都是助理或系统代写的派单/简报，绝对不是用户自己的口癖和表达方式**！
   - 严禁把这类代发内容摘录进 `new_exemplars`，也严禁据此总结用户的说话风格、篇幅偏好或句式；它仅用来帮助你理解后面「用户亲口说」的前因后果。
2. **正确对待「用户懒得点填、选择手打」的预测样本（极重要！）**：
   - 用户经常认同或部分认同某条预测，但觉得直接手打更快，或者用自己的大白话重说了一遍、顺手补了一点小条件。
   - 看到 `[✍️用户手打·待比对语义]` 和 `[◐手打部分认同]` 时，**绝不能一概当成「猜错」**！务必先比对语义并在 `manual_alignments` 里给对应 `fb_id` 打标：
     - **语义与某条预测大面积一致 (`aligned`)**：本质上猜中了用户的想法，属于正反馈——**不要当猜错反思，更不要因此削弱已有规则**；
     - **部分认同主方向、仅补充或改了局部 (`partial`)**：肯定猜对的那一半方向，**只把用户额外补充/改口的那一小块差异**提炼成增量边界；
     - **真正推翻、否决或另走完全不同路线 (`diverged`)**：才当作有效偏差去纠偏或放入 `weaken_rule_ids`。
3. **只学「意外 / 新边界」，不重复记录高频已知习惯**：
   - 高概率常规命中已由系统在本地直接计入 Beta 后验计数（见下方汇总），不要为已经学过的常规习惯重复新建规则或塞范例。
4. **绝不把「猜错」惩罚成「变保守」**：
   - 用户追求「有效」而非「安全」；真正偏离时优先反思是不是先验预测太保守、太顺着 Agent 菜单或停留在局部修补，而用户直接跳到了更高杠杆方案。
5. **记录每个会话的长期决策卡 (`session_updates`)** & **归并重叠规则 (`merge_rules`)** & **绝不覆写已有 `identity_summary`**（已有时输出空字符串 `""`）。
6. **成熟期克制改版（允许零改动 No-op）**：当已有规则库已经较饱满（例如 `>= 30` 条）且本批只是局部项目细节、一次性临时操作或已被现有规则覆盖时，**不要为了交作业强行新建规则、微调措辞或凑范例**！请直接将 `upsert_rules`、`merge_rules`、`weaken_rule_ids`、`new_exemplars` 留空数组 `[]`，在 `learn_summary` 里简明写清「现有画像已覆盖本批样本，无需升级版本」即可。

【当前已有风格档案（先验 Prior）】
{current_digest}

{f'【高概率常规样本与已隔离注入汇总（无需重复建规则）】{chr(10)}{routine_summary_line}{chr(10)}' if routine_summary_line and b_idx == 1 else ''}【本批预测反馈样本（按信息量降序，共 {len(batch_fb)} 条）】
{chr(10).join(fb_lines) if fb_lines else '（本批无待复盘反馈）'}

【本批高新奇度真实用户对话（已过滤助理/系统注入与常规确认，共 {len(batch_sessions)} 段）】
{chr(10).join(sess_blocks) if sess_blocks else '（本批无高新奇度对话）'}
"""
                prefer_codex, agy_model, codex_model = self._resolve_engine_and_models()
                res = run_structured_llm(
                    prompt,
                    LEARN_SCHEMA,
                    self._id_recorder,
                    model=agy_model,
                    timeout_sec=110,
                    expected_keys=("learn_summary", "upsert_rules"),
                    prefer_codex=prefer_codex,
                    codex_model=codex_model,
                )

                now = _utc_now_iso()
                local_now = _local_now_str()
                with self._lock:
                    # 1. Update rolling per-session long-term decision chronicles (unbounded!)
                    for su in res.get("session_updates") or []:
                        if not isinstance(su, dict):
                            continue
                        swid = str(su.get("work_id") or "").strip()
                        if not swid:
                            continue
                        smeta = sessions_meta.get(swid) or {}
                        cur_dg = dict(
                            self._session_digests.get(swid)
                            or {
                                "work_id": swid,
                                "title": smeta.get("title") or swid[:8],
                                "project": smeta.get("project") or "",
                                "engine": smeta.get("engine") or "agy",
                                "turns_covered": 0,
                                "key_decisions": [],
                                "lessons": [],
                            }
                        )
                        if smeta.get("title"):
                            cur_dg["title"] = smeta["title"]
                        if smeta.get("project"):
                            cur_dg["project"] = smeta["project"]
                        cur_dg["turns_covered"] = int(cur_dg.get("turns_covered") or 0) + len(smeta.get("pairs") or [])
                        cur_dg["key_decisions"] = _dedup_append_str(
                            cur_dg.get("key_decisions") or [], su.get("key_decisions") or [], limit=24
                        )
                        cur_dg["lessons"] = _dedup_append_str(
                            cur_dg.get("lessons") or [], su.get("lessons") or [], limit=16
                        )
                        cur_dg["last_updated_at"] = now
                        cur_dg["last_updated_local"] = local_now
                        self._session_digests[swid] = cur_dg
                    if res.get("session_updates"):
                        self._save_session_digests()

                    # 2. Gentle Beta prior softening on unreinforced unlocked rules (only once on last batch)
                    rules_by_id: dict[str, dict[str, Any]] = {}
                    for r in self._profile.get("rules") or []:
                        rcopy = dict(r)
                        _ensure_rule_beta(rcopy)
                        if b_idx == total_batches and not rcopy.get("locked"):
                            _bayesian_update_rule(rcopy, neg_weight=0.12)
                        rules_by_id[rcopy["id"]] = rcopy

                    # 3. Apply explicit merges (old rules archived, never deleted!)
                    merged_cnt, merged_archived = self._apply_merge_rules(rules_by_id, res.get("merge_rules") or [], now)
                    if merged_archived:
                        self._append_archived_rules(merged_archived, reason="merged")

                    # 4. Weaken list via Beta negative evidence (never touch locked rules)
                    weakened_cnt = 0
                    for wid_r in res.get("weaken_rule_ids") or []:
                        r = rules_by_id.get(str(wid_r).strip())
                        if r and not r.get("locked"):
                            _bayesian_update_rule(r, neg_weight=2.0)
                            r["updated_at"] = now
                            weakened_cnt += 1

                    # 4b. Persist LLM semantic alignment calibration for manual-typed replies
                    cal_map = dict(self._profile.get("feedback_alignments") or {})
                    fb_by_id = {str(f.get("id") or ""): f for f in batch_fb if f.get("id")}
                    for ma in res.get("manual_alignments") or []:
                        if not isinstance(ma, dict):
                            continue
                        fid = str(ma.get("fb_id") or "").strip()
                        al = str(ma.get("alignment") or "").strip().lower()
                        if fid and al in ("aligned", "partial", "diverged") and fid in fb_by_id:
                            cal_map[fid] = al
                            if al == "aligned":
                                m_rid = str(fb_by_id[fid].get("_matched_rid") or "")
                                if m_rid and m_rid in rules_by_id:
                                    _bayesian_update_rule(rules_by_id[m_rid], pos_weight=0.5)
                    if len(cal_map) > MAX_FEEDBACK_ALIGNMENTS:
                        excess = len(cal_map) - MAX_FEEDBACK_ALIGNMENTS
                        for old_k in list(cal_map.keys())[:excess]:
                            cal_map.pop(old_k, None)
                    self._profile["feedback_alignments"] = cal_map

                    # 5. Upsert rules via Beta conjugate posterior (diminishing returns on repeated hits)
                    added_cnt = 0
                    reinf_cnt = 0
                    rewritten_cnt = 0
                    for up in res.get("upsert_rules") or []:
                        if not isinstance(up, dict):
                            continue
                        rid = str(up.get("rule_id") or "").strip()
                        trig = str(up.get("trigger") or "").strip()[:90]
                        pat = str(up.get("pattern") or "").strip()[:200]
                        cat = str(up.get("category") or "个人偏好").strip()
                        if not trig or not pat:
                            continue
                        if rid and rid in rules_by_id:
                            r = rules_by_id[rid]
                            if not r.get("locked"):
                                if (
                                    r.get("trigger") != trig
                                    or r.get("pattern") != pat
                                    or r.get("category") != cat
                                ):
                                    rewritten_cnt += 1
                                r["trigger"] = trig
                                r["pattern"] = pat
                                r["category"] = cat
                            _bayesian_update_rule(r, pos_weight=1.0)
                            r["evidence_count"] = int(r.get("evidence_count") or 1) + 1
                            r["updated_at"] = now
                            reinf_cnt += 1
                        else:
                            dup = next(
                                (
                                    ex
                                    for ex in rules_by_id.values()
                                    if _char_similarity(ex.get("trigger", "") + ex.get("pattern", ""), trig + pat) > 0.72
                                ),
                                None,
                            )
                            if dup:
                                _bayesian_update_rule(dup, pos_weight=1.0)
                                dup["evidence_count"] = int(dup.get("evidence_count") or 1) + 1
                                dup["updated_at"] = now
                                reinf_cnt += 1
                            else:
                                new_id = f"r-{uuid.uuid4().hex[:6]}"
                                init_conf = float(up.get("confidence_delta") or 0.68)
                                if init_conf < 0.35 or init_conf > 0.9:
                                    init_conf = 0.68
                                new_rule: dict[str, Any] = {
                                    "id": new_id,
                                    "category": cat,
                                    "trigger": trig,
                                    "pattern": pat,
                                    "confidence": round(init_conf, 2),
                                    "evidence_count": 1,
                                    "source": "feedback" if batch_fb else "auto",
                                    "locked": False,
                                    "created_at": now,
                                    "updated_at": now,
                                }
                                _ensure_rule_beta(new_rule)
                                rules_by_id[new_id] = new_rule
                                added_cnt += 1

                    active_rules, overflow_rules = self._split_active_and_archived_rules(list(rules_by_id.values()))
                    self._profile["rules"] = active_rules
                    if overflow_rules:
                        self._append_archived_rules(overflow_rules, reason="dormant_or_capacity")

                    # Guard against goldfish-memory recency bias: incremental batches NEVER overwrite an
                    # existing identity_summary; only initial bootstrap or full Deep Rollup may update it!
                    identity_updated = False
                    if (
                        not str(self._profile.get("identity_summary") or "").strip()
                        and str(res.get("identity_summary") or "").strip()
                    ):
                        self._profile["identity_summary"] = str(res["identity_summary"]).strip()
                        identity_updated = True

                    # 6. Merge exemplars (archive overflow instead of hard slicing, and reject non-user quotes!)
                    exs = list(self._profile.get("exemplars") or [])
                    new_ex_cnt = 0
                    for ex in res.get("new_exemplars") or []:
                        if not isinstance(ex, dict):
                            continue
                        uq = str(ex.get("user_quote") or "").strip()[:110]
                        if not uq or detect_non_user_turn_origin(uq):
                            continue
                        if any(_char_similarity(e.get("user_quote", ""), uq) > 0.75 for e in exs):
                            continue
                        exs.insert(
                            0,
                            {
                                "id": f"ex-{uuid.uuid4().hex[:6]}",
                                "context": str(ex.get("context") or "").strip()[:60],
                                "user_quote": uq,
                                "takeaway": str(ex.get("takeaway") or "").strip()[:60],
                                "created_at": now,
                            },
                        )
                        new_ex_cnt += 1
                    if len(exs) > MAX_ACTIVE_EXEMPLARS:
                        arch_ex = list(self._profile.get("archived_exemplars") or [])
                        arch_ex = exs[MAX_ACTIVE_EXEMPLARS:] + arch_ex
                        self._profile["archived_exemplars"] = arch_ex
                        exs = exs[:MAX_ACTIVE_EXEMPLARS]
                    self._profile["exemplars"] = exs

                    # 7. Only bump version on real structural/content changes, and at most ONCE per learn run!
                    batch_material_change = bool(
                        added_cnt > 0
                        or merged_cnt > 0
                        or weakened_cnt > 0
                        or rewritten_cnt > 0
                        or new_ex_cnt > 0
                        or identity_updated
                        or int(self._profile.get("version") or 0) == 0
                    )
                    if batch_material_change:
                        any_material_change = True
                        if not version_bumped_this_run:
                            self._profile["version"] = int(self._profile.get("version") or 0) + 1
                            version_bumped_this_run = True
                    b_adopted = sum(
                        1
                        for x in batch_fb
                        if x.get("outcome") in ("accepted_direct", "accepted_edited")
                        or (
                            x.get("outcome") == "ignored_overridden"
                            and _effective_manual_alignment(x, cal_map)[0] == "aligned"
                        )
                    )
                    b_rate = round((b_adopted / len(batch_fb)) * 100, 1) if batch_fb else None
                    last_summary = str(res.get("learn_summary") or (
                        "已完成增量复盘进化" if batch_material_change else "已完成核验，现有画像已覆盖本批样本，无需升版"
                    )).strip()
                    rev_entry = {
                        "id": f"rev-{uuid.uuid4().hex[:8]}",
                        "at": now,
                        "local": local_now,
                        "kind": "incremental" if batch_material_change else "noop",
                        "version": self._profile["version"],
                        "batch": f"{b_idx}/{total_batches}",
                        "sessions_covered": list({s["title"] for s in batch_sessions}),
                        "turns_added": sum(len(s["pairs"]) for s in batch_sessions),
                        "feedback_count": len(batch_fb),
                        "adoption_rate": b_rate,
                        "summary": last_summary,
                        "hits_analysis": str(res.get("hits_analysis") or "").strip()[:200],
                        "misses_analysis": str(res.get("misses_analysis") or "").strip()[:240],
                        "rules_added": added_cnt,
                        "rules_reinforced": reinf_cnt,
                        "rules_merged": merged_cnt,
                        "rules_archived": len(merged_archived) + len(overflow_rules),
                    }
                    self._append_review(rev_entry)

                    st = dict(self._profile.get("stats") or {})
                    st["total_sessions_analyzed"] = max(
                        int(st.get("total_sessions_analyzed") or 0) + (len(sessions) if b_idx == 1 else 0),
                        len(self._session_digests),
                    )
                    st["total_turns_analyzed"] = int(st.get("total_turns_analyzed") or 0) + sum(len(s["pairs"]) for s in batch_sessions)
                    st["last_learned_at"] = now
                    st["last_learned_local"] = local_now
                    st["last_learn_summary"] = last_summary
                    self._profile["stats"] = st
                    fb_consumed += len(batch_fb)
                    self._profile["learned_feedback_cursor"] = min(len(all_fb), fb_consumed)
                    if b_idx == total_batches:
                        self._profile["watermarks"] = new_watermarks
                        self._profile["learned_feedback_cursor"] = len(all_fb)
                    self._save_profile(snapshot_version=batch_material_change)

            # 8. Auto-trigger pyramidal milestone rollup only after real profile changes accumulate
            if any_material_change:
                all_revs = self._read_review_lines()
                with self._lock:
                    last_ms_cnt = int(self._profile.get("last_milestone_review_count") or 0)
                if len(all_revs) - last_ms_cnt >= AUTO_MILESTONE_EVERY_REVIEWS:
                    try:
                        ms_title = self._run_deep_rollup_core()
                        last_summary = f"{last_summary}（并完成阶段总复盘：{ms_title}）"
                    except Exception as rollup_exc:
                        last_summary = f"{last_summary}（阶段总复盘稍后重试：{str(rollup_exc)[:60]}）"

            with self._lock:
                if any_material_change:
                    self._learn_status = f"✓ 已进化到 v{self._profile['version']}：{last_summary}"
                else:
                    self._learn_status = f"✓ 已核验（保持 v{self._profile['version']}）：{last_summary}"
        except Exception as exc:
            with self._lock:
                self._learn_status = f"✗ 学习异常：{str(exc)[:100]}"
        finally:
            with self._lock:
                self._learning = False

    def _deep_rollup_worker(self) -> None:
        try:
            title = self._run_deep_rollup_core()
            with self._lock:
                self._learn_status = f"✓ 阶段总复盘完成（v{self._profile['version']}）：{title}"
        except Exception as exc:
            with self._lock:
                self._learn_status = f"✗ 深度复盘异常：{str(exc)[:100]}"
        finally:
            with self._lock:
                self._learning = False

    def _run_deep_rollup_core(self) -> str:
        """Synthesize ALL historical session digests, reviews & full feedback trends into a Milestone Rollup."""
        with self._lock:
            self._learn_status = "📚 正在跨会话/跨周期汇总全部记忆与复盘，生成长期里程碑总结…"
            current_digest = self.build_prompt_digest(include_ids=True)
            digests = sorted(
                self._session_digests.values(),
                key=lambda d: str(d.get("last_updated_at") or ""),
                reverse=True,
            )
            prev_milestones = list(self._profile.get("milestone_reviews") or [])

        all_fb = self._read_feedback_lines()
        all_revs = self._read_review_lines()

        # Full statistical breakdown across ALL feedback (by project & outcome, zero truncation!)
        proj_stats: dict[str, dict[str, int]] = {}
        miss_samples: list[str] = []
        hit_samples: list[str] = []
        for f in all_fb:
            pj = str(f.get("project") or f.get("title") or "未分类")
            ps = proj_stats.setdefault(pj, {"total": 0, "hit": 0, "miss": 0})
            ps["total"] += 1
            outc = f.get("outcome")
            if outc in ("accepted_direct", "accepted_edited"):
                ps["hit"] += 1
                if f.get("actual_user_text"):
                    hit_samples.append(f"[{pj}] 「{str(f.get('actual_user_text'))[:100]}」")
            else:
                ps["miss"] += 1
                if f.get("actual_user_text") and f.get("predicted_options"):
                    miss_samples.append(
                        f"[{pj}] 猜「{str(f['predicted_options'][0])[:80]}」→ 实际「{str(f['actual_user_text'])[:100]}」"
                    )

        proj_lines = [
            f"- 项目 {pj}：共 {s['total']} 次反馈，采纳 {s['hit']} 次（{round(s['hit']/max(1,s['total'])*100,1)}%），未采纳 {s['miss']} 次"
            for pj, s in sorted(proj_stats.items(), key=lambda kv: kv[1]["total"], reverse=True)
        ]

        digest_lines = []
        for dg in digests[:24]:
            decs = "；".join((dg.get("key_decisions") or [])[:4])[:140]
            les = "；".join((dg.get("lessons") or [])[:2])[:80]
            line = f"- [{dg.get('project') or '默认'}/{dg.get('title')}] ({dg.get('turns_covered', 0)}轮) {decs or '无'}"
            if les:
                line += f" | 教训：{les}"
            digest_lines.append(line)

        rev_lines = [
            f"- v{r.get('version')} ({r.get('local')}) {str(r.get('summary') or '')[:110]} | 猜歪：{str(r.get('misses_analysis') or '无')[:80]}"
            for r in _stratified_sample(all_revs, 12)
        ]

        ms_lines = [
            f"- [{m.get('local')}] {m.get('title')}：{'; '.join((m.get('core_insights') or [])[:3])}"
            for m in prev_milestones[-4:]
        ]

        with self._lock:
            summary_locked = bool(self._profile.get("identity_summary_locked", False))
            has_existing_summary = bool(str(self._profile.get("identity_summary") or "").strip())
            anchor_rules = sorted(
                (r for r in (self._profile.get("rules") or []) if r.get("locked") or float(r.get("alpha") or 0) >= 5.0 or int(r.get("evidence_count") or 0) >= 4),
                key=lambda r: (1 if r.get("locked") else 0, float(r.get("alpha") or 0), int(r.get("evidence_count") or 0)),
                reverse=True,
            )[:12]
        anchor_lines = []
        for r in anchor_rules:
            tag = "铁律" if r.get("locked") else f"α={round(float(r.get('alpha') or 1), 1)}/β={round(float(r.get('beta') or 1), 1)}"
            anchor_lines.append(f"- [{tag}] {r.get('trigger', '')} -> {r.get('pattern', '')}")
        summary_rule_hint = (
            "（当前总体风格已被用户手动锁定，请直接输出空字符串 `\"\"`！）"
            if summary_locked
            else (
                "（当前已有稳定总体风格：**默认输出空字符串 `\"\"` 保持不变**！仅当上方高证据量锚点中出现了跨 >=3 个项目的新稳定底层特质时，才允许保留旧核心并做最小增量补充；严禁删除既有核心特质或掺入近几天单一项目/偶发细节！）"
                if has_existing_summary
                else "（当前尚未建立总体风格，请基于跨项目高证据量锚点提炼 3-4 句、160-240 字去事件化的稳定画像）"
            )
        )

        sampled_misses = _stratified_sample(miss_samples, 14)
        sampled_hits = _stratified_sample(hit_samples, 10)

        prompt = f"""你是 Swarmunity 的长期认知汇总复盘引擎。现在需要跨越所有历史会话、全部预测反馈与历次增量复盘，做一次**高密度金字塔总复盘**，产出阶段里程碑、去事件化的稳定总体风格画像与规则归并升维。
不要调用任何工具，直接按 JSON Schema 输出。

【总复盘核心原则】
1. **全局视角、彻底杜绝近因偏见（金鱼记忆）**：不要只盯最后 1-2 个会话，综合下面全周期均匀抽样的历史项目、跨会话记忆卡、前期里程碑与全量反馈统计。
2. **顶层 `identity_summary` 慢速锚定原则**：{summary_rule_hint}
   - **严禁**把最近某一次任务/论文/事故的专有名词或偶发做法写进 `identity_summary`（如具体会议年份、某个表大小、某次显存 fence、某次打包动作等——那些请归入 `project_patterns` 或留在会话记忆卡里）。
3. **坚持「有效 > 安全」反保守原则**：重点复盘哪些规则或思维习惯最能帮用户高杠杆推进，哪些保守套路反复导致猜歪。
4. **规则归并升维 (`merge_rules`) & 优雅归档 (`archive_rule_ids`)**：把高度重叠的细碎非铁律规则归并成凝练的元规则，把过时/保守的非铁律移入归档（绝不碰 `[铁律]`）。

【高证据量核心锚点规则（铁律 + 高 Beta 后验，作为总体风格唯一依据）】
{chr(10).join(anchor_lines) if anchor_lines else '（暂无高后验锚点）'}

【已有长期里程碑】
{chr(10).join(ms_lines) if ms_lines else '（首次建立长期里程碑）'}

【当前活跃规则与总览（含 rule_id）】
{current_digest[:6500]}

【全量预测反馈分项目统计（共 {len(all_fb)} 条，未截断）】
{chr(10).join(proj_lines[:14]) if proj_lines else '（暂无）'}

【代表性猜歪复盘（全周期均匀分层抽样）】
{chr(10).join(sampled_misses) if sampled_misses else '（暂无）'}

【代表性高价值命中（全周期均匀分层抽样）】
{chr(10).join(sampled_hits) if sampled_hits else '（暂无）'}

【历次增量复盘记录（全周期均匀分层抽样）】
{chr(10).join(rev_lines) if rev_lines else '（暂无）'}

【跨会话永久决策记忆卡（共 {len(digests)} 个会话）】
{chr(10).join(digest_lines) if digest_lines else '（暂无）'}
"""
        prefer_codex, agy_model, codex_model = self._resolve_engine_and_models()
        res = run_structured_llm(
            prompt,
            DEEP_ROLLUP_SCHEMA,
            self._id_recorder,
            model=agy_model,
            timeout_sec=160,
            expected_keys=("milestone_title", "long_term_chronicle", "core_insights"),
            prefer_codex=prefer_codex,
            codex_model=codex_model,
        )

        now = _utc_now_iso()
        local_now = _local_now_str()
        total_fb = len(all_fb)
        hit_fb = sum(1 for x in all_fb if x.get("outcome") in ("accepted_direct", "accepted_edited"))
        rate = round((hit_fb / total_fb) * 100, 1) if total_fb else 0.0

        with self._lock:
            rules_by_id = {r["id"]: dict(r) for r in (self._profile.get("rules") or [])}
            merged_cnt, merged_arch = self._apply_merge_rules(rules_by_id, res.get("merge_rules") or [], now)
            if merged_arch:
                self._append_archived_rules(merged_arch, reason="deep_rollup_merged")

            explicit_arch: list[dict[str, Any]] = []
            for arid in res.get("archive_rule_ids") or []:
                sid = str(arid).strip()
                if sid in rules_by_id and not rules_by_id[sid].get("locked"):
                    explicit_arch.append(rules_by_id.pop(sid))
            if explicit_arch:
                self._append_archived_rules(explicit_arch, reason="deep_rollup_archived")

            active_rules, overflow_rules = self._split_active_and_archived_rules(list(rules_by_id.values()))
            self._profile["rules"] = active_rules
            if overflow_rules:
                self._append_archived_rules(overflow_rules, reason="capacity_rollup")

            if str(res.get("long_term_chronicle") or "").strip():
                self._profile["long_term_chronicle"] = str(res["long_term_chronicle"]).strip()
            if not self._profile.get("identity_summary_locked") and str(res.get("identity_summary") or "").strip():
                self._profile["identity_summary"] = str(res["identity_summary"]).strip()
            if isinstance(res.get("project_patterns"), list) and res["project_patterns"]:
                self._profile["project_patterns"] = [
                    {"project": str(x.get("project") or "").strip(), "pattern": str(x.get("pattern") or "").strip()[:200]}
                    for x in res["project_patterns"]
                    if isinstance(x, dict) and str(x.get("project") or "").strip() and str(x.get("pattern") or "").strip()
                ][:20]

            ms_title = str(res.get("milestone_title") or f"阶段总复盘 #{len(prev_milestones) + 1}").strip()[:40]
            milestone = {
                "id": f"ms-{uuid.uuid4().hex[:8]}",
                "at": now,
                "local": local_now,
                "title": ms_title,
                "sessions_covered": max(len(self._session_digests), int((self._profile.get("stats") or {}).get("total_sessions_analyzed") or 0)),
                "feedback_covered": total_fb,
                "adoption_rate": rate,
                "core_insights": [str(x).strip()[:160] for x in (res.get("core_insights") or []) if str(x).strip()][:8],
                "anti_patterns": [str(x).strip()[:160] for x in (res.get("anti_patterns") or []) if str(x).strip()][:6],
                "rules_merged": merged_cnt,
                "rules_archived": len(merged_arch) + len(explicit_arch),
            }
            ms_list = list(self._profile.get("milestone_reviews") or [])
            ms_list.append(milestone)
            self._profile["milestone_reviews"] = ms_list
            self._profile["version"] = int(self._profile.get("version") or 0) + 1
            self._profile["last_milestone_review_count"] = len(all_revs) + 1

            self._append_review(
                {
                    "id": f"rev-{uuid.uuid4().hex[:8]}",
                    "at": now,
                    "local": local_now,
                    "kind": "deep_rollup",
                    "version": self._profile["version"],
                    "sessions_covered": [f"全部 {milestone['sessions_covered']} 个历史会话"],
                    "turns_added": 0,
                    "feedback_count": total_fb,
                    "adoption_rate": rate,
                    "summary": f"【阶段总复盘】{ms_title}",
                    "hits_analysis": "；".join(milestone["core_insights"][:3])[:200],
                    "misses_analysis": "；".join(milestone["anti_patterns"][:3])[:240],
                    "rules_added": 0,
                    "rules_reinforced": 0,
                    "rules_merged": merged_cnt,
                    "rules_archived": len(merged_arch) + len(explicit_arch),
                }
            )

            st = dict(self._profile.get("stats") or {})
            st["last_rollup_local"] = local_now
            st["last_learned_at"] = now
            st["last_learned_local"] = local_now
            st["last_learn_summary"] = f"阶段总复盘：{ms_title}"
            self._profile["stats"] = st
            self._save_profile(snapshot_version=True)
            return ms_title

    # --- Background Silent Loop ---

    def _has_dismiss_streak(self, work_id: str, limit: int = AUTO_PREDICT_DISMISS_STREAK_LIMIT) -> bool:
        """Skip silent auto-predict on sessions the user explicitly dismissed consecutively."""
        if limit <= 0:
            return False
        fb = self._read_feedback_lines()
        recent = [x for x in reversed(fb) if str(x.get("work_id") or "") == work_id][:limit]
        return len(recent) >= limit and all(x.get("outcome") == "dismissed" for x in recent)

    def _background_loop(self) -> None:
        if self._stop_evt.wait(10.0):
            return
        last_learn_check = 0.0
        while not self._stop_evt.is_set():
            try:
                with self._lock:
                    cfg = dict(self._profile.get("config") or DEFAULT_STYLE_CONFIG)
                    auto_predict = bool(cfg.get("auto_predict", True))
                    auto_learn = bool(cfg.get("auto_learn", True))
                    interval_sec = max(1, int(cfg.get("learn_interval_hours") or 24)) * 3600
                    prof_ver = int(self._profile.get("version") or 0)
                    last_learned_iso = str((self._profile.get("stats") or {}).get("last_learned_at") or "")
                    fb_cursor = int(self._profile.get("learned_feedback_cursor") or 0)
                    is_learning = self._learning

                now = time.time()
                if auto_learn and not is_learning and (now - last_learn_check >= 60.0):
                    last_learn_check = now
                    elapsed = 999999.0
                    if last_learned_iso:
                        try:
                            s = last_learned_iso[:-1] + "+00:00" if last_learned_iso.endswith("Z") else last_learned_iso
                            elapsed = max(0.0, now - datetime.fromisoformat(s).timestamp())
                        except Exception:
                            elapsed = 999999.0
                    unlearned_items = self._read_feedback_lines()[fb_cursor:]
                    with self._lock:
                        r_snap = list(self._profile.get("rules") or [])
                        e_snap = list(self._profile.get("exemplars") or [])
                        c_snap = dict(self._profile.get("feedback_alignments") or {})
                    surprise_bits = sum(_feedback_surprise_bits(x, r_snap, e_snap, c_snap)[0] for x in unlearned_items)
                    min_bits, min_cooldown = compute_auto_learn_thresholds(prof_ver, len(r_snap))
                    effective_interval = max(float(interval_sec), min_cooldown)
                    periodic_min_bits = max(12.0, min_bits * 0.35)
                    if (
                        prof_ver == 0
                        or (elapsed >= min_cooldown and surprise_bits >= min_bits)
                        or (
                            elapsed >= effective_interval
                            and (surprise_bits >= periodic_min_bits or (prof_ver < 15 and len(unlearned_items) >= 3))
                        )
                    ):
                        self.trigger_learn(force_full=False)

                if auto_predict:
                    base = self._daemon_url_fn()
                    with httpx.Client(trust_env=False, timeout=8.0) as c:
                        r = c.get(f"{base}/api/snapshot")
                        if r.status_code == 200:
                            items = (r.json() or {}).get("items") or []
                            live_ids = {str(it.get("work_id") or "") for it in items if it.get("work_id")}
                            if live_ids:
                                with self._lock:
                                    self._known_managed_ids = live_ids
                            for it in items:
                                if self._stop_evt.is_set():
                                    break
                                if not _is_style_memory_engine(it.get("source_type")):
                                    continue
                                if (it.get("memory") or {}).get("user_stage", "active") != "active":
                                    continue
                                if it.get("state") not in ("waiting_input", "waiting_approval"):
                                    continue
                                if int(it.get("message_count") or 0) <= 0:
                                    continue
                                # Skip stale waiting sessions untouched for >18h (user can still click Refresh anytime)
                                upd_iso = str(it.get("updated_at") or "").strip()
                                if upd_iso:
                                    try:
                                        s_iso = upd_iso[:-1] + "+00:00" if upd_iso.endswith("Z") else upd_iso
                                        age_h = (now - datetime.fromisoformat(s_iso).timestamp()) / 3600.0
                                        if age_h > AUTO_PREDICT_STALE_HOURS:
                                            continue
                                    except Exception:
                                        pass
                                wid = str(it.get("work_id") or "")
                                tkey = _turn_key_for_item(it)
                                with self._lock:
                                    cached = self._predictions.get(wid)
                                    busy = wid in self._predicting_ids
                                    fail_until = self._predict_fail_until.get(wid, 0.0)
                                if cached and cached.get("turn_key") == tkey:
                                    actual_has_notes = _has_user_notes(it.get("memory"))
                                    if bool(cached.get("based_on_notes")) != actual_has_notes:
                                        with self._lock:
                                            cur = self._predictions.get(wid)
                                            if cur is not None and cur.get("turn_key") == tkey:
                                                cur["based_on_notes"] = actual_has_notes
                                                self._save_predictions()
                                    continue
                                if busy or time.monotonic() < fail_until:
                                    continue
                                if self._has_dismiss_streak(wid):
                                    continue
                                with self._lock:
                                    self._predicting_ids.add(wid)
                                self._predict_one_worker(wid, force=False)
            except Exception:
                pass

            if self._stop_evt.wait(8.0):
                break
