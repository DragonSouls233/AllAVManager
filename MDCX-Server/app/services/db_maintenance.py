"""SQLite 数据库维护：ANALYZE 逐表落盘进度 + 按时间预算分批续跑（2026-12-26，F2）

参考 `ref106-atlas` 2.7.1：逐表落盘进度、按时间预算分批续跑、等待周期完成后
再返回，避免大库维护阻塞请求导致 30 秒超时/取消。

仅使用标准库 sqlite3，不依赖 ORM；`ANALYZE` 是只读统计更新，不锁业务表写入。
"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Callable, Optional

DEFAULT_ANALYZE_BUDGET = 20.0
_SAFE_TABLE_RE = __import__("re").compile(r"^[A-Za-z0-9_]+$")


def _load_state(state_path: Path) -> dict:
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    return {"done": []}


def _save_state(state_path: Path, state: dict) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def run_batched_analyze(
    db_path: str | Path,
    *,
    budget_seconds: float = DEFAULT_ANALYZE_BUDGET,
    state_path: Optional[str | Path] = None,
    clock: Callable[[], float] = time.monotonic,
) -> dict:
    """按时间预算逐表执行 ANALYZE，进度落盘，重复调用自动续跑。"""
    db = Path(db_path)
    state_file = Path(state_path) if state_path else Path(f"{db}.analyze_progress.json")
    state = _load_state(state_file)
    done: list[str] = [str(x) for x in state.get("done", [])]

    if not db.is_file():
        return {"finished": False, "error": f"数据库不存在: {db}", "done": done, "remaining": []}

    conn = sqlite3.connect(str(db))
    try:
        tables = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        ]
    finally:
        conn.close()

    done_set = set(done)
    remaining = [t for t in tables if t not in done_set and _SAFE_TABLE_RE.match(t)]
    started = clock()
    processed: list[str] = []

    for table in remaining:
        elapsed = clock() - started
        if processed and elapsed >= budget_seconds:
            break
        conn = sqlite3.connect(str(db))
        try:
            conn.execute(f'ANALYZE "{table}"')
            conn.commit()
        finally:
            conn.close()
        done.append(table)
        done_set.add(table)
        processed.append(table)

    left = [t for t in tables if t not in done_set]
    if not left:
        try:
            state_file.unlink()
        except OSError:
            pass
        return {
            "finished": True,
            "done": done,
            "processed": processed,
            "remaining": [],
            "next_table": None,
            "elapsed": round(clock() - started, 3),
        }

    _save_state(state_file, {"done": done, "remaining": left})
    return {
        "finished": False,
        "done": done,
        "processed": processed,
        "remaining": left,
        "next_table": left[0],
        "elapsed": round(clock() - started, 3),
    }
