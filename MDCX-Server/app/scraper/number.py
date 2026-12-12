"""
番号识别模块 - 迁移自 MDCX

v3.0 增强：
- 全角→半角归一化（unicode normalization）
- 后缀扩展支持 CHS/CHT/CH（中字多字符后缀）
- 分集/版本后缀剥离（-A/-B/-1/-v2/-r1）
- 方括号中字标记扫描（[中字]/[中文]/[CH]）
"""

import os
import re
import unicodedata
from dataclasses import dataclass
from enum import Enum
from typing import Optional


class NumberType(str, Enum):
    """番号类型"""
    JAV = "jav"              # 标准 JAV: ABC-123
    FC2 = "fc2"              # FC2: FC2-123456
    UNCENSORED = "uncensored"  # 无码: HEYZO-1234, 111111-111
    AMATEUR = "amateur"       # 素人: 259luxu-1456
    WESTERN = "western"       # 欧美: EvilAngel.20.01.01
    MYWIFE = "mywife"         # Mywife No.1111
    PORNHUB = "pornhub"       # Pornhub viewkey: 6a488932e1d19
    # 🔴 2026-10-04 新增：国产 / 里番 此前完全没有类型，
    # 导致 MD-0263（麻豆）、PACOPACOMAMA-123456 一律被判成 JAV，
    # 进而在 chinese 模块里根本不会被 chinese 源接手（源按 module 隔离）。
    CHINESE = "chinese"       # 国产: MD-0263 / MDCM-0006 / OM-001
    ANIME = "anime"           # 里番: ANI-2024-001 / SEFI-039 / 1LDK+
    UNKNOWN = "unknown"


@dataclass
class NumberResult:
    """番号识别结果"""
    number: str                    # 标准化后的番号（已去除 C/U/UC 后缀）
    original: str                  # 原始输入
    number_type: NumberType        # 番号类型
    prefix: Optional[str] = None   # 前缀（如 FC2, HEYZO）
    confidence: float = 1.0        # 置信度
    is_chinese: Optional[bool] = None   # 是否中文字幕（从 -C 后缀推断）
    is_mosaic: Optional[bool] = None    # 是否有码（从 -U 后缀推断，False=无码）
    # 🔴 2026-10-22 新增：高清无码（-LTX 后缀，新技术去码，画质高于普通 -U 破解版）
    #   与 is_mosaic=False 并存：LTX 既算无码（is_mosaic=False），又单独标记为高清无码。
    is_hd_uncensored: Optional[bool] = None
    formatted: str = ""            # 标准刮削格式：爬虫可直接使用的格式
                                   # JAV: ABC-123, FC2: FC2-4786921,
                                   # HEYZO: 0407, 麻豆: MD0263,
                                   # Pornhub: viewkey, 欧美: site.yy.mm.dd


# ============================================
# 正则表达式库
# ============================================

# 标准 JAV 番号: ABC-123, ABC-123Z
JAV_PATTERN = re.compile(r"[A-Z]{2,}-\d{2,}[Z]?", re.IGNORECASE)

# 素人番号: 259luxu-1456, SIRO-1234
# 🔴 2026-10-05 修正：原式 `\d{2,}[A-Z]{2,}-\d{2,}[A-Z]?` 强制要求
# 「数字段-字母段-数字段」三段齐全且必须有横杠，于是两种极常见写法会丢掉
# 前导数字、退化��普通 JAV 番号（实测服务器）：
#   200GANA3414.mp4     -> GANA-3414  (JAV)   丢了 200
#   200GANA-3414-C.mp4  -> GANA-3414  (JAV)   丢了 200，且被 -C 后缀带偏
# 而送源站搜 "GANA-3414" 搜不到/搜错（实测刮到另一部片，演员都对不上），
# 这正是「素人番号不带数字就刮不出来」的根因。
# 现在：数字段与字母段之间的分隔符改为**可选**。
# ⚠️ 尾号只允许**已知的版本/中字标记**（C/U/CU/UC/CHS/CHT/CH/LTX）：
#   早先写成 `(?:-[A-Z])?` 会把画质/版本标记当成尾号吞掉 ——
#   实测 `200GANA-3414-HD` 被截成 `200GANA-3414-H`（HD 只剩 H）。
#   这些后缀随后由 `_apply_suffix`→`parse_suffix_full` 解析出中字/无码/高清无码标记。
# 🔴 2026-10-22：补 LTX（高清无码）。`200GANA-3414-LTX` 现在能正确识别，
#   尾号不再把 LTX 当成未知字母吞掉。
# 🔴 2026-10-23 QA 修复：后缀段由 `?`（至多一个）改为 `*`（可多个）。
#   原写法只吃一层后缀 ⇒ `200GANA-3414-C-LTX` 匹配成 `200GANA-3414-C`，
#   后面的 `-LTX` 被丢在匹配之外 ⇒ 高清无码标记丢失（QA 实测 hd=None）。
AMATEUR_PATTERN = re.compile(
    r"\d{2,}[A-Z]{2,}-?\d{2,}(?:-(?:CU|UC|CHS|CHT|CH|LTX|C|U))*",
    re.IGNORECASE,
)


def _normalize_amateur(token: str) -> str:
    """把素人番号归一化成 `数字段-字母段-数字段`，并剥离尾号后缀。

    站点/库里的标准写法都带横杠（`200GANA-3414`），而文件名常见
    `200GANA3414`（无横杠）。不补横杠就会以错误番号去搜源站。
    尾号后缀（`-C` 中字 / `-U` 无码 / `-LTX` 高清无码）由 `_apply_suffix`→
    `parse_suffix_full` 负责剥离，这里必须先摘掉它，否则会把后缀误当成尾号数字段。
    """
    t = token.strip().upper()
    # 先摘掉尾部的 -C / -U / -CU / -CHS / -LTX 等版本后缀（与 AMATEUR_PATTERN 保持一致）
    # 🔴 2026-10-23 QA 修复：改**循环剥离**。AMATEUR_PATTERN 已允许多个后缀段
    #   （`-C-LTX`），而这里只剥一层 ⇒ `200GANA-3414-C-LTX` 剩 `200GANA-3414-C`，
    #   fullmatch 失败后原样返回，番号带着 `-C` 去搜源站。
    while True:
        new_t = re.sub(r"-(?:CU|UC|CHS|CHT|CH|LTX|C|U)$", "", t)
        if new_t == t:
            break
        t = new_t
    # 数字段与字母段之间补横杠；字母段与数字段之间若缺也补上
    m = re.fullmatch(r"(\d{2,})([A-Z]{2,})-?(\d{2,})", t)
    if m:
        return f"{m.group(1)}{m.group(2)}-{m.group(3)}"
    return t

# FC2 番号: FC2-123456, FC2PPV-123456
# 🔴 2026-10-04 修正：原式 `(?:PPV[-_])?` 的分隔符挂在 PPV **之后**，
# 于是 `fc2ppv1234567`（PPV 后直接跟数字、无分隔符）匹配不上 ——
# 而这恰恰是站点/文件名里最常见的紧凑写法。实测原式对 fc2ppv1234567 返回 None。
# 现在 PPV 自身也允许可选分隔符，覆盖
#   FC2-1234567 / FC2_1234567 / FC2PPV-1234567 / fc2ppv1234567 / FC2PPV1234567
# FC2/HEYZO 的番号与数字之间允许的分隔符。
# 🔴 2026-10-19：原式只认 [-_]，实测漏两类**真实存在**的写法：
#     "FC2 PPV 1084614 【生中出し】…"（空格分隔）
#         → 落到 JAV 模式被截成 PPV-1084614，FC2 前缀丢失、类型判成 jav
#     "(FC2)(424646)芸能人レベルの容姿…" / "(Heyzo)(1009)…"（站点名+括号包裹）
#         → 完全匹配不上 → 提取为空
#   而 number.py:1138 的注释早就写明「FC2 判据必须最先跑…否则 FC2 前缀丢失」——
#   **注释描述的设计意图和正则实现对不上**，本次把实现补齐到注释的水准。
# 上限 {0,2} 是有界的：不会把 FC2 和远处不相关的数字连起来。
_FC2_SEP = r"[-_ .()]{0,2}"

FC2_PATTERN = re.compile(
    rf"FC2{_FC2_SEP}(?:PPV{_FC2_SEP})?\d{{5,}}", re.IGNORECASE
)


def extract_fc2_id(raw: str) -> Optional[str]:
    """从任意写法的 FC2 番号中提取纯数字 ID，失败返 None。

    🔴 2026-10-04 新增（消除 11 处重复且互不一致的手写实现）。

    历史 bug：`fc2_enhanced.py` 写的是
        `code.upper().replace("FC2-PPV-","").replace("FC2-","").replace("FC2PPV","").strip()`
    清洗顺序把 `FC2PPV` 放在**最后** ⇒ 输入 `FC2PPV-1234567` 时，
    先删掉 `FC2-PPV-`（不匹配）与 `FC2-`（不匹配），最后删 `FC2PPV`
    留下一个**孤立的前导横杠** ⇒ 结果 `"-1234567"`，非纯数字
    ⇒ 拼进搜索 URL（`searchstr=-1234567`）必然搜不到任何东西。

    其余 10 处（fc2club / fc2_extended_detail×3 / md/*）末尾多了一步
    `.replace("-", "")` 才侥幸正确，但那是**巧合**不是设计：任何新增写法
    都会再次分叉。这里以 FC2_PATTERN 为唯一真相源。
    """
    if not raw:
        return None
    text = str(raw).strip().upper()
    # 先剥离 FC2 前缀（含紧连写法 fc2ppv1234567），**再**提数字 ——
    # 🔴 不能直接对原文 `re.sub(r"\D", "", ...)`：那会把前缀里的
    #    "FC2" 中的 2 也留下（'FC2-1234567' → '21234567'，实测踩过）。
    stripped = re.sub(r"^FC2[-_]?(?:PPV[-_]?)?", "", text, flags=re.IGNORECASE)
    digits = re.sub(r"\D", "", stripped)
    # FC2 ID 是 5~7 位；位数过短/过长都不像 FC2（防把别的东西当 ID）
    return digits if 5 <= len(digits) <= 7 else None

# HEYZO: HEYZO-1234
# 🔴 2026-10-19：分隔符与 FC2 对齐（原式只认 [-_]）。
#    实测 "(Heyzo)(1009)ロリで巨乳なバスケ部マネージャー…" 匹配不上 → 提取为空。
#    ⚠️ 仍未覆盖："[thz.la]heyzo_lt_1380_full" —— HEYZO 与数字之间夹了站点自己的
#       `lt_` 标签，要支持得再加一条可选的站点 tag 分支，本次不做（无本地样本佐证必要性）。
HEYZO_PATTERN = re.compile(rf"HEYZO{_FC2_SEP}\d{{3,}}", re.IGNORECASE)

# 无码数字番号: 111111-111, 111111_111
UNCENSORED_DIGIT_PATTERN = re.compile(
    r"^(?P<head>\d{6})(?P<sep>[-_])(?P<tail>\d{2,4})$", re.IGNORECASE
)

# 无码带前缀: 1pondo_111111_111, 10musume-111111-01
UNCENSORED_PREFIX_PATTERN = re.compile(
    r"^(?P<prefix>1pondo|1pon|10musume|caribbeancom|caribbeancompr|carib|pacopacomama|pacoma|paco)[-_ ]*"
    r"(?P<head>\d{6})(?P<sep>[-_])(?P<tail>\d{2,4})$",
    re.IGNORECASE,
)

# Mywife: Mywife No.1111
MYWIFE_PATTERN = re.compile(r"MYWIFE[-_ ]?NO\.?\s*(\d+)", re.IGNORECASE)

# 欧美站点: EvilAngel.20.01.01 或 bb.16.07.13
WESTERN_PATTERN = re.compile(
    r"([A-Za-z][A-Za-z]+)\.(\d{2})\.(\d{2})\.(\d{2})",
    re.IGNORECASE
)

# HEYDOUGA 三段式: HEYDOUGA-4030-123 或 HEY-4030-123
HEYDOUGA_PATTERN = re.compile(
    r"(?:HEYDOUGA|HEY)[-_](\d{4})[-_]0?(\d{3,5})",
    re.IGNORECASE,
)

# GETCHU: GETCHU-12345
GETCHU_PATTERN = re.compile(r"GETCHU[-_]?(\d+)", re.IGNORECASE)

# GYUTTO: GYUTTO-12345
GYUTTO_PATTERN = re.compile(r"GYUTTO[-_]?(\d+)", re.IGNORECASE)

# 东热: RED012 / RED0123 / SKY012 / SKY0123 / EX0012 (无横线,3字母+3~4数字)
# 比 JavSP 原始正则扩展支持 4 位数字(兼容 RED-0123 这种新格式)
TOKYO_HOT_PATTERN = re.compile(r"(RED[01]\d{2,3}|SKY[0-3]\d{2,3}|EX00[01]\d)", re.IGNORECASE)

# R18: R18-123
R18_PATTERN = re.compile(r"R18[-_]?(\d{2,5})", re.IGNORECASE)

# T28/T38: T28-557 / T38-123 (已在 UNCENSORED_PREFIXES,但提取正则缺失)
T28_PATTERN = re.compile(r"(T[23]8[-_]\d{3,4})", re.IGNORECASE)

# IBW 带z: IBW-123z
IBW_PATTERN = re.compile(r"(IBW)[-_](\d{2,5}z)", re.IGNORECASE)

# ============================================
# mdcx 借鉴正则补全（P7.4）— 特殊番号格式
# 来源:mdcx number.py:150-296
# ============================================

# CW3D2DBD-11:无码 3D 番号(mdcx:189)
CW3D2DBD_PATTERN = re.compile(r"CW3D2D?BD-?\d{2,}", re.IGNORECASE)

# MMR-AK089sp:素人字母组合番号(mdcx:193)
MMR_PATTERN = re.compile(r"MMR-?[A-Z]{2,}-?\d+[A-Z]*", re.IGNORECASE)

# MD-0165-1:带分集的 MD 番号(mdcx:197-201,排除 MDVR)
MD_PATTERN = re.compile(r"(?:^|[^A-Z])(MD[A-Z-]*\d{4,}(-\d)?)", re.IGNORECASE)

# XXX-AV-11111 / MKY-A-11111(mdcx:209-213)
XXX_AV_PATTERN = re.compile(r"XXX-AV-\d{4,}", re.IGNORECASE)
MKY_PATTERN = re.compile(r"MKY-[A-Z]+-\d{3,}", re.IGNORECASE)

# H4610-ki111111 / C0930-ki221218 / H0930-ori1665(mdcx:233-234)
H4610_PATTERN = re.compile(r"(H4610|C0930|H0930)-[A-Z]+\d{4,}", re.IGNORECASE)

# KIN8-111 / KIN8TENGOKU-111(mdcx:238)
KIN8_PATTERN = re.compile(r"KIN8(TENGOKU)?-?\d{3,}", re.IGNORECASE)

# S2MBD-002 / MCB3DBD-33(mdcx:241-245)
S2MBD_PATTERN = re.compile(r"S2M[BD]*-\d{3,}", re.IGNORECASE)
MCB3DBD_PATTERN = re.compile(r"MCB3D[BD]*-\d{2,}", re.IGNORECASE)

# TH101-140-112594(mdcx:250,TMA 片商特殊番号)
TH101_PATTERN = re.compile(r"TH101-\d{3,}-\d{5,}", re.IGNORECASE)

# 前导零修正:ssni00644 → ssni-644(mdcx:253)
LEADING_ZERO_PATTERN = re.compile(r"([A-Z]{2,})00(\d{3})", re.IGNORECASE)


def _normalize_padded_catalog_digits(digits: str) -> str:
    """FANZA/DMM content-ID 的 5 位补零数字段归一为正式番号（至少 3 位）。

    FANZA 的 content_id 形如 ``sone00035``（片商字母 + 5 位数字，前两位是补零），
    对应正式番号 ``SONE-035``；``ipvr00256`` → ``IPVR-256``。

    🔴 2026-11-06 实测缺陷：不做归一的话，同一目录下
      ``sone00035.mp4``       -> SONE-00035（_classify_token ⑨ 提前返回）
      ``sone00035.chs.srt``   -> SONE-035  （走到 1693 行 LEADING_ZERO_PATTERN）
    同一部片被拆成两个番号 ⇒ 查重、刮削、字幕配对全部错。

    只处理 ``00NNN``（5 位且前两位为 0）这一确定性形态，判据与
    :data:`LEADING_ZERO_PATTERN` 完全一致；``ABC-1234``、
    ``FC2-1234567``、``300MIUM-1437`` 等真实长番号不受影响。
    """
    if len(digits) == 5 and digits.startswith("00") and digits.isdigit():
        return str(int(digits)).zfill(3)
    return digits


def _normalize_padded_catalog_number(number: str) -> str:
    """把 ``PREFIX-00NNN`` / ``PREFIX00NNN`` 形态的 FANZA content-ID 归一。

    供 ``_apply_suffix``（extract_number 的公共出口）与 ``normalize_number``
    共用，保证「从文件名提取」和「标准化已有番号」两条路径结果一致。
    """
    m = re.fullmatch(r"([A-Za-z]{2,})-?(\d{5})([A-Za-z]?)", number)
    if m and m.group(2).startswith("00"):
        return (f"{m.group(1).upper()}-"
                f"{_normalize_padded_catalog_digits(m.group(2))}"
                f"{m.group(3).upper()}")
    return number


# h_173mega05:FANZA CDN 番号(mdcx:276)
H_FANZA_PATTERN = re.compile(r"H_\d{3,}([A-Z]{2,})(\d{2,})", re.IGNORECASE)

# 无码车牌前缀列表（来自 Hazard804 MDCX，约 40 个前缀）
UNCENSORED_PREFIXES = [
    "BT-", "CT-", "EMP-", "CCDV-", "CWP-", "CWPBD-", "DSAM-", "DRC-",
    "DRG-", "GACHI-", "GACHIG-", "heydouga", "JAV-", "LAF-", "LAFBD-", "HEYZO-",
    "FC2-", "KTG-", "KP-", "KG-", "LLDV-", "MCDV-", "MKD-", "MKBD-",
    "MMDV-", "NIP-", "PB-", "PT-", "QE-", "RED-", "RHJ-", "S2M-",
    "SKY-", "SKYHD-", "SMD-", "SSDV-", "SSKP-", "TRG-", "TS-",
    "xxx-av-", "YKB-", "bird", "bouga",
    "N-", "KT-", "GANA-", "SIRO-", "ARA-", "LULU-",
    "MIUM-", "MAAN-", "JUFD-", "T28-", "T-28-", "HEZ-",
    # 🔴 2026-10-04 补：G:\TEST\无码 实测样本 [CZ-012]（八潮会/TMA 系）
    #    形如 JAV（CZ=2字母+3数字）但实测归属 uncensored，
    #    旧代码靠 UNCENSORED_PREFIXES 判定，此处漏了 ⇒ 被判 jav ⇒ 无码源不接手。
    # 🔴 2026-10-20 移除 "SSNI-"/"MIAA-"/"PPPE-"（S1/MOODYZ/Oppai，日本有码大厂）：
    #    2026-10-19 已把这 3 个从 UNCENSORED_SHORT_STUDIOS 移除并留了证据，
    #    但本表漏改 ⇒ is_uncensored() 仍返回 True ⇒ infer_module 的 unknown
    #    兜底把 MIAA-291 / SSNI-866 路由到 uncensored 模块（实测），
    #    有码源永不接手。两张表必须同进同退——判定漂移比漏收更糟。
    # ⚠️ 同时去掉重复的 "SIRO-"（242 行已有一个）。
    "CZ-", "CRB-", "ATID-", "SIRO-", "MUKC-",
    "GOGO-", "MMMK-", "MIMK-",
    # 🔴 2026-10-18 补：SMBD- / DRGBD- / SMDV-（参考库 ref114-amane commit
    #    b7404bc5 / e4bef99b 同日两笔：SMBD/GACHIG 与東京熱 k 系、DRGBD/SMDV）。
    #    实测漏收后果：DRGBD-045 / SMDV-028 / SMBD-005 被 JAV_PATTERN 吞成 JAV
    #    ⇒ 走有码源、无码源不接手，必然刮不到。
    #    ⚠️ GACHIG- 不在这里补：GACHIG-256 已由下方聚合站白名单规则命中
    #      （GACHIG? 分支），且表里的 "GACHI-" 覆盖不到 "GACHIG-256"
    #      （startswith("GACHI-") 为 False），单独加条目会与那条规则重复。
    "SMBD-", "DRGBD-", "SMDV-",
]

# 无码短片商号（2~4 字母 + 3 位数字，形态与 JAV 完全同形，只能靠白名单区分）
# 来源：G:\TEST\无码 真实样本（15 个文件：倉本真理/児島奈央）。
# 🔴 2026-10-19 复核结论 —— 样本实际只支持 3 项：
#      gachi549/gachig116(GACHI/GACHIG) · 031811-647/062511-734(CRB) ·
#      HEYZO-0407/0410(HEYZO) · CZ-012(CZ) · HEYDOUGA-4169-024
#    ⇒ 本表中只有 "CZ" / "CRB" / "HEYZO" 有本地实测背书。
# 🔴 2026-10-19 移除 "SSNI"（S1 NO.1 STYLE，日本有码大厂，全目录无样本）与
#    "MIAA"（MOODYZ）/ "PPPE"（Oppai，同属日本有码）：
#    留着会让这些片走无码源、永远刮不到（实测 MIAA-291 原判 UNCENSORED）。
# ⚠️ 证据缺口（需用户按自己片库复核，我先不动）："ATID"(Attackers 像有码)、
#    "SIRO"/"LUXU"(素人，SOD 无码臂，判无码大概率对)、"MUKC"(無垢)、
#    "MIMK"/"GOGO"/"MMMK"/"T28"/"T38" —— 这 8 项目前**没有任何本地样本或
#    文档来源**，仅靠历史经验。若发现误判，按同样方式移除并在注释留证据。
UNCENSORED_SHORT_STUDIOS = (
    "CZ", "CRB", "ATID", "SIRO", "MUKC", "MIMK",
    "GOGO", "MMMK", "T28", "T38", "HEYZO", "LUXU",
)

# 长字母型无码片商（4~5 字母 + 3 位数字，形态同样与 JAV 完全同形）
# 来源：参考库 ref114-amane commit b7404bc5 / e4bef99b（2026-10-15 同日两笔）。
# 🔴 实测漏收后果：DRGBD-045 / SMDV-028 / SMBD-005 被 _classify_token 的
#    「⑧ 标准 JAV」分支吞成 JAV ⇒ 按有码源去刮、无码源不接手，必然刮不到。
#    只补 UNCENSORED_PREFIXES 不够——_classify_token 走的是 SHORT/LONG 白名单，
#    不读前缀表（这是两套并存判定的历史原因，见 is_uncensored 注释）。
# ⚠️ GACHIG 不在本表：GACHIG-256 已由 _classify_token 的 ③b 聚合站白名单命中。
UNCENSORED_LONG_STUDIOS = (
    "SMBD", "DRGBD", "SMDV",
)

# 无码聚合站独立番号片商（1pondo/pacopacomama 系 + SIRO/GACHI 等素人站）。
# 🔴 2026-10-20 从 _classify_token ③b 的**内联正则**抽成命名表：
#    旧实现只有 ③b 认这些片商，get_number_type 完全不认 ⇒
#    GACHIG-256 提取出 UNCENSORED 但 get_number_type 判 JAV（实测漂移）。
#    provider.py 按 get_number_type 选爬虫 ⇒ 聚合站片走错源。
# ⚠️ SIRO/LUXU 与 UNCENSORED_SHORT_STUDIOS 重叠（两条路径结论一致，无冲突）。
UNCENSORED_AGGREGATE_STUDIOS = (
    "PACOPACOMAMA", "PACOMA", "SIRO", "GACHI", "GACHIG", "GOCHI",
    "LUXU", "SIROSIMA", "H4610", "C0930", "H0930",
)

# 里番/同人动画片商号（SEFI-039 / KIN-001 …）。
# 🔴 2026-10-20 同上：从 _classify_token ③c 内联正则抽出，供 get_number_type 共用，
#    修 SEFI-039「提取=ANIME vs 类型=JAV」漂移。
# ⚠️ 与下方 ANIME_HINTS（目录名/社团名）是两回事：这里是**片商编号前缀**。
ANIME_STUDIOS = (
    "SEFI", "KIN", "BOMB", "CUCU", "ANIMATION", "HOTPOINT", "NUR",
)

#: ③b / ③c 的预编译形态（按长度降序，防止 PACOMA 抢先于 PACOPACOMAMA 匹配）
_AGGREGATE_STUDIO_RE = re.compile(
    r"(" + "|".join(sorted(UNCENSORED_AGGREGATE_STUDIOS, key=len, reverse=True))
    + r")[-_]?(\d{2,6})"
)
_ANIME_STUDIO_RE = re.compile(
    r"(" + "|".join(sorted(ANIME_STUDIOS, key=len, reverse=True))
    + r")[-_]?(\d{2,4})"
)


# ============================================
# 国产番号（2026-10-04 新增）
# ============================================
# 🔴 为什么要单独一套：国产番号全部形如 `XXX-NNNN`，**完全落在
# JAV_PATTERN `[A-Z]{2,}-\d{2,}` 的射程内**，于是：
#   MD-0263 / MDCM-0006 / OM-001 / PACOPACOMAMA-123456 / S-CRE-123
# 全部被判成 JAV ⇒ 进 chinese 模块时按 JAV 源去搜，必然刮不到。
# 国产的真实判据只有两条：**已知片商前缀** 或 **目录/文件名含中文片商名**。
#
# 🔴 2026-10-19 大清洗：原表里混进了 25 个**日本片商**前缀，后果是灾难性的——
#    infer_module() 按 NumberType 路由模块，而这些片被判 CHINESE ⇒ 走 chinese 模块，
#    日本有码/无码源**永不接手**，整厂片子刮不到。
#    实测证据（本地真机）：
#      · G:\TEST\国产 全目录只有 OM-001 / MD-0263 / MDCM-0006（麻豆系 + 偶蜜）；
#      · G:\TEST\有码\RARA\[2024-03-12][IPZZ-219]  ⇒ IPX 系属**有码**（IdeaPocket）；
#      · G:\TEST\无码 全目录无 SSNI ⇒ SSNI 也不该在无码表（已同步移除）；
#      · 国产源真实番号空间见 app/crawlers/chinese/aggregate.py:42-53 STUDIO_KEYWORDS
#        （麻豆/天美/果冻/精东/糖心/蜜桃/星空/SWAG/大象/爱豆），**无任何日本片商**。
#    已移除（均为日本片商，按厂牌归属各走其类）：
#      IPX/MIDV/ABP 系 IdeaPocket、MIAA(MOODYZ)、FSDSS(FALENO)、DLD/DLDSS、
#      ATID(Attackers)、SIRO/LUXU(素人)、CARIB(Caribbeancom)、GOGO/MIMK/MUKC、
#      SDJS/SDMM(SOD)、MIGD/CBZ/CACHET/MSZ/TRE/DOM/KISS/BCR/BOND/NHDT/NHDTA…
#    ⚠️ 只做「移除」不做「补齐」：STUDIO_KEYWORDS 里的 TM/GD/JD/TX/MT/XK/DX/AD
#       是 2 字母短前缀，与日本番号空间重叠面大，盲目补会引入新的误分类，
#       需按 G:\TEST\国产 的实测样本逐条验证后再加。
CHINESE_STUDIO_PREFIXES = (
    # 麻豆传媒系（实测样本：MD-0263 / MDCM-0006 / MDL-0009-1）
    "MDCM", "MDLM", "MDL", "MD",
    # 偶蜜国际（实测样本：OM-001）
    "OM",
)


def check_studio_whitelist_exclusivity() -> list[str]:
    """自检：三张片商白名单两两交集必须为空。

    2026-10-19 实测：原 CHINESE 表与 UNCENSORED_SHORT 表有 **7 个交集**
    （ATID/GOGO/LUXU/MIAA/MIMK/MUKC/SIRO），谁赢只取决于 _classify_token 里
    ⑦ 在 ⑧a 之前 —— 纯属运气，不是设计。交集非空时同一番号会被两张表争抢，
    后续任一侧改动都可能翻转判定。

    由测试调用（tests/test_number_parsing_2026-10-19.py），**不在 import 期 raise**：
    生产环境不应因为一张表的配置问题起不来。
    """
    problems: list[str] = []
    tables = {
        "CHINESE_STUDIO_PREFIXES": set(CHINESE_STUDIO_PREFIXES),
        "UNCENSORED_SHORT_STUDIOS": set(UNCENSORED_SHORT_STUDIOS),
        "UNCENSORED_LONG_STUDIOS": set(UNCENSORED_LONG_STUDIOS),
    }
    names = list(tables)
    for i in range(len(names)):
        for j in range(i + 1, len(names)):
            common = tables[names[i]] & tables[names[j]]
            if common:
                problems.append(
                    f"{names[i]} ∩ {names[j]} = {sorted(common)}"
                )
    return problems

# 国产番号：已知片商前缀 + 数字（允许 -1 分集后缀）
CHINESE_PATTERN = re.compile(
    r"\b(" + "|".join(sorted(CHINESE_STUDIO_PREFIXES, key=len, reverse=True))
    + r")[-_]?(\d{2,6})(?:[-_](\d{1,2}))?\b",
    re.IGNORECASE,
)

# 国产中文片商名（目录名/文件名里出现即判国产）。
# ⚠️ 与 is_chinese（中字标记）无关 —— 这里是「作品是国产片商出的」，
#    和「字幕是中文」是两件事，实测样本 `麻豆传媒映画.MD-0263…` 两者都成立。
CHINESE_STUDIO_HINTS = (
    "麻豆", "madou", "偶蜜", "番茄", "蜜桃", "糖心", "天美", "果冻",
    "精东", "爱豆", "大象", "黑丝", "白丝", "无码国产", "国产",
    "星辰", "sis001", "mey", "juyou", "magicbus", "mimk", "gogotv",
)


# ============================================
# 里番 / 动漫番号（2026-10-04 新增）
# ============================================
# 🔴 里番 = anime 模块（用户口径已确认，不是 uncensored/fc2）。
# 实测 G:\TEST\动漫 样本：
#   [SEFI-039] / [BOMB! CUTE! BOMB!]…[SEFI-039]   → 有 ANI-/片商号
#   [King Bee]1LDK＋J系… / [nur]社畜シンデレラ…    → **完全没有番号**
# 后者占了真实样本的绝大多数（无番号的同人作品/动画短片），
# 旧逻辑把它们判成 `unknown` conf=0.5 ⇒ 落进 unknown 桶，永不刮削。
ANIME_PATTERN = re.compile(r"\bANI[-_](\d{4})[-_](\d{2,3})\b", re.IGNORECASE)

# 动画/同人作品集前缀（这些前缀出现在标题里 ⇒ anime 模块）
# ⚠️ 全部来自 G:\TEST\动漫 **实测样本**的方括号社团名 + 常见同人社团，
#    不是拍脑袋列的。旧列表只认 anime/里番/アニメ 三个词，
#    实测样本里的 [King Bee] / [nur] / [BOMB! CUTE! BOMB!] / [GOLD BEAR] /
#    [AnimeFesta] 全部落进 unknown ⇒ 里番永远刮不到。
ANIME_HINTS = (
    "anime", "アニメ", "同人", "动画", "里番",
    # 实测社团名（G:\TEST\动漫）
    "king bee", "nur", "bOMB", "bomb!", "gold bear", "animefesta",
    # 常见同人社团/厂牌
    "baka mitai", "honki", "sanka", "circle", "studio", "works",
    "[rj]", "[dvd]", "[vcd]", "[bd]", "[h264]",
)


# ============================================
# PornHub viewkey 统一判据（单一真值来源）
# ============================================
# ⚠️ 修复过程中的实测结论（2026-10-03，两次诊断纠错，务必先读）：
#
# 【错误假设一】旧扫描器注释称「真实 PH viewkey 必定包含 g-z 范围的字母」——**这是错的**。
#   实测抓 pornhub.com 首页 + 3 个分类页，68 个真实 viewkey 样本：
#     必含 g-z = 0 个 (0.0%)，纯 a-f 十六进制 = 68 个 (100.0%)。
#   真实 viewkey 就是 13 位十六进制（6a488932e1d19 / 69ec001b86c55 …）。
#   照抄"必含 g-z"会把 100% 的真实数据判为非法。
#
# 【错误假设二】以为问题在"扫描端要 g-z、刮削端只吃 a-f"两端口径不一致——**这不是根因**。
#   真实根因是 `\b` 边界失效：PH 的 code 实际是**整段目录名**，形如
#     `_Channel__Anna_Cherry__…__6a488932e1d19_`
#   而 `_` 属于正则的 \w 字符类，于是 viewkey 前后都是"单词字符"，`\b` 永不成立。
#   实测：同一条目录名，`\b…\b` 匹配结果 = None；改用"非字母数字"边界 = 6a488932e1d19 ✅
#   ⇒ 扫描器对**所有**下划线/中文命名的目录（PH 实际主流命名）一律返回 None，
#     库里的 code 退化成整条目录名（实测 6/6 条），这也解释了为何补刮对不上号。
#
# 【正确判据】viewkey = 恰好 13 位 a-z0-9，边界为「非字母数字」或字符串首尾。
#   长度 13 是唯一可靠约束（实测 68/68 命中）；不再要求含 g-z。

_PH_VIEWKEY_LEN = 13
_PH_VIEWKEY_RE = re.compile(r"^[a-z0-9]{%d}$" % _PH_VIEWKEY_LEN)
# 边界用「非字母数字」而非 \b —— 下划线属于 \w，PH 目录名里 viewkey 前后必是下划线
_PH_IN_TEXT_RE = re.compile(
    r"(?:^|[^a-z0-9])(?:ph)?([a-z0-9]{%d})(?![a-z0-9])" % _PH_VIEWKEY_LEN,
    re.IGNORECASE,
)

# 🔴 2026-10-04 回归修复：本判据只看「长度 13 + a-z0-9」，会被恰好 13 位的
# **FC2 番号**误吞。实测 `fc2ppv1234567`（13 位）被判成 pornhub，
# 而它真实类型是 FC2 ⇒ FC2 模块的番号被路由到 PH 源，必然刮不到。
# 真实 PH viewkey 是十六进制串（含数字且字母只到 f 是常态，但不是硬约束），
# 而 `fc2`/`ppv` 这种**有意义的英文单词前缀**绝不可能出现在随机 viewkey 里。
# 故显式排除已知番号前缀，而不是靠"必须是十六进制"（那会误杀实测到的非十六进制 viewkey）。
_PH_VIEWKEY_DENY_PREFIXES = (
    "fc2", "fc2ppv", "ppv", "fc2club", "adult", "uncensored",
)


def is_valid_ph_viewkey(s: str) -> bool:
    """判断是否为 PornHub viewkey：恰好 13 位 a-z0-9，且不含已知番号前缀。

    这是全仓唯一判据，扫描器 / 爬虫 / 番号识别都必须调用本函数。

    ⚠️ 不要加"必含 g-z"之类附加条件——实测 68/68 真实 viewkey 都是纯 a-f 十六进制。
    长度 13 配合"非字母数字"边界已足够区分噪声；宽松匹配 + 失败后可重试
    远优于严格匹配 + 100% 漏判。

    ⚠️ 但必须排除 `fc2ppv1234567` 这类恰好 13 位的番号串（见上方 DENY 前缀），
    否则 FC2 番号会被误判成 PH viewkey。
    """
    if not s:
        return False
    t = s.strip().lower()
    if not _PH_VIEWKEY_RE.match(t):
        return False
    if t.startswith(_PH_VIEWKEY_DENY_PREFIXES):
        return False
    # 🔴 2026-10-12：必须含至少一个数字。实测频道名 `velvetcouplee`(13 个纯字母)
    #    被 _PH_IN_TEXT_RE 从文件名里误提成 viewkey ⇒ 该频道 45 个文件全部得到
    #    同一 code `phvelvetcouplee`，判重时第 1 个入库、其余 44 个被 existing_codes
    #    跳过 ⇒ PORNHUB 磁盘 822 / 库 764、重扫 added=0 的根因。
    #    真实 viewkey(十六进制/随机 base36)几乎必含数字；纯字母英文词不含数字，据此排除。
    if not any(ch.isdigit() for ch in t):
        return False
    return True


def normalize_ph_viewkey(code: str) -> Optional[str]:
    """从任意形态的 code / 文件名 / 目录名中提取裸 viewkey，失败返回 None。

    支持：``6a488932e1d19``、``ph6a488932e1d19``、``PH6A488932E1D19``，
    以及**内嵌在目录名中**的形态（PH 实际主流命名，下划线分隔）：
        ``_Channel__Anna__…__6a488932e1d19_`` → ``6a488932e1d19``

    ⚠️ 边界绝不能用 \\b：下划线属于 \\w，会导致 viewkey 前后无边界而永不匹配。
    """
    if not code:
        return None
    text = code.strip().lower()

    # 快路径：整串就是带/不带 ph 前缀的 13 位
    if len(text) == _PH_VIEWKEY_LEN + 2 and text.startswith("ph"):
        body = text[2:]
        if is_valid_ph_viewkey(body):
            return body
    if is_valid_ph_viewkey(text):
        return text

    # 退化：从任意字符串（目录名 / 文件名）中扫描内嵌的 13 位候选。
    # 一次匹配可能命中多个候选（如目录名里既有 ph 前缀形态又有裸形态），
    # 逐个验证直到找到合法项。
    for m in _PH_IN_TEXT_RE.finditer(text):
        cand = m.group(1)
        if is_valid_ph_viewkey(cand):
            return cand
    return None


def ph_viewkey_to_code(viewkey: str) -> str:
    """裸 viewkey → 落库 code。

    ⚠️ 历史包袱：库里现存 6/6 条 code 是**整段目录名**（扫描器正则失效导致），
    新旧两种形态并存。这里只保证"以后新扫的都带 ph 前缀"，
    旧数据的清洗需要单独一次性脚本，不在本函数职责内。

    🔴 2026-10-04 修复双前缀：旧实现无条件拼 ``ph``，调用方若已传入
    ``ph5a488932e1d19`` 这类带前缀的值，会产出 ``phph5a...`` 这种
    磁盘目录名和数据库对不上的 code。
    """
    v = viewkey.strip().lower()
    return v if v.startswith("ph") else f"ph{v}"


# ============================================
# 核心函数
# ============================================

# 素人前缀字典（来自 Hazard804 MDCX ManualConfig.SUREN_DIC）
# 键为前缀，值为数字前缀（如 259luxu 对应 259）
SUREN_DIC: dict[str, str] = {
    "SHN-": "116", "GANA": "200", "CUTE-": "229", "LUXU": "259",
    "ARA-": "261", "DCV-": "277", "EWDX": "299", "MAAN": "300",
    "MIUM": "300", "NTK-": "300", "KIRAY-": "314", "KJO-": "326",
    "NAMA-": "332", "KNB-": "336", "SIMM-": "345", "NTR-": "348",
    "JAC-": "390", "INST": "413", "SRYA": "417", "SUKE-": "428",
    "MFC-": "435", "HHH-": "451", "TEN-": "459", "MLA-": "476",
    "SGK-": "483", "GCB-": "485", "SEI-": "502", "STCV": "529",
    "MY-": "292", "ICHK": "368",
}


def is_suren(number: str) -> bool:
    """
    判断是否为素人番号

    素人番号特征：
    - 数字开头+字母+数字: 259luxu-1456
    - 或包含 SIRO
    - 或匹配素人前缀字典
    """
    if re.search(r"\d{3,}[A-Z]+-\d{2}", number.upper()) or "SIRO" in number.upper():
        return True
    upper = number.upper()
    return any(upper.startswith(key.upper()) for key in SUREN_DIC)


def is_uncensored(number: str) -> bool:
    """判断是否为无码番号"""
    # 模式匹配
    # 🔴 2026-10-18：n 系 → n/k 两系（來源 ref114-amane b7404bc5）。
    #    東京熱 k 系（K1363/k1393）此前漏认 ⇒ 判非无码。
    #    re.match 从头匹配，天然满足「字母前不是字母」约束（MK1234 不会命中）。
    if re.match(r"[nk]\d{4}", number, re.IGNORECASE):
        return True
    if re.search(r"[^.]+\.\d{2}\.\d{2}\.\d{2}", number):
        return True
    if normalize_uncensored_digit_number(number):
        return True

    # 前缀匹配
    return any(
        number.upper().startswith(prefix.upper())
        for prefix in UNCENSORED_PREFIXES
    )


def normalize_uncensored_digit_number(number: str) -> Optional[str]:
    """标准化无码数字番号"""
    # 纯数字: 111111-111
    if match := UNCENSORED_DIGIT_PATTERN.match(number):
        return f"{match.group('head')}-{match.group('tail')}"

    # 带前缀: 1pondo_111111_111
    if match := UNCENSORED_PREFIX_PATTERN.match(number):
        return f"{match.group('head')}-{match.group('tail')}"

    return None


# ============================================
# 番号后缀解析（C/U/UC/CHS/CHT/CH/LTX）
# ============================================

# 🔴 2026-10-22 重构：后缀解析改由 `_split_suffix`（迭代剥离，支持组合后缀
#   `-C-LTX` / `-UC-LTX` 与后缀后再跟 `-1080p` 的画质尾巴）+ `_classify_suffix_full`
#   （按"包含哪些标记"判定）完成，下面三个正则已无处引用，仅作历史口径注释保留说明：
#   优先级：CHS/CHT/CH (3字符) > LTX (3字符) > UC/CU (2字符) > U/C (1字符)
#   单字符后缀需要确保 base 末尾的字母不是 U/C（防止 ABC-123U 中的 U 被 base 吞掉）


def _classify_suffix_full(suffix: str, bracket_chinese: bool) -> tuple:
    """解析后缀标记（含 LTX 高清无码与组合后缀）。

    🔴 2026-10-22 新增。返回 `(is_chinese, is_mosaic, is_hd_uncensored)`：

        -C       → (True,  None,  None)   中文字幕
        -U       → (None,  False,  None)  无码破解
        -LTX     → (None,  False,  True)  **高清无码**（新技术去码）
        -C-LTX   → (True,  False,  True)  **中文 + 高清无码**
        -UC      → (True,  False,  None)  中字 + 无码破解
        -UC-LTX  → (True,  False,  True)  中字 + 高清无码

    为什么单独一个字段而不是复用 is_mosaic=False：
    用户明确要求「LTX 是高清无码，使用新技术去码，**要区别出来**」——
    它和无码破解版（-U）在画质/来源上都不同，混在一起就没法筛选与统计。

    `suffix` 可能是**组合串**（`_split_suffix` 迭代剥离后拼接而成，
    如 "CLTX" / "UCLTX" / "C-LTX"），所以这里按"包含哪些标记"判定，
    而非精确相等；先把非字母字符剔掉再判。
    """
    su = re.sub(r"[^A-Z]", "", (suffix or "").upper())

    # 纯中字三字符（不含 LTX/U）
    if su in ("CHS", "CHT", "CH"):
        return True, None, None

    # 含 LTX ⇒ 高清无码（is_mosaic 同时置 False，让"只看无码"的既有筛选也生效）
    if "LTX" in su:
        rest = su.replace("LTX", "")
        is_chinese = True if ("C" in rest or "CH" in rest) else None
        if is_chinese is None and bracket_chinese:
            is_chinese = True
        return is_chinese, False, True

    is_chinese = True if "C" in su else None
    is_mosaic = False if "U" in su else None
    if is_chinese is None and bracket_chinese:
        is_chinese = True
    return is_chinese, is_mosaic, None


#: 已知后缀全集（用于组合后缀的迭代剥离）
_KNOWN_SUFFIXES = frozenset({"CHS", "CHT", "CH", "LTX", "UC", "CU", "U", "C"})

#: 画质/编码类尾巴（出现在后缀之后，如 ABC-123-C-LTX-1080p）
_QUALITY_TAIL_RE = re.compile(
    r"^(?:1080p|720p|480p|2160p|4K|8K|HD|FHD|UHD|AI|HDR"
    r"|x264|x265|HEVC|H\.264|H\.265|AVC"
    r"|AAC|DTS|AC3|EAC3|FLAC|TRUEHD|ATMOS|OPUS|MP3)$",
    re.IGNORECASE,
)


def _split_suffix(number: str) -> tuple[Optional[str], Optional[str]]:
    """剥离已知后缀，返回 (base, suffix)。无后缀返回 (None, None)。

    🔴 2026-10-22 增强（两项）：
    1. **组合后缀**：支持 `-C-LTX` / `-LTX-C` / `-UC-LTX` 等。
       旧实现只剥一层，`ABC-123-C-LTX` 会剩下 `ABC-123-C` 当 base，
       既漏掉中字标记，又让番号本身带着 `-C` 去搜源站。
       现在从尾部**迭代剥离**所有已知后缀，拼成组合串交给
       `_classify_suffix_full` 解释（如 "CLTX" → 中字 + 高清无码）。
    2. **画质尾巴**：允许后缀之后再接 `-1080p` / `-HD` 等画质词
      （`ABC-123-C-LTX-1080p`）。旧正则应后缀必须在串尾 ⇒ 带画质词的
      真实文件名全部丢后缀（改造前 `ABC-123-C-1080p` 也一样丢，属既有缺陷）。
    """
    stripped = (number or "").strip()
    if not stripped:
        return None, None

    suffixes: list[str] = []
    work = stripped
    while True:
        m = re.match(r"^(.*?)[-_.\s]?([A-Za-z]{1,3})$", work)
        if not m:
            break
        cand = m.group(2).upper()
        if cand not in _KNOWN_SUFFIXES:
            break
        head = m.group(1)
        # 单字符后缀（U/C）要求剩余部分仍是合法番号，避免把
        # 任意以 U/C 结尾的串（如 "ABAB"）误判成带后缀番号
        if len(cand) == 1 and not re.search(r"[A-Za-z]{2,}.*\d", head):
            break
        suffixes.insert(0, cand)
        work = head

    if not suffixes:
        return None, None

    # 剥掉后缀后，尾巴可能还剩画质词（-1080p 等），一并摘除
    while True:
        m = re.match(r"^(.*?)[-_.\s]?([A-Za-z0-9.]{1,6})$", work)
        if not m:
            break
        cand = m.group(2)
        if not _QUALITY_TAIL_RE.match(cand):
            break
        work = m.group(1)
        if not work:
            break

    if not work:
        return None, None
    return work, "".join(suffixes)


def parse_suffix(number: str) -> tuple[str, Optional[bool], Optional[bool]]:
    """
    解析番号后缀，提取中文字幕和无码信息（**兼容版：不含 LTX 新字段**）。

    规则:
    - ABC-123-C 或 ABC-123C  → 中文字幕 (is_chinese=True)
    - ABC-123-U 或 ABC-123U  → 无码破解 (is_mosaic=False)
    - ABC-123-UC 或 ABC-123UC → 中文字幕 + 无码破解 (is_chinese=True, is_mosaic=False)
    - ABC-123-LTX 或 ABC-123LTX → 高清无码 (is_mosaic=False)
    - ABC-123-C-LTX → 中文字幕 + 高清无码 (is_chinese=True, is_mosaic=False)

    🔴 2026-10-22：本函数**刻意保持返回 3 元组**。
    全项目有 10+ 处 `base, is_chinese, is_mosaic = parse_suffix(...)` 解包，
    改成 4 元组会让它们全部 ValueError。需要 LTX 字段的调用方请用
    `parse_suffix_full()`（返回 4 元组）。

    Args:
        number: 原始番号

    Returns:
        (base_number, is_chinese, is_mosaic) 元组
    """
    base, suffix = _split_suffix(number)
    if base is None:
        return number.strip().upper(), None, None

    base = base.replace("_", "-").replace(".", "-").replace(" ", "-").upper()
    is_chinese, is_mosaic, _hd = _classify_suffix_full(suffix, False)
    return base, is_chinese, is_mosaic


def parse_suffix_full(number: str,
                      bracket_chinese: bool = False
                      ) -> tuple[str, Optional[bool], Optional[bool], Optional[bool]]:
    """解析番号后缀（含 LTX 高清无码）。

    🔴 2026-10-22 新增。返回 `(base, is_chinese, is_mosaic, is_hd_uncensored)`：

        ABC-123-C     → (ABC-123, True,  None,   None)
        ABC-123-U     → (ABC-123, None,  False,  None)
        ABC-123-LTX   → (ABC-123, None,  False,  True)   高清无码
        ABC-123-C-LTX → (ABC-123, True,  False,  True)   中文高清无码
        ABC-123-UC    → (ABC-123, True,  False,  None)

    LTX 判为无码（is_mosaic=False）**同时**置 is_hd_uncensored=True，
    这样既让"只看无码"的既有筛选继续生效，又能单独筛"高清无码"。
    """
    base, suffix = _split_suffix(number)
    if base is None:
        return number.strip().upper(), None, None, None

    base = base.replace("_", "-").replace(".", "-").replace(" ", "-").upper()
    is_chinese, is_mosaic, is_hd = _classify_suffix_full(suffix, bracket_chinese)
    return base, is_chinese, is_mosaic, is_hd


# ============================================
# v3.0 新增：全角归一化 + 方括号标记扫描 + 分集/版本剥离
# ============================================

# 全角→半角映射表（NFKC 归一化能处理大部分，但为了显式控制，这里手动处理）
# 全角字母 A-Z: Ａ-Ｚ (U+FF21-U+FF3A)
# 全角字母 a-z: ａ-ｚ (U+FF41-U+FF5A)
# 全角数字 0-9: ０-９ (U+FF10-U+FF19)
# 全角横线: － (U+FF0D), 全角下划线: ＿ (U+FF3F)
# 全角句点: ． (U+FF0E), 全角空格: 　 (U+3000)
FULLWIDTH_REPLACEMENTS = {
    ord("－"): "-", ord("＿"): "_", ord("．"): ".", ord("　"): " ",
    # 全角字符由 NFKC 处理
}


def normalize_fullwidth(text: str) -> str:
    """
    全角字符归一化为半角

    使用 Unicode NFKC 归一化，将全角字母/数字转为半角。
    同时处理全角标点（－→- ＿→_ ．→. 　→space）。

    Args:
        text: 可能包含全角字符的字符串

    Returns:
        归一化后的半角字符串

    示例:
        >>> normalize_fullwidth("ＡＢＣ－１２３")
        'ABC-123'
        >>> normalize_fullwidth("ａｂｃ_１２３")
        'abc_123'
    """
    if not text:
        return text
    # 先手动替换全角标点（NFKC 会把 － 转成 - 但有些环境不一致）
    text = text.translate(FULLWIDTH_REPLACEMENTS)
    # 再用 NFKC 处理全角字母/数字
    text = unicodedata.normalize("NFKC", text)
    return text


# 方括号中字标记正则：[中字]/[中文]/[中文字幕]/[CH]/[chs]/[cht]
# 支持中英混合、大小写不敏感
BRACKET_CHINESE_PATTERN = re.compile(
    r"\[\s*(?:中字|中文|中文字幕|字幕|CHS|CHT|CH|chs|cht|ch|Chinese)\s*\]",
    re.IGNORECASE,
)


def detect_chinese_bracket(filename: str) -> bool:
    """
    检测文件名方括号中字标记

    扫描 [中字]/[中文]/[中文字幕]/[CH]/[CHS]/[CHT]/[Chinese] 等标记。

    Args:
        filename: 原始文件名

    Returns:
        是否包含中字标记

    示例:
        >>> detect_chinese_bracket("[中文字幕]ABC-123.mp4")
        True
        >>> detect_chinese_bracket("[CH]ABC-123.mp4")
        True
        >>> detect_chinese_bracket("ABC-123.mp4")
        False
    """
    return bool(BRACKET_CHINESE_PATTERN.search(filename))


# 分集/版本后缀剥离正则
# -A/-B/-1/-2 (单字符分集)
# -v2/-r1/-v1 (版本号)
# -CD1/-EP1/-Part1 (已在 clean_filename 处理，这里不再重复)
EPISODE_SUFFIX_PATTERN = re.compile(
    r"[-_](?:[A-Z](?![A-Z0-9])|\d{1,2}|v\d{1,2}|r\d{1,2})$",  # 注意：单字母需避免吞掉番号末尾字母
    re.IGNORECASE,
)


def strip_episode_suffix(number: str) -> str:
    """
    剥离番号末尾的分集/版本后缀

    处理 ABC-123-A、ABC-123-1、ABC-123-v2、ABC-123-r1 等格式，
    只保留基础番号 ABC-123 用于对比。

    注意：仅在末尾是单字母（非 U/C/UC，避免误伤后缀）或纯数字/vN/rN 时剥离。

    Args:
        number: 已标准化的番号

    Returns:
        剥离分集后缀后的基础番号

    示例:
        >>> strip_episode_suffix("ABC-123-A")
        'ABC-123'
        >>> strip_episode_suffix("ABC-123-1")
        'ABC-123'
        >>> strip_episode_suffix("ABC-123-v2")
        'ABC-123'
        >>> strip_episode_suffix("ABC-123-C")  # 不应剥离 C 后缀
        'ABC-123-C'
    """
    # 先尝试匹配 -vN/-rN (版本号，明确)
    new = re.sub(r"[-_]v\d{1,2}$", "", number, flags=re.IGNORECASE)
    new = re.sub(r"[-_]r\d{1,2}$", "", new, flags=re.IGNORECASE)
    if new != number:
        return new

    # 尝试匹配 -数字 (分集)
    if re.search(r"-\d{1,2}$", number):
        # 但番号本身末尾就是数字（ABC-123），所以这里只剥离 -数字 中数字位数 < 2 的情况
        # ABC-123-1 → ABC-123 (剥离 -1)
        # ABC-123-12 → ABC-123 (剥离 -12)
        # 但 ABC-123 本身不应被剥离
        # 通过检查是否匹配 \w+-\d+-\d+ 格式
        m = re.match(r"^(.+?\d+)-(\d{1,2})$", number)
        if m:
            return m.group(1)

    # 尝试匹配 -单字母 (分集 A/B/C/D)，但要排除 C/U/UC 后缀（中字/无码标记）
    m = re.match(r"^(.+?)-([A-Z])$", number)
    if m and m.group(2) not in ("C", "U"):
        # 进一步确认 base 是有效番号（字母+数字）
        if re.search(r"[A-Za-z]{2,}.*\d", m.group(1)):
            return m.group(1)

    return number


# ---------------------------------------------------------------------------
# P2-2 · 分卷 / 分片识别（去重侧）· 来源 ref108-avm/app/dedupe.py
# ---------------------------------------------------------------------------
# 🔴 实测结论（2026-10-08，19 个真实分卷命名样本探针）：
#   duplicate_scanner 的 `_CODE_PATTERNS` 要求「番号 + 可选 -C/-UC/-U」后**直接到串尾**，
#   于是 `ABC-123-CD1` / `ABC-123-Part1` / `ABC-123 (1)` / `ABC-123-A` 这类分卷文件
#   全部 `extract_base_code() → None`，被**静默跳过**（13/19 样本命中）。
#
#   后果与路线图原判「CD1/CD2 可能误判重复」**不同**：不是误删，而是分卷文件对
#   去重扫描完全不可见 —— 既看不到「某番号有 CD1+CD2 两个分卷」（本来合法、不该删），
#   更发现不了「分卷 1 被存了两份」（这才是真正该清理的重复）。
#
# 修法：先定位番号，再只对**番号之后的剩余部分**匹配分卷标记。
#
# 🟢 关键防误判（与 ref108 的差异）：ref108 的 `_split_part` 是拿**整个文件名主干**
#   去匹配分卷后缀，所以 `ABC-123` 末尾的 `123` 也会命中它的 `[-_.\s](\d+)$`，
#   它必须额外加「拆分后基础名无数字则回退」的补丁。这里**只在番号之后**匹配，
#   番号自身的尾部数字根本不进入匹配范围，从源头规避该陷阱。
#
# 🟢 保守原则：剩余部分既不为空、也不是属性标记、也不是分卷标记时，返回
#   `(None, None)`（维持「跳过」），与改动前行为一致 —— 不认识的尾巴绝不猜。

#: 番号主干（只取这一段，其后才是后缀/分卷区）
# 🔴 2026-10-08 修复：番号前缀字母数上限 6 → 10。
#   实例：`PARATHD-4197-U.mp4` 被误识别成 `ARATHD-4197`——
#   原因 `{2,6}` 不包含 7 字母的 `PARATHD`，正则回退匹配到
#   5 字母的 `ARATHD`（同一串里的子串），多出一个错误番号。
#   库内实测：>=7 字母的番号有 2 个（PARATHD-4032 / PARATHD-4197），
#   6 字母 13 个；改后这些番号才能正确识别。
_CODE_HEAD_RE = re.compile(r"([A-Za-z]{2,10}-\d{2,5})")

#: 属性标记（中字 / 无码），必须完整吃掉剩余部分
#: 番号之后的「属性标记」整尾匹配：-C / -U / -UC / -CU，
#: 🔴 2026-10-22 追加可选的 LTX 段，支持组合：
#:   -C-LTX（中文高清无码）/ -U-LTX（高清无码）/ -UC-LTX（中字高清无码）
#:   不加这段，`ABC-123-C-LTX` 的尾巴 `-C-LTX` 匹配不上 ⇒ split_code_and_part
#:   返回 (None, None) ⇒ 整片被判「跳过」。
_ATTR_FULL_RE = re.compile(
    r"[-_.\s]?(?:[Uu][Cc]|[Cc]|[Uu])(?:[-_.\s]?[Ll][Tt][Xx])?"
)

#: 分卷标记（只作用于番号之后的剩余部分）
#:   1. -cd1 / -CD-2 / part03 / disk 2 / vol1 / dvd1 / EP1 / episode2
#:   2. (1) / [2]
#:   3. -1 / _2  （裸数字分卷）
#:   4. -A / _b  （单字母分卷）
_PART_RES = [
    re.compile(
        r"[-_.\s]?(?:cd|part|disk|disc|vol|dvd|ep|episode)[-_.\s]*(\d{1,2})$",
        re.IGNORECASE,
    ),
    re.compile(r"[-_.\s]?[\[(](\d{1,2})[\])]$"),
    re.compile(r"[-_](\d{1,2})$"),
    re.compile(r"[-_]([A-Za-z])$"),
]

#: 单字母分卷里要排除的字母 —— C/U 是**中字/无码属性标记**，不是分卷。
#: 🔴 不排除会把 `ABC-123-C.mp4`（中字）判成「分卷 c」，于是它不再与
#:    `ABC-123.mp4` 归入同组 ⇒ 破坏既有的「整片 vs 中字版」去重能力（真回归）。
_ATTR_LETTERS = frozenset({"C", "U"})

#: 画质 / 编码 / 属性标记（不含分卷）。番号**之后**的尾巴若**只**由这些标记组成，
#: 视为「无分卷」合法尾巴（返回 ``""``），而不是「不认识」⇒ 否则
#: ``ABC-123-HD`` / ``ABC-123-1080p`` / ``ABC-123-AI`` / ``ABC-123-4K`` 会返回
#: ``(None, None)``，导致整片被当成「跳过」（审计 #11，2026-10-19 实测）。
#: ⚠️ 只用 `^...$` 整尾匹配：真分卷（`-CD1` / `-1` / `-a`）含非画质 token，不会命中。
#: ⚠️ 不含裸 `C`/`U`——那俩是 `_ATTR_LETTERS` 属性标记，由 `_ATTR_FULL_RE` 单独处理，
#:    这里若把裸 C 收进来会破坏 `-C` 中字版去重。
#: 🔴 2026-10-20 扩充（来源 ref141-javinizer remaster.go 的词表与分隔符类）：
#:   1. 开头可选 `E`/`Z` 目录后缀标记（IPX-535Z-HD / IPX-535-ZHD / IPX-535-Z-HD）；
#:      javinizer 把 E/Z 与 marker 之间「任一侧有分隔符」都视为合法。
#:      ⚠️ 裸 `-E`/`-Z` 不会被这里吃掉——分卷正则先跑，单字母仍是分卷（见 _parse_tail）。
#:   2. 编码词独立成组：AAC / DTS / AC3 / EAC3 / FLAC / TRUEHD / ATMOS / OPUS / MP3
#:      （DTS-HD / AAC-LC / TRUEHD-ATMOS 由「token + 分隔符 + token」天然覆盖）。
#:   3. 中字多字符标记 CHS / CHT / CH（number.py:623 的后缀正则早已认这三种，
#:      但 split_code_and_part 漏了 ⇒ ABC-123-CHS 曾被判「跳过」）。
#:      🔴 2026-10-22 补 LTX（高清无码）—— 同理，不加则 ABC-123-LTX 的尾巴
#:      解析不出来，会被当成"未知尾巴"处理。
#:   4. 分隔符类加入花括号/方括号：ABC-123-HD{1080p}。
_TAIL_QUALITY_RE = re.compile(
    r"^[-_.\s{}\[\]]*(?:[EeZz][-_.\s{}\[\]]*)?"
    r"(?:(?:1080p|720p|480p|2160p|4K|8K|HD|FHD|UHD|AI|HDR"
    r"|x264|x265|HEVC|H\.264|H\.265|AVC"
    r"|AAC|DTS|AC3|EAC3|FLAC|TRUEHD|ATMOS|OPUS|MP3"
    r"|UNCENSORED|LEAKED|CHINESE|CN|CHS|CHT|CH|LTX|中字|字幕)"
    r"[-_.\s{}\[\]]*)*$",
    re.IGNORECASE,
)

#: 无横线番号主干（ABC1234HD 的兜底候选）。
#: 🔴 2026-10-20 新增：旧 `_CODE_HEAD_RE` 要求 `字母-数字`，无横线写法
#:    （ABC1234HD / RCT156HDvol2）连主句都匹配不上 ⇒ 直接 (None, None)。
#:    与 `_classify_token` ⑨（无横线 JAV）对齐，但**加了两道保守闸**：
#:    ① 只在有横线候选全部失败后才用；② 尾巴必须非空且 _parse_tail 可解析
#:    （纯 "ABC1234" 不过——避免把 HEVC265 这类编码词+数字误当番号）。
_CODE_HEAD_NOHYPHEN_RE = re.compile(r"([A-Za-z]{2,10})(\d{2,5})")


def _norm_part(num: str) -> str:
    """分卷序号归一化：`01`→`1`、`B`→`b`，便于 CD1 / cd01 / -1 归为同一卷。"""
    n = (num or "").strip()
    if n.isdigit():
        return str(int(n))
    return n.lower()


def _parse_tail(rem: str) -> Optional[str]:
    """解析番号**之后**的尾巴。

    返回：
      - ``"1"`` / ``"a"`` → 分卷序号
      - ``""``            → 合法但无分卷（空尾巴或纯 -C/-UC/-U 属性标记）
      - ``None``          → 尾巴不认识 ⇒ 调用方应「跳过」，绝不猜
    """
    for rx in _PART_RES:
        pm = rx.search(rem)
        if not pm:
            continue
        token = pm.group(1)
        # C/U 是属性标记而非分卷（否则会破坏 -C/-U 去重，见 _ATTR_LETTERS 注释）
        if token.isalpha() and token.upper() in _ATTR_LETTERS:
            continue
        head = rem[: pm.start()]
        # 🔴 2026-10-20：分卷标记前允许画质/编码标记（RCT156HDvol2 → part 2）。
        #    来源 javinizer remaster.go：vol 归入 part 标签组，且 marker 可在其前。
        #    ⚠️ 裸 C/U 仍走 _ATTR_LETTERS 排除（上方 continue），不受影响。
        if (head == "" or _ATTR_FULL_RE.fullmatch(head)
                or _TAIL_QUALITY_RE.fullmatch(head)):
            return _norm_part(token)

    if rem == "" or _ATTR_FULL_RE.fullmatch(rem):
        return ""

    # 🔴 2026-10-19：番号之后若**只剩**画质/编码/属性标记（HD/1080p/AI/4K/…），
    # 一律视为「无分卷」合法尾巴，不能返回 None。否则 `ABC-123-HD` 这类常见命名
    # 会被判成「跳过」（审计 #11）。
    if _TAIL_QUALITY_RE.fullmatch(rem):
        return ""

    return None


#: 括号番号兜底 `[ABC-123]` —— 旧 `_CODE_PATTERNS` 的第二条，必须保留，
#: 否则 `[ABC-123].mp4` 这类命名会从「能匹配」退化成「跳过」（真回归）。
_BRACKET_CODE_RE = re.compile(r"\[([A-Za-z]{2,10}-\d{2,5})\]")


def split_code_and_part(stem: str) -> tuple[Optional[str], Optional[str]]:
    """把文件名主干拆成 ``(番号, 分卷序号)``。

    - 无分卷标记：``("ABC-123", None)`` —— `ABC-123.mp4` / `ABC-123-C.mp4` / `ABC-123-UC.mp4`
    - 有分卷标记：``("ABC-123", "1")`` —— `ABC-123-CD1` / `ABC-123-part01` / `ABC-123 (1)` / `ABC-123CD1`
    - 识别不出（剩余尾巴不认识）：``(None, None)`` —— 维持「跳过」，不猜。

    分卷序号已归一化（``CD1``/``cd01``/``-1`` 都得到 ``"1"``），因此
    「同一卷的两个副本」能被去重扫到，而 **CD1 与 CD2 不会被当成彼此的重复**。

    示例:
        >>> split_code_and_part("ABC-123-CD1")
        ('ABC-123', '1')
        >>> split_code_and_part("ABC-123")
        ('ABC-123', None)
        >>> split_code_and_part("ABC-123-C")
        ('ABC-123', None)
    """
    if not stem:
        return None, None

    # 🔴 遍历**所有**番号候选，取最后一个「尾巴可解析」的结果。
    # 原因：旧 `_CODE_PATTERNS` 带 `$`，等价于「锚定串尾」，所以
    # `ABC-123 DEF-456` 这种多番号文件名旧逻辑取的是 **DEF-456**。
    # 若这里只取第一个匹配（ABC-123），尾巴 " DEF-456" 解析不了 ⇒ 返回 None，
    # 会把「原本能匹配的文件」变成「跳过」——那是真回归。
    best: Optional[tuple[str, Optional[str]]] = None
    for m in _CODE_HEAD_RE.finditer(stem):
        parsed = _parse_tail(stem[m.end():])
        if parsed is None:
            continue
        best = (m.group(1).upper(), parsed or None)

    if best is not None:
        return best

    # 括号兜底（旧行为的第二条 pattern）
    bm = _BRACKET_CODE_RE.search(stem)
    if bm:
        return bm.group(1).upper(), None

    # 🔴 2026-10-20：无横线写法兜底（ABC1234HD / RCT156HDvol2）。
    #    保守闸：尾巴必须**非空**且 _parse_tail 可解析——纯 "ABC1234" 不过，
    #    避免把 "HEVC265" 这类编码词+数字的随机串误当番号（_parse_tail 的
    #    「不认识的绝不猜」原则对无横线候选同样生效）。
    for m in _CODE_HEAD_NOHYPHEN_RE.finditer(stem):
        rem = stem[m.end():]
        if not rem:
            continue
        part = _parse_tail(rem)
        if part is None:
            continue
        return f"{m.group(1)}-{m.group(2)}".upper(), part or None

    return None, None


def is_multi_part(stems: list[str]) -> bool:
    """同一批文件名主干里是否出现了**多个不同分卷序号**。

    用于给去重组打「分卷」标记：同一基础名下出现 ≥2 个不同序号 ⇒ 这些文件是
    同一部片的合法分卷（CD1+CD2），**不是**冗余副本，不应计入可释放空间。
    """
    parts: set[str] = set()
    for s in stems or []:
        _code, part = split_code_and_part(os.path.splitext(s)[0] if s else "")
        if part is not None:
            parts.add(part)
    return len(parts) >= 2


def clean_filename(filename: str, escape_strings: Optional[list[str]] = None) -> str:
    """
    清洗文件名，去除广告词、分辨率、CRC等

    Args:
        filename: 原始文件名
        escape_strings: 需要移除的字符串列表

    Returns:
        清洗后的文件名
    """
    # 去除扩展名
    name = os.path.splitext(filename)[0].strip()

    # 去除自定义过滤字符串
    if escape_strings:
        for s in escape_strings:
            name = name.replace(s, "")

    # 去除广告域名 / 水印前缀（hhd800.com@XXX-123、www.xxx.com@XXX-123）
    # 必须放在分辨率清洗之前，否则 "hhd800" 里的 "HD" 会先被吃掉（见下方词边界说明）
    # 🔴 2026-10-19 主机段去掉 `-`（`[A-Za-z0-9_-]+` → `[A-Za-z0-9]+`）。
    #    来源：ref167-sakuramediabe/src/common/movie_numbers.py:111-121，其注释写明
    #    「主机名只允许字母数字（不含 -），避免把 n1335-kan224.com 的番号前缀一起吃掉」。
    #    实测带 `-` 的后果（语料 extracts/2026-10-19 实测，21 条提取为空）：
    #      "HEYZO-2254-nyap2p.com" 主机段贪婪吃到 nyap2p，接 .com 后到串尾 ⇒ 整串被删 → ''
    #      "SSNI-866-CS-fbfb.me"   同理 → ''
    #      "UUS75.COM"             同理 → ''（本应是 UUS-75）
    #    FC2/IPX 原先侥幸不受影响，只因 FC2_PATTERN/CHINESE_PATTERN 在 clean_filename 之前跑。
    name = re.sub(
        r"(?i)(?:www\.)?[A-Za-z0-9]+\.(?:com|net|org|xyz|club|asia|vip|cc|cn|co|me"
        r"|tw|to|live|work|info|icu|online|shop)@?"
        # 🔴 2026-10-18 补「TLD 后必须是真边界」断言。
        #    来源：参考库 ref167-sakuramediabe commit 154c3b2f（番号解析剥离直接粘连的站点水印）。
        #    原式在 TLD 后无条件剥 ⇒ 实测两个错样本：
        #      "4k2.meyd424.mp4"   被剥成 "yd424"      → 提成 YD-424（错，应 MEYD-424）
        #      "x.memories123.mp4" 被剥成 "mories123"  → 提成 MORIES-123（错，应 MEMORIES-123）
        #    现在要求 TLD（含可选 @）之后是：非字母数字 / 紧跟带分隔符的番号 / 到字符串末尾。
        #    ⚠️ 不能省 [A-Za-z]{2,10}[-_]\d{2,5} 这个分支——水印与番号直接粘连
        #      （4k2.meabf-391）时必须剥；也不能去掉 ^$ 分支。
        # 🔴 2026-10-19 补 `\d{6}[-_]\d{2,4}` 分支：无码日期式番号（062620-001）紧跟
        #    水印时要能剥。实测 "big2048.com@062620-001-carib-1080p" 原式在这里匹配不上
        #    （TLD 后是数字开头），导致域名留在串里、6 位数字 fullmatch 失败。
        #    📊 A/B 实测：extracts/2026-10-19/_probe_maker_strip.py
        r"(?=[^A-Za-z0-9]|[A-Za-z]{2,10}[-_]\d{2,5}|\d{6}[-_]\d{2,4}|$)",
        "", name,
    )

    # 🔴 2026-10-19 无码片商词剥离（位置独立：番号前后都可能出现，只保留数字段）。
    #    来源：ref37-metatube-sdk-go/common/number/number.go:25-26
    #      "(^|[-_\s]+)(carib(b?ean)?(com)?(pr)?|1?Pond?o?|10mu(sume)?|
    #       paco(paco)?(mama)?|mura(mura)?|Tokyo[-_\s]?Hot)([-_\s]+(?P<pattern>…)|$)"
    #    实测漏收后果（语料 29 条）：
    #      "062620-001-carib.mp4"   → 原提成 062620-001-CARIB（应 062620-001）
    #      "Carib-062620-001-nyap2p.com" → 原提成 CARIB-062620（应 062620-001）
    #    ⚠️ 两侧都有边界要求（^或分隔符 / 分隔符或$），所以 "muramura" 整体匹配而
    #       不会把标题里的 "mura" 单词误剥；"paco" 同理。
    #    ⚠️ 后缀边界用**前瞻** `(?=$|[-_ .])` 而不是消耗式 `(?:[-_ .]+|$)`：
    #       实测消耗式会把下一个 token 的分隔符一起吃掉 ——
    #       "062620-001-carib-1080p" 被剥成 "062620-0011080p"（1080p 的 `-` 没了，
    #       分辨率清洗随之失效），这是本次第一版的实测回归。
    #    ⚠️ 分隔符不可互换：一本道用 `_`、加勒比用 `-`，是同一天两部片的区分依据，
    #       这里只做"整词移除"，不动数字段内部的分隔符。
    name = re.sub(
        r"(?i)(?:^|[-_ .])(?:carib(?:beancom(?:pr)?)?|1?pon(?:do)?|10mu(?:sume)?|"
        r"paco(?:paco)?(?:mama)?|mura(?:mura)?|tokyo[-_ .]?hot)(?=$|[-_ .])",
        "", name,
    )

    # 🔴 2026-10-19 前导数字水印剥离（站点把 `水印数字` 直接粘在番号字母前）。
    #    来源：ref167-sakuramediabe 语料（956 条跨项目用例）**一致要求剥掉**——
    #    全表检索「期望值以 3-4 位数字开头且含字母」的条目数为 **0**。
    #    实测漏收后果（语料 10+ 条）：
    #      "229SCUTE-1014" → 原提成 229SCUTE-1014（应 SCUTE-1014）
    #      "001HMNF-063"   → 原提成 001HMNF-063  （应 HMNF-063）
    #      "0504xvsr060"   → 原提成 0504XVSR-060 （应 XVSR-060）
    #      "hjd2048.com-0119abp821-h264" → 域名剥掉后剩 -0119abp821-h264，
    #                              原提成 0119ABP-821（应 ABP-821）
    #    ⚠️ 纯数字番号**不受影响**：`\d{3,}` 贪婪匹配后要求紧跟 2+ 字母，
    #       012213_831 / 031811-647 / 111111-111 / 062620-001 全部匹配不上
    #       （数字后是分隔符或数字），实测已逐条验过。
    #    ⚠️ 已知行为变化：259LUXU-1456 → LUXU-1456（LUXU 才是真片商，
    #       259 是站点水印）。语料支持这个方向，但若库里已有按 259LUXU-1456
    #       入库的记录，需要一次 code 重算（已在落地记录里列为待办）。
    name = re.sub(r"^[-_ .]*\d{3,}(?=[A-Za-z]{2,})", "", name)

    # 去除分集标记 (CD1, CD2, Part1, EP.1)
    name = re.sub(r"[-_ .]?CD\d{1,2}", "", name, flags=re.IGNORECASE)
    name = re.sub(r"[-_ .]?[Pp]art\d{1,2}", "", name)
    name = re.sub(r"[-_ .]?EP\.?\d{1,2}", "", name, flags=re.IGNORECASE)

    # 去除日期 (2024-01-01, 24.01.01)
    name = re.sub(r"\d{4}[-_.]\d{1,2}[-_.]\d{1,2}", "", name)
    name = re.sub(r"\d{2}[-_.]\d{2}[-_.]\d{2}", "", name)

    # 🔴 以下三组清洗一律加「词边界」保护：(?<![A-Za-z0-9]) … (?![A-Za-z0-9])
    #    否则会发生子串误伤：
    #      "hhd800.com@" 里的 HD 被吃掉 -> "h800.com@"
    #      "javhd.net@"  里的 HD 被吃掉 -> "jav.net@"
    #      "ABCN-123"    里的 CN 被吃掉 -> "AB-123"
    #    写法要点：[-_ .]? 先吃掉左侧分隔符，再用后顾断言确认标记左边不是字母数字。

    # 去除分辨率标记（补 8k / 2160p / UHD）
    # 🔴 2026-10-19：HD/SD/FHD/UHD 四个字母型标记补 `(?![.-]\d)` 负向前瞻。
    #    来源：ref114-amane/src/amane/parsing/file_info.py:240-241
    #      ("HD", re.compile(r"\bHD\b(?![.-]\d)"))   # HD/SD 不得是番号前缀
    #    实测（2026-10-19）：`clean_filename('HD-123')` 原返回 `'123'` ——
    #    HD 被当分辨率剥掉，番号被毁，只剩裸数字 123。HD-123 / HD_123 是真实存在的
    #    番号形态（下划线归一成点后同形），amane 的 tests/parsing/test_file_info.py:132-137
    #    专门为它写了负例。
    #    ⚠️ 只对字母型标记加，不对 1080p/720p 等数字型加——后者本身就是画质词，
    #       且 `(?![.-]\d)` 会把 `ABC-123-1080p-1`（分卷 1）里的 1080p 放过，反而漏剥。
    name = re.sub(
        r"[-_ .]?(?<![A-Za-z0-9])(1080p|720p|480p|2160p|4K|8K|HD|FHD|UHD)(?![A-Za-z0-9])"
        r"(?![.-]\d)",
        "", name, flags=re.IGNORECASE,
    )

    # 去除视频编码标记
    name = re.sub(
        r"[-_ .]?(?<![A-Za-z0-9])(x264|x265|HEVC|H\.264|H\.265|AVC)(?![A-Za-z0-9])",
        "", name, flags=re.IGNORECASE,
    )

    # 去除字幕标记
    name = re.sub(
        r"[-_ .]?(?<![A-Za-z0-9])(UNCENSORED|LEAKED|CHINESE|CN|中字|字幕)(?![A-Za-z0-9])",
        "", name, flags=re.IGNORECASE,
    )

    # 去除 CRC
    name = re.sub(r"\[[A-Fa-f0-9]{8}\]", "", name)

    # 去除网站标记
    # 🔴 2026-10-19 `[^\]]+` → `[^\]]*`：允许**空**括号 `[]`。
    #    实测 "[ThZu.Cc]062620-001-carib-1080p.mp4"：域名正则先把 `ThZu.Cc`
    #    （cc 在 TLD 表里）剥掉，剩下 `[]062620-001…`，而 `+` 要求括号内至少一字符
    #    ⇒ `[]` 清不掉，最后提成 `[]062620-001…`。
    name = re.sub(r"\[[^\]]*\]", "", name)  # [xxx]
    name = re.sub(r"\([^\)]*\)", "", name)  # (xxx)

    # 清理多余字符
    name = re.sub(r"[-_. ]{2,}", " ", name)
    name = name.strip("-_. ")

    # 🔴 2026-10-19 兜底：清洗后为空 ⇒ 回退原文（去掉域名前的 name）。
    #    场景 "UUS75.COM"：域名本身就是番号载体，剥完什么都不剩。
    #    sakuramediabe 的同一策略见 movie_numbers.py:148-152（剥离后解析不出则回退原文）。
    #    ⚠️ 只在「全空」时回退，不做「变短就回退」——那会把 hhd800.com@ABC-123
    #       这类正常水印样本也退回带水印的原文。
    if not name:
        return os.path.splitext(filename)[0].strip()

    return name


def _apply_suffix(result: NumberResult, bracket_chinese: bool = False) -> NumberResult:
    """对提取结果应用番号后缀解析

    Args:
        result: NumberResult 提取结果
        bracket_chinese: 是否从方括号中检测到中字标记（v3.0 新增）
    """
    # 🔴 2026-11-06：FANZA/DMM content-ID 补零归一放在后缀解析**之前**，
    #   这是 extract_number 绝大多数分支的公共出口，一次覆盖无横线/带横线/
    #   带分卷等全部形态（详见 _normalize_padded_catalog_digits 的实测说明）。
    result.number = _normalize_padded_catalog_number(result.number)
    # 🔴 2026-10-22：改用 parse_suffix_full，让 -LTX / -C-LTX 的 is_hd_uncensored
    #   能一路带到 NumberResult（此前只解包 3 元组，LTX 信息在这里被丢掉）。
    base, is_chinese, is_mosaic, is_hd = parse_suffix_full(
        result.number, bracket_chinese)
    result.number = base
    # 方括号中字标记作为补充：若后缀未给出中字信息，但方括号检测到中字，则标记为中字
    if is_chinese is None and bracket_chinese:
        result.is_chinese = True
    else:
        result.is_chinese = is_chinese
    result.is_mosaic = is_mosaic
    result.is_hd_uncensored = is_hd
    # 计算标准刮削格式
    result.formatted = compute_formatted(result)
    return result


def _try_match_raw_with_suffix(filename: str, bracket_chinese: bool = False) -> Optional[NumberResult]:
    """在原始文件名上尝试匹配带后缀的番号

    Args:
        filename: 文件名（已全角归一化）
        bracket_chinese: 是否从方括号检测到中字标记
    """
    name = os.path.splitext(filename)[0]

    # 🔴 2026-10-05：素人番号带版本后缀必须**先于**下面的 JAV 后缀规则判定。
    # 下面两条规则都要求 `[A-Za-z]{2,}-\d{2,}` 以**字母**开头，于是
    # `200GANA-3414-C` 只会被匹配到 `GANA-3414-C`（丢掉前导 200），
    # 抢先返回 JAV ⇒ 素人番号「不带数字」去搜源站，必然搜不到/搜错。
    # 这里复用 AMATEUR_PATTERN（数字段开头），保证 200GANA/259LUXU 形态原样保留。
    if match := AMATEUR_PATTERN.search(name):
        raw_token = match.group()
        base = _normalize_amateur(raw_token)
        # 🔴 2026-10-22：必须用**原始 token** 解析后缀，不能用剥离后的 base。
        #   `_normalize_amateur` 内部已把 `-C/-U/-LTX` 等尾号摘掉，若拿它的返回值
        #   再 parse_suffix_full，后缀信息早已不存在 ⇒ 素人番号的中字/无码/高清无码
        #   标记全部丢失（实测 `200GANA-3414-C` 的 is_chinese 恒为 None，
        #   改造前就有此缺陷，LTX 会同样踩中）。
        _b, is_chinese, is_mosaic, is_hd = parse_suffix_full(raw_token, bracket_chinese)
        result = NumberResult(
            number=base, original=filename, number_type=NumberType.AMATEUR,
            confidence=0.85, is_chinese=is_chinese, is_mosaic=is_mosaic,
            is_hd_uncensored=is_hd,
        )
        if bracket_chinese and result.is_chinese is None:
            result.is_chinese = True
        result.formatted = compute_formatted(result)
        return result

    # v3.0: 优先匹配三字符后缀 CHS/CHT/CH；v3.1(2026-10-22) 加入 LTX 与组合后缀
    # 🔴 2026-10-22 两项改动：
    #   1. suffix_pat 列表把 **LTX 组合**（-C-LTX / -U-LTX / -UC-LTX / -LTX-C …）
    #      排在最前。旧列表只有单层后缀，`ABC-123-C-LTX` 匹配不上 ⇒ 掉到
    #      _try_match_raw 分支，后缀信息全丢。
    #   2. 正则末尾由 `{suffix_pat}$` 改为 `{suffix_pat}(?:[-_.\s]?{quality})*$`，
    #      允许后缀之后再接画质/编码词（`ABC-123-C-LTX-1080p`）。旧写法要求后缀
    #      必须在串尾 ⇒ 真实文件名（几乎都带 -1080p/-HD）全部丢后缀
    #      （改造前 `ABC-123-C-1080p` 也一样丢，属既有缺陷）。
    _LTX_COMBO = r"(?:[UC]{1,2}[-_.\s]?LTX|LTX[-_.\s]?[UC]{1,2}|LTX)"
    _QUALITY_ALT = (r"1080p|720p|480p|2160p|4K|8K|HD|FHD|UHD|AI|HDR"
                    r"|x264|x265|HEVC|AVC|AAC|DTS|AC3|EAC3|FLAC|TRUEHD|ATMOS|OPUS|MP3")
    for suffix_pat in [rf"({_LTX_COMBO})", r"(CHS|CHT|CH)", r"(UC|CU)", r"(U|C)"]:
        # 带横线: ABC-123-UC, ABC-123-C, ABC-123-CHS, ABC-123-LTX, ABC-123-C-LTX
        #         （以及上述任一形态再跟 -1080p / -HD / -x264 等）
        jav_suffix_pattern = re.compile(
            rf"([A-Za-z]{{2,}}-\d{{2,}}[A-Za-z]?)[-_.\s]?{suffix_pat}"
            rf"(?:[-_.\s]?(?:{_QUALITY_ALT}))*$",
            re.IGNORECASE,
        )
        if match := jav_suffix_pattern.search(name):
            # 🔴 2026-11-06：本分支直接 return、不经 _apply_suffix，
            #   必须在这里单独做 FANZA content-ID 补零归一。
            base = _normalize_padded_catalog_number(match.group(1).upper())
            suffix = re.sub(r"[^A-Za-z]", "", match.group(2)).upper()
            is_chinese, is_mosaic, is_hd = _classify_suffix_full(suffix, bracket_chinese)
            result = NumberResult(
                number=base, original=filename, number_type=NumberType.JAV,
                confidence=0.90, is_chinese=is_chinese, is_mosaic=is_mosaic,
                is_hd_uncensored=is_hd,
            )
            result.formatted = compute_formatted(result)
            return result

    # v3.0: 无横线也优先匹配三字符（同样支持 LTX 组合与画质尾巴）
    for suffix_pat in [rf"({_LTX_COMBO})", r"(CHS|CHT|CH)", r"(UC|CU)", r"(U|C)"]:
        # 无横线: ABC123UC, ABC123C, ABC123CHS, ABC123LTX, ABC123CLTX
        jav_nosep_suffix = re.compile(
            rf"([A-Za-z]{{2,}})(\d{{2,}}){suffix_pat}"
            rf"(?:[-_.\s]?(?:{_QUALITY_ALT}))*$",
            re.IGNORECASE,
        )
        if match := jav_nosep_suffix.search(name):
            prefix = match.group(1).upper()
            digits = match.group(2)
            suffix = re.sub(r"[^A-Za-z]", "", match.group(3)).upper()
            number = f"{prefix}-{_normalize_padded_catalog_digits(digits)}"
            is_chinese, is_mosaic, is_hd = _classify_suffix_full(suffix, bracket_chinese)
            result = NumberResult(
                number=number, original=filename, number_type=NumberType.JAV,
                confidence=0.85, is_chinese=is_chinese, is_mosaic=is_mosaic,
                is_hd_uncensored=is_hd,
            )
            result.formatted = compute_formatted(result)
            return result

    return None


def extract_number(filename: str, escape_strings: Optional[list[str]] = None) -> NumberResult:
    """
    从文件名提取番号

    v3.0 增强：
    - 入口处全角→半角归一化（ＡＢＣ－１２３ → ABC-123）
    - 入口处方括号中字标记扫描（[中字]/[中文]/[CH]）
    - 后缀扩展支持 CHS/CHT/CH

    Args:
        filename: 文件名
        escape_strings: 需要移除的字符串列表

    Returns:
        NumberResult 番号识别结果（已解析 -C/-U/-UC/-CHS/-CHT/-CH 后缀）
    """
    original = filename

    # v3.0: 全角→半角归一化
    filename = normalize_fullwidth(filename)

    # v3.0: 方括号中字标记扫描（在 clean_filename 移除方括号前）
    bracket_chinese = detect_chinese_bracket(filename)

    # 🔴 2026-10-04：FC2 判据必须**最先**跑。
    # 原来它排在第 30+ 位，前面已有一堆宽松模式会先命中并吃掉 FC2 前缀：
    #   实测 `fc2ppv1234567`（无分隔符写法）→ 被 JAV 模式截成 `PPV-1234567`，
    #   **FC2 前缀丢失、类型判成 jav** ⇒ 后续按 JAV 源去搜必然刮不到。
    # FC2_PATTERN 的分隔符全是可选的，能同时覆盖
    #   FC2-1234567 / FC2_1234567 / FC2PPV-1234567 / fc2ppv1234567 四种写法。
    # 统一归一为 `FC2-{id}`（与站点 URL 及 fc2ppvdb 源一致，见 normalize_number）。
    if match := FC2_PATTERN.search(filename):
        number = re.sub(
            rf"^FC2{_FC2_SEP}(?:PPV{_FC2_SEP})?", "FC2-", match.group(), flags=re.IGNORECASE
        )
        return _apply_suffix(
            NumberResult(
                number=number.upper(),
                original=original,
                number_type=NumberType.FC2,
                confidence=0.95,
            ),
            bracket_chinese,
        )

    # 🔴 2026-10-19：HEYZO 判据同样必须**最先**跑（与上面 FC2 同理）。
    # 实测 `(Heyzo)(1009)ロリで巨乳なバスケ部マネージャー…` 提取为空 —— 根因是
    # clean_filename 的「去网站标记」`\([^\)]+\)` 先把 `(Heyzo)` 和 `(1009)` 当成
    # 网站标记删掉，等走到第 4 步 HEYZO_PATTERN.search(cleaned) 时已无痕迹。
    # 下方第 4 步的 cleaned 版本保留不动（覆盖非括号包裹的常规写法）。
    if match := HEYZO_PATTERN.search(filename):
        number = match.group().upper()
        number = number.replace("_", "-")
        if not number.startswith("HEYZO-"):
            number = "HEYZO-" + number.replace("HEYZO", "").strip("-_()")
        return _apply_suffix(
            NumberResult(
                number=number,
                original=original,
                number_type=NumberType.UNCENSORED,
                prefix="HEYZO",
                confidence=0.95,
            ),
            bracket_chinese,
        )

    # 先在原始文件名上尝试匹配带后缀的番号（传入 bracket_chinese）
    raw_suffix_result = _try_match_raw_with_suffix(filename, bracket_chinese)
    if raw_suffix_result:
        return raw_suffix_result

    # 再尝试直接在原始文件名上匹配（保留括号等结构）
    raw_result = _try_match_raw(filename)
    if raw_result:
        return _apply_suffix(raw_result, bracket_chinese)

    # 5. 欧美: EvilAngel.20.01.01（优先于 clean_filename，以免日期被清理）
    # 注意：此检查在 clean_filename 之前，因为 clean_filename 会移除数字前缀如 16.05.27
    if match := WESTERN_PATTERN.search(filename.lower().rstrip(".")):
        site, y, m, d = match.groups()
        number = f"{site}.{y}.{m}.{d}"
        return _apply_suffix(NumberResult(number=number, original=original, number_type=NumberType.WESTERN, confidence=0.90), bracket_chinese)

    # 5b. Pornhub 视频 ID（viewkey）：6a488932e1d19 或 ph6a488932e1d19
    # 修复(2026-10-03)：旧正则 [a-f0-9]{13} 只吃 a-f，而扫描器要求"必含 g-z"，
    # 导致扫描入库的真实 viewkey 在这里解不出来。改走全仓统一判据。
    if _ph := normalize_ph_viewkey(filename):
        return _apply_suffix(NumberResult(number=_ph.upper(), original=original, number_type=NumberType.PORNHUB, confidence=0.90), bracket_chinese)

    # 5c. 国产番号（2026-10-04）：MD-0263 / MDCM-0006 / OM-001
    # 🔴 必须排在 JAV_PATTERN 之前 —— 国产号与 JAV 号完全同形（XXX-NNNN），
    #    旧流程必然在第 7 步被 JAV_PATTERN 吃掉 ⇒ 判成 jav ⇒ chinese 源永不接手。
    #    判据 = 已知片商前缀白名单（不是猜中文，是猜**有穷的片商前缀集**）。
    if match := CHINESE_PATTERN.search(filename):
        prefix, digits, ep = match.group(1), match.group(2), match.group(3)
        number = f"{prefix.upper()}-{digits}" + (f"-{ep}" if ep else "")
        return _apply_suffix(NumberResult(number=number, original=original, number_type=NumberType.CHINESE, prefix=prefix.upper(), confidence=0.90), bracket_chinese)

    # 5d. 里番 ANI-2024-001（2026-04）
    if match := ANIME_PATTERN.search(filename):
        y, n = match.group(1), match.group(2)
        number = f"ANI-{y}-{n}"
        return _apply_suffix(NumberResult(number=number, original=original, number_type=NumberType.ANIME, prefix="ANI", confidence=0.90), bracket_chinese)

    cleaned = clean_filename(filename, escape_strings)

    # 1a. 東京熱 n / k 两系（n1234 / k1363，都是无码）
    # 🔴 2026-10-19 补：此前该规则只存在于 _classify_token 的 ③d（方括号 token 路径），
    #    **extract_number 主链里没有** ⇒ 语料 73 条全挂。实测样本：
    #      "k0111_kana_matsuura_oo.avi"  原提成 K0111_KANA_MATSUURA（应 K0111）
    #      "Tokyo Hot N0001 ~ Mai Kuramoto.avi" 原提成 N0001 ~ MAI KURAMOTO（应 N0001）
    #      "n1234.mp4" 虽能提出 N1234，但类型靠 _classify_token 才判 UNCENSORED，
    #      而 is_uncensored("N1234") 又是 True —— 三条链路判定不一致。
    #    来源：ref114-amane/src/amane/parsing/file_info.py:553
    #      if m := re.search(r"([^A-Z]|^)([NK]\d{4})(\D|$)", c):
    #          return m.group(2).lower(), ContentType.UNCENSORED
    #    🔴 前后边界断言**不能省**：
    #      - 前导 `([^A-Z]|)` 防 MK1234 / AN1234 / SNK1234 被切成 K1234
    #        （amane tests/parsing/test_file_info.py:252-255 有专门负例）
    #      - 后缀 `(\D|$)` 防把 K0111 后面的 _KANA_MATSUURA 一起吞进来
    if m := re.search(r"([^A-Za-z]|^)([NK]\d{4})(\D|$)", cleaned):
        return _apply_suffix(
            NumberResult(
                number=m.group(2).upper(),
                original=original,
                number_type=NumberType.UNCENSORED,
                prefix=m.group(2)[0].upper(),
                confidence=0.92,
            ),
            bracket_chinese,
        )

    # 1. 无码数字番号: 111111-111
    if number := normalize_uncensored_digit_number(cleaned):
        return _apply_suffix(NumberResult(number=number, original=original, number_type=NumberType.UNCENSORED, confidence=0.95), bracket_chinese)

    # 2. Mywife: Mywife No.1111
    if match := MYWIFE_PATTERN.search(cleaned):
        number = f"Mywife No.{match.group(1)}"
        return _apply_suffix(NumberResult(number=number, original=original, number_type=NumberType.MYWIFE, prefix="MYWIFE", confidence=0.95), bracket_chinese)

    # 2b. 无码聚合站独立番号 PACOPACOMAMA-123456（2026-10-04）
    # 🔴 实测被 JAV_PATTERN 吞成 jav ⇒ 无码模块永不接手。判据用站白名单，
    #    不能只看"前缀长"（SEFI-039 前缀也长，但那是里番）。
    if match := re.search(
        r"\b(PACOPACOMAMA|PACOMA|GACHIG?|GOCHI|LUXU|SIROSIMA)"
        r"[-_ ]?(\d{2,6})\b", cleaned, re.IGNORECASE,
    ):
        return _apply_suffix(NumberResult(
            number=f"{match.group(1).upper()}-{match.group(2)}",
            original=original, number_type=NumberType.UNCENSORED,
            prefix=match.group(1).upper(), confidence=0.90), bracket_chinese)

    # 2c. 里番片商号 SEFI-039（2026-10-04，实测 G:\TEST\动漫 样本）
    if match := re.search(
        r"\b(SEFI|KIN|BOMB|CUCU|HOTPOINT)\s*[-_]?\s*(\d{2,4})\b",
        cleaned, re.IGNORECASE,
    ):
        return _apply_suffix(NumberResult(
            number=f"{match.group(1).upper()}-{match.group(2)}",
            original=original, number_type=NumberType.ANIME,
            prefix=match.group(1).upper(), confidence=0.88), bracket_chinese)

    # 3. FC2: FC2-123456
    if match := FC2_PATTERN.search(cleaned):
        number = match.group().upper()
        number = re.sub(r"FC2[-_]?PPV[-_]?", "FC2-", number, flags=re.IGNORECASE)
        return _apply_suffix(NumberResult(number=number, original=original, number_type=NumberType.FC2, prefix="FC2", confidence=0.95), bracket_chinese)

    # 4. HEYZO: HEYZO-1234
    if match := HEYZO_PATTERN.search(cleaned):
        number = match.group().upper()
        number = number.replace("_", "-")
        if not number.startswith("HEYZO-"):
            number = "HEYZO-" + number.replace("HEYZO", "").strip("-_")
        return _apply_suffix(NumberResult(number=number, original=original, number_type=NumberType.UNCENSORED, prefix="HEYZO", confidence=0.95), bracket_chinese)

    # 4b. HEYDOUGA 三段式: HEYDOUGA-4030-123 / HEY-4030-123 (新支持)
    if match := HEYDOUGA_PATTERN.search(cleaned):
        p1, p2 = match.groups()
        number = f"HEYDOUGA-{p1}-{int(p2)}"  # 去 p2 前导 0
        return _apply_suffix(NumberResult(number=number, original=original, number_type=NumberType.UNCENSORED, prefix="HEYDOUGA", confidence=0.95), bracket_chinese)

    # 4c. GETCHU: GETCHU-12345 (新支持)
    if match := GETCHU_PATTERN.search(cleaned):
        number = f"GETCHU-{match.group(1)}"
        return _apply_suffix(NumberResult(number=number, original=original, number_type=NumberType.JAV, prefix="GETCHU", confidence=0.95), bracket_chinese)

    # 4d. GYUTTO: GYUTTO-12345 (新支持)
    if match := GYUTTO_PATTERN.search(cleaned):
        number = f"GYUTTO-{match.group(1)}"
        return _apply_suffix(NumberResult(number=number, original=original, number_type=NumberType.JAV, prefix="GYUTTO", confidence=0.95), bracket_chinese)

    # 4e. 东热 RED/SKY/EX 系列(无横线): RED0123 / SKY0123 / EX0012 (新支持)
    if match := TOKYO_HOT_PATTERN.search(cleaned):
        number = match.group(1).upper()
        return _apply_suffix(NumberResult(number=number, original=original, number_type=NumberType.UNCENSORED, confidence=0.90), bracket_chinese)

    # 4f. R18: R18-123 (新支持)
    if match := R18_PATTERN.search(cleaned):
        number = f"R18-{match.group(1)}"
        return _apply_suffix(NumberResult(number=number, original=original, number_type=NumberType.JAV, prefix="R18", confidence=0.90), bracket_chinese)

    # 4g. T28/T38: T28-557 / T38-123 (TMA 片商,提取正则补全)
    if match := T28_PATTERN.search(cleaned):
        number = match.group(1).upper()
        return _apply_suffix(NumberResult(number=number, original=original, number_type=NumberType.UNCENSORED, confidence=0.90), bracket_chinese)

    # 4h. IBW 带 z 后缀: IBW-123z (JavSP 特殊处理)
    if match := IBW_PATTERN.search(cleaned):
        number = f"{match.group(1).upper()}-{match.group(2)}"
        return _apply_suffix(NumberResult(number=number, original=original, number_type=NumberType.JAV, prefix="IBW", confidence=0.90), bracket_chinese)

    # === 4i. mdcx 借鉴特殊番号(P7.4)===
    # CW3D2DBD-11:无码 3D 番号
    if match := CW3D2DBD_PATTERN.search(cleaned):
        return _apply_suffix(NumberResult(number=match.group().upper(), original=original, number_type=NumberType.UNCENSORED, confidence=0.90), bracket_chinese)

    # MMR-AK089sp:素人字母组合番号(保留原始大小写,只把 MMR- 前缀转 MMR)
    # 注意:mdcx 原始行为保留大小写,故不调用 _apply_suffix(它会强制 upper)
    if match := MMR_PATTERN.search(cleaned):
        number = match.group().replace("MMR-", "MMR").replace("mmr-", "MMR")
        result = NumberResult(number=number, original=original, number_type=NumberType.AMATEUR, prefix="MMR", confidence=0.90)
        if bracket_chinese:
            result.is_chinese = True
        result.formatted = compute_formatted(result)
        return result

    # MD-0165-1:带分集的 MD 番号(排除 MDVR)
    # 🔴 2026-10-04：MD 系列是**国产麻豆**番号（实测样本 MD-0263/MDCM-0006/MDL-0009-1），
    #    旧代码判成 JAV ⇒ 永远进不了 chinese 模块。已改判 CHINESE。
    #    （CHINESE_PATTERN 在更早的第 5c 步已覆盖大部分情况，这里是
    #     cleaned 之后仍残留的形态，如全角/符号变体。）
    if "MDVR" not in cleaned.upper():
        if match := MD_PATTERN.search(cleaned):
            number = match.group(1).upper()
            return _apply_suffix(NumberResult(number=number, original=original, number_type=NumberType.CHINESE, prefix="MD", confidence=0.85), bracket_chinese)

    # XXX-AV-11111 / MKY-A-11111
    if match := XXX_AV_PATTERN.search(cleaned):
        return _apply_suffix(NumberResult(number=match.group().upper(), original=original, number_type=NumberType.UNCENSORED, confidence=0.90), bracket_chinese)
    if match := MKY_PATTERN.search(cleaned):
        return _apply_suffix(NumberResult(number=match.group().upper(), original=original, number_type=NumberType.UNCENSORED, confidence=0.90), bracket_chinese)

    # H4610-ki111111 / C0930-ki221218 / H0930-ori1665
    if match := H4610_PATTERN.search(cleaned):
        return _apply_suffix(NumberResult(number=match.group().upper(), original=original, number_type=NumberType.UNCENSORED, confidence=0.90), bracket_chinese)

    # KIN8-111 / KIN8TENGOKU-111
    if match := KIN8_PATTERN.search(cleaned):
        number = match.group().upper().replace("TENGOKU", "-").replace("--", "-")
        return _apply_suffix(NumberResult(number=number, original=original, number_type=NumberType.UNCENSORED, confidence=0.90), bracket_chinese)

    # S2MBD-002 / MCB3DBD-33
    if match := S2MBD_PATTERN.search(cleaned):
        return _apply_suffix(NumberResult(number=match.group().upper(), original=original, number_type=NumberType.UNCENSORED, confidence=0.90), bracket_chinese)
    if match := MCB3DBD_PATTERN.search(cleaned):
        return _apply_suffix(NumberResult(number=match.group().upper(), original=original, number_type=NumberType.UNCENSORED, confidence=0.90), bracket_chinese)

    # TH101-140-112594(TMA 片商特殊番号,mdcx 行为:转小写)
    # 注意:不调用 _apply_suffix,因为 mdcx 强制 .lower()
    if match := TH101_PATTERN.search(cleaned):
        number = match.group().lower()
        result = NumberResult(number=number, original=original, number_type=NumberType.JAV, confidence=0.90)
        if bracket_chinese:
            result.is_chinese = True
        result.formatted = compute_formatted(result)
        return result

    # 前导零修正:ssni00644 → ssni-644
    if match := LEADING_ZERO_PATTERN.search(cleaned):
        number = f"{match.group(1).upper()}-{match.group(2)}"
        return _apply_suffix(NumberResult(number=number, original=original, number_type=NumberType.JAV, confidence=0.85), bracket_chinese)

    # h_173mega05:FANZA CDN 番号
    if match := H_FANZA_PATTERN.search(cleaned):
        a, b = match.groups()
        number = f"{a}-{b}"
        return _apply_suffix(NumberResult(number=number.upper(), original=original, number_type=NumberType.UNCENSORED, confidence=0.85), bracket_chinese)

    # 5. 欧美: EvilAngel.20.01.01
    if match := WESTERN_PATTERN.search(cleaned):
        site, y, m, d = match.groups()
        number = f"{site}.{y}.{m}.{d}"
        return _apply_suffix(NumberResult(number=number, original=original, number_type=NumberType.WESTERN, confidence=0.90), bracket_chinese)

    # 6. 素人番号: 259luxu-1456 / 200GANA3414（无横杠）/ 200GANA-3414-C
    if match := AMATEUR_PATTERN.search(cleaned):
        number = _normalize_amateur(match.group())
        return _apply_suffix(NumberResult(number=number, original=original, number_type=NumberType.AMATEUR, confidence=0.85), bracket_chinese)

    # 7. 标准 JAV: ABC-123（先尝试带横线）
    if match := JAV_PATTERN.search(cleaned):
        number = match.group().upper()
        return _apply_suffix(NumberResult(number=number, original=original, number_type=NumberType.JAV, confidence=0.90), bracket_chinese)

    # 8. 尝试各种分隔符的番号: ABC_123, ABC.123, ABC 123 -> ABC-123
    normalized = re.sub(r"[_.\s]", "-", cleaned)
    if match := re.search(r"([A-Za-z]{2,})-(\d{2,})", normalized):
        prefix, digits = match.groups()
        number = f"{prefix.upper()}-{digits}"
        return _apply_suffix(NumberResult(number=number, original=original, number_type=NumberType.JAV, prefix=prefix.upper(), confidence=0.85), bracket_chinese)

    # 9. 尝试无横线番号: ABC123 -> ABC-123
    if match := re.search(r"([A-Za-z]{2,})(\d{2,})", cleaned):
        prefix, digits = match.groups()
        number = f"{prefix.upper()}-{digits}"
        return _apply_suffix(NumberResult(number=number, original=original, number_type=NumberType.JAV, prefix=prefix.upper(), confidence=0.85), bracket_chinese)

    # 9b. 移植自 JavSP avid.py:)( 分隔符修正
    # 某些文件名用 )( 作为分隔符(如 ABC-123(DEF-456)),替换为 - 后重试
    if ")(" in cleaned:
        retry = cleaned.replace(")(", "-")
        if match := re.search(r"([A-Za-z]{2,})-(\d{2,})", retry):
            prefix, digits = match.groups()
            number = f"{prefix.upper()}-{digits}"
            return _apply_suffix(NumberResult(number=number, original=original, number_type=NumberType.JAV, prefix=prefix.upper(), confidence=0.80), bracket_chinese)

    # 9c. 移植自 JavSP avid.py:域名移除重试
    # 文件名含 .com/.net/.app/.xyz 后缀时,移除后重试
    # 注意:只匹配纯字母域名(2-10 字母),避免误伤番号中的数字
    domain_match = re.search(r"[A-Za-z]{2,10}\.(COM|NET|APP|XYZ)\b", cleaned, re.IGNORECASE)
    if domain_match:
        no_domain = cleaned[:domain_match.start()] + cleaned[domain_match.end():]
        no_domain = re.sub(r"[-_. ]{2,}", " ", no_domain).strip("-_. ")
        if no_domain and no_domain != cleaned:
            if match := re.search(r"([A-Za-z]{2,})-?(\d{2,})", no_domain):
                prefix, digits = match.groups()
                number = f"{prefix.upper()}-{digits}"
                return _apply_suffix(NumberResult(number=number, original=original, number_type=NumberType.JAV, prefix=prefix.upper(), confidence=0.80), bracket_chinese)

    # 10. 兜底
    if cleaned and not re.match(r"^[a-zA-Z]+$", cleaned) and not re.match(r"^\d+$", cleaned):
        if re.search(r"[A-Za-z]", cleaned) and re.search(r"\d", cleaned):
            return _apply_suffix(NumberResult(number=cleaned, original=original, number_type=NumberType.UNKNOWN, confidence=0.5), bracket_chinese)

    return NumberResult(number="", original=original, number_type=NumberType.UNKNOWN, confidence=0.0)


# 方括号/圆括号内可能的番号形态（2026-10-04 大幅扩展）。
# 🔴 旧式 `\[([A-Za-z]{2,}-\d{2,}[A-Za-z]?)\]` 只有 3 个真实缺口，
#    全部由 G:\TEST 实测样本暴露：
#   ① 三段式    [HEYDOUGA-4169-024]   ← `\d{2,}[A-Za-z]?` 不允许再跟一段 -NNN
#   ② 下划线数字 [012213_831]        ← 完全不含字母，正则要求 {2,} 个字母
#   ③ 六位日期式 [062511-734]        ← 同上，纯数字+分隔符+数字
#   ④ 里番片商号 [SEFI-039]          ← 能匹配但硬编码判成 JAV
# ⇒ 全部返回 None ⇒ 落进 unknown 兜底 ⇒ 永不刮削。
_BRACKET_TOKEN_RE = re.compile(r"[\[\(]([^\[\]\(\)]{2,40})[\]\)]")


def _classify_token(token: str) -> Optional[NumberResult]:
    """判定一个候选 token（来自方括号/独立片段）是否为番号，返回类型化结果。

    按**特异性从高到低**判定：FC2 → 无码数字 → HEYZO/HEYDOUGA → 里番 ANI
    → 国产片商前缀 → 标准 JAV。顺序颠倒会让 MD-0263 / 012213_831 被
    宽松的 JAV 规则先吃掉。
    """
    t = token.strip()
    if not t:
        return None
    # 去掉结尾常见噪声
    t = re.sub(r"[-_. ]+$", "", t)
    if not t or len(t) < 3:
        return None

    upper = t.upper()

    # ① FC2
    if m := FC2_PATTERN.fullmatch(upper):
        num = re.sub(r"^FC2[-_]?(?:PPV[-_]?)?", "FC2-", m.group(), flags=re.IGNORECASE)
        return NumberResult(num.upper(), "", NumberType.FC2, prefix="FC2", confidence=0.95)

    # ② 无码数字 6 位头 + 2~4 位尾（012213_831 / 062511-734 / 111111-111）
    if m := re.fullmatch(r"(\d{6})[-_](\d{2,4})", upper):
        return NumberResult(f"{m.group(1)}-{m.group(2)}", "", NumberType.UNCENSORED, confidence=0.95)

    # ③ 无码片商前缀（1pondo/10musume/caribbean/pacopacomama + 数字）
    if m := UNCENSORED_PREFIX_PATTERN.fullmatch(upper.replace(" ", "-")):
        return NumberResult(f"{m.group('head')}-{m.group('tail')}", "", NumberType.UNCENSORED, confidence=0.95)

    # ③b. 无码聚合站独立番号（PACOPACOMAMA-123456 / SIRO-1234 / GACHI-549）
    # 🔴 旧流程在这里直接落到 ⑧ 的宽松 JAV 规则 —— `PACOPACOMAMA-123456`
    #    字面上就是 `[A-Za-z]+-数字`，被判成 jav ⇒ 无码模块永不接手。
    #    但**不能**把所有长前缀都当无码（如 SEFI-039 是里番片商号），
    #    故用无码站白名单精确判定。
    # 🔴 2026-10-20：内联正则改为共享 UNCENSORED_AGGREGATE_STUDIOS 表
    #    （get_number_type 也读它，消除两套判定漂移，见该表注释）。
    if m := _AGGREGATE_STUDIO_RE.fullmatch(upper):
        return NumberResult(f"{m.group(1)}-{m.group(2)}", "",
                            NumberType.UNCENSORED, prefix=m.group(1), confidence=0.90)

    # ③c. 里番片商号（SEFI-039 / KIN-001 / BOMB-012 …）
    # 实测 G:\TEST\动漫 样本 `[SEFI-039]`。这些是**同人动画**的片商编号，
    # 形似 JAV 但语义上是里番 ⇒ 必须归 anime，否则进 jav 模块查无此片。
    # 🔴 2026-10-20：内联正则改为共享 ANIME_STUDIOS 表（get_number_type 也读它）。
    if m := _ANIME_STUDIO_RE.fullmatch(upper):
        return NumberResult(f"{m.group(1)}-{m.group(2)}", "",
                            NumberType.ANIME, prefix=m.group(1), confidence=0.88)

    # ③d. 東京熱 n / k 两系（n1234 / K1363）——都是无码
    # 🔴 2026-10-18 补：来源参考库 ref114-amane commit b7404bc5（#439）。
    #    实测漏收：`K1363.mp4` 提取出 K1363 但 number_type=UNKNOWN ⇒ 永不刮削；
    #    `n1234.mp4` 更糟——提取出 N1234 但类型也是 UNKNOWN，而 is_uncensored("N1234")
    #    却返回 True，**提取链路与 is_uncensored 两套判定漂移**。
    # ⚠️ 前导约束 `(?<![A-Z])` 不能省：否则 "MK1234" 会被切成 K1234 误判无码
    #    （amane 的测试用例明确 MK1234 仍是有码番号）。
    if m := re.fullmatch(r"(?<![A-Z])[NK]\d{4}", upper):
        return NumberResult(m.group().upper(), "", NumberType.UNCENSORED,
                            prefix=m.group()[0].upper(), confidence=0.90)

    # ④ HEYZO
    if m := HEYZO_PATTERN.fullmatch(upper):
        return NumberResult(m.group().upper().replace("_", "-"), "", NumberType.UNCENSORED, prefix="HEYZO", confidence=0.95)

    # ⑤ HEYDOUGA 三段式
    if m := HEYDOUGA_PATTERN.fullmatch(upper):
        return NumberResult(f"HEYDOUGA-{m.group(1)}-{int(m.group(2))}", "", NumberType.UNCENSORED, prefix="HEYDOUGA", confidence=0.95)

    # ⑥ 里番 ANI-YYYY-NNN
    if m := ANIME_PATTERN.fullmatch(upper):
        return NumberResult(f"ANI-{m.group(1)}-{m.group(2)}", "", NumberType.ANIME, prefix="ANI", confidence=0.92)

    # ⑦ 国产片商前缀
    if m := CHINESE_PATTERN.fullmatch(upper):
        num = f"{m.group(1).upper()}-{m.group(2)}" + (f"-{m.group(3)}" if m.group(3) else "")
        return NumberResult(num, "", NumberType.CHINESE, prefix=m.group(1).upper(), confidence=0.92)

    # ⑧ 标准 JAV：字母{2,}-数字{2,}[字母?][-数字?]（含 -1 分集）
    if m := re.fullmatch(r"([A-Za-z]{2,})-(\d{2,6})([A-Za-z]?)(?:-(\d{1,2}))?", upper):
        # ⑧a. 无码短片商白名单（CZ-012 / CRB-48 …）与长字母无码片商（SMBD-005 …）
        # 🔴 形态与 JAV 完全同形，只能靠白名单区分。实测 G:\TEST\无码 样本
        #    `[2014-08-01][CZ-012]…` 被判成 jav ⇒ 无码模块永不接手。
        # 🔴 2026-10-18：补 UNCENSORED_LONG_STUDIOS（SMBD/DRGBD/SMDV），
        #    来源 ref114-amane b7404bc5 / e4bef99b，漏收时同样被判 jav。
        if (m.group(1) in UNCENSORED_SHORT_STUDIOS
                or m.group(1) in UNCENSORED_LONG_STUDIOS):
            num = f"{m.group(1)}-{m.group(2)}" + (f"-{m.group(4)}" if m.group(4) else "")
            return NumberResult(num, "", NumberType.UNCENSORED, prefix=m.group(1), confidence=0.90)
        num = f"{m.group(1)}-{m.group(2)}{m.group(3)}" + (f"-{m.group(4)}" if m.group(4) else "")
        return NumberResult(num, "", NumberType.JAV, prefix=m.group(1).upper(), confidence=0.95)

    # ⑨ 无横线 JAV：ABP123 / SEFI039
    if m := re.fullmatch(r"([A-Za-z]{2,})(\d{3,6})", upper):
        # ⑨a. 无横线的长字母无码片商（drgbd046 / smdv029）
        # 🔴 2026-10-18 补：与 ⑧a 同理，漏了会被判 JAV ⇒ 无码源不接手。
        if m.group(1) in UNCENSORED_LONG_STUDIOS:
            return NumberResult(f"{m.group(1)}-{m.group(2)}", "",
                                NumberType.UNCENSORED, prefix=m.group(1), confidence=0.90)
        return NumberResult(f"{m.group(1)}-{m.group(2)}", "", NumberType.JAV, prefix=m.group(1).upper(), confidence=0.85)

    return None


def _try_match_raw(filename: str) -> Optional[NumberResult]:
    """在原始文件名上尝试匹配（不经过 clean_filename 处理）

    🔴 2026-10-04 重构：旧实现只做一次方括号内 `[A-Za-z]{2,}-数字` 的
    方括号匹配，且**硬编码判成 JAV**。真实样本暴露 4 个缺口（见
    _BRACKET_TOKEN_RE 上方注释）。现在改为：扫描全部方括号/圆括号 token，
    逐个交给 _classify_token() 做分类型判定，并按「方括号命中优先、
    整体串次之」的顺序取第一个成功项。
    """
    name = os.path.splitext(filename)[0]

    best: Optional[NumberResult] = None
    for m in _BRACKET_TOKEN_RE.finditer(name):
        token = m.group(1)
        # 跳过中字标记 / 频道名 / 站点名等噪声
        low = token.lower().strip()
        if low in ("chs", "cht", "ch", "c", "u", "uc", "cu", "4k", "1080p",
                   "hd", "fhd", "hevc", "x264", "x265", "mp4", "channel"):
            continue
        if re.fullmatch(r"(19|20)\d{2}[-/.]\d{1,2}[-/.]\d{1,2}", low):  # 纯日期
            continue
        r = _classify_token(token)
        if r:
            r.original = filename
            return r

    # 方括号没命中 → 整体串里找（去掉扩展名的完整 token）
    r = _classify_token(name)
    if r:
        r.original = filename
        return r

    # 仍没有 → 整串按无横线/带横线宽松匹配（保留旧行为兜底）
    if m := re.search(r"\[([A-Za-z]{2,}-\d{2,}[A-Za-z]?)\]", name):
        return NumberResult(number=m.group(1).upper(), original=filename,
                            number_type=NumberType.JAV, confidence=0.95)
    return best


def normalize_number(number: str) -> str:
    """
    标准化番号格式

    Args:
        number: 原始番号

    Returns:
        标准化后的番号
    """
    # 统一大写
    number = number.upper()

    # 统一分隔符
    number = number.replace("_", "-")

    # 去除多余空格
    number = number.strip()

    # FC2 特殊处理
    if "FC2" in number:
        number = re.sub(r"FC2[-_]?PPV[-_]?", "FC2-", number)
        number = re.sub(r"FC2-+", "FC2-", number)

    # 🔴 2026-11-06：与 extract_number 的归一保持同一口径，避免 DB 里已有
    #   SONE-00035 与新提取的 SONE-035 被当成两部片（查重键=(番号,分卷)）。
    number = _normalize_padded_catalog_number(number)
    return number


def compute_formatted(result: NumberResult) -> str:
    """根据番号类型计算标准刮削格式

    各模块爬虫期望的格式不同，此处做统一转换：

    - JAV: ABC-123 → ABC-123（不���）
    - FC2: FC2-4786921 → FC2-4786921（不变）
    - HEYZO: HEYZO-0407 → 0407（仅数字，HeyzoCrawler 需要）
    - 其他无码: 111111-111 → 111111-111（不变）
    - 麻豆: MD-0263 → MD0263（去掉连字符用于站内搜索）
    - Pornhub: viewkey 不变
    - 欧美: site.yy.mm.dd → 不变（小写，爬虫 GraphQL 查询用）
    - 素人: 259luxu-1456 → 不变
    """
    if result.number_type == NumberType.UNCENSORED and result.prefix == "HEYZO":
        # HEYZO: 仅数字
        digits = re.sub(r'[^\d]', '', result.number)
        return digits[-4:].zfill(4) if digits else result.number

    if result.number_type == NumberType.JAV or result.number_type == NumberType.FC2:
        # JAV/FC2: 直接使用 number
        # 但 MD/OM 前缀的番号是国产麻豆格式，需要去掉连字符用于站内搜索
        if result.prefix and re.match(r'^MD|OM', result.prefix, re.I):
            return result.number.replace("-", "")
        if re.match(r'^MD[A-Z-]*\d{4,}', result.number.upper()):
            return result.number.replace("-", "")
        return result.number

    if result.number_type == NumberType.PORNHUB:
        # Pornhub: viewkey 不变
        return result.number

    if result.number_type == NumberType.WESTERN:
        # 欧美: 小写，保持 site.yy.mm.dd
        return result.number.lower()

    if result.number_type == NumberType.UNKNOWN:
        return result.number

    # 默认: 去掉连字符（麻豆等国产模块的搜索格式）
    return result.number.replace("-", "")


def get_number_type(number: str) -> NumberType:
    """
    获取番号类型

    Args:
        number: 番号

    Returns:
        NumberType 番号类型
    """
    # 直接使用正则匹配番号类型（不通过 extract_number 的完整流程）
    upper = number.upper()

    # FC2
    if upper.startswith("FC2"):
        return NumberType.FC2

    # 纯 13 位 a-z0-9 且必含 g-z → Pornhub viewkey
    # 修复(2026-10-03)：旧式 ^[A-F0-9]{13}$ 与扫描器判据不一致，见 is_valid_ph_viewkey
    if is_valid_ph_viewkey(number):
        return NumberType.PORNHUB

    # HEYZO
    if upper.startswith("HEYZO"):
        return NumberType.UNCENSORED

    # 无码数字
    if re.match(r"\d{6}-\d{2,4}$", number):
        return NumberType.UNCENSORED

    # 東京熱 n / k 两系（n1234 / K1363）——无码
    # 🔴 2026-10-18 补（來源 ref114-amane b7404bc5）：此前漏认 ⇒ UNKNOWN，
    #    与 is_uncensored 的判定漂移。放在「标准 JAV」之前，虽然 JAV 规则
    #    要求横线本来吃不掉它们，但显式声明避免将来规则变动时被误吃。
    if re.match(r"[nk]\d{4}", number, re.IGNORECASE):
        return NumberType.UNCENSORED

    # 🔴 2026-10-20 修：国产/无码片商白名单必须在「标准 JAV」**之前**判。
    #    旧实现是反的：白名单放在 JAV 规则之后（注释却写着"先查白名单再落 JAV"，
    #    实现与注释相反）。而 MD-0263 / OM-001 / DRGBD-045 / SIRO-1234 字面全部
    #    命中 `[A-Z]{2,}-\d{2,}` ⇒ 旧国产分支对主形态是**死代码**，
    #    get_number_type 从未返回过 CHINESE；旧实现也完全不读
    #    UNCENSORED_SHORT/LONG_STUDIOS（DRGBD-045 实测判 JAV）。
    #    与 _classify_token 的 ⑦/⑧a 对齐，消除「提取链路 vs 类型链路」漂移。
    #    实测影响面：provider.py:223 按 get_number_type 选爬虫 ⇒ 判错即选错源。
    #    ⚠️ 尾巴允许可选分集号（MDLM-0009-1），与 CHINESE_PATTERN 的
    #       `(?:[-_](\d{1,2}))?` 一致——否则国产分集会重新漂移回 JAV。
    if m := re.match(r"([A-Za-z]{2,})[-_]?(\d{2,6})(?:[-_]?\d{1,2})?$", upper):
        head = m.group(1)
        if (head in UNCENSORED_SHORT_STUDIOS or head in UNCENSORED_LONG_STUDIOS
                or head in UNCENSORED_AGGREGATE_STUDIOS):
            return NumberType.UNCENSORED
        if head in ANIME_STUDIOS:
            return NumberType.ANIME
        if head in CHINESE_STUDIO_PREFIXES:
            return NumberType.CHINESE

    # 标准 JAV
    if re.match(r"[A-Z]{2,}-\d{2,}", upper):
        return NumberType.JAV

    # 素人（复用 AMATEUR_PATTERN，避免与 extract_number 判定漂移；
    # 且它以数字开头，不会被下面的「标准 JAV」吃掉）
    if AMATEUR_PATTERN.match(upper):
        return NumberType.AMATEUR

    # 欧美
    if re.match(r"[A-Za-z]+\.\d{2}\.\d{2}\.\d{2}", number):
        return NumberType.WESTERN

    # Mywife
    if upper.startswith("MYWIFE"):
        return NumberType.MYWIFE

    # 里番 ANI-2024-001
    if ANIME_PATTERN.fullmatch(upper) or upper.startswith("ANI-"):
        return NumberType.ANIME

    return NumberType.UNKNOWN


# ============================================
# 模块推断（2026-10-04 新增，全仓唯一口径）
# ============================================
# 🔴 旧实现只有两处，且都不可靠：
#   1) read_only_service._guess_module() —— 只认「国产/无码/欧美」几个中文词，
#      且**只扫完整路径**，目录名写「有码/里番/动漫」全部落 jav。
#   2) 扫描入库时根本没走模块推断，纯靠用户手选模块。
# 结果：番号类型（NumberType）与模块归属各行其是，
# MD-0263 判成 jav 就永远进不了 chinese 模块，源按 module 隔离 ⇒ 刮不到。
#
# 新口径（优先级从高到低）：
#   1) 路径里的**中文目录名**（有码/无码/国产/欧美/里番/FC2/pornhub）——最强信号
#   2) 番号类型（NumberType）
#   3) 兜底 jav

# 中文/英文目录名 → 模块。键统一小写。
MODULE_DIR_KEYWORDS: dict[str, str] = {
    # 国产
    "国产": "chinese", "麻豆": "chinese", "madou": "chinese",
    "偶蜜": "chinese", "chinese": "chinese",
    # 无码
    "无码": "uncensored", "uncensored": "uncensored",
    # 里番 / 动漫
    "里番": "anime", "动漫": "anime", "anime": "anime",
    # 欧美
    "欧美": "western", "western": "western",
    # FC2
    "fc2": "fc2",
    # Pornhub
    "pornhub": "pornhub",
    # 有码（放最后，避免「国产无码」这类混合名误命中前面的键）
    "有码": "jav", "jav": "jav",
}


def infer_module_from_path(filepath: str) -> Optional[str]:
    """从**路径**推断模块（中文目录名优先）。

    只看路径，不看番号 —— 番号推断在 infer_module() 里做。
    命中即返回，未命中返回 None 交由上层用番号兜底。
    """
    if not filepath:
        return None
    p = filepath.replace("\\", "/").lower()
    # 逐段扫（目录名），并集命中；取**路径中最靠后**的命中段
    # （更贴近实际归属：/媒体库/国产/麻豆传媒/xxx/ 里的最后命中）
    best_pos = -1
    best_mod: Optional[str] = None
    for seg in p.split("/"):
        for kw, mod in MODULE_DIR_KEYWORDS.items():
            if kw in seg:
                pos = p.rfind(seg)
                if pos > best_pos:
                    best_pos = pos
                    best_mod = mod
    return best_mod


def infer_module(
    filepath_or_name: str = "",
    number_result: Optional["NumberResult"] = None,
    number: str = "",
) -> str:
    """推断影片归属模块 —— 全仓唯一口径。

    优先级：路径中文目录名 > 番号类型 > 番号前缀 > jav。
    供扫描器 / 批量刮削 / 手动刮削路由共用，避免各写一套。
    """
    mod = infer_module_from_path(filepath_or_name)
    if mod:
        return mod

    if number_result is None and number:
        try:
            number_result = extract_number(number)
        except Exception:
            number_result = None

    code = (number_result.number if number_result else number) or ""
    ntype = number_result.number_type if number_result else (
        get_number_type(code) if code else NumberType.UNKNOWN
    )

    # NumberType → module
    if ntype == NumberType.FC2:
        return "fc2"
    if ntype == NumberType.PORNHUB:
        return "pornhub"
    if ntype == NumberType.WESTERN:
        return "western"
    if ntype == NumberType.UNCENSORED or ntype == NumberType.AMATEUR:
        return "uncensored"
    if ntype == NumberType.CHINESE:
        return "chinese"
    if ntype == NumberType.ANIME:
        return "anime"
    if ntype == NumberType.MYWIFE:
        return "uncensored"

    # unknown：再从番号/文件名里找片商词
    text = f"{code} {filepath_or_name}".lower()
    if any(h in text for h in CHINESE_STUDIO_HINTS):
        return "chinese"
    if any(h in text for h in ANIME_HINTS):
        return "anime"
    if is_uncensored(code):
        return "uncensored"
    return "jav"


def extract_number_from_path(
    filepath: str,
    escape_strings: Optional[list[str]] = None,
) -> NumberResult:
    """从文件路径提取番号(含父目录回退)

    移植自 JavSP avid.py:get_id 的父目录递归回退逻辑

    当文件名无意义(如 unknown.mp4, video1.mp4)时,
    使用父目录名(常为番号命名)再试。

    Args:
        filepath: 文件路径(如 "/movies/ABC-123/unknown.mp4")
        escape_strings: 需要移除的字符串列表

    Returns:
        NumberResult 番号识别结果

    示例:
        >>> extract_number_from_path("/movies/ABC-123/unknown.mp4").number
        'ABC-123'
        >>> extract_number_from_path("/movies/SSIS-001/video1.mp4").number
        'SSIS-001'
    """
    # 先尝试从文件名提取
    filename = os.path.basename(filepath) if filepath else ""
    result = extract_number(filename, escape_strings)

    # 如果文件名提取失败或置信度低,尝试父目录名
    if result.number and result.confidence >= 0.85:
        return result

    # 递归回退到父目录
    parent = os.path.dirname(filepath)
    while parent:
        parent_name = os.path.basename(parent)
        if not parent_name:
            break
        # 跳过常见无意义目录名
        if parent_name.lower() in (
            "movies", "videos", "downloads", "media", "adult",
            "jav", "video", "movie", "未分类", "unknown",
        ):
            break
        # 尝试从父目录名提取
        parent_result = extract_number(parent_name, escape_strings)
        if parent_result.number and parent_result.confidence >= 0.85:
            return parent_result
        # 继续向上回退
        parent = os.path.dirname(parent)

    return result


# ── 番号错配通用校验（2026-12-12 P1，ref141-javinizer-go ca9735a 等一组 fix）──
_JAV_CODE_SHAPE_RE = re.compile(r"^[A-Z]{2,6}-?\d{2,6}$", re.IGNORECASE)
# 版本后缀（-C/中文版、-UC、-U）——同一作品的合法变体，比对前先剥掉。
_JAV_VERSION_SUFFIX_RE = re.compile(r"-?(?:UC|C|U)$")


def _jav_match_key(code: str):
    """JAV 番号比对 key = (字母前缀, 数字 int)；非标准形态返回 None 放行。

    🔴 2026-12-12 修复：不能复用 `normalize_number` 判前导零——它只归特定前缀，
    `ABP-998`→`ABP998` 而 `ABP-0998`→`ABP0998`，会误杀正常番号（实测误杀 1/19）。
    这里按 code_verify._strong_norm 的成熟口径：字母段保留、数字段 int 化去前导零。
    """
    s = _JAV_VERSION_SUFFIX_RE.sub("", code.strip().upper())
    if not _JAV_CODE_SHAPE_RE.match(s):
        return None
    m = re.match(r"^([A-Z]{2,6})-?(\d{2,6})$", s)
    return (m.group(1), int(m.group(2))) if m else None


def scraped_code_matches(expected: str, scraped: str) -> bool:
    """判断爬虫返回番号是否与请求番号一致（防「返回另一部作品」）。

    🔴 2026-12-12（ref141-javinizer-go ca9735a/0aa9019、ref43 libredmm 实测）：
      多个站点会把请求番号归一到**另一部作品**（libredmm 把 SSIS-001-4K 归一成
      SSIS-014；AVEntertainment/DLgetchu 同理）。若源声明了精确匹配却返回不同番号，
      合并时会把错片的标题/演员/封面写进目标文件。

    设计原则（避免误杀，务必保留）：
      1. 只在**两边都是标准 JAV 番号形态**（`ABC-123`）时才判定，中文/PH/欧美/FC2
         番号形态不同 ⇒ 一律返回 True 放行，交给各自模块的专属校验。
      2. 归一化口径复用 `normalize_number()`（含前导零：`SONE-00035`→`SONE-035`）
         与 `split_code_and_part()`（剥掉 `-CD1`/`part2` 分卷尾巴）。
      3. 容忍字母版本后缀 `-C`/`-UC`/`C`（同一作品的中文/破解版）。
      4. 请求或返回任一为空/非 JAV 形态 ⇒ 无法可靠判定 ⇒ 放行。

    Args:
        expected: 本轮请求的番号
        scraped: 爬虫返回结果的 code

    Returns:
        True=一致或无法判定（放行）；False=明确是另一部作品（应丢弃该结果）
    """
    if not expected or not scraped:
        return True
    exp_up = str(expected).strip().upper()
    got_up = str(scraped).strip().upper()
    req_base, _ = split_code_and_part(exp_up)
    got_base, _ = split_code_and_part(got_up)
    # split_code_and_part 对部分无横线写法（如 SSIS014）返回 None，
    # 回退到原串继续判定，避免错片因「拆不出」而被放行。
    req_base = req_base or exp_up
    got_base = got_base or got_up
    # 只对标准 JAV 番号形态启用；其它形态（中文/PH/FC2/纯数字等）不在此管
    req_key = _jav_match_key(req_base)
    got_key = _jav_match_key(got_base)
    if req_key is None or got_key is None:
        return True  # 非标准形态（含已剥版本后缀后仍不合规）⇒ 放行
    if req_key == got_key:
        return True
    # 走到这里 = 字母前缀或数字主体不同 ⇒ 明确是另一部作品
    return False
