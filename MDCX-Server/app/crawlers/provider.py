"""
刮削器注册中心
"""

import logging
from enum import Enum
from typing import Optional, Type

from app.crawlers.base import BaseCrawler, CrawlerInfo, CrawlerPriority, CrawlerStatus
from app.scraper.number import NumberType, get_number_type

logger = logging.getLogger(__name__)


# 模块 → 爬虫 supported_types 映射
# 与前端 Patch.vue 的 MODULE_TYPES 保持一致：补刮 / 模块级刮削时，
# 确保 western 模块只用 western 爬虫、pornhub 模块只用 pornhub 爬虫，
# 避免误用 JAV 有码爬虫（历史 bug：欧美/ pornhub 补刮内容全是 JAV）。
MODULE_CRAWLER_TYPES: dict[str, list[str]] = {
    "jav": ["jav", "jav_uncensored", "fc2"],
    "fc2": ["fc2"],
    "uncensored": ["jav_uncensored"],
    "chinese": ["chinese"],
    "western": ["western"],
    "pornhub": ["pornhub"],
    # 🔴 2026-10-04 修复：里番 = anime 模块，但本表**从来没有 anime 键**
    # ⇒ `get_crawlers_for_module("anime")` 恒返回空列表，
    #    服务器上已导入的里番数据走统一补刮入口时一个爬虫都调不到。
    #    `app/crawlers/md/getchu.py` / `kin8.py` 的 supported_types 需同步
    #    加上 "anime"（见下方 _ANIME_TYPE_AUGMENT 运行时兜底）。
    "anime": ["anime", "jav"],
}

# 里番爬虫的历史遗留：注册时只写了 supported_types=['jav']。
# 直接改源文件风险大（会连带影响 jav 模块的爬虫选择），
# 这里在 provider 层做**运行时类型增补**，让 anime 模块能取到它们。
_ANIME_TYPE_AUGMENT: set[str] = {"getchu", "kin8", "dmm_web", "dmm_api"}

# 已失效的外部爬虫（站点已关闭或被 Cloudflare 封禁，不再使用）
# 保留注册仅用于前端显示，运行时被自动禁用，避免反复重试浪费时间
DISABLED_CRAWLERS: set[str] = {
    "mgstage",      # www.mgstage.com → Cloudflare 封禁
    "prestige",     # www.prestige-av.com → 需 Cookie 登录
    "missav",       # missav.ws → Cloudflare 封禁
    "avsex",        # gg5.co → Cloudflare 封禁
    "lulubar",      # lulubar.co → Cloudflare 封禁
    "faleno",       # faleno.jp → 需 Cookie 登录
    "mywife",       # seesaawiki.jp → 403
    "javlibrary",   # www.javlibrary.com → Cloudflare 封禁
    "love6",        # love6.tv → SSL 协商失败
    "fc2hub",       # javten.com → 403（且为 fc2 模块）
    # 🔴 2026-12-01 复活移出：avbase.net 直连被 CF 挡，但走内置 Xray 代理实测
    #   /works?q= 返回 200 + __NEXT_DATA__，6 番号 3/6 命中。已加 requires_proxy=True，
    #   作为备用源补位（canon AUX 尾部），不再禁用。
    # "avbase",     # 旧判定：www.avbase.net → Cloudflare 封禁（已纠正）
    "airav",        # cn.airav.wiki → HTTP 521
    "airav_cc",     # airav.io → 403
    "gachi",        # www.gachinet.com → 代理无法解析
    "t28",          # www.t28-tokyo.com → 代理无法解析
    # 🔴 2026-12-01 实测：javplace 整站 ReadTimeout（25s 无响应，直连/代理都不通），
    #   此前是 CF 403 + 搜索页只有 JS 混淆页。留在辅助序里等于每部未命中的片白等超时，
    #   已从 canon.AUX_SOURCE_ORDER 移除并在此禁用。
    "javplace",     # javplace.com → ReadTimeout（已死源）
    # 🔴 2026-10-05 实测：`dmm`（旧 GraphQL）的两个端点都已废：
    #   - `api.fanza.xyz` → DNS 完全无法解析（getaddrinfo failed）
    #   - `api.dmm.com`   → 域名活着，但**全站 404**（`/graphql` 也返回
    #     `{"result":{"status":404,"message":"NOT FOUND"}}`）
    # 留着只会每次刮削白跑一轮请求。
    # DMM 数据改由 `dmm_web` 走官方现行端点 `api.video.dmm.co.jp/graphql`
    # （需日本出口），已在 app/crawlers/dmm.py 实测打通。
    "dmm",
    # 🔴 2026-11-06 实测：FC2Club 三个域名都已拿不到影片页，留着只会让
    #   FC2 刮削每部白跑一轮超时请求（且返回 None 会误触发熔断）。
    #     fc2club.net  /html/FC2-4573362.html → 302 跳 http://survey-twist.com
    #                  （广告/调查页，跟随重定向后只有 494B，无 h3 标题）
    #     fc2club.top  → TLS 连接被重置（curl 55 Send failure）
    #     fc2club.com  → TLS 连接被重置（curl 56 missing close_notify）
    #   站点复活后从本集合移除即可，爬虫代码保留（见 app/crawlers/fc2club.py
    #   与 app/crawlers/md/fc2club.py 的兼容性修复）。
    "fc2club",
    # 🔴 2026-11-06 实测：S1 官网已改版，旧爬虫 `s1style` 双重失效——
    #   ① 它拼的 URL `www.s1s1s1.com/moviepages/{id}/index.html` 对 1234/0123
    #      均返回 **HTTP 404**（6603B 的 404 页）；现行作品页是
    #      `s1s1s1.com/works/detail/{无横线番号}`，实测 SSIS698 → 200/81KB
    #      带真实标题/発売日（需 age_check cookie 过年龄门）。
    #   ② `_convert_code()` 只认 `S1-1234` / `SQS-123` 老番号，现代番号
    #      `SSIS-698` / `SONE-035` 一律返回 None ⇒ 根本不发请求就 `return None`。
    #   该源注册在 jav_uncensored 类型，会被 jav / uncensored 两个模块的
    #   `get_crawlers_for_module()` 捞到；`return None` 会被 engine 记成源失败
    #   并喂熔断器（见 app/scraper/errors.py 文件头）⇒ 每刮一部就误熔断。
    #   与其留着 0 命中拖慢每次刮削、污染熔断，不如禁用；站点若要复活需
    #   同时改 URL 格式 + 番号前缀 + 年龄门 cookie + 新页面解析（非小改）。
    "s1style",
    # 🔴 2026-12-22（D1）实测：avwikidb.com 直连与现有 socks 代理均返回
    #   Cloudflare 403 "Just a moment..."，拿不到 __NEXT_DATA__。
    #   爬虫/解析器已落地，但默认禁用，避免每条 JAV 刮削都白跑一轮挑战页并污染熔断器；
    #   配好过盾出口后从本集合移除即可启用。
    "avwikidb",
}


class CrawlerProvider:
    """
    刮削器注册中心
    
    管理所有站点刮削器的注册、路由和调用。
    """
    
    _instance: Optional["CrawlerProvider"] = None
    
    def __new__(cls) -> "CrawlerProvider":
        """单例模式"""
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._crawlers: dict[str, BaseCrawler] = {}
            cls._instance._crawler_classes: dict[str, Type[BaseCrawler]] = {}
            cls._instance._prefix_map: dict[str, list[str]] = {}
            cls._instance._type_map: dict[str, list[str]] = {}
            # 别名映射（alias -> 主名）：爬虫改名后保留旧名可查，兼容历史配置/数据
            cls._instance._alias_map: dict[str, str] = {}
            # 运行时优先级覆盖（来自数据库设置，保存后即时生效，无需重启）
            cls._instance._priority_overrides: dict[str, int] = {}
        return cls._instance
    
    def register(self, crawler_class: Type[BaseCrawler]) -> None:
        """
        注册刮削器类
        
        Args:
            crawler_class: 刮削器类（未实例化）
        """
        # 创建实例
        crawler = crawler_class()
        name = crawler.name
        
        if name in self._crawlers:
            logger.warning(f"Crawler '{name}' already registered, replacing...")
        
        # 存储实例和类
        self._crawlers[name] = crawler
        self._crawler_classes[name] = crawler_class
        
        # 构建前缀映射
        for prefix in crawler.supported_prefixes:
            if prefix not in self._prefix_map:
                self._prefix_map[prefix] = []
            if name not in self._prefix_map[prefix]:
                self._prefix_map[prefix].append(name)
        
        # 构建类型映射
        for type_name in crawler.supported_types:
            if type_name not in self._type_map:
                self._type_map[type_name] = []
            if name not in self._type_map[type_name]:
                self._type_map[type_name].append(name)
        
        logger.info(
            f"Registered crawler: {name} "
            f"(types={crawler.supported_types}, prefixes={crawler.supported_prefixes})"
        )
        
        # 自动禁用已失效的爬虫（避免反复重试浪费时间和日志）
        if name in DISABLED_CRAWLERS:
            crawler.disable()
            logger.info(f"Crawler '{name}' auto-disabled (site no longer accessible)")

        # 注册别名（爬虫改名兼容）：旧名也能查到同一实例，但不会重复出现在列表/统计里
        aliases = list(getattr(crawler_class, "aliases", []) or [])
        for alias in aliases:
            alias = str(alias).strip()
            if not alias or alias == name:
                continue
            alias_map = getattr(self, "_alias_map", {})
            if alias in self._crawlers or alias in alias_map:
                logger.warning(f"Crawler alias '{alias}' already taken, skipping (new name={name})")
                continue
            alias_map[alias] = name
            logger.info(f"Registered crawler alias: {alias} -> {name}")
    
    def unregister(self, name: str) -> bool:
        """
        注销刮削器
        
        Args:
            name: 刮削器名称
            
        Returns:
            是否成功注销
        """
        if name not in self._crawlers:
            return False
        
        crawler = self._crawlers[name]
        
        # 清理前缀映射
        for prefix in crawler.supported_prefixes:
            if prefix in self._prefix_map and name in self._prefix_map[prefix]:
                self._prefix_map[prefix].remove(name)
        
        # 清理类型映射
        for type_name in crawler.supported_types:
            if type_name in self._type_map and name in self._type_map[type_name]:
                self._type_map[type_name].remove(name)
        
        # 删除刮削器
        del self._crawlers[name]
        del self._crawler_classes[name]
        
        logger.info(f"Unregistered crawler: {name}")
        return True
    
    def _resolve(self, name: str) -> Optional[str]:
        """把爬虫名/别名解析为主名；不存在返回 None。"""
        if name in self._crawlers:
            return name
        alias_map = getattr(self, "_alias_map", {}) or {}
        return alias_map.get(name)

    def get(self, name: str) -> Optional[BaseCrawler]:
        """
        获取刮削器实例（支持别名，如改名前的旧名）

        Args:
            name: 刮削器名称或别名

        Returns:
            刮削器实例，不存在返回 None
        """
        key = self._resolve(name)
        if key is None:
            return None
        return self._crawlers.get(key)
    
    def get_all(self) -> dict[str, BaseCrawler]:
        """获取所有刮削器"""
        return self._crawlers.copy()
    
    def get_for_number(self, number: str) -> list[BaseCrawler]:
        """
        根据番号获取适用的刮削器列表（按优先级排序）
        
        Args:
            number: 番号
            
        Returns:
            刮削器列表
        """
        # 1. 根据番号前缀匹配
        number_upper = number.upper()
        matched_names: set[str] = set()
        
        for prefix, names in self._prefix_map.items():
            if number_upper.startswith(prefix.upper()):
                matched_names.update(names)
        
        # 2. 根据番号类型匹配
        number_type = get_number_type(number)
        type_key = number_type.value
        
        if type_key in self._type_map:
            matched_names.update(self._type_map[type_key])
        
        # 3. 如果没有匹配，返回所有启用的刮削器
        if not matched_names:
            matched_names = set(
                name for name, crawler in self._crawlers.items()
                if crawler.status == CrawlerStatus.ENABLED
            )
        
        # 4. 获取实例并按优先级排序（使用生效优先级：数据库设置优先于类属性）
        crawlers = [
            self._crawlers[name]
            for name in matched_names
            if name in self._crawlers and self._crawlers[name].status == CrawlerStatus.ENABLED
        ]
        
        # 按优先级排序（数字越小优先级越高）
        crawlers.sort(key=lambda c: self._effective_priority(c))
        
        return crawlers

    # ============================================
    # 运行时优先级（数据库设置生效）
    # ============================================

    def _effective_priority(self, crawler: BaseCrawler) -> int:
        """获取爬虫的生效优先级

        优先级顺序：数据库保存的覆盖值 > 类属性默认值。
        数据库设置语义为「数值越大越优先」（站点优先级界面 1000/999/...），
        覆盖时取负值转换为「数值越小越优先」与爬虫类属性一致。
        """
        override = self._priority_overrides.get(crawler.name)
        if override is not None:
            return override
        p = getattr(crawler, "priority", CrawlerPriority.NORMAL)
        return p.value if isinstance(p, Enum) else int(p)

    def effective_priority(self, crawler: BaseCrawler) -> int:
        """对外公开的生效优先级（供刮削合并使用）"""
        return self._effective_priority(crawler)

    def apply_saved_settings(self, settings: dict[str, str]) -> None:
        """应用数据库中保存的站点设置到爬虫实例（即时生效，无需重启）

        支持的 key（来自 site_priority / crawlers 路由）：
        - crawler_{name}_priority : 站点优先级（数值越大越优先）
        - crawler_{name}_enabled  : "true" / "false" 启用状态
        """
        for key, value in (settings or {}).items():
            if not isinstance(value, str) or not value:
                continue
            if key.startswith("crawler_") and key.endswith("_priority"):
                name = key[len("crawler_"):-len("_priority")]
                # 别名 → 主名：旧配置里 crawler_{oldname}_priority 也能落到改名后的实例
                crawler = self.get(name)
                if crawler is None:
                    continue
                try:
                    raw = int(value)
                except (TypeError, ValueError):
                    continue
                main_name = self._resolve(name) or name
                self._priority_overrides[main_name] = -abs(raw) if raw != 0 else 0
            elif key.startswith("crawler_") and key.endswith("_enabled"):
                name = key[len("crawler_"):-len("_enabled")]
                crawler = self.get(name)
                if crawler is None:
                    continue
                if value == "false":
                    crawler.disable()
                elif value == "true":
                    crawler.enable()

    def clear_priority_overrides(self) -> None:
        """清空运行时优先级覆盖（回到类属性默认）"""
        self._priority_overrides.clear()

    def list_crawlers(self, status: Optional[CrawlerStatus] = None) -> list[CrawlerInfo]:
        """
        列出所有刮削器信息
        
        Args:
            status: 过滤状态，None 表示不过滤
            
        Returns:
            刮削器信息列表
        """
        crawlers = [
            crawler.get_info()
            for crawler in self._crawlers.values()
            if status is None or crawler.status == status
        ]
        
        # 按优先级排序
        crawlers.sort(key=lambda c: c.priority)
        return crawlers
    
    def enable(self, name: str) -> bool:
        """启用刮削器（支持别名）"""
        key = self._resolve(name)
        if key is None:
            return False
        self._crawlers[key].enable()
        return True

    def disable(self, name: str) -> bool:
        """禁用刮削器（支持别名）"""
        key = self._resolve(name)
        if key is None:
            return False
        self._crawlers[key].disable()
        return True
    
    def clear(self) -> None:
        """清空所有刮削器"""
        self._crawlers.clear()
        self._crawler_classes.clear()
        self._prefix_map.clear()
        self._type_map.clear()
        logger.info("Cleared all crawlers")


# ============================================
# 全局便捷函数
# ============================================

_provider = CrawlerProvider()


def register_crawler(crawler_class: Type[BaseCrawler]) -> Type[BaseCrawler]:
    """
    注册刮削器（装饰器用法）
    
    用法:
        @register_crawler
        class JavBusCrawler(BaseCrawler):
            ...
    """
    _provider.register(crawler_class)
    return crawler_class


def get_crawler(name: str) -> Optional[BaseCrawler]:
    """获取刮削器实例"""
    return _provider.get(name)


def get_crawlers_for_number(number: str) -> list[BaseCrawler]:
    """根据番号获取适用的刮削器列表"""
    return _provider.get_for_number(number)


def get_crawlers_for_module(module: str) -> list[BaseCrawler]:
    """根据模块获取适用的刮削器列表（按优先级排序）

    用于补刮 / 模块级刮削：保证模块隔离，western 只用 western 爬虫、
    pornhub 只用 pornhub 爬虫。模块名无效或无对应爬虫时返回空列表。
    """
    types = MODULE_CRAWLER_TYPES.get(module)
    if not types:
        return []
    names: set[str] = set()
    for t in types:
        names.update(_provider._type_map.get(t, []))
    # 里番兜底：把已知的里番爬虫按名字捞进来（它们注册时只写了 jav）
    if module == "anime":
        names.update(_ANIME_TYPE_AUGMENT & set(_provider._crawlers))
    crawlers = [
        _provider._crawlers[name]
        for name in names
        if name in _provider._crawlers
        and _provider._crawlers[name].status == CrawlerStatus.ENABLED
    ]
    # 按优先级排序（数字越小优先级越高）
    crawlers.sort(key=lambda c: _provider._effective_priority(c))
    return crawlers


def list_crawlers(status: Optional[CrawlerStatus] = None) -> list[CrawlerInfo]:
    """列出所有刮削器信息"""
    return _provider.list_crawlers(status)


def get_provider() -> CrawlerProvider:
    """获取全局 Provider 实例"""
    return _provider
