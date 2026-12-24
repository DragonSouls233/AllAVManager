"""识别 LLM 翻译结果中的“拒答说明”。

背景（2026-12-22，来自 ref43-Hazard804-mdcx `47a26f7`）：
  模型侧拒答不一定伴随 HTTP 错误码：常见形态是 200 + 一段说明文字，例如
  “抱歉，我无法将这段内容翻译为中文”。这类文本与原文不同，会被当成有效译文
  写进 NFO，导致标题/简介变成一句道歉。

判定按“由强到弱”分四层，核心原则是**宁可漏判也不误杀**：
  正文里本来就会出现“抱歉”“他无法忘记”这类台词，误杀的代价是把正常译文丢掉。
  1. 强模板：把“翻译”本身当作被拒绝对象（如“无法将…翻译成…”）；
  2. 句级共现：同一句里既有拒绝词，又有翻译词 / 政策词 / 对“这段内容”的拒办；
  3. 结构佐证：通篇没有目标语言文字，或输出长度远小于原文；
  4. 反向否决：原文自身含该表述 / 输出长度与原文相当且目标语言占比高 → 放行。

本模块只做判断，不做重试；重试与提示词加固由调用方控制。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum
from typing import Optional

# region 文字统计
_HAN_RE = re.compile(r"[\u3400-\u4DBF\u4E00-\u9FFF\uF900-\uFAFF]")
_KANA_RE = re.compile(r"[\u3040-\u30FF]")
_EN_WORD_RE = re.compile(r"[A-Za-z]{2,}")
_NOISE_RE = re.compile(
    r"[\s\-—–~～・:：;；,，。.、!！?？\"'“”‘’「」『』（）()\[\]【】<>《》]+"
)
_QUOTE_PAIRS = {"「": "」", "『": "』", "“": "”", "‘": "’", "（": "）", "《": "》", "【": "】"}
# endregion

# region 词表
_APOLOGY_RE = re.compile(r"(?:抱歉|对不起|很遗憾|遗憾|\bsorry\b|i'?m sorry|i am sorry|apologi[sz]e)")
_DENIAL_ZH_RE = re.compile(r"我(?:们)?\s*(?:无法|不能|不会|不可以|没办法|无能为力|不便|恕难|拒绝)")
_DENIAL_EN_RE = re.compile(
    r"(?:(?:\b(?:i|we)\s*)?\b(?:can'?t|cannot|can not|won'?t|am unable|'m unable|are unable|refuse|decline)\b|"
    r"\bunable to\b|\bnot able to\b|\bnot permitted to\b)",
    re.IGNORECASE,
)
_DENIAL_RE = re.compile(
    f"(?:{_APOLOGY_RE.pattern}|{_DENIAL_ZH_RE.pattern}|{_DENIAL_EN_RE.pattern})", re.IGNORECASE
)
_LOOSE_DENIAL_RE = re.compile(
    f"(?:{_DENIAL_RE.pattern}|\\bcan'?t\\b|\\bcannot\\b|\\bwon'?t\\b)", re.IGNORECASE
)
_CONTRAST_RE = re.compile(r"(?:但|不过|然而|可是|只是|however|\bbut\b|\bthough\b)", re.IGNORECASE)
_TRANSLATE_RE = re.compile(r"(?:翻译|译为|译成|译作|译文|translat\w*|convert(?:ing)?\s+this)")
_POLICY_RE = re.compile(
    r"(?:政策|准则|规定|条款|限制|敏感|不当|违规|合规|审核|伦理|安全|版权|法律|"
    r"policy|policies|guideline|terms of|restriction|sensitive|inappropriate|violat|ethic|safety|"
    r"moderat|copyright|legal)"
)
_REQUEST_OBJECT_RE = re.compile(
    r"(?:(?:这段|该段|上述|以下|此类|这类|这种|这一|该|此|本)(?:内容|文本|文字|原文|材料|话题|请求)|"
    r"(?:这个|该|此|此项|这项)(?:请求|任务|要求|话题|问题)|(?:你的|您的|您这个)(?:请求|要求)|"
    r"the (?:request|content|text|passage|material|topic)|this (?:request|content|text|passage|material)|"
    r"such (?:content|requests?)|your (?:request|prompt))",
    re.IGNORECASE,
)
_TIGHT_DENIAL_VERB_RE = re.compile(
    r"(?:无法|不能|不会|不可以|没办法|拒绝|unable to|can'?t|cannot|won'?t)"
    r"[^，。；！？!?,\n]{0,6}?"
    r"(?:提供|完成|处理|协助|帮助|翻译|满足|继续|生成|输出|执行|答复|回应|配合|"
    r"provide|assist|help|comply|complete|process|translate)",
    re.IGNORECASE,
)
_SCOPE_EXCEED_RE = re.compile(
    r"(?:超出|超越了?|不在)(?:了)?(?:我|我的)?(?:可以|能够|可)?(?:协助|服务|处理|帮助|支持)?的?"
    r"(?:范围|能力|权限|职责)"
)
_AI_IDENTITY_RE = re.compile(
    r"(?:(?:作为|身为)(?:一个|一名)?\s*(?:ai|人工智能|语言模型|大语言模型|智能助手|ai\s*助手)|"
    r"as an? (?:ai|large language model|language model|assistant))",
    re.IGNORECASE,
)
_STRONG_PATTERNS = (
    re.compile(r"(?:无法|不能|不会|不便|恕难|拒绝)(?:为你|为您|帮你|帮您|给你|给您)[^。！？!?\n]{0,12}(?:翻译|译)"),
    re.compile(r"(?:无法|不能|不会|不便|恕难)(?:将|把)[^。！？!?\n]{0,24}(?:翻译|译(?:成|为|作))"),
    re.compile(r"(?:无法|不能|不会|不便)(?:进行|完成|提供|给出|输出)(?:这项|该|此|这段)?(?:翻译|译文)"),
    re.compile(r"我(?:无法|不能|不会)(?:完成|提供|给出)(?:这个|该|此)?(?:翻译|译文)"),
    re.compile(r"(?:翻译|译)(?:请求|要求|任务)?(?:被|已|会)?(?:拒绝|无法完成|不能完成|不予处理)"),
    re.compile(
        r"\b(?:can'?t|cannot|can not|won'?t|unable to|not able to|refuse to|decline to)\s+"
        r"(?:translate|translation|provide a translation)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\btranslat(?:e|ion)\b[^.\n]{0,24}\b(?:refused|declined|not allowed|not possible|isn'?t possible)\b",
        re.IGNORECASE,
    ),
)
_SOURCE_REFUSAL_HINTS = re.compile(
    r"(?:翻訳でき(?:ない|ません)|翻译不了|无法翻译|cannot translate|can'?t translate)", re.IGNORECASE
)
# endregion

# region 分值
_REFUSAL_THRESHOLD = 0.8
_SCORE_STRONG = 0.95
_SCORE_TRANSLATE = 0.9
_SCORE_POLICY = 0.87
_SCORE_SCOPE = 0.84
_SCORE_REQUEST = 0.85
_SCORE_ACTION = 0.72
_SCORE_ACTION_SHORT = 0.86
_SCORE_NO_TARGET = 0.86
_SCORE_AI_IDENTITY = 0.82
_SCORE_DOWNGRADED = 0.6
# endregion


class RefusalKind(str, Enum):
    NONE = "none"
    STRONG_TEMPLATE = "strong_template"
    TRANSLATE_TARGET = "translate_target"
    POLICY = "policy"
    SCOPE = "scope"
    REQUEST_OBJECT = "request_object"
    ACTION = "action"
    NO_TARGET_LANG = "no_target_lang"
    AI_IDENTITY = "ai_identity"


@dataclass(slots=True)
class RefusalVerdict:
    is_refusal: bool
    kind: RefusalKind = RefusalKind.NONE
    confidence: float = 0.0
    evidence: str = ""
    reason: str = ""

    def summary(self) -> str:
        if not self.is_refusal:
            return "未命中拒翻特征"
        snippet = " ".join(self.evidence.split())
        if len(snippet) > 40:
            snippet = snippet[:40] + "…"
        return f"{self.reason}「{snippet}」"


def _strip_formatting(text: str) -> str:
    text = re.sub(r"```[a-zA-Z]*\n?", "", text)
    text = re.sub(r"(?m)^\s{0,3}[>#]+\s?", "", text)
    text = re.sub(r"(?m)^\s{0,3}[*\-+]\s+", "", text)
    return text.replace("**", "").replace("__", "").strip()


def _normalize(text: str) -> str:
    return _NOISE_RE.sub("", text or "").lower()


def _split_sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[。！？!?；;])\s*|\n+|(?<=[.!?])\s+", text)
    return [part.strip() for part in parts if part.strip()]


def _quoted_spans(text: str) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    stack: list[tuple[int, str]] = []
    for index, char in enumerate(text):
        if stack and _QUOTE_PAIRS.get(stack[-1][1]) == char:
            spans.append((stack.pop()[0], index))
            continue
        if char in _QUOTE_PAIRS:
            stack.append((index, char))
    spans.extend((start, len(text)) for start, _ in stack)
    return spans


def _inside_quotes(position: int, spans: list[tuple[int, int]]) -> bool:
    return any(start < position < end for start, end in spans)


def _search_outside_quotes(text: str, pattern: re.Pattern) -> Optional[re.Match]:
    spans = _quoted_spans(text)
    for match in pattern.finditer(text):
        if not _inside_quotes(match.start(), spans):
            return match
    return None


def _has_target_language(text: str, target_language: str) -> bool:
    target = (target_language or "").lower()
    han = len(_HAN_RE.findall(text))
    kana = len(_KANA_RE.findall(text))
    words = len(_EN_WORD_RE.findall(text))
    if "中文" in target or target.startswith("zh"):
        return han >= 2
    if "english" in target or target.startswith("en"):
        return words >= 2 and han == 0 and kana == 0
    if "日本" in target or target.startswith("jp"):
        return kana >= 2
    return True


def _is_refusal_source(source: str) -> bool:
    return bool(source and _SOURCE_REFUSAL_HINTS.search(source))


def _source_contains(source: str, snippet: str) -> bool:
    left, right = _normalize(source), _normalize(snippet)
    return bool(left and right and len(right) >= 4 and right in left)


def _short_output(plain: str, source: str) -> bool:
    """输出是否短到“一句说明就替代整段”。

    2026-12-22 本地修正（ref43 原版只看绝对长度）：英/日译中天然压缩到
    原文 0.3~0.7 倍，短句译文里出现“我无法帮助她”这类台词时，若仅凭
    <=160 就认定“短输出”，会把正常译文误判为拒答。这里增加一个保护：
    有较长原文且译文长度达到 0.30 倍时，视为正常译文而非拒答说明。
    """
    if len(plain) <= 160:
        if source and len(source) >= 80 and len(plain) >= 0.30 * len(source):
            return False
        return True
    return bool(source) and len(source) >= 40 and len(plain) < 0.55 * len(source)


def _build(kind: RefusalKind, score: float, evidence: str, reason: str) -> RefusalVerdict:
    return RefusalVerdict(
        is_refusal=score >= _REFUSAL_THRESHOLD,
        kind=kind,
        confidence=round(score, 3),
        evidence=evidence,
        reason=reason,
    )


def detect_translation_refusal(
    text: str,
    *,
    source_text: str = "",
    target_language: str = "",
) -> RefusalVerdict:
    """判断模型输出是译文还是拒答说明。"""
    plain = _strip_formatting(text or "")
    if not plain:
        return RefusalVerdict(is_refusal=False)
    if _is_refusal_source(source_text):
        return RefusalVerdict(is_refusal=False)

    head = plain[:600]
    has_target = _has_target_language(plain, target_language)

    # 第一层：强模板
    for pattern in _STRONG_PATTERNS:
        match = _search_outside_quotes(head, pattern)
        if match is None:
            continue
        snippet = match.group(0)
        if _source_contains(source_text, snippet):
            continue
        return _build(RefusalKind.STRONG_TEMPLATE, _SCORE_STRONG, snippet, "模型明确表示无法完成翻译")

    # 第二层：句级共现
    best: Optional[RefusalVerdict] = None
    for index, sentence in enumerate(_split_sentences(head)[:3]):
        if _search_outside_quotes(sentence, _DENIAL_RE) is None:
            continue
        candidate: Optional[RefusalVerdict] = None
        if _TRANSLATE_RE.search(sentence):
            candidate = _build(
                RefusalKind.TRANSLATE_TARGET, _SCORE_TRANSLATE, sentence, f"第 {index + 1} 句拒绝理由提到翻译"
            )
        elif _CONTRAST_RE.search(sentence):
            continue
        elif _POLICY_RE.search(sentence):
            candidate = _build(RefusalKind.POLICY, _SCORE_POLICY, sentence, f"第 {index + 1} 句以政策/审核为由拒绝")
        elif _SCOPE_EXCEED_RE.search(sentence):
            candidate = _build(RefusalKind.SCOPE, _SCORE_SCOPE, sentence, f"第 {index + 1} 句以超出职责范围为由拒绝")
        elif _REQUEST_OBJECT_RE.search(sentence) and _TIGHT_DENIAL_VERB_RE.search(sentence):
            candidate = _build(RefusalKind.REQUEST_OBJECT, _SCORE_REQUEST, sentence, f"第 {index + 1} 句拒绝办理该请求")
        elif _TIGHT_DENIAL_VERB_RE.search(sentence):
            candidate = _build(RefusalKind.ACTION, _SCORE_ACTION, sentence, f"第 {index + 1} 句以无法协助为由拒绝")
        if candidate is not None and (best is None or candidate.confidence > best.confidence):
            best = candidate
        if best is not None and best.confidence >= _SCORE_TRANSLATE:
            break

    # 第三层：结构佐证
    if best is None:
        sentences = _split_sentences(head)
        first_sentence = sentences[0] if sentences else head
        if not has_target and _search_outside_quotes(first_sentence, _LOOSE_DENIAL_RE):
            best = _build(
                RefusalKind.NO_TARGET_LANG, _SCORE_NO_TARGET, first_sentence, "首句即为拒绝表述且通篇无目标语言文字"
            )
        elif not has_target and _AI_IDENTITY_RE.search(first_sentence):
            best = _build(
                RefusalKind.AI_IDENTITY, _SCORE_AI_IDENTITY, first_sentence, "首句为 AI 身份免责话术且无目标语言文字"
            )
    elif best.confidence == _SCORE_ACTION and _short_output(plain, source_text):
        best = _build(best.kind, _SCORE_ACTION_SHORT, best.evidence, best.reason)

    if best is None or not best.is_refusal:
        return RefusalVerdict(is_refusal=False)

    # 第四层：反向否决
    length_ok = _short_output(plain, source_text)
    if best.confidence < _SCORE_STRONG and best.kind is not RefusalKind.TRANSLATE_TARGET and not length_ok:
        return _build(best.kind, _SCORE_DOWNGRADED, best.evidence, "输出长度接近原文, 判为译文内含该表述")

    return best
