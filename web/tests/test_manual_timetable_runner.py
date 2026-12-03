"""验收工具的凭据刷新和脱敏库恢复，非浏览器实测。"""
import sqlite3
import pytest
from api import auth
from web.tests.manual_timetable_runner import panel_credentials,restore_test_database


def test_refresh_issues_valid_tokens_without_accepting_expired_ones(monkeypatch):
    monkeypatch.setenv('UNIPULSE_AUTH_MODE','demo')
    monkeypatch.setattr(auth.time,'time',lambda:1000000)
    old=panel_credentials(auth)
    monkeypatch.setattr(auth.time,'time',lambda:1000000+5*3600)
    fresh=panel_credentials(auth)
    for label,uid in [('用户甲','us_demo_a'),('用户乙','us_manual_b')]:
        with pytest.raises(auth.AuthError):
            auth.decode_token(old[label])
        identity=auth.decode_token(fresh[label])
        assert identity.user_id == uid
        assert identity.expires_at-identity.issued_at == 4*3600
        assert fresh[label] != old[label]


def test_restore_copies_test_database_without_changing_source(tmp_path):
    source=tmp_path/'source.sqlite3'
    destination=tmp_path/'restored.sqlite3'
    with sqlite3.connect(source) as db:
        db.execute('CREATE TABLE saved_test_rows (id INTEGER PRIMARY KEY, label TEXT)')
        db.execute("INSERT INTO saved_test_rows VALUES (1,'synthetic saved class')")
    restore_test_database(source,destination)
    with sqlite3.connect(destination) as db:
        assert db.execute('SELECT label FROM saved_test_rows').fetchone()[0]=='synthetic saved class'
        db.execute('DELETE FROM saved_test_rows')
    with sqlite3.connect(source) as db:
        assert db.execute('SELECT COUNT(*) FROM saved_test_rows').fetchone()[0]==1
