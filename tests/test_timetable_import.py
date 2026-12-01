"""课表上传预览/确认导入测试（解析逻辑用可控替身；另有真实解析器用例）。"""

from __future__ import annotations

import json
import zipfile
from datetime import date
from io import BytesIO

import pytest
from fastapi.testclient import TestClient

from api import app as app_module
from api import auth
from database.connection import get_connection, init_db
from demo import seed as seed_module
from services import classes, clock, preview as preview_module, queries, scheduler as scheduler_module, timetable, workspace

U = seed_module.DEMO_USER_ID
PARSER = timetable.Path(timetable.__file__).resolve().parent.parent / "agent/unipulse/timetable_parser.py"


@pytest.fixture()
def conn(tmp_path, monkeypatch):
    monkeypatch.setenv(clock.ENV_TIME_MODE, "demo")
    monkeypatch.setenv(clock.ENV_DEMO_NOW, "2026-11-30T09:00:00+08:00")
    path = tmp_path / "tt.db"
    init_db(path)
    connection = get_connection(path)
    seed_module.seed(connection)
    with connection:
        connection.execute("INSERT INTO users (id, name) VALUES ('us_other', '别人')")
    yield connection
    connection.close()


def _sessions(weeks=(1, 2), course="测试课程", location="教室A", hour=8):
    out = []
    monday = date(2026, 9, 7)
    for week in weeks:
        day = date.fromordinal(monday.toordinal() + 7 * (week - 1))
        out.append({
            "payload": {"course": course, "location": location,
                        "start_at": f"{day}T{hour:02d}:00:00+08:00",
                        "end_at": f"{day}T{hour + 1:02d}:40:00+08:00"},
            "metadata": {"week": week, "teacher": "测试教师", "source_file": "样例.doc"},
        })
    return out


def _fake_parse(sessions, title="2026学年度第一学期测试课表"):
    def fake(data, filename, monday, tmp_dir=None):
        return {"title": title}, sessions
    return fake


def test_preview_ready_and_no_writes(conn, monkeypatch):
    monkeypatch.setattr(timetable, "_parse_upload", _fake_parse(_sessions()))
    before = conn.execute("SELECT COUNT(*) AS n FROM class_sessions").fetchone()["n"]

    result = timetable.create_preview(U, "样例.doc", b"<xml/>", "2026-09-07", conn=conn)

    assert result["status"] == "ready"
    assert result["summary"] == {
        "unique_courses": 1, "total_sessions": 2, "new_count": 2,
        "duplicate_count": 0, "conflict_count": 0, "missing_location_count": 0,
    }
    assert all(row["status"] == "new" for row in result["rows"])
    assert conn.execute("SELECT COUNT(*) AS n FROM class_sessions").fetchone()["n"] == before


def test_confirm_imports_and_is_idempotent(conn, monkeypatch):
    monkeypatch.setattr(timetable, "_parse_upload", _fake_parse(_sessions()))
    preview = timetable.create_preview(U, "样例.doc", b"<xml/>", "2026-09-07", conn=conn)

    first = timetable.confirm_import(U, preview["preview_id"], conn=conn)
    assert first["created_count"] == 2 and first["skipped_count"] == 0

    workspace_classes = workspace.build_workspace(U, conn=conn)["classes"]
    dates = sorted(c["start_at"][:10] for c in workspace_classes if c["course"] == "测试课程")
    assert dates == ["2026-09-07", "2026-09-14"]

    again = timetable.confirm_import(U, preview["preview_id"], conn=conn)
    assert again["duplicate"] is True
    assert again["created_count"] == 2
    count = conn.execute(
        "SELECT COUNT(*) AS n FROM class_sessions WHERE start_time = '08:00'"
    ).fetchone()["n"]
    assert count == 2


def test_reupload_same_timetable_skips_duplicates(conn, monkeypatch):
    monkeypatch.setattr(timetable, "_parse_upload", _fake_parse(_sessions()))
    first = timetable.create_preview(U, "样例.doc", b"<xml/>", "2026-09-07", conn=conn)
    timetable.confirm_import(U, first["preview_id"], conn=conn)

    second = timetable.create_preview(U, "另一个文件名.docx", b"<xml/>", "2026-09-07", conn=conn)
    assert second["summary"]["duplicate_count"] == 2
    assert second["summary"]["new_count"] == 0
    result = timetable.confirm_import(U, second["preview_id"], conn=conn)
    assert result["created_count"] == 0 and result["skipped_count"] == 2


def test_conflict_blocks_preview_and_confirm(conn, monkeypatch):
    classes.add_class(U, {"course": "已有课程", "location": "教室A",
                          "start_at": "2026-09-07T08:00:00+08:00",
                          "end_at": "2026-09-07T09:40:00+08:00"}, conn=conn)
    monkeypatch.setattr(timetable, "_parse_upload", _fake_parse(_sessions()))

    preview = timetable.create_preview(U, "样例.doc", b"<xml/>", "2026-09-07", conn=conn)
    assert preview["status"] == "blocked"
    assert preview["summary"]["conflict_count"] == 1

    with pytest.raises(timetable.TimetableError) as excinfo:
        timetable.confirm_import(U, preview["preview_id"], conn=conn)
    assert excinfo.value.code == "TIMETABLE_HAS_CONFLICTS"
    assert conn.execute(
        "SELECT COUNT(*) AS n FROM class_sessions WHERE start_time='08:00'"
    ).fetchone()["n"] == 1


def test_conflict_appearing_after_preview(conn, monkeypatch):
    monkeypatch.setattr(timetable, "_parse_upload", _fake_parse(_sessions()))
    preview = timetable.create_preview(U, "样例.doc", b"<xml/>", "2026-09-07", conn=conn)
    assert preview["status"] == "ready"

    classes.add_class(U, {"course": "插队课程", "location": "教室B",
                          "start_at": "2026-09-14T08:30:00+08:00",
                          "end_at": "2026-09-14T09:00:00+08:00"}, conn=conn)

    with pytest.raises(timetable.TimetableError) as excinfo:
        timetable.confirm_import(U, preview["preview_id"], conn=conn)
    assert excinfo.value.code == "TIMETABLE_CONFLICT_CHANGED"
    assert conn.execute(
        "SELECT COUNT(*) AS n FROM class_sessions WHERE start_time='08:00'"
    ).fetchone()["n"] == 0


def test_user_isolation(conn, monkeypatch):
    monkeypatch.setattr(timetable, "_parse_upload", _fake_parse(_sessions()))
    preview = timetable.create_preview(U, "样例.doc", b"<xml/>", "2026-09-07", conn=conn)

    with pytest.raises(timetable.TimetableError) as excinfo:
        timetable.get_import("us_other", preview["preview_id"], conn=conn)
    assert excinfo.value.code == "TIMETABLE_NOT_FOUND"
    with pytest.raises(timetable.TimetableError):
        timetable.confirm_import("us_other", preview["preview_id"], conn=conn)


def test_invalid_first_week_monday(conn):
    with pytest.raises(timetable.TimetableError) as excinfo:
        timetable.create_preview(U, "x.doc", b"<xml/>", "2026-09-08", conn=conn)
    assert excinfo.value.code == "INVALID_DATE"

    with pytest.raises(timetable.TimetableError):
        timetable.create_preview(U, "x.doc", b"<xml/>", "09/07/2026", conn=conn)


def test_invalid_files(conn):
    with pytest.raises(timetable.TimetableError) as excinfo:
        timetable.create_preview(U, "x.txt", b"<xml/>", "2026-09-07", conn=conn)
    assert excinfo.value.code == "INVALID_FILE"

    with pytest.raises(timetable.TimetableError) as excinfo:
        timetable.create_preview(U, "x.doc", b"<!DOCTYPE x [<!ENTITY e 'x'>]><x/>", "2026-09-07", conn=conn)
    assert excinfo.value.code == "INVALID_FILE"

    with pytest.raises(timetable.TimetableError) as excinfo:
        timetable.create_preview(U, "x.doc", b"a" * (timetable.MAX_FILE_BYTES + 1), "2026-09-07", conn=conn)
    assert excinfo.value.code == "TIMETABLE_TOO_LARGE"


def test_term_mismatch(conn, monkeypatch):
    monkeypatch.setattr(timetable, "_parse_upload",
                        _fake_parse(_sessions(), title="2024学年度第一学期课表"))
    with pytest.raises(timetable.TimetableError) as excinfo:
        timetable.create_preview(U, "样例.doc", b"<xml/>", "2026-09-07", conn=conn)
    assert excinfo.value.code == "TIMETABLE_TERM_MISMATCH"


def test_expired_preview(conn, monkeypatch):
    monkeypatch.setattr(timetable, "_parse_upload", _fake_parse(_sessions()))
    preview = timetable.create_preview(U, "样例.doc", b"<xml/>", "2026-09-07", conn=conn)
    with conn:
        conn.execute("UPDATE timetable_imports SET expires_at='2026-11-01T00:00:00+08:00' WHERE id=?",
                     (preview["preview_id"],))

    with pytest.raises(timetable.TimetableError) as excinfo:
        timetable.confirm_import(U, preview["preview_id"], conn=conn)
    assert excinfo.value.code == "TIMETABLE_EXPIRED"


def test_transaction_rollback(conn, monkeypatch):
    monkeypatch.setattr(timetable, "_parse_upload", _fake_parse(_sessions()))
    preview = timetable.create_preview(U, "样例.doc", b"<xml/>", "2026-09-07", conn=conn)

    calls = {"n": 0}
    original = timetable._insert_session
    def boom(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("模拟写入失败")
        return original(*args, **kwargs)
    monkeypatch.setattr(timetable, "_insert_session", boom)

    before = conn.execute("SELECT COUNT(*) AS n FROM class_sessions").fetchone()["n"]
    with pytest.raises(RuntimeError):
        timetable.confirm_import(U, preview["preview_id"], conn=conn)
    assert conn.execute("SELECT COUNT(*) AS n FROM class_sessions").fetchone()["n"] == before


def test_missing_location_counted(conn, monkeypatch):
    monkeypatch.setattr(timetable, "_parse_upload", _fake_parse(_sessions(location="")))
    preview = timetable.create_preview(U, "样例.doc", b"<xml/>", "2026-09-07", conn=conn)
    assert preview["summary"]["missing_location_count"] == 2
    assert all(row["location"] == "" for row in preview["rows"])


# ---------------------------------------------------------------- HTTP 层
@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv(clock.ENV_TIME_MODE, "demo")
    monkeypatch.setenv(clock.ENV_DEMO_NOW, "2026-11-30T09:00:00+08:00")
    monkeypatch.delenv(auth.ENV_AUTH_MODE, raising=False)
    monkeypatch.delenv(auth.ENV_TOKEN_SECRET, raising=False)
    path = tmp_path / "tt_http.db"
    init_db(path)
    setup = get_connection(path)
    seed_module.seed(setup)
    with setup:
        setup.execute("INSERT INTO users (id, name) VALUES ('us_other', '别人')")
    setup.close()

    monkeypatch.setattr(queries, "get_connection", lambda: get_connection(path))
    monkeypatch.setattr(preview_module, "get_connection", lambda: get_connection(path))
    monkeypatch.setattr(scheduler_module, "get_connection", lambda: get_connection(path))
    monkeypatch.setattr(app_module, "init_db", lambda *a, **k: path)
    monkeypatch.setattr(app_module, "DB_PATH", path)
    monkeypatch.setattr(timetable, "_parse_upload", _fake_parse(_sessions()))

    with TestClient(app_module.app) as test_client:
        test_client.headers.update({"Authorization": "Bearer " + auth.create_token(U)})
        yield test_client


def test_http_preview_confirm_and_workspace(client):
    resp = client.post(
        "/v1/timetables/preview",
        files={"file": ("样例.doc", b"<xml/>", "application/xml")},
        data={"first_week_monday": "2026-09-07"},
    )
    assert resp.status_code == 200, resp.text
    preview = resp.json()["data"]
    assert preview["status"] == "ready"

    confirmed = client.post(f"/v1/timetables/{preview['preview_id']}/confirm").json()["data"]
    assert confirmed["created_count"] == 2

    workspace_classes = client.get("/v1/workspace").json()["data"]["classes"]
    assert any(c["course"] == "测试课程" and c["start_at"].startswith("2026-09-07")
               for c in workspace_classes)

    detail = client.get(f"/v1/timetables/{preview['preview_id']}").json()["data"]
    assert detail["status"] == "applied"


def test_http_other_user_cannot_read(client):
    preview = client.post(
        "/v1/timetables/preview",
        files={"file": ("样例.doc", b"<xml/>", "application/xml")},
        data={"first_week_monday": "2026-09-07"},
    ).json()["data"]
    other = {"Authorization": "Bearer " + auth.create_token("us_other")}

    assert client.get(f"/v1/timetables/{preview['preview_id']}", headers=other).status_code == 404
    assert client.post(f"/v1/timetables/{preview['preview_id']}/confirm", headers=other).status_code == 404


# ---------------------------------------------------------------- 真实解析器（需 A 的解析器文件）
@pytest.mark.skipif(not PARSER.exists(), reason="A 的 timetable_parser.py 尚未合并到本分支")
def test_real_parser_end_to_end(tmp_path, monkeypatch):
    import xml.etree.ElementTree as ET

    ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    W = "{" + ns + "}"
    doc = ET.Element(W + "document")
    body = ET.SubElement(doc, W + "body")
    ET.SubElement(ET.SubElement(body, W + "p"), W + "t").text = "2026学年度第一学期测试课程表"
    table = ET.SubElement(body, W + "tbl")
    rows = [
        ["", "星期日", "星期一", "星期二", "星期三", "星期四", "星期五", "星期六"],
        ["第1节08:00~08:45", "", "1-2每周/本(专必)测试课程/测试教师/教室A/20人", "", "", "", "", ""],
        ["第2节08:55~09:40", "", "", "", "", "", "", ""],
    ]
    for index, values in enumerate(rows):
        row = ET.SubElement(table, W + "tr")
        for column, text in enumerate(values):
            cell = ET.SubElement(row, W + "tc")
            if column == 2 and index:
                merge = ET.SubElement(ET.SubElement(cell, W + "tcPr"), W + "vMerge")
                if index == 1:
                    merge.set(W + "val", "restart")
            ET.SubElement(ET.SubElement(cell, W + "p"), W + "t").text = text
    data = ET.tostring(doc, encoding="utf-8")
    path = tmp_path / "school.doc"
    path.write_bytes(data)

    monkeypatch.setenv(clock.ENV_TIME_MODE, "demo")
    monkeypatch.setenv(clock.ENV_DEMO_NOW, "2026-11-30T09:00:00+08:00")
    db = tmp_path / "real.db"
    init_db(db)
    connection = get_connection(db)
    try:
        seed_module.seed(connection)
        preview = timetable.create_preview(
            U, "school.doc", data, "2026-09-07", conn=connection
        )
        assert preview["summary"]["total_sessions"] == 2
        result = timetable.confirm_import(
            U, preview["preview_id"], conn=connection
        )
        assert result["created_count"] == 2
    finally:
        connection.close()


# ---------------------------------------------------------------- 仓库内脱敏样例
SAMPLE = timetable.Path(timetable.__file__).resolve().parent.parent / "demo/timetable_samples/sample_2026_fall.doc"


@pytest.mark.skipif(not PARSER.exists() or not SAMPLE.exists(), reason="需要 A 的解析器与脱敏样例")
def test_repo_sample_expected_result(tmp_path):
    import json as _json

    expected = _json.loads(
        (SAMPLE.parent / "expected_preview.json").read_text(encoding="utf-8")
    )
    db = tmp_path / "sample.db"
    init_db(db)
    connection = get_connection(db)
    try:
        seed_module.seed(connection)
        preview = timetable.create_preview(
            U, expected["source_filename"], SAMPLE.read_bytes(),
            expected["first_week_monday"], conn=connection,
        )
        assert preview["status"] == expected["status"]
        assert preview["can_confirm"] is True
        assert preview["date_from"] == expected["date_from"]
        assert preview["date_to"] == expected["date_to"]
        assert preview["summary"] == expected["summary"]

        confirmed = timetable.confirm_import(U, preview["preview_id"], conn=connection)
        assert confirmed["created_count"] == expected["summary"]["new_count"]
        assert confirmed["date_from"] == expected["date_from"]
        assert confirmed["date_to"] == expected["date_to"]

        classes = workspace.build_workspace(U, conn=connection)["classes"]
        ours = [c for c in classes if c["course"] in {"数据结构", "大学英语"}]
        assert len(ours) == expected["summary"]["total_sessions"]
        assert ours[0]["teacher"]
    finally:
        connection.close()
