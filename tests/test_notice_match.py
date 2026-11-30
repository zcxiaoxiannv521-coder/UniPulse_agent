"""通知候选匹配测试（B2）：只读、可解释、用户隔离。"""

from __future__ import annotations

import pytest

from database.connection import get_connection, init_db
from demo import seed as seed_module
from services import clock, notices
from services.notices import NoticeError

U = seed_module.DEMO_USER_ID
EXAM_ID = seed_module.EXAM_ID


@pytest.fixture()
def conn(tmp_path, monkeypatch):
    monkeypatch.setenv(clock.ENV_TIME_MODE, "demo")
    monkeypatch.setenv(clock.ENV_DEMO_NOW, "2026-11-30T09:00:00+08:00")

    path = tmp_path / "match.db"
    init_db(path)
    connection = get_connection(path)
    seed_module.seed(connection)
    yield connection
    connection.close()


def test_unique_exam_candidate(conn):
    result = notices.match_notice(
        U, {"type": "exam", "title": "机器学习期末考试", "date": "2026-12-04"}, conn=conn
    )

    assert len(result["candidates"]) == 1
    candidate = result["candidates"][0]
    assert candidate["id"] == EXAM_ID
    assert candidate["type"] == "exam"
    assert set(candidate["matched_fields"]) == {"title", "date"}
    assert candidate["differences"] == []
    assert result["ambiguous"] is False
    assert result["missing_fields"] == []


def test_unique_class_candidate(conn):
    result = notices.match_notice(
        U, {"type": "class", "course": "机器学习", "date": "2026-11-30"}, conn=conn
    )

    assert len(result["candidates"]) == 1
    assert result["candidates"][0]["id"] == "cs_demo_01"
    assert set(result["candidates"][0]["matched_fields"]) == {"course", "date"}


def test_unique_task_candidate(conn):
    result = notices.match_notice(U, {"type": "task", "title": "复习第三章"}, conn=conn)

    assert len(result["candidates"]) == 1
    assert result["candidates"][0]["id"] == "tk_demo_ch3"


def test_multiple_candidates_are_not_guessed(conn):
    result = notices.match_notice(U, {"type": "class", "course": "机器学习"}, conn=conn)

    assert len(result["candidates"]) == 3
    assert result["ambiguous"] is True
    assert result["needs_user_confirmation"] is True


def test_no_candidates(conn):
    result = notices.match_notice(
        U, {"type": "exam", "title": "完全不存在", "date": "2026-12-31"}, conn=conn
    )

    assert result["candidates"] == []
    assert result["ambiguous"] is False
    assert result["needs_user_confirmation"] is False


def test_missing_fields(conn):
    result = notices.match_notice(U, {"type": "exam"}, conn=conn)

    assert result["candidates"] == []
    assert set(result["missing_fields"]) == {"title", "date"}


def test_time_conflict_is_reported(conn):
    result = notices.match_notice(
        U,
        {"type": "exam", "title": "机器学习期末考试",
         "start_at": "2026-12-04T09:00:00+08:00"},
        conn=conn,
    )

    assert len(result["candidates"]) == 1
    candidate = result["candidates"][0]
    assert "start_at" not in candidate["matched_fields"]
    assert any("时间不一致" in diff for diff in candidate["differences"])


def test_location_mismatch_is_reported(conn):
    result = notices.match_notice(
        U,
        {"type": "exam", "title": "机器学习期末考试", "location": "教五 101"},
        conn=conn,
    )

    candidate = result["candidates"][0]
    assert "location" not in candidate["matched_fields"]
    assert any("地点不一致" in diff for diff in candidate["differences"])


def test_other_users_objects_are_invisible(conn):
    with conn:
        conn.execute("INSERT INTO users (id, name) VALUES ('us_other', '别人')")
        conn.execute(
            "INSERT INTO exams (id, user_id, name, exam_date, start_time) "
            "VALUES ('ex_other', 'us_other', '机器学习期末考试', '2026-12-04', '14:00')"
        )

    result = notices.match_notice(
        U, {"type": "exam", "title": "机器学习期末考试", "date": "2026-12-04"}, conn=conn
    )

    assert [c["id"] for c in result["candidates"]] == [EXAM_ID]


@pytest.mark.parametrize(
    "candidate",
    [
        {"type": "exam", "date": "12-04"},                              # 日期格式
        {"type": "exam", "start_at": "2026-12-04T14:00:00"},            # 无时区
        {"type": "class", "start_at": "不是时间"},                        # 无法解析
        {"type": "exam", "start_at": "2026-12-04T15:00:00+08:00",
         "end_at": "2026-12-04T14:00:00+08:00"},                        # 结束早于开始
    ],
)
def test_invalid_time_inputs(conn, candidate):
    with pytest.raises(NoticeError) as excinfo:
        notices.match_notice(U, candidate, conn=conn)
    assert excinfo.value.code == "INVALID_TIME"


def test_unknown_type(conn):
    result = notices.match_notice(U, {"type": "unknown", "title": "随便"}, conn=conn)

    assert result["candidates"] == []
    assert result["missing_fields"] == ["type"]


def test_invalid_type_rejected(conn):
    with pytest.raises(NoticeError) as excinfo:
        notices.match_notice(U, {"type": "homework"}, conn=conn)
    assert excinfo.value.code == "INVALID_ARGUMENT"


def test_match_does_not_modify_any_table(conn):
    tables = ["exams", "class_sessions", "tasks", "plans", "plan_items", "notifications"]

    def snapshot():
        return {
            table: [tuple(row) for row in conn.execute(f"SELECT * FROM {table}")]
            for table in tables
        }

    before = snapshot()
    for candidate in (
        {"type": "exam", "title": "机器学习期末考试", "date": "2026-12-04"},
        {"type": "class", "course": "机器学习", "date": "2026-11-30"},
        {"type": "task", "title": "复习第三章"},
        {"type": "unknown"},
    ):
        notices.match_notice(U, candidate, conn=conn)

    assert snapshot() == before


# ---------------------------------------------------------------- 日期/时间差异判断（B2.1）
def test_all_fields_consistent(conn):
    result = notices.match_notice(
        U,
        {"type": "exam", "title": "机器学习期末考试", "date": "2026-12-04",
         "start_at": "2026-12-04T14:00:00+08:00", "location": "教三 302"},
        conn=conn,
    )
    candidate = result["candidates"][0]
    assert set(candidate["matched_fields"]) >= {"title", "date", "start_at", "location"}
    assert candidate["differences"] == []
    assert "差异" not in candidate["reason"]
    assert result["needs_user_confirmation"] is True


def test_same_title_different_date_keeps_candidate(conn):
    result = notices.match_notice(
        U, {"type": "exam", "title": "机器学习期末考试", "date": "2026-12-02"}, conn=conn
    )

    candidate = result["candidates"][0]
    assert candidate["id"] == EXAM_ID
    assert "title" in candidate["matched_fields"]
    assert "date" not in candidate["matched_fields"]
    assert any("日期不一致" in diff for diff in candidate["differences"])
    assert result["ambiguous"] is False
    assert result["needs_user_confirmation"] is True


def test_same_title_different_start_time(conn):
    result = notices.match_notice(
        U,
        {"type": "exam", "title": "机器学习期末考试",
         "date": "2026-12-04", "start_at": "2026-12-04T09:00:00+08:00"},
        conn=conn,
    )

    candidate = result["candidates"][0]
    assert "start_at" not in candidate["matched_fields"]
    assert "date" in candidate["matched_fields"]
    assert any("时间不一致" in diff for diff in candidate["differences"])


def test_date_and_time_both_different(conn):
    result = notices.match_notice(
        U,
        {"type": "exam", "title": "机器学习期末考试",
         "date": "2026-12-02", "start_at": "2026-12-02T14:00:00+08:00"},
        conn=conn,
    )

    candidate = result["candidates"][0]
    assert "date" not in candidate["matched_fields"]
    assert "start_at" not in candidate["matched_fields"]
    assert any("日期不一致" in diff for diff in candidate["differences"])
    assert any("时间不一致" in diff for diff in candidate["differences"])


def test_same_title_different_location(conn):
    result = notices.match_notice(
        U,
        {"type": "exam", "title": "机器学习期末考试", "location": "教五 101"},
        conn=conn,
    )

    candidate = result["candidates"][0]
    assert "location" not in candidate["matched_fields"]
    assert any("地点不一致" in diff for diff in candidate["differences"])


def test_different_title_same_date(conn):
    result = notices.match_notice(
        U, {"type": "exam", "title": "大学英语四级考试", "date": "2026-12-04"}, conn=conn
    )

    candidate = result["candidates"][0]
    assert "title" not in candidate["matched_fields"]
    assert "date" in candidate["matched_fields"]
    assert any("标题不一致" in diff for diff in candidate["differences"])


def test_missing_date_is_not_matched(conn):
    result = notices.match_notice(
        U, {"type": "exam", "title": "机器学习期末考试"}, conn=conn
    )

    candidate = result["candidates"][0]
    assert "date" not in candidate["matched_fields"]
    assert "start_at" not in candidate["matched_fields"]
    assert "date" in result["missing_fields"]


def test_missing_time_is_not_matched(conn):
    result = notices.match_notice(
        U, {"type": "exam", "title": "机器学习期末考试", "date": "2026-12-04"}, conn=conn
    )

    candidate = result["candidates"][0]
    assert "start_at" not in candidate["matched_fields"]
    assert not any("时间不一致" in diff for diff in candidate["differences"])


def test_naive_start_time_rejected(conn):
    with pytest.raises(NoticeError) as excinfo:
        notices.match_notice(
            U, {"type": "exam", "title": "机器学习期末考试",
                "start_at": "2026-12-02T14:00:00"},
            conn=conn,
        )
    assert excinfo.value.code == "INVALID_TIME"


def test_reschedule_candidate_reason_mentions_difference(conn):
    """改期场景：日期/时间不同，但候选仍返回，reason 必须体现差异。"""
    result = notices.match_notice(
        U,
        {"type": "exam", "title": "机器学习期末考试",
         "date": "2026-12-02", "start_at": "2026-12-02T14:00:00+08:00"},
        conn=conn,
    )

    candidate = result["candidates"][0]
    assert candidate["id"] == EXAM_ID
    assert "差异" in candidate["reason"]
    assert "日期不一致" in candidate["reason"]
    assert "时间不一致" in candidate["reason"]
