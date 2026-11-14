"""Bounded reuse of native reads, without changing their observation times."""

import asyncio
from collections import OrderedDict, deque
from time import monotonic
from ati_shared_sdk.common.options.errors import OptionDomainError


class OptionReadCache:
    def __init__(self, limit=256):
        self.limit = limit
        self.values = OrderedDict()
        self.pending = {}
        self.closed = False

    def cached(self, key, *, valid):
        if self.closed:
            return None
        cached = self.values.get(key)
        if cached is not None:
            until, value = cached
            if monotonic() < until and valid(value):
                self.values.move_to_end(key)
                return value
            self.values.pop(key, None)
        return None

    async def read(self, key, load, *, ttl, valid):
        if self.closed:
            raise OptionDomainError('OPTION_MARKET_UNAVAILABLE','Native read service is shutting down.',status=503)
        cached = self.cached(key, valid=valid)
        if cached is not None:
            return cached

        task = self.pending.get(key)
        if task is None:
            async def fill():
                value = await load()
                self.remember(key, value, ttl=ttl, valid=valid)
                return value
            task = self.pending[key] = asyncio.create_task(fill())
            def finished(done):
                self.pending.pop(key, None)
                # A caller cancellation must not cancel a read shared by others.
                if not done.cancelled():
                    done.exception()
            task.add_done_callback(finished)
        return await asyncio.shield(task)

    def remember(self, key, value, *, ttl, valid):
        if not self.closed and valid(value):
            self.values[key] = (monotonic() + ttl, value)
            self.values.move_to_end(key)
            while len(self.values) > self.limit:
                self.values.popitem(last=False)

    async def aclose(self):
        self.closed = True
        tasks = list(self.pending.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.pending.clear()


class NativeReadCohorts:
    def __init__(self, load, identities, *, limit=256, batch_limit=100, window=.01, timeout=30):
        self.load, self.identities = load, identities
        self.limit, self.batch_limit, self.window = limit, batch_limit, window
        if not 0 < timeout <= 30:
            raise ValueError('Native read cohort budget must be positive and at most 30 seconds')
        self.timeout = timeout
        self.pending, self.workers, self.count = {}, {}, 0
        self.closed = False

    async def read(self, key, request):
        if self.closed:
            raise OptionDomainError('OPTION_MARKET_UNAVAILABLE','Native read service is shutting down.',status=503)
        if self.count >= self.limit:
            raise OptionDomainError('OPTION_CATALOG_BUSY', 'Native read queue is at its bounded capacity.', status=503)
        future = asyncio.get_running_loop().create_future()
        future.add_done_callback(lambda done: None if done.cancelled() else done.exception())
        self.pending.setdefault(key, deque()).append((request, future))
        self.count += 1
        if key not in self.workers:
            self.workers[key] = asyncio.create_task(self._drain(key))
        try:
            async with asyncio.timeout(self.timeout):
                return await asyncio.shield(future)
        except TimeoutError:
            future.cancel()
            raise OptionDomainError('OPTION_COHORT_DEADLINE_EXCEEDED',
                'Native read cohort exceeded its bounded collection budget.', status=503) from None
        except asyncio.CancelledError:
            future.cancel()  # Other callers still own the shared native read.
            raise

    async def _drain(self, key):
        batch = []
        try:
            while self.pending[key]:
                # One bounded admission window, never state polling.
                await asyncio.sleep(self.window)
                batch, union = [], set()
                queue = self.pending[key]
                while queue and len(batch) < 32:
                    request, future = queue[0]
                    try:
                        ids = set(self.identities(request))
                    except Exception as error:
                        queue.popleft()
                        self.count -= 1
                        if not future.done():future.set_exception(error)
                        continue
                    if batch and len(union | ids) > self.batch_limit:
                        break
                    queue.popleft()
                    if future.cancelled():
                        self.count -= 1
                        continue
                    if len(ids) > self.batch_limit:
                        self.count -= 1
                        future.set_exception(OptionDomainError('MARKET_REQUEST_INVALID', 'Native read exceeds batch capacity.'))
                        continue
                    batch.append((request, future))
                    union.update(ids)
                if not batch:
                    continue
                try:
                    async with asyncio.timeout(self.timeout):
                        results = await self.load([request for request, _ in batch])
                    if len(results) != len(batch):
                        raise RuntimeError('Native cohort projection count differs')
                except Exception as error:
                    if isinstance(error, TimeoutError):
                        error = OptionDomainError('OPTION_COHORT_DEADLINE_EXCEEDED',
                            'Native read cohort exceeded its bounded collection budget.', status=503)
                    results = [error] * len(batch)
                for (_, future), result in zip(batch, results):
                    if not future.done():
                        if isinstance(result, Exception):
                            future.set_exception(result)
                        else:
                            future.set_result(result)
                    self.count -= 1
                batch = []
        finally:
            # Service shutdown/cancellation must not leave waiters or workers.
            for _, future in [*batch, *self.pending.pop(key, ())]:
                self.count -= 1
                if not future.done():
                    future.cancel()
            self.workers.pop(key, None)

    async def aclose(self):
        self.closed = True
        tasks = list(self.workers.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        # A task canceled before its coroutine starts cannot run its finally.
        for queue in self.pending.values():
            for _, future in queue:
                self.count -= 1
                if not future.done():future.cancel()
        self.pending.clear()
        self.workers.clear()
