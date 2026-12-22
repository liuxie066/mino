"""Pinned Futu private hooks, isolated from normal manual/scheduled queries."""
from contextvars import ContextVar

LISTENER_QUERY = ContextVar('futu_listener_query', default=False)


def bounded_context_class(sdk, base_cls=None):
    class BoundedContext(base_cls or sdk.OpenSecTradeContext):
        def __init__(self, **kwargs):
            try:
                super().__init__(**kwargs)
            except BaseException:
                if hasattr(self, "_lock"):
                    self.close()
                raise

        def close(self, *args, **kwargs):
            try:
                return super().close(*args, **kwargs)
            finally:
                # SDK close returns early for CLOSED after a failed TCP connect.
                if getattr(self, '_callback_executor', None) is not None:
                    self._close_callback_executor()

        def _init_connect_sync(self):
            self._auto_reconnect = False
            self.listener_connect_result = super()._init_connect_sync()
            return self.listener_connect_result

        def on_api_socket_reconnected(self):
            # Do not let SDK subscribe every account, including simulated ones.
            return sdk.RET_OK, ''
    return BoundedContext


class DealSession:
    def __init__(self, profile, emit, *, sdk=None):
        if sdk is None:
            import futu as sdk
        if hasattr(sdk, 'listener_protocol'):
            SubAccPush, TrdEnv_Real = sdk.listener_protocol
        else:
            from futu.trade.trade_query import SubAccPush
            from futu.common.pb.Trd_Common_pb2 import TrdEnv_Real
        self.sdk = sdk
        self.context = None
        self.live = False
        self.profile = profile
        owner = self

        class Handler(sdk.TradeDealHandlerBase):
            def on_recv_rsp(self, rsp_pb):
                if getattr(rsp_pb, 'retType', sdk.RET_OK) != sdk.RET_OK:
                    return sdk.RET_OK, None
                header = rsp_pb.s2c.header
                if (not owner.live or int(header.accID) != profile['acc_id']
                        or int(header.trdEnv) != TrdEnv_Real):
                    return sdk.RET_OK, None
                # Raw protobuf includes revision fields discarded by SDK DataFrame.
                emit(str(header.trdMarket) + ':' + rsp_pb.s2c.orderFill.SerializeToString().hex())
                return sdk.RET_OK, None
        try:
            self.context = bounded_context_class(sdk)(
                host=profile['host'], port=profile['port'], filter_trdmarket=sdk.TrdMarket.NONE)
            if self.context.listener_connect_result != sdk.RET_OK:
                raise RuntimeError('connection_failed')
            if self.context.set_handler(Handler()) != sdk.RET_OK:
                raise RuntimeError("handler_registration_failed")
            self.check()
            ret, _, _ = self.context._query_sync(
                SubAccPush.pack_req, SubAccPush.unpack_rsp,
                acc_id_list=[profile['acc_id']], conn_id=self.context.get_sync_conn_id())
            if ret != sdk.RET_OK:
                raise RuntimeError('subscription_failed')
            self.live = True
        except BaseException:
            self.close()
            raise

    def check(self):
        ret, state = self.context.get_global_state()
        if ret != self.sdk.RET_OK or state.get('trd_logined') not in (True, 1, '1'):
            raise RuntimeError('trade_login_unavailable')
        ret, accounts = self.context.get_acc_list()
        if ret != self.sdk.RET_OK:
            raise RuntimeError('account_verification_failed')
        real = [r for r in accounts.to_dict('records') if r.get('trd_env') == 'REAL']
        if len(real) != 1 or int(real[0]['acc_id']) != self.profile['acc_id']:
            raise RuntimeError('account_identity_mismatch')

    def close(self):
        self.live = False
        if self.context is not None:
            self.context.close()
