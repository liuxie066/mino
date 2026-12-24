"""Per-mapping sessions live only under the existing refresh worker's ownership."""
import logging
from time import monotonic
from queue import Queue, Empty, Full
from threading import Event, Thread

from .futu_listener_sdk import DealSession, SESSION_ERROR_CODES

LOGGER = logging.getLogger(__name__)
_SESSION_ERROR_CODES = {code: code for code in SESSION_ERROR_CODES}


def _session_error_code(exc):
    if type(exc) is RuntimeError and len(exc.args) == 1 and type(exc.args[0]) is str:
        return _SESSION_ERROR_CODES.get(exc.args[0], 'session_error')
    return 'session_error'


class FutuDealListener:
    def __init__(self, store, mode, mappings, *, session_factory=DealSession, is_paused=None,
                 dispatch=None, notifications=None):
        self.store, self.mode, self.mappings = store, mode, mappings
        self.session_factory = session_factory
        self.is_paused = is_paused or (lambda: False)
        self.dispatch = dispatch
        self.notifications = notifications or (lambda: False)
        self.stop = Event()
        self.threads = []
        self.queues = {a: Queue(maxsize=1024) for a in mappings}
        self.overflow = {a: Event() for a in mappings}
        self.review_pending = {a: Event() for a in mappings}
        self.connected = {a: False for a in mappings}
        self.connection_flags = {a: Event() for a in mappings}
        self.observed = {a: 0 for a in mappings}
        self.observed_connections = {a: 0 for a in mappings}
        self.observed_disconnects = {a: 0 for a in mappings}
        self.last_observation = {}
        self.blocked = False

    def _emit(self, account, kind, value=None):
        if kind == 'connected':
            self.connection_flags[account].set()
            self.observed_connections[account] += 1
        elif kind == 'disconnected':
            self.connection_flags[account].clear()
            self.observed_disconnects[account] += 1
        if self.mode == 'observe' and kind == 'deal':
            self.observed[account] = min(self.observed[account] + 1, 2147483647)
        try:
            self.queues[account].put_nowait((kind, value))
        except Full:
            if kind == 'deal':
                self.review_pending[account].set()
            self.overflow[account].set()

    def _session(self, account, profile):
        delay = 1
        while not self.stop.is_set():
            session = None
            try:
                session = self.session_factory(profile, lambda event: self._emit(account, 'deal', event))
                self._emit(account, 'connected')
                delay = 1
                while not self.stop.wait(10):
                    session.check()
            except Exception as exc:
                LOGGER.warning("mino_deal_listener_session_failed account=%s reason=%s",
                               account, _session_error_code(exc))
                self._emit(account, 'disconnected')
            finally:
                if session is not None:
                    try:
                        session.close()
                    except Exception:
                        LOGGER.warning("mino_deal_listener_session_failed account=%s reason=%s",
                                       account, 'session_error')
            if self.stop.wait(delay):
                break
            delay = min(delay * 2, 60)

    def tick(self):
        if self.mode == 'off':
            return
        if self.is_paused():
            # No DB writes or dispatch while backup lease is held. Collapse pushes;
            # startup reconciliation covers a process crash during the lease.
            for account, queue in self.queues.items():
                while True:
                    try:
                        kind, _ = queue.get_nowait()
                        if kind == 'deal':
                            self.review_pending[account].set()
                        if kind != 'deal':
                            self.connected[account] = self.connection_flags[account].is_set()
                        self.overflow[account].set()
                    except Empty:
                        break
            return
        # Active never drains old OM work or assumes responsibility alongside it.
        self.blocked = self.mode == 'active' and self.store.listener_blocked()
        if self.blocked:
            return
        if not self.threads:
            for account, profile in self.mappings.items():
                thread = Thread(target=self._session, args=(account, profile), name='mino-deal-session')
                thread.start()
                self.threads.append(thread)
        for account, profile in self.mappings.items():
            try:
                self._tick_account(account, profile)
            except Exception:
                LOGGER.exception("mino_deal_listener_account_failed account=%s", account)

    def _tick_account(self, account, profile):
        mapping = profile['mapping']
        queue = self.queues[account]
        if self.overflow[account].is_set():
            review = self.review_pending[account].is_set()
            self.overflow[account].clear()
            self.review_pending[account].clear()
            try:
                if self.mode == 'active':
                    self.store.record_listener_event(account, mapping, immediate=True, review=review)
            except Exception:
                self.overflow[account].set()
                if review:
                    self.review_pending[account].set()
                raise
        for _ in range(1024):
            try:
                kind, value = queue.get_nowait()
            except Empty:
                break
            try:
                if self.mode == 'active' and kind in ('deal', 'connected'):
                    self.store.record_listener_event(account, mapping, value if kind == 'deal' else None,
                                                     immediate=kind == 'connected')
            except Exception:
                self.overflow[account].set()
                if kind == 'deal':
                    self.review_pending[account].set()
                raise
        self.connected[account] = self.connection_flags[account].is_set()
        if self.mode == 'observe':
            snapshot = (self.connected[account], self.observed_connections[account],
                        self.observed_disconnects[account], self.observed[account])
            previous, at = self.last_observation.get(account, (None, 0))
            if previous is None or snapshot[0] != previous[0] or (snapshot != previous and monotonic() - at >= 30):
                LOGGER.info("mino_deal_listener_observe account=%s connected=%s connections=%d disconnects=%d pushes=%d",
                            account, *snapshot)
                self.last_observation[account] = (snapshot, monotonic())
        if self.mode == 'active':
            keys = self.store.listener_health(account, mapping, connected=self.connected[account],
                                              notifications=self.notifications())
            if self.dispatch:
                for key in keys:
                    try:
                        self.dispatch(receipt_key=key)
                    except Exception:
                        LOGGER.exception("mino_deal_listener_dispatch_failed account=%s", account)

    def close(self):
        self.stop.set()
        for thread in self.threads:
            thread.join()
        self.threads.clear()
