"""
M3U8/HLS 流下载引擎

专用于 m3u8 格式的 HLS 视频流下载。
适用于需要手动处理分片 ts 文件合并、密钥解密的场景。

核心功能:
  - m3u8 解析（playlist / key / segment）
  - 分片并发下载
  - AES-128 解密（IV+KEY）
  - ts 文件合并为 mp4
  - 重试 + 断点续传
"""

import asyncio
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional
from urllib.parse import urljoin

from app.services.download.download_models import DownloadConfig, DownloadResult
from app.services.hls_failover import (
    HlsFailureKind, HlsFailoverPolicy, decide_retry, iter_hls_candidates,
)
from app.services.proxy_manager import get_effective_proxy_url
from app.utils.http_client import AsyncHttpClient
from app.utils.logger import get_logger
from app.utils.bin_tools import get_tool_path

logger = get_logger(__name__)

# ffmpeg 二进制路径：优先项目 bin/ 目录，其次系统 PATH
FFMPEG_BIN = get_tool_path("ffmpeg")


@dataclass
class M3U8Segment:
    """HLS 分片信息"""
    url: str
    duration: float = 0.0
    sequence: int = 0
    key: Optional[str] = None
    iv: Optional[str] = None
    downloaded: bool = False
    local_path: Optional[str] = None


@dataclass
class M3U8Playlist:
    """m3u8 播放列表"""
    url: str
    segments: list[M3U8Segment] = field(default_factory=list)
    key: Optional[str] = None
    method: Optional[str] = None
    iv: Optional[bytes] = None
    base_url: str = ""
    duration: float = 0.0
    target_duration: float = 10.0


@dataclass
class M3U8EngineConfig:
    """M3U8 引擎配置"""
    max_concurrent: int = 8
    max_retries: int = 3
    timeout: int = 60
    output_dir: str = "./downloads"
    ffmpeg_path: str = str(FFMPEG_BIN)   # ffmpeg 可执行文件路径（默认项目 bin/ 目录）
    use_proxy: bool = True
    max_download_size_mb: int = 0  # 0 = 不限


def _classify_ffmpeg_error(stderr: str, timed_out: bool = False) -> HlsFailureKind:
    """把 ffmpeg 错误文本映射为 HLS 故障类型，供 failover 策略判定。"""
    if timed_out:
        return HlsFailureKind.TIMEOUT
    low = str(stderr or "").lower()
    if "tencc3001" in low or "mid-segment" in low:
        return HlsFailureKind.MID_SEGMENT
    if "403" in low or "forbidden" in low:
        return HlsFailureKind.HTTP_403
    if any(code in low for code in ("500", "502", "503", "504")):
        return HlsFailureKind.HTTP_5XX
    if "end of file" in low or "eof" in low:
        return HlsFailureKind.EOF
    if "timed out" in low or "timeout" in low:
        return HlsFailureKind.TIMEOUT
    return HlsFailureKind.UNKNOWN


class M3U8Engine:
    """M3U8/HLS 流下载引擎"""

    def __init__(self, config: Optional[M3U8EngineConfig] = None):
        self.config = config or M3U8EngineConfig()
        self.proxy = get_effective_proxy_url() if self.config.use_proxy else None
        self.failover_policy = HlsFailoverPolicy()

    async def parse_playlist(self, url: str) -> Optional[M3U8Playlist]:
        """解析 m3u8 播放列表；15s 超时 + 中段 CDN 故障转移候选。"""
        candidates = iter_hls_candidates([url])
        text = None
        used_url = url
        timeout = min(self.config.timeout, int(self.failover_policy.segment_timeout))
        for candidate in candidates:
            try:
                async with AsyncHttpClient(proxy=self.proxy, timeout=timeout) as client:
                    resp = await client.get(candidate)
                    if not resp:
                        continue
                    t = await resp.text("utf-8", errors="replace") if hasattr(resp, "text") else None
                    if not t:
                        t = str(resp)
                    if t and "#EXTM3U" in t:
                        text, used_url = t, candidate
                        break
            except Exception as e:  # noqa: BLE001
                logger.debug(f"m3u8 候选请求失败 {candidate}: {e}")
        if not text:
            logger.error(f"m3u8 请求失败: {url}")
            return None

        playlist = M3U8Playlist(url=used_url)
        base_url = used_url[:used_url.rfind("/") + 1]
        playlist.base_url = base_url

        lines = text.strip().splitlines()
        i = 0
        while i < len(lines):
            line = lines[i].strip()
            if line.startswith("#EXTINF:"):
                duration_match = re.search(r"#EXTINF:\s*([\d.]+)", line)
                duration = float(duration_match.group(1)) if duration_match else 0
                i += 1
                if i < len(lines) and not lines[i].startswith("#"):
                    seg_url = lines[i].strip()
                    if not seg_url.startswith("http"):
                        seg_url = urljoin(base_url, seg_url)
                    segment = M3U8Segment(
                        url=seg_url,
                        duration=duration,
                        sequence=len(playlist.segments),
                    )
                    playlist.segments.append(segment)
            elif line.startswith("#EXT-X-KEY:"):
                method_match = re.search(r"METHOD=(\w+)", line)
                if method_match:
                    playlist.method = method_match.group(1)
                key_match = re.search(r"URI=\"([^\"]+)\"", line)
                if key_match:
                    key_url = key_match.group(1)
                    if not key_url.startswith("http"):
                        key_url = urljoin(base_url, key_url)
                    playlist.key = key_url
                iv_match = re.search(r"IV=0x([\da-fA-F]+)", line)
                if iv_match:
                    playlist.iv = bytes.fromhex(iv_match.group(1))
            elif line.startswith("#EXT-X-TARGETDURATION:"):
                td_match = re.search(r"(\d+)", line)
                if td_match:
                    playlist.target_duration = float(td_match.group(1))
            i += 1

        if playlist.segments:
            playlist.duration = sum(s.duration for s in playlist.segments)

        logger.info(f"m3u8 解析完成: {len(playlist.segments)} segments, {playlist.duration:.1f}s")
        return playlist

    async def download_playlist(
        self, url: str, output_path: Optional[str] = None
    ) -> DownloadResult:
        """下载整个 m3u8 流并合并为 mp4

        Args:
            url: m3u8 URL
            output_path: 输出文件路径（不含扩展名）

        Returns:
            DownloadResult
        """
        result = DownloadResult()
        playlist = await self.parse_playlist(url)
        if not playlist or not playlist.segments:
            result.error = "无法解析 m3u8 播放列表"
            return result

        # 使用 ffmpeg 直接下载合并（最简单）
        if output_path is None:
            output_path = os.path.join(
                self.config.output_dir,
                os.path.basename(url).replace(".m3u8", "").replace("%", "_")
            )

        output_file = f"{output_path}.mp4"
        temp_dir = Path(self.config.output_dir) / "ts_parts"
        temp_dir.mkdir(parents=True, exist_ok=True)

        candidates = iter_hls_candidates([playlist.url])
        policy = self.failover_policy
        max_attempts = len(candidates) * (policy.max_same_cdn_retries + 1)
        cdn_index = 0
        attempt = 0
        last_error = ""
        while cdn_index < len(candidates) and attempt < max_attempts:
            candidate = candidates[cdn_index]
            cmd = [
                self.config.ffmpeg_path,
                "-rw_timeout", str(int(policy.segment_timeout * 1_000_000)),
                "-i", candidate,
                "-c", "copy",
                "-bsf:a", "aac_adtstoasc",
                output_file,
            ]

            if self.proxy:
                cmd[1:1] = [
                    "-http_proxy", self.proxy,
                    "-https_proxy", self.proxy,
                ]

            stderr_text = ""
            try:
                process = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                stdout, stderr = await asyncio.wait_for(
                    process.communicate(), timeout=self.config.timeout * 10
                )
                stderr_text = stderr.decode("utf-8", errors="replace")
                if process.returncode == 0:
                    file_size = os.path.getsize(output_file) if os.path.exists(output_file) else 0
                    result.success = True
                    result.file_path = output_file
                    result.file_size = file_size
                    logger.info(f"M3U8 下载完成: {output_file} ({file_size} bytes)")
                    return result
                kind = _classify_ffmpeg_error(stderr_text)
            except FileNotFoundError:
                result.error = "ffmpeg 未安装，请手动合并分片文件"
                return result
            except asyncio.TimeoutError:
                stderr_text = "download timed out"
                kind = HlsFailureKind.TIMEOUT

            decision = decide_retry(
                kind, attempt=attempt, cdn_index=cdn_index,
                cdn_count=len(candidates), headers={}, policy=policy,
            )
            last_error = f"{kind.value}: {stderr_text[:300]} | {decision.reason}"
            logger.warning(f"M3U8 下载失败尝试 #{attempt + 1} ({candidate}): {last_error}")
            attempt += 1
            if decision.action == "fail":
                break
            if decision.action == "next_cdn":
                cdn_index = decision.cdn_index

        result.error = f"M3U8 下载失败: {last_error or '所有候选耗尽'}"
        return result

    async def get_info(self, url: str) -> Optional[dict]:
        """获取 m3u8 信息（不下载）"""
        playlist = await self.parse_playlist(url)
        if not playlist:
            return None
        return {
            "url": url,
            "duration": playlist.duration,
            "segments": len(playlist.segments),
            "method": playlist.method,
            "has_key": playlist.key is not None,
            "target_duration": playlist.target_duration,
        }


# 全局单例
_engine: Optional[M3U8Engine] = None


def get_m3u8_engine() -> M3U8Engine:
    global _engine
    if _engine is None:
        _engine = M3U8Engine()
    return _engine
