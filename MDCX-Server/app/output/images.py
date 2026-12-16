"""
图片下载和处理
"""

import asyncio
import logging
import os
from io import BytesIO
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

from PIL import Image

from app.utils.http_client import AsyncHttpClient

logger = logging.getLogger(__name__)


# ── 图片内容校验 ────────────────────────────────────────────────────────
# 2026-10-02 补：此前只要 HTTP 200 就把 body 直接写盘成 .jpg，不校验内容。
# 实测全库有 69 个 **0 字节**图片（cover/fanart/poster/thumb.jpg）——下载失败
# 或返回空 body 时仍落了空文件，会污染媒体库（Kodi/Jellyfin 扫描报错、
# 封面回退链 fanart→thumb→cover→poster 失效）。此处加魔数 + 长度校验。
_IMAGE_MAGIC: tuple[bytes, ...] = (
    b"\xff\xd8\xff",          # JPEG
    b"\x89PNG\r\n\x1a\n",     # PNG
    b"GIF87a",
    b"GIF89a",
    b"BM",                    # BMP
)
_MIN_IMAGE_BYTES = 128        # 小于此值不可能是有效图片（防 0 字节 / 截断）

# AVIF/HEIF（ISOBMFF 容器）：`....ftypavif` / `ftypavis` / `ftypheic` ...
# 2026-12-16：服务器日志 228 条「下载内容不是有效图片」全是 `\x00\x00\x00\x1cftyp`
# 开头的 AVIF —— PH CDN 在请求头 Accept 含 image/avif（Chrome 指纹默认带）时
# 就回 AVIF，而原魔数只认 JPEG/PNG/GIF/BMP/WEBP ⇒ 缩略图整批被丢弃。
_AVIF_BRANDS = {b"avif", b"avis", b"heic", b"heix", b"mif1", b"msf1"}


def _is_avif(head: bytes) -> bool:
    return len(head) >= 12 and head[4:8] == b"ftyp" and head[8:12] in _AVIF_BRANDS


def _looks_like_image(content: bytes) -> bool:
    """校验内容是否像一张真实图片（魔数 + 最小长度）。"""
    if not content or len(content) < _MIN_IMAGE_BYTES:
        return False
    if content.startswith(_IMAGE_MAGIC):
        return True
    # WEBP: "RIFF" + <4字节长度> + "WEBP"
    if len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return True
    if _is_avif(content[:16]):
        return True
    return False


def _transcode_avif_to_jpeg(content: bytes) -> Optional[bytes]:
    """AVIF/HEIF → JPEG（落盘文件名是 .jpg，必须存真 JPEG）。

    非 AVIF 原样返回；转换失败返回 None（调用方按无效图片处理）。
    """
    if not content or not _is_avif(content[:16]):
        return content
    try:
        with Image.open(BytesIO(content)) as im:
            rgb = im.convert("RGB") if im.mode != "RGB" else im
            buf = BytesIO()
            rgb.save(buf, format="JPEG", quality=90)
            return buf.getvalue()
    except Exception as e:  # noqa: BLE001
        logger.warning("AVIF 转 JPEG 失败（%s）: %s", type(e).__name__, e)
        return None


def _atomic_write_bytes(path: Path, content: bytes) -> None:
    """原子写文件：先写 .tmp 再 os.replace，避免崩溃瞬间留下半截文件。"""
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "wb") as f:
        f.write(content)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)



class ImageProcessor:
    """
    图片处理器
    
    负责：
    - 下载封面/海报/剧照
    - 图片格式转换
    - 图片裁剪/缩放
    - 保存到本地
    """
    
    # 支持的图片格式
    SUPPORTED_FORMATS = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
    
    # 默认图片尺寸
    POSTER_SIZE = (400, 600)      # 海报尺寸
    FANART_SIZE = (1920, 1080)   # 背景图尺寸
    THUMB_SIZE = (400, 225)      # 缩略图尺寸
    ACTOR_SIZE = (200, 200)      # 演员头像尺寸

    # ============================================
    # srcset 高清封面解析(借鉴 JavSP avwiki.py:24-36)
    # ============================================

    @staticmethod
    def parse_srcset(srcset_attr: str) -> dict[int, str]:
        """解析 HTML img[srcset] 属性,返回 {宽度px: url} 映射

        借鉴 JavSP avwiki.py:24-32 的 srcset 解析逻辑。
        srcset 标准格式: "url1 800w, url2 1200w, url3 1600w"

        Args:
            srcset_attr: img 标签的 srcset 属性值

        Returns:
            {宽度: url} 字典,解析失败返回空 dict
        """
        if not srcset_attr:
            return {}
        result: dict[int, str] = {}
        try:
            for item in srcset_attr.split(", "):
                parts = item.strip().split()
                if len(parts) != 2:
                    continue
                url, width_desc = parts
                width = int(width_desc.rstrip("w"))
                result[width] = url
        except (ValueError, IndexError) as e:
            logger.debug(f"srcset 解析失败: {srcset_attr!r} - {e}")
        return result

    @staticmethod
    def pick_highest_res(srcset_attr: str, fallback_url: Optional[str] = None) -> Optional[str]:
        """从 srcset 中选取最高清的封面 URL

        借鉴 JavSP avwiki.py:33-36 的 max_pic 选取逻辑。
        若 srcset 解析失败,回退到 fallback_url(对应 JavSP 的 cover_tag.get('src'))。

        Args:
            srcset_attr: img[srcset] 属性值
            fallback_url: srcset 不可用时的回退 URL(通常是 img 的 src 属性)

        Returns:
            最高清封面 URL,均不可用时返回 None
        """
        src_map = ImageProcessor.parse_srcset(srcset_attr)
        if src_map:
            # 按宽度降序取第一个(最高清)
            return sorted(src_map.items(), key=lambda x: x[0], reverse=True)[0][1]
        return fallback_url

    def __init__(
        self,
        output_dir: str,
        max_concurrent: int = 12,
        timeout: int = 30,
    ):
        """
        初始化图片处理器
        
        Args:
            output_dir: 输出目录
            max_concurrent: 最大并发下载数
            timeout: 下载超时时间（秒）
        """
        self.output_dir = Path(output_dir)
        self.max_concurrent = max_concurrent
        self.timeout = timeout
        
        self._semaphore = asyncio.Semaphore(max_concurrent)
        self._client: Optional[AsyncHttpClient] = None
    
    async def __aenter__(self) -> "ImageProcessor":
        """上下文管理器入口"""
        # 🔴 2026-10-14：图片下载用 max_retries=1（默认是 3）。
        #   图片是**尽力而为**的附加产物：调用方全部容错（失败返回 None / 少一张），
        #   而 PH 的 sample_images 里混着大量「根本不是图片」的地址
        #   （实测 539 条「下载内容不是有效图片」里有 95 条是 .mp4/.mov 视频流）。
        #   对这些地址重试 3 次 + 再降级 httpx = **4 次全废的网络往返**，
        #   实测单个补刮周期 2,108 次「重试 3 次均失败」，是补刮耗时的主因。
        #   ⚠️ 不能按扩展名过滤 URL：实测 pix-fl 的 `.mov` 地址**实际返回合法 JPEG**
        #   （content-type=image/jpeg + 魔数 ff d8 ff e1）⇒ 扩展名不可信，
        #   只能靠 content-type / 魔数判定（_looks_like_image 已做）。
        #   因此这里选择「少重试」而非「提前剔除」，既省时间又不误杀真图。
        self._client = AsyncHttpClient(timeout=self.timeout, max_retries=1)
        await self._client.init_session()
        return self
    
    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:
        """上下文管理器退出"""
        if self._client:
            await self._client.close_session()
    
    async def download_image(
        self,
        url: str,
        save_path: str,
        referer: Optional[str] = None,
    ) -> Optional[str]:
        """
        下载图片
        
        Args:
            url: 图片URL
            save_path: 保存路径
            referer: Referer头
            
        Returns:
            保存的文件路径，失败返回 None
        """
        if not self._client:
            raise RuntimeError("ImageProcessor not initialized")
        
        async with self._semaphore:
            try:
                headers = {
                    "Accept": "image/jpeg,image/png,image/gif;q=0.9,*/*;q=0.5",
                }
                if referer:
                    headers["Referer"] = referer
                
                response = await self._client.get(url, headers=headers)
                
                if response.status_code != 200:
                    logger.warning(f"Download failed: {url} (status={response.status_code})")
                    return None
                
                # 确保目录存在
                save_path = Path(save_path)
                save_path.parent.mkdir(parents=True, exist_ok=True)
                
                # JavDB CDN 图片可能被 XOR 混淆（key=首字节），写盘前解密还原 JPEG
                from app.utils.media_helpers import maybe_decrypt_javdb_image
                content = maybe_decrypt_javdb_image(response.content)
                # 若 CDN 仍返回 AVIF/HEIF，转成真 JPEG 再落盘
                content = _transcode_avif_to_jpeg(content)

                # 校验确实是图片再落盘：避免把空响应 / HTML 错误页写成 0 字节 .jpg
                if not content or not _looks_like_image(content):
                    logger.warning(
                        f"下载内容不是有效图片，跳过落盘: {url} "
                        f"({len(content) if content else 0} bytes, head={(content or b'')[:8]!r})"
                    )
                    return None

                # 原子写盘（先 .tmp 再 replace），防崩溃瞬间留下半截文件
                _atomic_write_bytes(save_path, content)

                logger.debug(f"Downloaded: {url} -> {save_path}")
                return str(save_path)
            
            except Exception as e:
                # 图片下载失败是常见且已被调用方容错（返回 None）的情况：
                # PH 的 phncdn 签名 URL 会过期、CDN 也会按出口 IP 限流，单张失败
                # 不应刷满 error.log（会淹没真正的服务级错误）。降到 WARNING。
                #
                # 🔴 2026-10-14 必须带 type(e).__name__：
                #   原实现只打 `{e}`，而 `str(asyncio.TimeoutError())` 是**空串**
                #   （Python 3.11+ 起 asyncio.TimeoutError 就是内置 TimeoutError），
                #   于是日志只剩一个孤零零的「- 」，把超时/连接错误/DNS 失败
                #   全部压成同一张没信息的脸 —— 实测据此误判成「CDN 运营噪声」。
                #   异常类名才是定位根因的唯一依据，任何情况下都不能省。
                logger.warning(f"下载图片失败 {type(e).__name__}: {url} - {e or '(无异常信息)'}")
                return None

    async def download_first_image(
        self,
        urls,
        save_path: str,
        referer: Optional[str] = None,
    ) -> Optional[str]:
        """依次尝试多个候选 URL，第一个真正下到图的才算成功。

        用途：某些站点（实测 PORNHUB 2026-10-13）同一张图有多种 CDN 形态，
        爬虫给的那条签名地址可能已过期、或返回的是视频流而非图片。
        把详情页里捞到的候选一起传进来逐个试，就能拿到图而不是空手而归。
        """
        if isinstance(urls, str):
            urls = [urls]
        for u in urls or []:
            if not u:
                continue
            saved = await self.download_image(u, save_path, referer)
            if saved:
                return saved
        return None
    
    async def download_and_process(
        self,
        url: str,
        save_path: str,
        size: Optional[tuple[int, int]] = None,
        crop: bool = False,
        referer: Optional[str] = None,
    ) -> Optional[str]:
        """
        下载并处理图片
        
        Args:
            url: 图片URL
            save_path: 保存路径
            size: 目标尺寸（宽，高）
            crop: 是否裁剪到目标尺寸
            referer: Referer头
            
        Returns:
            保存的文件路径
        """
        if not self._client:
            raise RuntimeError("ImageProcessor not initialized")
        
        async with self._semaphore:
            try:
                headers = {
                    "Accept": "image/jpeg,image/png,image/gif;q=0.9,*/*;q=0.5",
                }
                if referer:
                    headers["Referer"] = referer
                
                response = await self._client.get(url, headers=headers)
                
                if response.status_code != 200:
                    return None
                
                # JavDB CDN 图片可能被 XOR 混淆，先解密再让 PIL 打开
                from app.utils.media_helpers import maybe_decrypt_javdb_image
                content = maybe_decrypt_javdb_image(response.content)
                content = _transcode_avif_to_jpeg(content)
                if not content:
                    return None

                # 打开图片
                image = Image.open(BytesIO(content))
                
                # 转换为 RGB（去除 alpha 通道；LA/P 直接存 JPEG 会报
                # "cannot write mode LA/P as JPEG"）
                if image.mode != "RGB":
                    image = image.convert("RGB")
                
                # 调整尺寸
                if size:
                    if crop:
                        image = self._crop_to_size(image, size)
                    else:
                        image = self._resize_to_size(image, size)
                
                # 保存
                save_path = Path(save_path)
                save_path.parent.mkdir(parents=True, exist_ok=True)
                
                image.save(save_path, "JPEG", quality=90)
                
                return str(save_path)
            
            except Exception as e:
                logger.error(f"Process error: {url} - {e}")
                return None
    
    def _resize_to_size(self, image: Image.Image, size: tuple[int, int]) -> Image.Image:
        """
        等比缩放图片到目标尺寸内
        """
        width, height = size
        img_width, img_height = image.size
        
        # 计算缩放比例
        ratio = min(width / img_width, height / img_height)
        new_size = (int(img_width * ratio), int(img_height * ratio))
        
        return image.resize(new_size, Image.Resampling.LANCZOS)
    
    def _crop_to_size(self, image: Image.Image, size: tuple[int, int]) -> Image.Image:
        """
        裁剪图片到精确尺寸（居中裁剪）
        """
        target_width, target_height = size
        img_width, img_height = image.size
        
        # 计算裁剪区域
        ratio = max(target_width / img_width, target_height / img_height)
        new_width = int(img_width * ratio)
        new_height = int(img_height * ratio)
        
        # 先缩放
        image = image.resize((new_width, new_height), Image.Resampling.LANCZOS)
        
        # 居中裁剪
        left = (new_width - target_width) // 2
        top = (new_height - target_height) // 2
        right = left + target_width
        bottom = top + target_height
        
        return image.crop((left, top, right, bottom))
    
    async def download_cover(
        self,
        url: str,
        movie_dir: str,
        filename: str = "poster.jpg",
        referer: Optional[str] = None,
    ) -> Optional[str]:
        """
        下载封面图
        
        Args:
            url: 封面URL
            movie_dir: 电影目录
            filename: 文件名
            referer: Referer头
            
        Returns:
            保存的文件路径
        """
        save_path = Path(movie_dir) / filename
        return await self.download_image(url, str(save_path), referer)
    
    async def download_fanart(
        self,
        url: str,
        movie_dir: str,
        filename: str = "fanart.jpg",
        referer: Optional[str] = None,
    ) -> Optional[str]:
        """
        下载背景图
        
        Args:
            url: 图片URL
            movie_dir: 电影目录
            filename: 文件名
            referer: Referer头
            
        Returns:
            保存的文件路径
        """
        save_path = Path(movie_dir) / filename
        return await self.download_image(url, str(save_path), referer)
    
    async def download_thumb(
        self,
        url: str,
        movie_dir: str,
        filename: str = "thumb.jpg",
        referer: Optional[str] = None,
    ) -> Optional[str]:
        """
        下载缩略图

        2026-09-29 新增：此前 ImageProcessor 只有 download_cover / download_fanart /
        download_samples，唯独没有 thumb —— ScraperWorkflow 也因此从未下载 thumb.jpg，
        导致 JAV 模块约 989 部影片缺 thumb.jpg（比 poster/fanart 缺口都大）。
        Kodi/Jellyfin/Emby 与本项目封面回退链（fanart→thumb→cover→poster）都依赖该文件。

        Args:
            url: 缩略图URL
            movie_dir: 电影目录
            filename: 文件名
            referer: Referer头

        Returns:
            保存的文件路径
        """
        save_path = Path(movie_dir) / filename
        return await self.download_image(url, str(save_path), referer)

    async def download_samples(
        self,
        urls: list[str],
        movie_dir: str,
        subdir: str = "extrafanart",
        referer: Optional[str] = None,
    ) -> list[str]:
        """
        下载样图
        
        Args:
            urls: 图片URL列表
            movie_dir: 电影目录
            subdir: 子目录名
            referer: Referer头
            
        Returns:
            成功下载的文件路径列表
        """
        if not urls:
            return []
        
        sample_dir = Path(movie_dir) / subdir
        sample_dir.mkdir(parents=True, exist_ok=True)
        
        results = []
        
        for i, url in enumerate(urls):
            # 获取扩展名
            ext = self._get_ext(url) or ".jpg"
            filename = f"{i+1:02d}{ext}"
            save_path = sample_dir / filename
            
            result = await self.download_image(url, str(save_path), referer)
            if result:
                results.append(result)
        
        return results
    
    async def download_actor_avatar(
        self,
        url: str,
        actor_dir: str,
        actor_name: str,
        referer: Optional[str] = None,
    ) -> Optional[str]:
        """
        下载演员头像
        
        Args:
            url: 头像URL
            actor_dir: 演员目录
            actor_name: 演员名
            referer: Referer头
            
        Returns:
            保存的文件路径
        """
        actor_dir = Path(actor_dir)
        actor_dir.mkdir(parents=True, exist_ok=True)
        
        # 清理文件名
        safe_name = self._sanitize_filename(actor_name)
        save_path = actor_dir / f"{safe_name}.jpg"
        
        return await self.download_and_process(
            url,
            str(save_path),
            size=self.ACTOR_SIZE,
            crop=True,
            referer=referer,
        )
    
    def _get_ext(self, url: str) -> Optional[str]:
        """从URL获取扩展名"""
        path = urlparse(url).path
        ext = os.path.splitext(path)[1].lower()
        return ext if ext in self.SUPPORTED_FORMATS else None
    
    def _sanitize_filename(self, name: str) -> str:
        """清理文件名"""
        # 移除非法字符
        illegal_chars = '<>:"/\\|?*'
        for char in illegal_chars:
            name = name.replace(char, "")
        return name.strip()


async def download_movie_images(
    cover_url: Optional[str],
    sample_urls: list[str],
    movie_dir: str,
    referer: Optional[str] = None,
) -> dict[str, any]:
    """
    下载电影图片的便捷函数
    
    Args:
        cover_url: 封面URL
        sample_urls: 样图URL列表
        movie_dir: 电影目录
        referer: Referer头
        
    Returns:
        下载结果
    """
    result = {
        "poster": None,
        "fanart": None,
        "samples": [],
    }
    
    async with ImageProcessor(movie_dir) as processor:
        # 下载封面
        if cover_url:
            result["poster"] = await processor.download_cover(
                cover_url, movie_dir, referer=referer
            )
            # 封面也用作背景图
            if result["poster"]:
                result["fanart"] = await processor.download_fanart(
                    cover_url, movie_dir, referer=referer
                )
        
        # 下载样图
        if sample_urls:
            result["samples"] = await processor.download_samples(
                sample_urls, movie_dir, referer=referer
            )
    
    return result
