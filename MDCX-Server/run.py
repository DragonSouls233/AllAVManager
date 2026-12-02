"""
MDCX 服务端启动入口 - 桌面托盘模式

启动后自动进入系统托盘（右下角），日志显示在控制台窗口。
控制台窗口可随时隐藏/显示，服务在后台持续运行。
"""
# =============================================================================
# 控制台配色（ANSI）
# =============================================================================
import argparse
import os
import platform
import signal
import subprocess
import sys
import threading
import time
import traceback
import webbrowser
from pathlib import Path

# =============================================================================
# 控制台编码兜底（必须在任何 print 之前执行）
# =============================================================================
# 2026-09-29: Windows 控制台/重定向到文件时默认编码是 GBK(cp936)，而本启动器会打印
# ✔ ✘ ⚠ ℹ ▸ 等符号，一旦编不出来就抛 UnicodeEncodeError，把整个进程带崩——
# 服务化(python.exe run.py > log) 场景必现：明明只是"想打印一行警告"，结果服务起不来。
# 这里统一切到 UTF-8 并允许替换，彻底消除"打印失败导致服务无法启动"。
try:
    if sys.stdout is not None and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if sys.stderr is not None and hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

# =============================================================================
# curl_cffi 开关（2026-10-12 强制禁用 → 2026-12-02 恢复默认启用）
# -----------------------------------------------------------------------------
# 历史：服务器跑 Python 3.14.7 + curl_cffi 0.16.3 时，预编译原生扩展会随机抛
# "initializer for ctype 'void *' must be a cdata pointer, not NoneType"，
# 整批刮削直接判失败，当时只能强制禁用、全量走 httpx 降级。
#
# 2026-12-02 复测：升级到 curl_cffi 0.17.0 后，同一台机器（Python 3.14.7）
# 同步 5 次 + AsyncSession 8 次请求全部成功，不再出现该崩溃 ⇒ 恢复默认启用，
# 重新拿到浏览器指纹模拟（PornHub / Cloudflare 站点成功率显著更高）。
#
# 需要临时退回 httpx 时，显式设置环境变量即可，不需要改代码：
#     set MDCX_DISABLE_CURL_CFFI=1
# 若再次出现 0xC0000005 访问冲突，按 app/utils/http_client.py 顶部的降级说明处理。
# 注意：这里不再写入任何默认值 —— http_client 在各请求点直接读该环境变量。

# =============================================================================
# 启动引导日志（必须在导入任何 app.* 模块之前执行）
# =============================================================================
# 2026-08-05: 此前日志初始化写在 app/main.py 的 lifespan 内部，进程跑到那一行
# 之前的所有崩溃（import 失败、配置解析失败、uvicorn 自身启动失败）全都不落盘，
# 控制台窗口一关就彻底查不到原因。这里在进程最早期就把文件日志和崩溃钩子拉起来。
sys.path.insert(0, str(Path(__file__).resolve().parent))

try:
    from app.utils.crash_logger import (
        get_crash_log_path,
        get_log_dir,
        init_early_logging,
        log_crash,
    )

    LOG_FILE = init_early_logging()
    LOG_DIR = get_log_dir()
    _EARLY_LOG_OK = True
except Exception as _boot_err:  # pragma: no cover - 引导失败不能阻止服务启动
    LOG_FILE = None
    LOG_DIR = None
    _EARLY_LOG_OK = False
    print(f"[警告] 启动日志初始化失败（不影响运行，但崩溃将无法追溯）: {_boot_err}")

    def log_crash(*_args, **_kwargs):  # type: ignore[misc]
        return None

    def get_crash_log_path():  # type: ignore[misc]
        return None


# =============================================================================
# 崩溃取证：faulthandler 落「独立 + 追加」文件（2026-10-01 加）
# =============================================================================
# 背景：进程被**原生崩溃**打死时（实测 Windows 0xC0000005 / APPCRASH，
# 故障模块 ntdll.dll，异常偏移 0xaa83），Python 层拿不到任何异常对象，
# 唯一可能的现场就是 faulthandler 的线程栈。
# 但默认 faulthandler 输出走 stderr，而 stderr 被重定向到 data/logs/server_stderr.log，
# 该文件不归 logging 体系管、历史上出现过被清空/覆盖的情况（实测崩溃后文件里只剩
# 重启之后的启动横幅，崩溃栈永久丢失，最后只能靠 WER 的"故障模块"瞎猜）。
# 这里把 faulthandler 固定写到**独立、追加模式**的 faulthandler.log，谁都别截断它。
# 注意：`faulthandler.enable(all_threads=True)` 报错时会打印**所有**线程的栈，
# 这正是判断"崩在哪个原生扩展（curl_cffi / lxml ）"的关键。
_FAULT_LOG_FILE = None
try:
    import faulthandler as _faulthandler

    _fault_dir = Path(LOG_DIR) if LOG_DIR else (Path(__file__).resolve().parent / "data" / "logs")
    _fault_dir.mkdir(parents=True, exist_ok=True)
    _FAULT_LOG_FILE = open(_fault_dir / "faulthandler.log", "a", encoding="utf-8", errors="replace")
    _faulthandler.enable(file=_FAULT_LOG_FILE, all_threads=True)
    try:
        _faulthandler.register(signal.SIGABRT, file=_FAULT_LOG_FILE, all_threads=True, chain=False)
    except Exception:
        pass
except Exception as _fh_err:  # pragma: no cover - 取证失败不能阻止服务启动
    print(f"[警告] faulthandler 初始化失败（原生崩溃时将无 Python 层栈）: {_fh_err}")


class Style:
    RESET = "\033[0m"
    BOLD = "\033[1m"
    DIM = "\033[2m"
    RED = "\033[91m"
    GREEN = "\033[92m"
    YELLOW = "\033[93m"
    BLUE = "\033[94m"
    MAGENTA = "\033[95m"
    CYAN = "\033[96m"
    WHITE = "\033[97m"
    GREY = "\033[90m"


def _init_ansi():
    if platform.system() == "Windows":
        try:
            import ctypes
            kernel32 = ctypes.windll.kernel32
            kernel32.SetConsoleMode(kernel32.GetStdHandle(-11), 7)
        except Exception:
            for attr in dir(Style):
                if not attr.startswith("_"):
                    setattr(Style, attr, "")


_init_ansi()


_console_visible = True
_server_process: subprocess.Popen = None
_tray_thread: threading.Thread = None


# =============================================================================
# 控制台窗口管理（Windows）
# =============================================================================
def _get_console_hwnd():
    """获取控制台窗口句柄"""
    try:
        if platform.system() == "Windows":
            import ctypes
            return ctypes.windll.kernel32.GetConsoleWindow()
    except Exception:
        pass
    return None


def toggle_console():
    """切换控制台窗口显示/隐藏"""
    global _console_visible
    hwnd = _get_console_hwnd()
    if not hwnd:
        return
    try:
        import ctypes
        if _console_visible:
            ctypes.windll.user32.ShowWindow(hwnd, 0)  # SW_HIDE
            _console_visible = False
        else:
            ctypes.windll.user32.ShowWindow(hwnd, 5)  # SW_SHOW
            ctypes.windll.user32.SetForegroundWindow(hwnd)
            _console_visible = True
    except Exception:
        pass


# =============================================================================
# 启动前端口清理（Windows）
# =============================================================================
_CLEAN_PORTS = [8420, 18920, 18921]


def _kill_process_on_port(port: int) -> bool:
    """杀掉占用指定端口的进程"""
    if platform.system() != "Windows":
        return False
    try:
        result = subprocess.run(
            f'netstat -ano | findstr ":{port} "',
            shell=True, capture_output=True, text=True, timeout=5
        )
        for line in result.stdout.strip().split("\n"):
            parts = line.strip().split()
            if len(parts) >= 5 and "LISTENING" in line:
                pid = parts[-1]
                try:
                    proc = subprocess.run(
                        f"taskkill /F /PID {pid}",
                        shell=True, capture_output=True, text=True, timeout=5
                    )
                    if proc.returncode == 0:
                        return True
                except Exception:
                    pass
    except Exception:
        pass
    return False


def _cleanup_before_start(server_port: int):
    """启动前清理：杀掉残留进程"""
    ports_to_check = list(set([server_port] + _CLEAN_PORTS))

    # 杀掉占用关键端口的进程
    killed_any = False
    for port in ports_to_check:
        if _kill_process_on_port(port):
            _warn(f"已清理端口 {port} 上的残留进程")
            killed_any = True

    # 杀掉占用本项目 Xray 端口（18920/18921）的进程，不杀其他程序的 xray
    for xray_port in [18920, 18921]:
        if _kill_process_on_port(xray_port):
            _warn(f"已清理端口 {xray_port} 上的残留 xray 进程")
            killed_any = True

    # 清理 PID 和锁文件
    for lock_file in ["data/proxy/xray_config.json"]:
        lock_path = Path(lock_file)
        if lock_path.exists():
            try:
                lock_path.unlink()
            except Exception:
                pass

    if killed_any:
        time.sleep(1)  # 等端口彻底释放
        _ok("端口和进程清理完成")


# =============================================================================
# 横幅与日志
# =============================================================================
BANNER = f"""{Style.CYAN}{Style.BOLD}
   __  __  ____   ______  __  __
  |  \\/  |/ __ \\ / ____/ |  \\/  |
  | \\  / | |  | | |     | \\  / |
  | |\\/| | |  | | |     | |\\/| |
  | |  | | |__| | |____ | |  | |
  |_|  |_|\\____/ \\_____||_|  |_|
  {Style.GREEN}龙魂视频管理系统 - Server{Style.RESET}
"""


def _p(label, msg, color=Style.WHITE):
    print(f"  {Style.BOLD}{color}▸{Style.RESET} {Style.DIM}{label}:{Style.RESET} {color}{msg}{Style.RESET}")


def _info(msg):
    print(f"  {Style.BOLD}{Style.BLUE}ℹ{Style.RESET} {msg}{Style.RESET}")


def _ok(msg):
    print(f"  {Style.BOLD}{Style.GREEN}✔{Style.RESET} {Style.GREEN}{msg}{Style.RESET}")


def _warn(msg):
    print(f"  {Style.BOLD}{Style.YELLOW}⚠{Style.RESET} {Style.YELLOW}{msg}{Style.RESET}")


def _err(msg):
    print(f"  {Style.BOLD}{Style.RED}✘{Style.RESET} {Style.RED}{msg}{Style.RESET}")


# =============================================================================
# 崩溃现场保留（防止控制台窗口一闪而过）
# =============================================================================
def _pause_on_crash(no_pause: bool = False) -> None:
    """服务异常退出后暂停，让用户能看清错误信息。

    双击运行时窗口会随进程退出立即关闭，错误信息根本来不及看。
    以下场景自动跳过暂停（避免无人值守时卡住）:
      - 显式传入 --no-pause
      - 环境变量 MDCX_NO_PAUSE=1
      - 非交互式终端（服务模式 / 重定向输出）
    """
    if no_pause or os.environ.get("MDCX_NO_PAUSE", "").strip() == "1":
        return
    try:
        if not sys.stdin or not sys.stdin.isatty():
            return
    except Exception:
        return
    try:
        print(f"\n  {Style.YELLOW}{Style.BOLD}按 Enter 键退出...{Style.RESET}")
        input()
    except Exception:
        pass


def _report_fatal(exc: BaseException, context: str, no_pause: bool = False) -> None:
    """统一的致命错误处理：控制台打印 + 完整堆栈落盘 + 暂停"""
    tb_text = traceback.format_exc()

    _err(f"{context}: {type(exc).__name__}: {exc}")
    print(f"{Style.DIM}{tb_text}{Style.RESET}")

    crash_path = None
    try:
        crash_path = log_crash(type(exc), exc, exc.__traceback__, context=context)
    except Exception:
        pass

    print(f"  {Style.BOLD}{Style.YELLOW}排查提示：{Style.RESET}")
    if crash_path:
        print(f"    完整堆栈已写入 {Style.CYAN}{crash_path}{Style.RESET}")
    if LOG_DIR:
        print(f"    错误日志       {Style.CYAN}{Path(LOG_DIR) / 'error.log'}{Style.RESET}")
        print(f"    完整运行日志   {Style.CYAN}{Path(LOG_DIR) / 'app.log'}{Style.RESET}")

    _pause_on_crash(no_pause)


# =============================================================================
# 参数解析
# =============================================================================
def _parse_args():
    p = argparse.ArgumentParser(
        description="MDCX 服务端启动器（桌面托盘模式）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""\
示例:
  python run.py                    # 默认启动（带系统托盘）
  python run.py --port 8420        # 指定端口
  python run.py --no-browser       # 不打开浏览器
  python run.py --no-tray          # 纯控制台模式（不启动托盘）
  python run.py --debug            # 调试模式（热重载）
        """
    )
    p.add_argument("--host", default=None, help="监听地址")
    p.add_argument("--port", type=int, default=None, help="监听端口")
    p.add_argument("--workers", type=int, default=None, help="Worker 进程数")
    p.add_argument("--no-browser", action="store_true", help="不自动打开浏览器")
    p.add_argument("--no-tray", action="store_true", help="纯控制台模式（无系统托盘）")
    p.add_argument("--no-cleanup", action="store_true", help="跳过启动前端口清理")
    p.add_argument("--debug", action="store_true", help="Debug 模式（自动重载）")
    p.add_argument(
        "--no-pause",
        action="store_true",
        help="崩溃后不暂停（无人值守/服务模式使用）",
    )
    return p.parse_args()


def _load_config():
    try:
        sys.path.insert(0, str(Path(__file__).parent))
        # 2026-09-29 修正: get_config 的真身在 app.config.manager（config.models 只有 pydantic 模型，
        # 从这里 import 必然 ImportError → 配置永远加载失败、静默退回默认 host/port）。
        from app.config.manager import get_config
        return get_config()
    except Exception as e:
        _warn(f"配置加载失败: {e}")
        return None


def _get_local_ips():
    import socket
    ips = ["127.0.0.1"]
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            ips.append(s.getsockname()[0])
    except Exception:
        pass
    return list(dict.fromkeys(ips))


# =============================================================================
# 服务进程管理
# =============================================================================
def _start_server(host, port, workers, debug):
    """启动服务器（使用 uvicorn.run 内嵌启动，中文日志）"""
    # Python 3.14 在 Windows 上的 ProactorEventLoop 有断言 bug，且会在客户端握手前
    # 断开时抛 OSError [WinError 64] 指定的网络名不再可用（asyncio 报
    # "Task exception was never retrieved" / "Accept failed on a socket"）。
    # 必须改用 SelectorEventLoop —— 但仅 set_event_loop(SelectorEventLoop()) 无效：
    # uvicorn 内部 asyncio.run / new_event_loop 会忽略已设的 loop，改由默认 policy
    # 重新创建 Proactor loop。只有 set_event_loop_policy() 才能真正让它生效。
    if sys.platform == "win32":
        import asyncio
        try:
            asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
        except Exception:
            pass

    import uvicorn
    from app.utils.log_config import LOGGING_CONFIG, UvicornLogFilter

    # 设置第三方库日志级别（降低噪音）
    import logging
    for noisy in ("apscheduler", "httpx", "httpcore", "urllib3", "PIL", "pystray"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    # 为 uvicorn 添加中文翻译过滤器
    for name in ("uvicorn", "uvicorn.error"):
        logging.getLogger(name).addFilter(UvicornLogFilter())

    uvicorn.run(
        "app.main:app",
        host=host,
        port=port,
        workers=workers,
        reload=debug,
        log_config=LOGGING_CONFIG,
        loop="asyncio",
    )


def _start_server_subprocess(host, port, workers, debug):
    """启动服务器子进程（可独立管理生命周期）"""
    global _server_process
    cmd = [
        sys.executable, "-m", "uvicorn",
        "app.main:app",
        "--host", str(host),
        "--port", str(port),
        "--workers", str(workers),
        "--log-level", "info",
    ]
    if debug:
        cmd.append("--reload")
    _server_process = subprocess.Popen(
        cmd,
        cwd=str(Path(__file__).parent),
        stdout=None,
        stderr=None,
    )
    return _server_process


def _restart_server():
    """重启服务器进程"""
    global _server_process
    _warn("正在重启服务...")
    if _server_process:
        try:
            _server_process.terminate()
            _server_process.wait(timeout=10)
        except Exception:
            pass
    time.sleep(1)
    cfg = _load_config()
    args = _parse_args()
    host = args.host or "0.0.0.0"
    port = args.port or 8420
    workers = args.workers or 1
    _start_server_subprocess(host, port, workers, args.debug)
    _ok("服务已重启")


# =============================================================================
# 主入口
# =============================================================================
def main():
    global _tray_thread, _server_process

    args = _parse_args()

    # 加载配置（提前加载，用于清理）
    cfg = _load_config()
    host = args.host or (cfg.server.host if cfg else "0.0.0.0")
    port = args.port or (cfg.server.port if cfg else 8420)
    workers = args.workers or (cfg.server.workers if cfg else 1)

    # ===== 网络存储：非交互会话下重连持久映射（best-effort，后台线程，不阻塞启动）=====
    # 2026-10-14：改为「启动时重连 + 常驻巡检」。此前只在启动时连一次，NAS 掉线后
    # 要等重启或手动点「一键重连」才恢复——duplicate_scanner 等直接读媒体目录的
    # 功能会静默跳过（日志刷「目录不存在」）。现在每 10 分钟探测一次，仅在**确有
    # 盘符掉线**时才调 ensure_all 重连（幽灵盘符也会被 net_drives 自动摘除），
    # 健康时仅 9 次 isdir 探测、零副作用；只在状态变化时打日志，不刷屏。
    _NET_PATROL_INTERVAL = 600  # 秒

    def _restore_network_drives():
        try:
            from app.utils import net_drives

            mappings = net_drives.list_persistent_mappings()
            if not mappings:
                return  # 未配置网络盘，无需巡检
            letters = [m["drive"] for m in mappings]
            bad_before: set[str] | None = None  # None=未知（首轮）, set=已知掉线盘符
            while True:
                try:
                    down = [
                        d for d in letters
                        if not net_drives.is_connected(d, timeout=4.0)
                    ]
                    if down:
                        res = net_drives.ensure_all(probe_timeout=4.0)
                        bad = [r for r in res if not r.get("connected")]
                        bad_now = {r["drive"] for r in bad}
                        if bad_before != bad_now:
                            if bad:
                                _warn("网络存储不可达: " + ", ".join(
                                    f"{r['drive']}→{r['remote']}" for r in bad))
                                _info("可在 MDCXServerManager 的「网络存储」页填入共享账号密码，一键重连")
                            else:
                                _ok("网络存储已恢复: " + ", ".join(
                                    r["drive"] for r in res if r.get("connected")))
                        bad_before = bad_now
                    else:
                        if bad_before is None:
                            _ok("网络存储已连接: " + ", ".join(letters))
                        elif bad_before:
                            _ok("网络存储已恢复: " + ", ".join(letters))
                        bad_before = set()
                except Exception as e:  # noqa: BLE001
                    _warn(f"网络存储巡检异常（不影响服务）: {e}")
                time.sleep(_NET_PATROL_INTERVAL)
        except Exception as e:  # noqa: BLE001
            _warn(f"网络存储重连失败（不影响服务）: {e}")

    threading.Thread(target=_restore_network_drives, daemon=True).start()

    # ===== 启动前端口清理 =====
    if not args.no_cleanup:
        # 先显示标题用于清理日志
        os.system("cls" if platform.system() == "Windows" else "clear")
        print(BANNER)
        print(f"  {Style.DIM}{Style.BOLD}启动前端口清理...{Style.RESET}")
        _cleanup_before_start(port)
        print()
    else:
        os.system("cls" if platform.system() == "Windows" else "clear")
        print(BANNER)

    print(f"  {Style.DIM}{'─' * 54}{Style.RESET}")

    # ===== 显示信息 =====
    _p("服务地址", f"http://127.0.0.1:{port}", Style.CYAN)
    for ip in _get_local_ips():
        if ip != "127.0.0.1":
            _p("局域网地址", f"http://{ip}:{port}", Style.CYAN)
    _p("工作进程", f"{workers} 个", Style.WHITE)
    _p("Debug 模式", "开" if args.debug else "关", Style.WHITE)
    _p("系统托盘", "开" if not args.no_tray else "关", Style.WHITE)
    _p("自动打开浏览器", "否" if args.no_browser else "是", Style.WHITE)
    if _EARLY_LOG_OK and LOG_DIR:
        _p("日志目录", str(LOG_DIR), Style.MAGENTA)
    else:
        _warn("启动日志未就绪，崩溃将无法追溯")

    # ===== 启动系统托盘 =====
    if not args.no_tray:
        try:
            from app.utils.tray import start_tray
            _tray_thread = start_tray(
                port=port,
                host=host,
                on_quit=lambda: os._exit(0),
                on_restart=_restart_server,
                on_toggle_console=toggle_console,
            )
            _ok("系统托盘已启动（右下角图标）")
        except Exception as e:
            _warn(f"系统托盘启动失败（不影响服务运行）: {e}")
    else:
        _info("纯控制台模式，未启动系统托盘")

    # ===== 自动打开浏览器 =====
    if not args.no_browser:
        def _open_browser_later():
            time.sleep(2.5)
            try:
                webbrowser.open(f"http://127.0.0.1:{port}")
                _ok(f"已打开浏览器 http://127.0.0.1:{port}")
            except Exception as e:
                _warn(f"自动打开浏览器失败: {e}")
        threading.Thread(target=_open_browser_later, daemon=True).start()

    print(f"  {Style.DIM}{'─' * 54}{Style.RESET}")
    print(f"  {Style.GREEN}{Style.BOLD}服务启动中... 日志如下：{Style.RESET}")
    print(f"  {Style.DIM}按 Ctrl+C 停止服务 | 系统托盘图标管理窗口可见性{Style.RESET}\n")

    # ===== 启动服务（直接内嵌） =====
    # 2026-08-05 关键修复: uvicorn 在应用启动失败时打印
    # "Application startup failed. Exiting." 后会调用 sys.exit(3)，
    # 抛出的是 SystemExit（继承自 BaseException），原先的 `except Exception`
    # 根本捕获不到 —— 于是进程直接退出、控制台窗口关闭，用户什么都看不到。
    # 这里显式捕获 SystemExit 并保留崩溃现场。
    try:
        _start_server(host, port, workers, args.debug)
    except KeyboardInterrupt:
        print(f"\n  {Style.YELLOW}服务已通过键盘中断关闭{Style.RESET}")
    except SystemExit as e:
        code = e.code if isinstance(e.code, int) else 1
        if code not in (0, None):
            _err(f"服务启动失败并退出（退出码 {code}）")
            print(f"  {Style.BOLD}{Style.YELLOW}排查提示：{Style.RESET}")
            print(f"    多数情况是应用启动阶段抛异常（数据库迁移 / 配置 / 端口占用）。")
            if LOG_DIR:
                print(f"    错误日志     {Style.CYAN}{Path(LOG_DIR) / 'error.log'}{Style.RESET}")
                print(f"    崩溃堆栈     {Style.CYAN}{Path(LOG_DIR) / 'crash.log'}{Style.RESET}")
                print(f"    启动输出     {Style.CYAN}{Path(LOG_DIR) / 'startup.log'}{Style.RESET}")
            _pause_on_crash(args.no_pause)
    except Exception as e:
        _report_fatal(e, "服务异常退出", args.no_pause)
    finally:
        _info("服务进程已结束")


if __name__ == "__main__":
    # 兜住 main() 自身的崩溃（配置加载、端口清理、托盘初始化等阶段）
    try:
        main()
    except KeyboardInterrupt:
        print(f"\n  {Style.YELLOW}已通过键盘中断退出{Style.RESET}")
    except SystemExit:
        raise
    except BaseException as _fatal:
        _report_fatal(_fatal, "启动器致命错误")
        sys.exit(1)
