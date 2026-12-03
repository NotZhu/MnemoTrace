"""限制并行历史和待作答题目，协调工作线程退出。"""

from collections import deque
from collections.abc import Callable, Iterable, Iterator, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import contextmanager
from threading import Condition

from .config import Config
from .contracts import BackendName, Case

_WAIT_SECONDS = 0.1  # 主线程定期返回 Python，便于响应 Ctrl+C。


def _finish(futures: Iterable[Future[None]]) -> None:
    interrupted = False
    for future in futures:
        future.cancel()
        while not future.done():
            try:
                future.exception(timeout=_WAIT_SECONDS)
            except TimeoutError:
                continue
            except KeyboardInterrupt:
                # 重复中断也要等在途工作退出，随后才能进入空间清理。
                interrupted = True
    if interrupted:
        raise KeyboardInterrupt


class EvaluationWork:
    """一条跨对照组复用的有界答评队列，以及独立的历史并发窗口。"""

    def __init__(
        self, config: Config, answer_and_score: Callable[[BackendName, Case], None]
    ) -> None:
        self._config = config
        self._answer_and_score = answer_and_score
        self._queue: deque[tuple[BackendName, Case]] = deque()
        self._changed = Condition()
        self._answering = 0
        self._stopped = False
        self._failure: BaseException | None = None

    @property
    def stopped(self) -> bool:
        """是否已停止派发新工作。"""
        with self._changed:
            return self._stopped

    @contextmanager
    def consuming(self) -> Iterator[None]:
        """启动答评消费者，退出时等待已开始的答评任务。"""
        with ThreadPoolExecutor(
            max_workers=self._config.answer_score_concurrency,
            thread_name_prefix="eval-answer",
        ) as executor:
            consumers: list[Future[None]] = []
            try:
                for _ in range(self._config.answer_score_concurrency):
                    consumers.append(executor.submit(self._consume))
                yield
            finally:
                self._stop()
                _finish(consumers)

    def submit(self, backend: BackendName, case: Case) -> None:
        """将已保存召回且未评分的题目放入队列。"""
        with self._changed:
            while not self._stopped and len(self._queue) >= (
                self._config.answer_score_queue_capacity
            ):
                self._changed.wait(_WAIT_SECONDS)
            if not self._stopped:
                self._queue.append((backend, case))
                self._changed.notify_all()

    @contextmanager
    def submitting_saved_retrievals(
        self, backend: BackendName, cases: Sequence[Case]
    ) -> Iterator[None]:
        """独立派发已提交召回的题目，让队列背压只阻塞当前生产者。"""
        if not cases:
            yield
            return
        with ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="eval-resume"
        ) as pool:
            producer = None
            try:
                producer = pool.submit(self._submit_saved_retrievals, backend, cases)
                yield
                while not producer.done():
                    wait((producer,), timeout=_WAIT_SECONDS)
                producer.result()
            except BaseException:
                self._stop()
                if producer is not None:
                    _finish((producer,))
                raise

    def _submit_saved_retrievals(
        self, backend: BackendName, cases: Sequence[Case]
    ) -> None:
        try:
            for case in cases:
                if self.stopped:
                    return
                self.submit(backend, case)
        except BaseException as exc:
            self._stop(exc)
            raise

    def submit_retrieval(
        self, backend: BackendName, case: Case, save: Callable[[], None]
    ) -> None:
        """提交本题召回结果后，再等待答评队列接收。"""
        save()
        self.submit(backend, case)

    def retrieve_histories(self, jobs: Iterable[Callable[[], None]]) -> None:
        """最多提交指定数量的历史，释放一个名额后再补一个。"""
        jobs = iter(jobs)
        with ThreadPoolExecutor(
            max_workers=self._config.history_concurrency,
            thread_name_prefix="eval-history",
        ) as executor:
            pending: set[Future[None]] = set()
            try:
                while not self.stopped:
                    for _ in range(self._config.history_concurrency - len(pending)):
                        job = next(jobs, None)
                        if job is None or self.stopped:
                            break
                        pending.add(executor.submit(job))
                    if not pending:
                        break
                    done, pending = wait(
                        pending, timeout=_WAIT_SECONDS, return_when=FIRST_COMPLETED
                    )
                    for future in done:
                        future.result()
            except BaseException:
                self._stop()
                raise
            finally:
                _finish(pending)

    def drain(self) -> None:
        """等待本对照组答评结束，并向调用方传播后台异常。"""
        with self._changed:
            while not self._stopped and (self._queue or self._answering):
                self._changed.wait(_WAIT_SECONDS)
            if self._failure is not None:
                raise self._failure

    def _consume(self) -> None:
        while True:
            with self._changed:
                self._changed.wait_for(lambda: self._stopped or bool(self._queue))
                if self._stopped:
                    return
                backend, case = self._queue.popleft()
                self._answering += 1
                self._changed.notify_all()
            try:
                self._answer_and_score(backend, case)
            except BaseException as exc:  # noqa: BLE001 - 由调度线程重新抛出。
                self._stop(exc)
            finally:
                with self._changed:
                    self._answering -= 1
                    self._changed.notify_all()

    def _stop(self, failure: BaseException | None = None) -> None:
        with self._changed:
            if not self._stopped:
                self._failure = failure
                self._stopped = True
                self._queue.clear()
                self._changed.notify_all()
