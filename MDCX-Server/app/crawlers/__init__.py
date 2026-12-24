"""
站点刮削器模块
"""

from app.crawlers.base import BaseCrawler, ScrapeResult
from app.crawlers.provider import (
    CrawlerProvider,
    register_crawler,
    get_crawler,
    get_crawlers_for_number,
    list_crawlers,
)

# 导入原始爬虫以触发注册
from app.crawlers import javbus, javdb, fc2, avsox, avmoo, javdatabase, javbooks

# TheJavDB 开放 API 爬虫（免 Cookie 绕 CF，见 javdbapi.py 头部版本追踪说明）。
# 2026-09-07 起注册名为 "thejavdb"（显示名 TheJavDB (API)），旧名 "javdbapi" 保留为别名，
# 模块文件名暂不变（本行注释与下方 __all__ 的 javdbapi 均指文件/模块对象）。
from app.crawlers import javdbapi

# 顶层 DMM/FANZA 网页爬虫（name="dmm_web"）。注意 md/dmm.py 是另一套 GraphQL
# API 爬虫（name="dmm"），两者都需注册；若漏导入，refill 传 dmm_web 会"未找到爬虫"。
from app.crawlers import dmm

# 导入 md 爬虫（包含 fc2ppvdb/fc2club 等，会自动注册）
from app.crawlers import md

# 导入 MDCX 迁移爬虫以触发注册（dmm/theporndb 已通过 md/western 导入，此处不再重复）
from app.crawlers.md import (
    airav, airav_cc, avbase, avsex, cableav, cnmdb, dahlia,
    faleno, fantastica, fc2club, fc2hub, fc2ppvdb, freejavbt, getchu,
    getchu_dl, giga, hdouban, hscangku, iqqtv, jav321, javday,
    javdb_new, javlibrary, kin8, love6, lulubar, madouqu, mdtv,
    mgstage, missav, mmtv, mywife, official, prestige,
    theporndb_movies, xcity,
)

# 导入无码站点爬虫
from app.crawlers import uncensored, uncensored_detail

# 导入 FC2 扩展爬虫
from app.crawlers import fc2_extended, fc2_extended_detail
from app.crawlers import fc2_enhanced

# FC2 JavBus 补全爬虫（演员/高清封面，多源合并一员；参考 ref107-garage javbus 解析）
from app.crawlers import fc2_javbus

# FC2DB 补充源（2026-11-06 实测：/work/<id>/ 直出标题/封面/标签/演员/发售日）
from app.crawlers import fc2db

# 导入欧美刮削器（Vixen / NaughtyAmerica / AdultTime / AyloAPI / Aggregate / Stash）
from app.crawlers.western import vixen_network, naughtyamerica, adulttime, aylo_api, theporndb
from app.crawlers import western_aggregate
from app.crawlers import pornhub
from app.crawlers import pornhub_api
from app.services import stash_scraper_bridge

# 导入国产模块增强爬虫
from app.crawlers import chinese

# 导入本次迁移新增爬虫
from app.crawlers import dmm_api, missav_api, av123, myjav, javmost, javxx, javsb, javplace, javmenu, heyzo

# LibreDMM 公开 API（2026-12-01 从 ref141-javinizer-go 实测接入，免登录字段齐全）
from app.crawlers import libredmm

# javtxt 中文补充源（2026-12-01 从 GitHub 搜索发现，免登录中文标题/简介）
from app.crawlers import javtxt

# javarchive / avfan（2026-12-01 从 ref43-Hazard804-mdcx 移植，实测 MIDE-980/SSIS-001/ABP-998）
# 🔴 avfan 站内存在标题与演员错配，只当最低优先级补位（详见文件头注释）
from app.crawlers import javarchive, avfan

# avwho（2026-12-01 从 ref190-miyabi 移植）：/product/{code} 直连，ld+json 权威演员表 + 竖版海报
from app.crawlers import avwho

# avwikidb（2026-12-22 D1，从 ref43 移植）：__NEXT_DATA__ 真实演员/厂牌/系列；
# 当前 CF 403，已在 provider.DISABLED_CRAWLERS 默认禁用，待过盾出口后启用
from app.crawlers import avwikidb

__all__ = [
    "BaseCrawler",
    "ScrapeResult",
    "CrawlerProvider",
    "register_crawler",
    "get_crawler",
    "get_crawlers_for_number",
    "list_crawlers",
    # 原始爬虫
    "javbus",
    "javdb",
    "javdbapi",
    "fc2",
    "avsox",
    "dmm",
    "avmoo",
    "javdatabase",
    "javbooks",
    "fc2ppvdb",
    "fc2club",
    # MDCX 迁移爬虫
    "javlibrary",
    "mgstage",
    "jav321",
    "freejavbt",
    "avsex",
    "fantastica",
    "love6",
    "lulubar",
    "airav",
    "airav_cc",
    "iqqtv",
    "fc2club",
    "fc2hub",
    "fc2ppvdb",
    "fc2db",
    "faleno",
    "dahlia",
    "dmm",
    "prestige",
    "giga",
    "kin8",
    "mywife",
    "xcity",
    "getchu",
    "getchu_dl",
    "cnmdb",
    "cableav",
    "hdouban",
    "hscangku",
    "madouqu",
    "mdtv",
    "javday",
    "mmtv",
    "theporndb",
    "official",
    # 新式类爬虫
    "avbase",
    "javdb_new",
    "missav",
    "theporndb_movies",
    "avwikidb",
    "pornhub",
    # 兜底源：官方 webmasters JSON 接口（不碰 HTML / JS Challenge）
    "pornhub_api",
]
