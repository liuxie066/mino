"""Full isolated backup roundtrip for both pre-listener and current operation schemas."""
import sqlite3

import pytest

from src.app.operation_state import OperationStateStore
from src.storage.sqlite.backup import backup_consistent_recovery, restore_consistent_recovery
from tests.test_sqlite_backup_and_recovery import _seed_full_runtime_dir


@pytest.mark.parametrize('legacy', [False, True])
def test_listener_pending_and_dedup_restore_or_legacy_upgrade(tmp_path, monkeypatch, legacy):
    data_dir = tmp_path / 'runtime'
    monkeypatch.setenv('PM_DATA_DIR', str(data_dir))
    monkeypatch.delenv('FUTU_MMF_FUNDING_DIR', raising=False)
    _seed_full_runtime_dir(data_dir)
    db = data_dir / 'mino_operation_state.sqlite3'
    store = OperationStateStore(db)
    if legacy:
        with sqlite3.connect(db) as c:
            c.execute('DROP TABLE futu_deal_listener')
            c.execute('DROP TABLE futu_deal_seen')
            c.execute('ALTER TABLE futu_refresh_inbox DROP COLUMN listener_json')
            c.execute('ALTER TABLE futu_refresh_inbox DROP COLUMN source')
            c.execute("DELETE FROM operation_meta WHERE key='futu_deal_listener_schema_version'")
    else:
        store.record_listener_event('synthetic', 'mapping', 'fill', immediate=True)
    backup = tmp_path / 'backup'
    assert backup_consistent_recovery(out_dir=backup, data_dir=data_dir)['success']
    target = tmp_path / 'restored'
    assert restore_consistent_recovery(from_dir=backup, target_data_dir=target, verify_only=True)['success']
    assert restore_consistent_recovery(from_dir=backup, target_data_dir=target, verify_only=False, confirm=True)['success']
    restored = OperationStateStore(target / 'mino_operation_state.sqlite3')
    with restored._connect() as c:
        assert c.execute('SELECT count(*) FROM futu_deal_seen').fetchone()[0] == (0 if legacy else 1)
    if not legacy:
        assert not restored.record_listener_event('synthetic', 'mapping', 'fill')
        item = restored.claim_futu_refresh(mode='active', mappings={'synthetic': {'mapping': 'mapping'}})
        assert item['account'] == 'synthetic'
