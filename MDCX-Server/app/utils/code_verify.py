"""番号反向校验与等价比较工具（防抓错片串号入库）。

来源：
- ``same_code``：移植 JavLibrarian 的 `_same_code`（忽略大小写、分隔符与前导零的强等价比较）。
- ``is_consistent_code``：2026-12-12 参考库同步，移植 ref206-JAVscraper
  ``av_scraper/code_match.py`` 的「三级判定 + 双向包含 + 边界校验」。解决的是
  「同一部片被判成不一致」的误报，例如 ``heydouga-4030-2090`` vs ``4030-2090``、
  ``ABP-123-C`` vs ``ABP-123``、``300MIUM-1437`` vs ``MIUM-1437``；
  同类问题见 ref141-javinizer-go #816 / #824（同一批修复同时收紧「源返回别的片」）。

用途：
- 刮削拿到元数据后，用返回的番号（或标题中解析出的番号）与目标番号做反向比对。
- 若不一致，说明刮削源返回了错误/无关影片，应拒绝入库或降级，避免串号。

判定顺序（``is_consistent_code``，从强到弱）：
0. 旧口径 ``same_code`` 先过 —— 这是**关键安全性质**：新判定 ⊇ 旧判定，
   升级只会放宽、不会收窄，存量调用方（javdb 搜索卡片命中）不会因升级丢结果；
1. 归一化直比：两边都按 ``number.normalize_number`` 归一后（去分隔符/空白）逐字相等；
2. 提取器（可选）：两边都能被 ``extract_number`` 识别且标准形式相同时判一致。
   识别结果**不一致时不直接否决**，继续往下走 —— 提取器对怪写法会失效，
   一旦让它能否决就会误杀（ref206 原实现只在前两级做过快速路径，
   这里改为「只加不删」）；
3. 双向包含 + 边界校验：短的一方作为「完整番号」出现在长的一方里，且拼接处不越界。

边界规则（在归一化后的串上执行，取自 ref206 ``code_match.py``）：
- needle 以字母开头 → 前一字符不能是字母（``AB123`` 不命中 ``XAB123``）；
- needle 以数字结尾 → 后一字符不能是数字（``4030-2090`` 不命中 ``…-20901``）。

提供：
- normalize_code：标准归一化（复用 number.normalize_number）
- same_code：强等价比较（IPVR-256 == ipvr_0256）
- is_consistent_code：三级一致判定（见上）
- reverse_code_check：反向校验入口，返回 (is_match, normalized_expected, normalized_got)
"""
from __future__ import annotations

import logging
import re
from typing import Optional, Union

logger = logging.getLogger(__name__)

__all__ = [
    "normalize_code",
    "same_code",
    "is_consistent_code",
    "reverse_code_check",
]

#: 比较用归一化要折叠的字符：分隔符与各类空白。
_SEPARATORS_RE = re.compile(r"[\s\-_]+")


def normalize_code(code: str) -> str:
    """标准归一化番号：大写、统一分隔符、清理 FC2 前缀。"""
    from app.scraper.number import normalize_number

    return normalize_number(code or "")


def _strong_norm(code: Optional[str]) -> str:
    """JavLibrarian 强归一化：字母-数字，数字去前导零。

    'IPVR-256' / 'ipvr_0256' / 'IPVR0256' 全部归一为 'IPVR-256'。
    """
    code = (code or "").strip()
    m = re.match(r"^([A-Za-z]+)[-_]?0*(\d+)$", code)
    if m:
        return f"{m.group(1).upper()}-{int(m.group(2))}"
    return code.upper()


def same_code(a: str, b: str) -> bool:
    """强等价比较：忽略大小写、分隔符、前导零。

    >>> same_code("IPVR-256", "ipvr_0256")
    True
    >>> same_code("ABP-123", "ABP-124")
    False
    """
    return _strong_norm(a) == _strong_norm(b)


def _comparison_norm(code: str) -> str:
    """比较用归一化：大写 → 折叠 FC2 变体 → 去掉分隔符与空白。

    ``ABP-123`` / ``abp_123`` / ``ABP 123`` 都变成 ``ABP123``；
    ``FC2PPV-1234567`` / ``fc2-ppv-1234567`` 都变成 ``FC21234567``。
    """
    s = (code or "").upper()
    # 先折叠 FC2 变体（此时还带分隔符，两种写法都要认），再统一去分隔符。
    s = s.replace("FC2PPV", "FC2").replace("FC2-PPV", "FC2")
    return _SEPARATORS_RE.sub("", s)


def _contains_with_boundary(needle: str, haystack: str) -> bool:
    """needle 是否作为「完整番号」出现在 haystack 里（两者都已归一化）。

    边界规则见模块 docstring。找不到、或任一边界不过 → False。
    额外护栏（本项目新增）：needle 必须含数字且长度 ≥ 3，避免纯字母串
    （如 ``AB``）或极短串在长串里乱命中。
    """
    if not needle or not haystack or len(needle) > len(haystack):
        return False
    if len(needle) < 3 or not any(ch.isdigit() for ch in needle):
        return False

    idx = haystack.find(needle)
    while idx != -1:
        left_ok = True
        if needle[0].isalpha() and idx > 0:
            if haystack[idx - 1].isalpha():
                left_ok = False

        right_ok = True
        end = idx + len(needle)
        if needle[-1].isdigit() and end < len(haystack):
            if haystack[end].isdigit():
                right_ok = False

        if left_ok and right_ok:
            return True
        idx = haystack.find(needle, idx + 1)
    return False


def is_consistent_code(
    expected: str,
    got: Optional[str],
    *,
    use_extractor: bool = True,
) -> bool:
    """综合判断两个番号是不是「同一部片」（四级，见模块 docstring）。

    Args:
        expected: 目标番号（文件名/请求的番号）
        got: 刮削源返回的番号
        use_extractor: 是否允许用 ``number.extract_number`` 做第 2 级加分
            （关闭后行为只剩归一化比较 + 双向包含，便于单测与排障）

    任一边为空 → False。本函数**只放宽不收窄**：凡是 ``same_code`` 为真的
    输入一定为真，因此可安全替换旧的单级比较。
    """
    if not expected or not got:
        return False

    # 0) 旧口径：强等价（保证「新判定 ⊇ 旧判定」）
    if same_code(expected, got):
        return True

    t_norm = _comparison_norm(normalize_code(expected))
    g_norm = _comparison_norm(normalize_code(got))

    # 1) 归一化直比（去分隔符/空白后逐字相等）
    if t_norm and t_norm == g_norm:
        return True

    # 2) 提取器：仅当两边都识别得出「相同标准形式」时加分；
    #    识别结果不一致时继续往下走，不让提取器噪声造成误杀。
    if use_extractor and t_norm and g_norm:
        try:
            from app.scraper.number import extract_number

            t_res = extract_number(expected)
            g_res = extract_number(got)
            t_num = getattr(t_res, "number", "") if t_res is not None else ""
            g_num = getattr(g_res, "number", "") if g_res is not None else ""
            if t_num and g_num and _comparison_norm(t_num) == _comparison_norm(g_num):
                return True
        except Exception:  # noqa: BLE001 - 提取器只是加分项，不能被它拖垮
            logger.debug("is_consistent_code: extract_number 降级失败", exc_info=True)

    # 3) 双向包含 + 边界校验（「一致」是对称关系，两个方向都查）
    return _contains_with_boundary(t_norm, g_norm) or _contains_with_boundary(
        g_norm, t_norm
    )


def reverse_code_check(expected: str, got: Optional[str]) -> tuple[bool, str, str]:
    """反向校验：刮削返回的番号 got 是否与目标 expected 一致。

    Args:
        expected: 目标番号（文件名/请求的番号）
        got: 刮削源返回的番号（可为空）

    Returns:
        (is_match, normalized_expected, normalized_got)
        - is_match=True：一致，可入库
        - got 为空：返回 (False, norm_e, "")，调用方可选择放行或拒绝
    """
    norm_e = normalize_code(expected)
    if not got:
        return False, norm_e, ""
    norm_g = normalize_code(got)
    return is_consistent_code(expected, got), norm_e, norm_g


if __name__ == "__main__":
    # 旧口径（保持不动）
    assert same_code("IPVR-256", "ipvr_0256") is True
    assert same_code("ABP-123", "ABP-124") is False
    assert same_code("SDDE-611", "SDDE611") is True

    # 新：常规写法
    assert is_consistent_code("SSIS-001", "ssis001") is True
    assert is_consistent_code("SSIS-001", "SSIS-002") is False
    # 新：双向包含 + 边界
    assert is_consistent_code("4030-2090", "heydouga-4030-2090") is True
    assert is_consistent_code("heydouga-4030-2090", "4030-2090") is True
    assert is_consistent_code("300MIUM-1437", "MIUM-1437") is True
    assert is_consistent_code("AB123", "XAB123") is False
    assert is_consistent_code("SSIS-001", "SSIS-0010") is False
    # 新：后缀/前缀变体
    assert is_consistent_code("SSIS-001", "SSIS-001-C") is True
    assert is_consistent_code("FC2PPV-1234567", "FC2-1234567") is True
    # 新：空值
    assert is_consistent_code("SSIS-001", "") is False

    ok, e, g = reverse_code_check("SDDE-611", "SDDE-611")
    assert ok and e == "SDDE-611" and g == "SDDE-611"
    ok, _, _ = reverse_code_check("SDDE-611", "SDDE-999")
    assert ok is False
    ok, _, _ = reverse_code_check("SDDE-611", "")
    assert ok is False
    print("code_verify OK")
