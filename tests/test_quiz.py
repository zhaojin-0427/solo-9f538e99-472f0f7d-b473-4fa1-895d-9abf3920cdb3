"""End-to-end tests for the online chart-reading quiz."""

import os
import re
import sys
import tempfile
import threading

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import create_app  # noqa: E402
from app import db  # noqa: E402


@pytest.fixture()
def app():
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    application = create_app(database_path=tmp.name)
    application.config.update(TESTING=True)
    yield application
    os.unlink(tmp.name)


@pytest.fixture()
def client(app):
    return app.test_client()


# ---------------------------------------------------------------- helpers

def _setup_signed_chart(client, n_points=4):
    """Manuscript with three series and one approved chart.

    Values (x = 1..4):
        甲: 1 4 2 5
        乙: 2 3 2 4
        丙: 5 1 4 2
    All pairs touch but no coincident segments -> nobody is extracted,
    so all three lines are in the main panel. 甲 vs 乙 at x=2: 4 > 3 ("a");
    at x=3: 2 == 2 ("equal"); 乙 vs 丙 at x=1: 2 < 5 ("b").
    """
    resp = client.post("/manuscripts/new", data={
        "name": "读图题讲义", "n_points": str(n_points),
    }, follow_redirects=True)
    assert resp.status_code == 200
    ms_id = 1
    for name in ["甲", "乙", "丙"]:
        client.post(f"/manuscripts/{ms_id}/series", data={"name": name},
                    follow_redirects=True)
    client.post(f"/manuscripts/{ms_id}/charts", data={"name": "图1"},
                follow_redirects=True)
    resp = client.post("/charts/1", data={
        "y_1": "1 4 2 5", "y_2": "2 3 2 4", "y_3": "5 1 4 2",
    }, follow_redirects=True)
    assert "已保存" in resp.get_data(as_text=True)
    resp = client.post(f"/manuscripts/{ms_id}/proof", follow_redirects=True)
    assert "校样完成" in resp.get_data(as_text=True)
    with db.get_conn() as conn:
        proof = db.current_proof(conn, ms_id)
        assert proof["extracted"] == []  # all three lines stay in main panel
    resp = client.post("/charts/1/approve", follow_redirects=True)
    assert "已签样" in resp.get_data(as_text=True)
    return ms_id


def _create_quiz(client, ms_id=1, title="第1次"):
    resp = client.post(f"/manuscripts/{ms_id}/quizzes", data={"title": title},
                       follow_redirects=True)
    assert resp.status_code == 200
    with db.get_conn() as conn:
        quiz = db.list_quizzes(conn, ms_id)[-1]
    return quiz["id"], quiz["token"]


def _publish(client, quiz_id, chart_id=1, series_a=1, series_b=2, x_index=2):
    return client.post(
        f"/quizzes/{quiz_id}/publish",
        data={"chart_id": str(chart_id), "series_a": str(series_a),
              "series_b": str(series_b), "x_index": str(x_index)},
        follow_redirects=True,
    )


def _claim(client, token, student_id):
    resp = client.post(f"/quiz/{token}/claim",
                       data={"student_id": student_id},
                       follow_redirects=False)
    assert resp.status_code == 303
    return resp.headers["Location"]


def _claim_id(location):
    return int(re.search(r"/claims/(\d+)", location).group(1))


# ---------------------------------------------------------------- TA side

def test_publish_requires_approved_chart(app, client):
    client.post("/manuscripts/new", data={"name": "m", "n_points": "4"},
                follow_redirects=True)
    client.post("/manuscripts/1/series", data={"name": "甲"},
                follow_redirects=True)
    client.post("/manuscripts/1/series", data={"name": "乙"},
                follow_redirects=True)
    client.post("/manuscripts/1/charts", data={"name": "图1"},
                follow_redirects=True)
    client.post("/charts/1", data={"y_1": "1 2 3 4", "y_2": "4 3 2 1"},
                follow_redirects=True)
    quiz_id, _ = _create_quiz(client)
    resp = _publish(client, quiz_id)
    assert "尚未签样" in resp.get_data(as_text=True)
    with db.get_conn() as conn:
        assert db.current_publication(conn, quiz_id) is None


def test_publish_validation_errors(app, client):
    _setup_signed_chart(client)
    quiz_id, _ = _create_quiz(client)
    # same series twice
    resp = _publish(client, quiz_id, series_a=1, series_b=1)
    assert "不同的系列" in resp.get_data(as_text=True)
    # x point out of range
    resp = _publish(client, quiz_id, x_index=9)
    assert "横点须在 1–4 之间" in resp.get_data(as_text=True)
    # series not on the chart
    client.post("/manuscripts/1/series", data={"name": "丁"},
                follow_redirects=True)
    resp = _publish(client, quiz_id, series_a=1, series_b=4)
    assert "不在图" in resp.get_data(as_text=True)
    with db.get_conn() as conn:
        assert db.current_publication(conn, quiz_id) is None


def test_publish_rejects_extracted_series(app, client):
    # Two series sharing a coincident segment -> one gets extracted.
    client.post("/manuscripts/new", data={"name": "m", "n_points": "3"},
                follow_redirects=True)
    client.post("/manuscripts/1/series", data={"name": "甲"},
                follow_redirects=True)
    client.post("/manuscripts/1/series", data={"name": "乙"},
                follow_redirects=True)
    client.post("/manuscripts/1/charts", data={"name": "图1"},
                follow_redirects=True)
    client.post("/charts/1", data={"y_1": "1 2 3", "y_2": "1 2 9"},
                follow_redirects=True)
    client.post("/manuscripts/1/proof", follow_redirects=True)
    with db.get_conn() as conn:
        extracted = db.current_proof(conn, 1)["extracted"]
        assert len(extracted) == 1
    client.post("/charts/1/approve", follow_redirects=True)
    quiz_id, _ = _create_quiz(client)
    resp = _publish(client, quiz_id, series_a=extracted[0],
                    series_b=3 - extracted[0], x_index=1)
    assert "不在主图中" in resp.get_data(as_text=True)


# ---------------------------------------------------------------- student flow

def test_full_quiz_flow_claim_answer_grade(app, client):
    _setup_signed_chart(client)
    quiz_id, token = _create_quiz(client)
    resp = _publish(client, quiz_id, series_a=1, series_b=2, x_index=2)
    assert "已发布题目" in resp.get_data(as_text=True)

    # Landing page and claim.
    resp = client.get(f"/quiz/{token}")
    assert resp.status_code == 200 and "学号" in resp.get_data(as_text=True)
    location = _claim(client, token, "20240101")
    resp = client.get(location)
    body = resp.get_data(as_text=True)
    assert "<svg" in body and "第2点" in body  # frozen main panel + marker
    assert "线「甲」更高" in body and "两线等高" in body

    # 甲(4) > 乙(3) at x=2 -> option "a" is correct.
    resp = client.post(f"{location}/submit", data={"choice": "a"},
                       follow_redirects=True)
    assert "答对" in resp.get_data(as_text=True)

    # Another student picking the wrong option is graded 答错.
    location2 = _claim(client, token, "20240102")
    resp = client.post(f"{location2}/submit", data={"choice": "equal"},
                       follow_redirects=True)
    assert "答错" in resp.get_data(as_text=True)


def test_claim_before_publish_then_publish(app, client):
    _setup_signed_chart(client)
    quiz_id, token = _create_quiz(client)
    resp = client.post(f"/quiz/{token}/claim",
                       data={"student_id": "S1"}, follow_redirects=True)
    assert "还没有发布题目" in resp.get_data(as_text=True)
    with db.get_conn() as conn:
        quiz = db.get_quiz(conn, quiz_id)
        assert conn.execute(
            "SELECT COUNT(*) c FROM quiz_claim WHERE quiz_id = ?",
            (quiz["id"],),
        ).fetchone()["c"] == 0
    _publish(client, quiz_id)
    location = _claim(client, token, "S1")
    assert client.get(location).status_code == 200


def test_resubmission_returns_original_grade(app, client):
    _setup_signed_chart(client)
    quiz_id, token = _create_quiz(client)
    _publish(client, quiz_id, series_a=1, series_b=2, x_index=2)
    location = _claim(client, token, "S1")
    # First submission is wrong ("equal"); later correct resubmission must
    # not change the recorded grade.
    resp = client.post(f"{location}/submit", data={"choice": "equal"},
                       follow_redirects=True)
    assert "答错" in resp.get_data(as_text=True)
    resp = client.post(f"{location}/submit", data={"choice": "a"},
                       follow_redirects=True)
    body = resp.get_data(as_text=True)
    assert "重交不改分" in body and "答错" in body and "答对 ✓" not in body
    with db.get_conn() as conn:
        claim_id = _claim_id(location)
        sub = db.get_submission(conn, claim_id)
        assert sub["choice"] == "equal" and sub["correct"] == 0


def test_invalid_choice_is_not_recorded(app, client):
    _setup_signed_chart(client)
    quiz_id, token = _create_quiz(client)
    _publish(client, quiz_id)
    location = _claim(client, token, "S1")
    resp = client.post(f"{location}/submit", data={"choice": "bogus"},
                       follow_redirects=True)
    assert "请选择一个选项" in resp.get_data(as_text=True)
    with db.get_conn() as conn:
        assert db.get_submission(conn, _claim_id(location)) is None
    # A valid submission afterwards is still the first valid one.
    resp = client.post(f"{location}/submit", data={"choice": "a"},
                       follow_redirects=True)
    assert "答对" in resp.get_data(as_text=True)


def test_republish_old_claims_keep_question_new_claims_get_new(app, client):
    _setup_signed_chart(client)
    quiz_id, token = _create_quiz(client)
    _publish(client, quiz_id, series_a=1, series_b=2, x_index=2)
    old_location = _claim(client, token, "S1")

    # TA swaps the question on the same link (x=3: 甲 == 乙 -> "equal").
    resp = _publish(client, quiz_id, series_a=1, series_b=2, x_index=3)
    assert "已换题" in resp.get_data(as_text=True)

    # The student who claimed earlier still sees the original question.
    body = client.get(old_location).get_data(as_text=True)
    assert "第2点" in body and "第3点" not in body
    resp = client.post(f"{old_location}/submit", data={"choice": "a"},
                       follow_redirects=True)
    assert "答对" in resp.get_data(as_text=True)  # graded on the old question

    # A new student gets the new question on the same link.
    new_location = _claim(client, token, "S2")
    assert new_location != old_location
    body = client.get(new_location).get_data(as_text=True)
    assert "第3点" in body and "第2点" not in body
    resp = client.post(f"{new_location}/submit", data={"choice": "equal"},
                       follow_redirects=True)
    assert "答对" in resp.get_data(as_text=True)

    # The already-claimed student re-entering keeps the original question.
    assert _claim(client, token, "S1") == old_location


def test_same_student_two_pages_get_same_claim(app, client):
    _setup_signed_chart(client)
    quiz_id, token = _create_quiz(client)
    _publish(client, quiz_id)
    locations = [
        _claim(app.test_client(), token, "S1"),
        _claim(app.test_client(), token, "S1"),
    ]
    assert locations[0] == locations[1]
    with db.get_conn() as conn:
        assert conn.execute(
            "SELECT COUNT(*) c FROM quiz_claim WHERE student_id = 'S1'"
        ).fetchone()["c"] == 1


def test_concurrent_claims_collapse_to_one(app, client):
    _setup_signed_chart(client)
    quiz_id, token = _create_quiz(client)
    _publish(client, quiz_id)

    barrier = threading.Barrier(8)
    locations, errors = [], []

    def worker():
        c = app.test_client()
        try:
            barrier.wait(timeout=10)
            resp = c.post(f"/quiz/{token}/claim",
                          data={"student_id": "S1"},
                          follow_redirects=False)
            assert resp.status_code == 303
            locations.append(resp.headers["Location"])
        except Exception as exc:  # pragma: no cover - failure diagnostics
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert not errors
    assert len(locations) == 8
    assert len(set(locations)) == 1  # every page got the same claim/question
    with db.get_conn() as conn:
        assert conn.execute(
            "SELECT COUNT(*) c FROM quiz_claim WHERE student_id = 'S1'"
        ).fetchone()["c"] == 1


def test_claims_during_republish_stay_consistent(app, client):
    """Two pages claiming while the TA swaps the question must agree."""
    _setup_signed_chart(client)
    quiz_id, token = _create_quiz(client)
    _publish(client, quiz_id, series_a=1, series_b=2, x_index=2)

    barrier = threading.Barrier(3)
    locations, errors = [], []

    def claimer():
        c = app.test_client()
        try:
            barrier.wait(timeout=10)
            resp = c.post(f"/quiz/{token}/claim",
                          data={"student_id": "S1"},
                          follow_redirects=False)
            assert resp.status_code == 303
            locations.append(resp.headers["Location"])
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    def publisher():
        c = app.test_client()
        try:
            barrier.wait(timeout=10)
            resp = c.post(f"/quizzes/{quiz_id}/publish",
                          data={"chart_id": "1", "series_a": "1",
                                "series_b": "2", "x_index": "3"},
                          follow_redirects=True)
            assert resp.status_code == 200
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=claimer),
               threading.Thread(target=claimer),
               threading.Thread(target=publisher)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert not errors
    # Both pages got the very same claim, hence the same question.
    assert len(locations) == 2 and len(set(locations)) == 1
    # And a student claiming only now gets the new question (x=3).
    late_location = _claim(client, token, "S2")
    body = client.get(late_location).get_data(as_text=True)
    assert "第3点" in body


def test_restart_keeps_question_and_grade(app, client):
    _setup_signed_chart(client)
    quiz_id, token = _create_quiz(client)
    _publish(client, quiz_id, series_a=1, series_b=2, x_index=2)
    location = _claim(client, token, "S1")
    resp = client.post(f"{location}/submit", data={"choice": "equal"},
                       follow_redirects=True)
    assert "答错" in resp.get_data(as_text=True)

    # Simulate a service restart: a brand-new app instance on the same DB.
    app2 = create_app(database_path=app.db_path())
    client2 = app2.test_client()
    body = client2.get(location).get_data(as_text=True)
    assert "第2点" in body            # same frozen chart/question
    assert "答错" in body              # original grade still there
    # Resubmission after the restart returns the original grade.
    resp = client2.post(f"{location}/submit", data={"choice": "a"},
                        follow_redirects=True)
    body = resp.get_data(as_text=True)
    assert "重交不改分" in body and "答错" in body


def test_stats_per_publication_on_manuscript_page(app, client):
    _setup_signed_chart(client)
    quiz_id, token = _create_quiz(client)
    _publish(client, quiz_id, series_a=1, series_b=2, x_index=2)
    loc1 = _claim(client, token, "S1")
    loc2 = _claim(client, token, "S2")
    client.post(f"{loc1}/submit", data={"choice": "a"}, follow_redirects=True)
    client.post(f"{loc2}/submit", data={"choice": "b"}, follow_redirects=True)
    # Swap the question and collect one more answer on the new publication.
    _publish(client, quiz_id, series_a=1, series_b=2, x_index=3)
    loc3 = _claim(client, token, "S3")
    client.post(f"{loc3}/submit", data={"choice": "equal"},
                follow_redirects=True)

    with db.get_conn() as conn:
        stats = db.publication_stats(conn, quiz_id)
    assert len(stats) == 2
    first = next(s for s in stats if not s["publication"]["is_current"])
    second = next(s for s in stats if s["publication"]["is_current"])
    assert first["claims"] == 2 and first["submissions"] == 2
    assert first["counts"] == {"a": 1, "b": 1, "equal": 0}
    assert first["correct"] == 1
    assert second["claims"] == 1 and second["counts"]["equal"] == 1
    assert second["correct"] == 1

    body = client.get("/manuscripts/1").get_data(as_text=True)
    assert "选「A 更高」" in body and "选「等高」" in body
    assert "答对人数" in body


def test_quiz_pages_404_for_unknown_token_or_foreign_claim(app, client):
    _setup_signed_chart(client)
    quiz_id, token = _create_quiz(client)
    _publish(client, quiz_id)
    location = _claim(client, token, "S1")
    assert client.get("/quiz/does-not-exist").status_code == 404
    # A claim id under a different token must not be reachable.
    _, token2 = _create_quiz(client, title="另一条链接")
    claim_id = _claim_id(location)
    assert client.get(f"/quiz/{token2}/claims/{claim_id}").status_code == 404
