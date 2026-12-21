"""RelayController 的信任与配对面（B7 拆分，见 docs/internal/流程/优化建议清单.md）。

主控确认/撤销从机，从机维护自己的配对记录。准入判定本身在 relay_pairing。
共享 ``self``：配置、信任库与配对库都由 RelayController.__init__ 建立。
"""
import os

import relay


class ControllerPairingMixin:
    # --- 信任 ---

    def _resolve_pairing_target(self, node, key: str):
        if node is None:
            return None
        key = str(key or '')
        for item in node.pairing_records():
            if item.get('nodeId') == key or item.get('peerId') == key:
                return item
        return None

    def _tombstone_store(self):
        path = os.path.join(os.path.dirname(self._pairing_path_for(self.config.nodeId)),
                            relay.TOMBSTONE_FILENAME)
        return relay.TombstoneStore(path)

    def confirm_peer(self, peer_id: str, accept: bool = True) -> tuple[bool, str]:
        """兼容旧单对确认入口：内部转单元素批量确认。"""
        results = self.confirm_peers([peer_id], accept=accept)
        item = next(iter(results.values()), {'success': False, 'message': '未找到对端'})
        ok = bool(item.get('success'))
        if accept and ok:
            self._emit_status(force=True)
        return ok, str(item.get('message') or '')

    def confirm_peers(self, node_ids, accept: bool = True) -> dict:
        """批量确认/忽略：逐项结果 ``{nodeId: {success, message, reasonCode?}}``。

        nodeId 为主键（兼容 peerId 归一）。成功项立即单飞提交验证；批量结束
        由 50ms 去抖合并推送一次状态/设备。``accept=True`` 同时清除墓碑。
        """
        keys = [str(item or '').strip() for item in (node_ids or [])]
        keys = [key for key in keys if key]
        if self.config.role != relay.ROLE_MASTER:
            return {key: {'success': False, 'message': '从机等待主控选择并确认连接，无需在从机确认对端',
                          'reasonCode': 'not-master'} for key in keys}
        node = self.node
        if node is None:
            return {key: {'success': False, 'message': '跨机中转未启用',
                          'reasonCode': 'relay-not-running'} for key in keys}
        results = {}
        confirmed_any = False
        for key in keys:
            canonical = key
            try:
                target = self._resolve_pairing_target(node, key)
                canonical = (target.get('nodeId') if target and target.get('nodeId') else key)
                peer_id = str((target or {}).get('peerId') or '')
                if accept:
                    if target is None or not target.get('nodeId') or not target.get('online'):
                        results[canonical] = {
                            'success': False,
                            'message': '尚未发现在线实例，请等待对端启动；旧版对端需要升级后才能确认连接',
                            'reasonCode': relay.REASON_PEER_NOT_READY,
                        }
                        continue
                    node.pair_peer(target['nodeId'], peer_id=peer_id)
                    record = node.confirm_peer(peer_id or key, note='用户确认连接')
                    peer_id = str(record.peerId or peer_id)
                    with self._lock:
                        self._notified_peers.discard((peer_id, record.fingerprint))
                        self._notified_peers.discard(('wait-confirm', str(peer_id)))
                        self._notified_peers.discard(('wait-confirm', str(target['nodeId'])))
                    results[canonical] = {
                        'success': True, 'message': '已确认',
                        'nodeId': target['nodeId'], 'peerId': peer_id,
                    }
                    confirmed_any = True
                    # 成功项立即单飞提交验证，不等其它项或 1s tick。
                    self._submit_verification(peer_id)
                else:
                    ignore_key = peer_id or key
                    with self._lock:
                        self._notified_peers.add((str(ignore_key), ''))
                        if target and target.get('nodeId'):
                            self._notified_peers.add(('wait-confirm', str(ignore_key)))
                    self._push_event({'kind': 'trust',
                                      'text': f'已忽略对端 {ignore_key}（不会接受其请求）'})
                    results[canonical] = {
                        'success': True, 'message': '已忽略',
                        'nodeId': canonical, 'peerId': peer_id,
                    }
            except Exception as exc:
                results[canonical] = {
                    'success': False, 'message': f'{type(exc).__name__}: {exc}',
                    'reasonCode': 'confirm-failed',
                }
        if confirmed_any:
            try:
                self._mark_dirty(devices=True, reconcile=True)
                self._reconcile_sessions()
            except Exception:
                pass
        return results

    def disconnect_peers(self, node_ids) -> dict:
        """主动断开（保留配对）：写持久墓碑、发送 close-connection、清 verified。"""
        keys = [str(item or '').strip() for item in (node_ids or [])]
        keys = [key for key in keys if key]
        if self.config.role != relay.ROLE_MASTER:
            return {key: {'success': False, 'message': '仅主控可主动断开对端',
                          'reasonCode': 'not-master'} for key in keys}
        node = self.node
        results = {}
        for key in keys:
            try:
                target = self._resolve_pairing_target(node, key) if node is not None else None
                node_id = str((target or {}).get('nodeId') or key)
                peer_id = str((target or {}).get('peerId') or '')
                if not peer_id and node is not None:
                    record = node.pairing.get(node_id)
                    peer_id = str(record.peerId if record is not None else '')
                canonical = node_id or peer_id or key
                if node is None:
                    self._tombstone_store().add(node_id=node_id, peer_id=peer_id)
                    results[canonical] = {
                        'success': True, 'message': '已断开连接（保留配对）',
                        'nodeId': node_id, 'peerId': peer_id,
                    }
                    continue
                outcome = node.disconnect_peer(peer_id, node_id)
                results[canonical] = {
                    'success': bool(outcome.get('success')),
                    'message': str(outcome.get('message') or ''),
                    'nodeId': node_id, 'peerId': peer_id,
                }
                if not outcome.get('success'):
                    results[canonical]['reasonCode'] = 'disconnect-failed'
            except Exception as exc:
                results[key] = {'success': False, 'message': f'{type(exc).__name__}: {exc}',
                                'reasonCode': 'disconnect-failed'}
        if node is not None and any(item.get('success') for item in results.values()):
            try:
                self._mark_dirty(devices=True, reconcile=True, status=True)
                self._reconcile_sessions()
            except Exception:
                pass
        return results

    def unpair_peers(self, node_ids) -> dict:
        """批量解除配对（逐项结果），写墓碑 + 清信任/已验证。"""
        keys = [str(item or '').strip() for item in (node_ids or [])]
        keys = [key for key in keys if key]
        results = {}
        for key in keys:
            try:
                ok, message = self.unpair_peer(key)
                results[key] = {'success': bool(ok), 'message': message, 'nodeId': key}
                if not ok:
                    results[key]['reasonCode'] = 'unpair-failed'
            except Exception as exc:
                results[key] = {'success': False, 'message': f'{type(exc).__name__}: {exc}',
                                'nodeId': key, 'reasonCode': 'unpair-failed'}
        return results

    def revoke_peer(self, peer_id: str) -> tuple[bool, str]:
        node = self.node
        if node is None:
            return False, '跨机中转未启用'
        done = node.revoke_peer(peer_id)
        self._emit_status(force=True)
        return done, '已移除' if done else '该对端不在信任名单中'

    def pair_peer(self, node_id: str, *, peer_id: str = '') -> tuple[bool, str]:
        """把某个实例加入配对名单。

        节点没在跑时也能配对（直接写本机的配对名单）：配对是长期决定，不该被
        「这一刻节点是否启动」挡住 —— 用户完全可能先配好再启用。
        """
        if self.config.role != relay.ROLE_MASTER:
            return False, '从机等待主控选择并确认连接，不能主动选择对端'
        node_id = str(node_id or '').strip()
        if not node_id:
            return False, '配对需要实例键'
        node = self.node
        try:
            if node is not None:
                node.pair_peer(node_id, peer_id=peer_id)
            else:
                store = self._pairing_store()
                store.confirm(node_id, peer_id=peer_id)
                self._push_event({'kind': 'trust', 'text': f'已配对实例 {node_id}（节点未运行）'})
            self._emit_status(force=True)
            return True, '已配对'
        except Exception as exc:
            return False, f'{type(exc).__name__}: {exc}'

    def unpair_peer(self, node_id: str) -> tuple[bool, str]:
        node_id = str(node_id or '').strip()
        if not node_id:
            return False, '需要实例键'
        node = self.node
        try:
            if node is not None:
                record = node.pairing.get(node_id)
                if self.config.role == relay.ROLE_MASTER and record and record.is_paired and record.peerId:
                    # 先通知在线从机关闭准入与 PTY；对端离线时仍立即撤销本机关系。
                    node.submit(record.peerId, relay.KIND_CLOSE_CONNECTION, timeout=2.0)
                done = node.unpair_peer(node_id)
            else:
                store = self._pairing_store()
                record = store.get(node_id)
                peer_id = str(record.peerId if record is not None else '')
                done = store.revoke(node_id)
                self._tombstone_store().add(node_id=node_id, peer_id=peer_id)
            self._emit_status(force=True)
            return done, '已解除配对' if done else '该实例不在配对名单中'
        except Exception as exc:
            return False, f'{type(exc).__name__}: {exc}'

    def pairing_snapshot(self) -> list[dict]:
        """配对/发现名单。节点在跑就用节点的实时视图（含心跳里发现的实例），
        否则退回本机配对名单 —— 界面在两种状态下都能渲染同一形状的数据。"""
        node = self.node
        if node is not None:
            try:
                return node.pairing_records()
            except Exception:
                pass
        try:
            store = self._pairing_store()
            return [
                {
                    'nodeId': record.nodeId,
                    'peerId': record.peerId,
                    'fingerprint': record.fingerprint,
                    'host': record.host,
                    'state': record.state,
                    'stateLabel': record.stateLabel,
                    'paired': record.is_paired,
                    'confirmedAt': record.confirmedAt,
                    'revokedAt': record.revokedAt,
                    'discovered': False,
                }
                for record in sorted(store.items(), key=lambda item: item.nodeId)
            ]
        except Exception:
            return []
