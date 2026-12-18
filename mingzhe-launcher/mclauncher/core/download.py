"""并发文件下载：校验 SHA1/大小、失败重试、镜像回退和进度回调。"""

from __future__ import annotations

import hashlib
import os
import stat
import threading
import time
import uuid
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from http.client import HTTPException
from pathlib import Path
from typing import Callable, Iterable, Sequence
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from .mirror import USER_AGENT
from .util import sha1_file

CHUNK_SIZE = 64 * 1024
RETRYABLE_HTTP = {408, 429, 500, 502, 503, 504}


class DownloadError(RuntimeError):
    def __init__(self, message: str, summary: "DownloadSummary | None" = None) -> None:
        super().__init__(message)
        self.summary = summary


class DownloadCancelled(RuntimeError):
    pass


@dataclass(frozen=True)
class DownloadTask:
    dest: Path
    urls: tuple[str, ...]
    sha1: str | None = None
    size: int | None = None
    executable: bool = False
    label: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "dest", Path(self.dest))
        object.__setattr__(self, "urls", tuple(self.urls))
        if not self.urls:
            raise ValueError(f"下载任务没有可用地址: {self.dest}")
        if self.sha1:
            object.__setattr__(self, "sha1", self.sha1.lower())


@dataclass(frozen=True)
class DownloadProgress:
    total_files: int
    total_bytes: int
    finished_files: int
    processed_bytes: int
    completed_files: int
    skipped_files: int
    errors: int
    elapsed: float
    speed_bps: float

    @property
    def percent(self) -> float:
        if self.total_bytes > 0:
            return min(100.0, self.processed_bytes * 100.0 / self.total_bytes)
        if self.total_files > 0:
            return min(100.0, self.finished_files * 100.0 / self.total_files)
        return 100.0


@dataclass
class DownloadSummary:
    total_files: int
    skipped_files: int
    completed_files: int
    failed_files: int
    total_bytes: int
    downloaded_bytes: int
    elapsed: float
    errors: tuple[str, ...] = field(default_factory=tuple)


def task_is_satisfied(task: DownloadTask) -> bool:
    """检查目标文件是否已存在且大小/SHA1 正确。"""
    try:
        if not task.dest.is_file():
            return False
        if task.size is not None and task.dest.stat().st_size != task.size:
            return False
        if task.sha1 and sha1_file(task.dest) != task.sha1:
            return False
        return True
    except OSError:
        return False


class _HostHealth:
    """对短时间内多次失败的下载主机做冷却，避免每个文件都等镜像超时。"""

    def __init__(self, *, failure_threshold: int = 2, failure_window: float = 30.0, cooldown: float = 120.0) -> None:
        self.failure_threshold = max(1, failure_threshold)
        self.failure_window = max(1.0, failure_window)
        self.cooldown = max(1.0, cooldown)
        self._lock = threading.Lock()
        self._failures: dict[str, list[float]] = {}
        self._cooldown_until: dict[str, float] = {}

    @staticmethod
    def host_of(url: str) -> str:
        try:
            return urlsplit(url).netloc.lower()
        except ValueError:
            return ""

    def is_down(self, url: str) -> bool:
        host = self.host_of(url)
        if not host:
            return False
        with self._lock:
            return time.monotonic() < self._cooldown_until.get(host, 0.0)

    def record_success(self, url: str) -> None:
        host = self.host_of(url)
        if not host:
            return
        with self._lock:
            self._failures.pop(host, None)

    def record_failure(self, url: str) -> None:
        host = self.host_of(url)
        if not host:
            return
        now = time.monotonic()
        with self._lock:
            failures = [stamp for stamp in self._failures.get(host, []) if now - stamp <= self.failure_window]
            failures.append(now)
            if len(failures) >= self.failure_threshold:
                self._cooldown_until[host] = now + self.cooldown
                failures = []
            self._failures[host] = failures


class _Stats:
    def __init__(self, tasks: Sequence[DownloadTask]) -> None:
        self.total_files = len(tasks)
        self.total_bytes = sum(task.size or 0 for task in tasks)
        self._lock = threading.Lock()
        self.skipped_files = 0
        self.skipped_bytes = 0
        self.completed_files = 0
        self.completed_bytes = 0
        self._active: dict[int, int] = {}
        self._transferred = 0
        self.errors: list[str] = []
        self._start = time.monotonic()

    def mark_skipped(self, task: DownloadTask) -> None:
        with self._lock:
            self.skipped_files += 1
            self.skipped_bytes += task.size or 0

    def set_active(self, index: int, size: int) -> None:
        with self._lock:
            previous = self._active.get(index, 0)
            if size > previous:
                self._transferred += size - previous
            self._active[index] = size

    def complete_active(self, index: int, size: int) -> None:
        with self._lock:
            self._active.pop(index, None)
            self.completed_files += 1
            self.completed_bytes += size

    def clear_active(self, index: int) -> None:
        with self._lock:
            self._active.pop(index, None)

    def add_error(self, message: str) -> None:
        with self._lock:
            self.errors.append(message)

    def snapshot(self) -> DownloadProgress:
        with self._lock:
            elapsed = max(time.monotonic() - self._start, 1e-9)
            processed = self.skipped_bytes + self.completed_bytes + sum(self._active.values())
            return DownloadProgress(
                total_files=self.total_files,
                total_bytes=self.total_bytes,
                finished_files=self.skipped_files + self.completed_files,
                processed_bytes=processed,
                completed_files=self.completed_files,
                skipped_files=self.skipped_files,
                errors=len(self.errors),
                elapsed=elapsed,
                speed_bps=self._transferred / elapsed,
            )

    def summary(self, failed_files: int) -> DownloadSummary:
        with self._lock:
            return DownloadSummary(
                total_files=self.total_files,
                skipped_files=self.skipped_files,
                completed_files=self.completed_files,
                failed_files=failed_files,
                total_bytes=self.total_bytes,
                downloaded_bytes=self.completed_bytes,
                elapsed=max(time.monotonic() - self._start, 1e-9),
                errors=tuple(self.errors),
            )


class DownloadManager:
    def __init__(
        self,
        *,
        workers: int = 8,
        timeout: float = 30.0,
        attempts_per_url: int = 2,
        chunk_size: int = CHUNK_SIZE,
        progress_interval: float = 0.25,
        health_failure_threshold: int = 2,
        health_failure_window: float = 30.0,
        health_cooldown: float = 120.0,
    ) -> None:
        if workers < 1:
            raise ValueError("workers 必须大于 0")
        self.workers = workers
        self.timeout = timeout
        self.attempts_per_url = max(1, attempts_per_url)
        self.chunk_size = chunk_size
        self.progress_interval = progress_interval
        self.health_failure_threshold = health_failure_threshold
        self.health_failure_window = health_failure_window
        self.health_cooldown = health_cooldown

    def download(
        self,
        tasks: Iterable[DownloadTask],
        *,
        progress: Callable[[DownloadProgress], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> DownloadSummary:
        # 同一目标只允许一个任务，避免并发写同一个文件。
        unique: dict[str, DownloadTask] = {}
        for task in tasks:
            key = os.path.normcase(str(task.dest))
            previous = unique.get(key)
            if previous is None:
                unique[key] = task
            elif previous != task:
                raise ValueError(f"同一目标存在不同下载任务: {task.dest}")
        task_list = list(unique.values())
        if cancel_event is not None and cancel_event.is_set():
            raise DownloadCancelled("下载已取消")

        stats = _Stats(task_list)
        pending: list[DownloadTask] = []
        for task in task_list:
            if task_is_satisfied(task):
                stats.mark_skipped(task)
            else:
                pending.append(task)

        last_report = 0.0

        def report(force: bool = False) -> None:
            nonlocal last_report
            if progress is None:
                return
            now = time.monotonic()
            if force or now - last_report >= self.progress_interval:
                last_report = now
                progress(stats.snapshot())

        report(force=True)
        if not pending:
            if progress is not None:
                progress(stats.snapshot())
            return stats.summary(0)

        cancelled = False
        future_map: dict[Future[None], tuple[int, DownloadTask]] = {}
        ordered = list(enumerate(pending))
        health = _HostHealth(
            failure_threshold=self.health_failure_threshold,
            failure_window=self.health_failure_window,
            cooldown=self.health_cooldown,
        )
        with ThreadPoolExecutor(max_workers=self.workers, thread_name_prefix="mz-download") as pool:
            for index, task in ordered:
                future = pool.submit(self._download_task, task, index, stats, cancel_event, health)
                future_map[future] = (index, task)
            remaining = set(future_map)
            while remaining:
                if cancel_event is not None and cancel_event.is_set():
                    cancelled = True
                done, remaining = wait(remaining, timeout=0.5, return_when=FIRST_COMPLETED)
                for future in done:
                    index, task = future_map[future]
                    try:
                        future.result()
                    except DownloadCancelled:
                        cancelled = True
                        stats.clear_active(index)
                    except Exception as exc:  # noqa: BLE001 - 汇总错误后由调用方展示
                        stats.clear_active(index)
                        stats.add_error(f"{task.label or task.dest.name}: {exc}")
                report(force=bool(cancelled))

        summary = stats.summary(len(stats.errors))
        report(force=True)
        if cancelled:
            raise DownloadCancelled("下载已取消")
        if stats.errors:
            message = f"{len(stats.errors)} 个文件下载失败，首个错误: {stats.errors[0]}"
            raise DownloadError(message, summary)
        return summary

    def _download_task(
        self,
        task: DownloadTask,
        index: int,
        stats: _Stats,
        cancel_event: threading.Event | None,
        health: _HostHealth,
    ) -> None:
        last_error: str | None = None
        dest = task.dest
        healthy = [url for url in task.urls if not health.is_down(url)]
        candidate_urls = healthy or list(task.urls)
        for url in candidate_urls:
            for attempt in range(1, self.attempts_per_url + 1):
                if cancel_event is not None and cancel_event.is_set():
                    raise DownloadCancelled("下载已取消")
                temp = dest.parent / f".{dest.name}.{uuid.uuid4().hex}.part"
                try:
                    if cancel_event is not None and cancel_event.is_set():
                        raise DownloadCancelled("下载已取消")
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    digest = hashlib.sha1()
                    size = 0
                    request = Request(url, headers={"User-Agent": USER_AGENT})
                    with urlopen(request, timeout=self.timeout) as response, open(temp, "wb") as handle:
                        while True:
                            if cancel_event is not None and cancel_event.is_set():
                                raise DownloadCancelled("下载已取消")
                            block = response.read(self.chunk_size)
                            if not block:
                                break
                            handle.write(block)
                            digest.update(block)
                            size += len(block)
                            stats.set_active(index, size)
                    if task.size is not None and size != task.size:
                        raise DownloadError(f"大小不符（期望 {task.size}，实际 {size}）")
                    if task.sha1 and digest.hexdigest() != task.sha1:
                        raise DownloadError("SHA1 校验不符")
                    if task.executable and os.name != "nt":
                        os.chmod(temp, os.stat(temp).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
                    os.replace(temp, dest)
                    stats.complete_active(index, size)
                    health.record_success(url)
                    return
                except DownloadCancelled:
                    stats.clear_active(index)
                    raise
                except HTTPError as exc:
                    stats.clear_active(index)
                    last_error = f"HTTP {exc.code}"
                    if exc.code in RETRYABLE_HTTP:
                        health.record_failure(url)
                    if exc.code not in RETRYABLE_HTTP:
                        break
                except (DownloadError, URLError, TimeoutError, OSError, ValueError, HTTPException) as exc:
                    stats.clear_active(index)
                    last_error = f"{type(exc).__name__}: {exc}"
                    health.record_failure(url)
                finally:
                    try:
                        if temp.exists():
                            temp.unlink()
                    except OSError:
                        pass
                if attempt < self.attempts_per_url:
                    time.sleep(min(0.4 * attempt, 1.5))
        raise DownloadError(last_error or "所有下载地址均失败")
