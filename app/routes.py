"""HTTP routes for the black-and-white proof-sheet app."""

from __future__ import annotations

import json
import secrets

from flask import (
    Blueprint, abort, flash, redirect, render_template, request, url_for,
)

from . import db
from .render import MARKERS, render_chart_svg, render_quiz_svg
from .solver import LINE_STYLES, solve

bp = Blueprint("main", __name__)


# ---------------------------------------------------------------- helpers

def _parse_int_list(raw, n_points, label):
    tokens = [t.strip() for t in raw.replace(",", " ").split()]
    if len(tokens) != n_points:
        raise ValueError(f"{label}：需要 {n_points} 个整数纵值，实际 {len(tokens)} 个")
    values = []
    for tok in tokens:
        try:
            values.append(int(tok))
        except ValueError:
            raise ValueError(f"{label}：纵值必须是整数（发现 “{tok}”）")
    return values


def _read_chart_form(form, series, n_points):
    """Return {series_id: [int]} for the rows present in the chart form."""
    values_by_series = {}
    for s in series:
        raw = form.get(f"y_{s['id']}", "")
        if not raw.strip():
            continue
        values_by_series[s["id"]] = _parse_int_list(
            raw, n_points, f"系列「{s['name']}」"
        )
    if not values_by_series:
        raise ValueError("图中至少要录入一个系列的纵值")
    return values_by_series


def _load_manuscript_or_404(conn, manuscript_id):
    manuscript = db.get_manuscript(conn, manuscript_id)
    if manuscript is None:
        abort(404)
    return manuscript


def _run_proof(conn, manuscript):
    """Run the solver against current chart data, honouring freezes.

    On success the new proof becomes the current proof. On failure the
    previous current proof (if any) is retained and the conflict is logged.
    Returns (result_dict, conflict_payload_or_None).
    """
    manuscript_id = manuscript["id"]
    charts = db.manuscript_chart_values(conn, manuscript_id)
    if not charts:
        raise ValueError("请至少录入一张图后再校样")
    series = db.list_series(conn, manuscript_id)
    series_ids = [s["id"] for s in series]
    frozen = db.freeze_map(conn, manuscript_id)

    result = solve(charts, series_ids, frozen)
    if not result["ok"]:
        series_names = {s["id"]: s["name"] for s in series}
        chart_names = {c["id"]: c["name"]
                       for c in db.list_charts(conn, manuscript_id)}
        conflict = {
            "conflicts": _annotate(result["conflicts"], series_names,
                                   chart_names),
            "kept_current_proof_id": (
                db.current_proof(conn, manuscript_id) or {}
            ).get("id"),
        }
        db.save_conflict(conn, manuscript_id, conflict)
        return None, conflict

    markers = {sid: MARKERS[i % len(MARKERS)]
               for i, sid in enumerate(sorted(series_ids))}
    payload = {
        "styles": {str(sid): style for sid, style in result["styles"].items()},
        "extracted_styles": {
            str(sid): style
            for sid, style in result["extracted_styles"].items()
        },
        "extracted": result["extracted"],
        "markers": {str(sid): m for sid, m in markers.items()},
        "line_styles": list(LINE_STYLES),
    }
    proof_id = db.save_proof(conn, manuscript_id, payload)
    payload["id"] = proof_id
    return payload, None


def _annotate(conflicts, series_names, chart_names):
    out = []
    for c in conflicts:
        item = dict(c)
        item["series_names"] = [series_names.get(sid, f"#{sid}")
                                for sid in c["series"]]
        item["chart_names"] = [chart_names.get(cid, f"#{cid}")
                               for cid in c["chart_ids"]]
        if "edges" in item:
            for edge in item["edges"]:
                edge["series_names"] = [
                    series_names.get(sid, f"#{sid}") for sid in edge["series"]
                ]
                edge["chart_names"] = [
                    chart_names.get(cid, f"#{cid}")
                    for cid in edge["chart_ids"]
                ]
        out.append(item)
    return out


# ---------------------------------------------------------------- pages

@bp.route("/")
def index():
    with db.get_conn() as conn:
        return render_template("index.html",
                               manuscripts=db.list_manuscripts(conn))


@bp.route("/manuscripts/new", methods=["POST"])
def create_manuscript():
    name = request.form.get("name", "").strip() or "未命名讲义"
    try:
        n_points = int(request.form.get("n_points", ""))
    except (TypeError, ValueError):
        flash("横坐标点数必须是整数", "error")
        return redirect(url_for(".index"), code=303)
    if not db.MIN_POINTS <= n_points <= db.MAX_POINTS:
        flash(f"等距横坐标点数须在 {db.MIN_POINTS}–{db.MAX_POINTS} 之间", "error")
        return redirect(url_for(".index"), code=303)
    with db.get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO manuscript (name, n_points) VALUES (?, ?)",
            (name, n_points),
        )
        manuscript_id = cur.lastrowid
    flash("已创建稿件，请录入系列和图", "ok")
    return redirect(url_for(".manuscript", manuscript_id=manuscript_id), code=303)


@bp.route("/manuscripts/<int:manuscript_id>")
def manuscript(manuscript_id):
    with db.get_conn() as conn:
        m = _load_manuscript_or_404(conn, manuscript_id)
        series = db.list_series(conn, manuscript_id)
        charts = db.list_charts(conn, manuscript_id)
        if len(series) > db.MAX_SERIES or len(charts) > db.MAX_CHARTS:
            abort(500)
        chart_rows_map = {}
        for chart in charts:
            rows = []
            for row in db.chart_rows(conn, chart["id"]):
                row_obj = dict(row)
                row_obj["y_values"] = json.loads(row_obj["y_values"])
                rows.append(row_obj)
            chart_rows_map[chart["id"]] = rows
        proof = db.current_proof(conn, manuscript_id)
        frozen = db.freeze_map(conn, manuscript_id)
        approved = set(db.approved_chart_ids(conn, manuscript_id))
        conflict = db.latest_conflict(conn, manuscript_id)
        proof_stale = False
        if proof is not None:
            covered = {int(k) for k in proof["styles"]} | set(
                proof["extracted"]
            )
            proof_stale = any(s["id"] not in covered for s in series)

        svgs = {}
        if proof:
            for chart in charts:
                svgs[chart["id"]] = render_chart_svg(
                    chart["name"], chart_rows_map[chart["id"]], proof,
                    m["n_points"]
                )

        # Quiz links and their per-publication tallies for the TA.
        quiz_views = []
        for quiz in db.list_quizzes(conn, manuscript_id):
            quiz_views.append({
                "quiz": quiz,
                "url": url_for(".quiz_landing", token=quiz["token"],
                               _external=True),
                "current": db.current_publication(conn, quiz["id"]),
                "stats": db.publication_stats(conn, quiz["id"]),
            })
        # Series drawn in the main (combined) panel of each approved chart,
        # shown next to the publish form so the TA picks valid lines.
        main_panel = {}
        for chart in charts:
            if chart["id"] not in approved:
                continue
            main_panel[chart["id"]] = [
                row["series_name"] for row in chart_rows_map[chart["id"]]
                if not frozen.get(row["series_id"], {}).get("extracted")
            ]
        return render_template(
            "manuscript.html",
            m=m, series=series, charts=charts,
            chart_rows_map=chart_rows_map,
            proof=proof, frozen=frozen, approved=approved,
            conflict=conflict, svgs=svgs, proof_stale=proof_stale,
            max_charts=db.MAX_CHARTS, max_series=db.MAX_SERIES,
            line_styles=LINE_STYLES,
            quiz_views=quiz_views, main_panel=main_panel,
        )


@bp.route("/manuscripts/<int:manuscript_id>/series", methods=["POST"])
def add_series(manuscript_id):
    with db.get_conn() as conn:
        _load_manuscript_or_404(conn, manuscript_id)
        if len(db.list_series(conn, manuscript_id)) >= db.MAX_SERIES:
            flash(f"每份稿件最多 {db.MAX_SERIES} 个系列", "error")
            return redirect(url_for(".manuscript", manuscript_id=manuscript_id), code=303)
        name = request.form.get("name", "").strip()
        if not name:
            flash("系列名称不能为空", "error")
            return redirect(url_for(".manuscript", manuscript_id=manuscript_id), code=303)
        try:
            conn.execute(
                "INSERT INTO series (manuscript_id, name) VALUES (?, ?)",
                (manuscript_id, name),
            )
        except Exception:
            flash(f"系列「{name}」已存在", "error")
        else:
            flash(f"已添加系列「{name}」", "ok")
    return redirect(url_for(".manuscript", manuscript_id=manuscript_id), code=303)


@bp.route("/charts/<int:chart_id>", methods=["POST"])
def update_chart(chart_id):
    with db.get_conn() as conn:
        chart = db.get_chart(conn, chart_id)
        if chart is None:
            abort(404)
        manuscript_id = chart["manuscript_id"]
        if db.is_chart_approved(conn, chart_id):
            flash(f"图「{chart['name']}」已签样，线型与拆出状态已固定，不能再修改",
                  "error")
            return redirect(url_for(".manuscript", manuscript_id=manuscript_id), code=303)
        manuscript = db.get_manuscript(conn, manuscript_id)
        series = db.list_series(conn, manuscript_id)
        try:
            values_by_series = _read_chart_form(
                request.form, series, manuscript["n_points"]
            )
        except ValueError as exc:
            flash(str(exc), "error")
            return redirect(url_for(".manuscript", manuscript_id=manuscript_id), code=303)
        conn.execute("DELETE FROM chart_series WHERE chart_id = ?", (chart_id,))
        for sid, values in values_by_series.items():
            conn.execute(
                "INSERT INTO chart_series (chart_id, series_id, y_values) "
                "VALUES (?, ?, ?)",
                (chart_id, sid, json.dumps(values)),
            )
        conn.execute(
            "UPDATE chart SET updated_at = datetime('now') WHERE id = ?",
            (chart_id,),
        )
        flash(f"图「{chart['name']}」已保存（未签样，可继续替换重校）", "ok")
    return redirect(url_for(".manuscript", manuscript_id=manuscript_id), code=303)


@bp.route("/manuscripts/<int:manuscript_id>/charts", methods=["POST"])
def add_chart(manuscript_id):
    with db.get_conn() as conn:
        _load_manuscript_or_404(conn, manuscript_id)
        if len(db.list_charts(conn, manuscript_id)) >= db.MAX_CHARTS:
            flash(f"每份稿件最多 {db.MAX_CHARTS} 张图", "error")
            return redirect(url_for(".manuscript", manuscript_id=manuscript_id), code=303)
        name = request.form.get("name", "").strip()
        if not name:
            flash("图名不能为空", "error")
            return redirect(url_for(".manuscript", manuscript_id=manuscript_id), code=303)
        try:
            conn.execute(
                "INSERT INTO chart (manuscript_id, name) VALUES (?, ?)",
                (manuscript_id, name),
            )
        except Exception:
            flash(f"图「{name}」已存在", "error")
        else:
            flash(f"已添加图「{name}」，请在下方录入纵值", "ok")
    return redirect(url_for(".manuscript", manuscript_id=manuscript_id), code=303)


@bp.route("/manuscripts/<int:manuscript_id>/proof", methods=["POST"])
def make_proof(manuscript_id):
    with db.get_conn() as conn:
        manuscript = _load_manuscript_or_404(conn, manuscript_id)
        try:
            proof, conflict = _run_proof(conn, manuscript)
        except ValueError as exc:
            flash(str(exc), "error")
            return redirect(url_for(".manuscript", manuscript_id=manuscript_id), code=303)
        if conflict is None:
            extracted_names = [
                s["name"] for s in db.list_series(conn, manuscript_id)
                if s["id"] in set(proof["extracted"])
            ]
            if extracted_names:
                flash(
                    "校样完成，拆出系列（已保证全稿拆出数最少）："
                    + "、".join(extracted_names), "ok"
                )
            else:
                flash("校样完成：无需拆出系列，三种线型已全稿统一分配", "ok")
        else:
            if conflict.get("kept_current_proof_id"):
                flash("重新校样排不开，已保留上一次校样；冲突明细见下方", "error")
            else:
                flash("当前数据排不开，尚无可用校样；冲突明细见下方", "error")
    return redirect(url_for(".manuscript", manuscript_id=manuscript_id), code=303)


@bp.route("/charts/<int:chart_id>/approve", methods=["POST"])
def approve_chart(chart_id):
    with db.get_conn() as conn:
        chart = db.get_chart(conn, chart_id)
        if chart is None:
            abort(404)
        manuscript_id = chart["manuscript_id"]
        proof = db.current_proof(conn, manuscript_id)
        if proof is None:
            flash("还没有校样，无法签样", "error")
            return redirect(url_for(".manuscript", manuscript_id=manuscript_id), code=303)
        if db.is_chart_approved(conn, chart_id):
            flash("该图已签样", "error")
            return redirect(url_for(".manuscript", manuscript_id=manuscript_id), code=303)
        rows = db.chart_rows(conn, chart_id)
        if not rows:
            flash("空图不能签样", "error")
            return redirect(url_for(".manuscript", manuscript_id=manuscript_id), code=303)
        styles = {int(k): v for k, v in proof["styles"].items()}
        styles.update({int(k): v for k, v in proof["extracted_styles"].items()})
        extracted = set(proof["extracted"])
        db.write_freeze(conn, chart_id, proof["id"], styles, extracted)
        flash(f"图「{chart['name']}」已签样：系列线型与拆出状态从此固定", "ok")
    return redirect(url_for(".manuscript", manuscript_id=manuscript_id), code=303)


# ---------------------------------------------------------------- quiz (TA)

def _build_publication_payload(conn, quiz, form):
    """Validate the publish form and freeze a question snapshot.

    Only approved (signed-off) charts may be used, and both chosen series
    must be drawn in that chart's main (combined) panel — extracted series
    live in their own side panels and cannot be picked. The snapshot stores
    the integer y-values and the correct option so grading later uses the
    original values regardless of what changes afterwards.
    """
    manuscript = db.get_manuscript(conn, quiz["manuscript_id"])
    try:
        chart_id = int(form.get("chart_id", ""))
    except (TypeError, ValueError):
        raise ValueError("请选择一张已签样的图")
    chart = db.get_chart(conn, chart_id)
    if chart is None or chart["manuscript_id"] != manuscript["id"]:
        raise ValueError("所选图不属于本稿件")
    if not db.is_chart_approved(conn, chart_id):
        raise ValueError(f"图「{chart['name']}」尚未签样，只有已签样的图才能出题")

    try:
        sid_a = int(form.get("series_a", ""))
        sid_b = int(form.get("series_b", ""))
    except (TypeError, ValueError):
        raise ValueError("请选择主图中的两条线")
    if sid_a == sid_b:
        raise ValueError("两条线必须是不同的系列")

    try:
        x_index = int(form.get("x_index", ""))
    except (TypeError, ValueError):
        raise ValueError("横点必须是整数")
    if not 1 <= x_index <= manuscript["n_points"]:
        raise ValueError(f"横点须在 1–{manuscript['n_points']} 之间")

    names = {s["id"]: s["name"]
             for s in db.list_series(conn, manuscript["id"])}
    rows = db.chart_rows(conn, chart_id)
    in_chart = {row["series_id"] for row in rows}
    for sid in (sid_a, sid_b):
        if sid not in in_chart:
            raise ValueError(
                f"系列「{names.get(sid, sid)}」不在图「{chart['name']}」中"
            )

    frozen = db.freeze_map(conn, manuscript["id"])
    main_rows = [
        row for row in rows
        if not frozen.get(row["series_id"], {}).get("extracted")
    ]
    main_ids = {row["series_id"] for row in main_rows}
    for sid in (sid_a, sid_b):
        if sid not in main_ids:
            raise ValueError(
                f"系列「{names.get(sid, sid)}」已拆出单独成图、不在主图中，"
                "请改选主图里的线"
            )

    proof = db.current_proof(conn, manuscript["id"]) or {}
    markers = {int(k): v for k, v in (proof.get("markers") or {}).items()}
    proof_styles = {int(k): v
                    for k, v in (proof.get("styles") or {}).items()}
    snapshot_rows = []
    for row in main_rows:
        sid = row["series_id"]
        freeze = frozen.get(sid) or {}
        snapshot_rows.append({
            "series_id": sid,
            "name": names.get(sid, f"#{sid}"),
            "style": freeze.get("style")
                     or proof_styles.get(sid, LINE_STYLES[0]),
            "marker": markers.get(sid, MARKERS[sid % len(MARKERS)]),
            "y_values": json.loads(row["y_values"]),
        })

    values = {row["series_id"]: json.loads(row["y_values"]) for row in rows}
    y_a = values[sid_a][x_index - 1]
    y_b = values[sid_b][x_index - 1]
    correct = "a" if y_a > y_b else "b" if y_b > y_a else "equal"
    return {
        "chart_id": chart_id,
        "chart_name": chart["name"],
        "x_index": x_index,
        "n_points": manuscript["n_points"],
        "series_a": {"id": sid_a, "name": names.get(sid_a, f"#{sid_a}")},
        "series_b": {"id": sid_b, "name": names.get(sid_b, f"#{sid_b}")},
        "y_a": y_a,
        "y_b": y_b,
        "correct": correct,
        "rows": snapshot_rows,
    }


@bp.route("/manuscripts/<int:manuscript_id>/quizzes", methods=["POST"])
def create_quiz(manuscript_id):
    with db.get_conn() as conn:
        _load_manuscript_or_404(conn, manuscript_id)
        title = request.form.get("title", "").strip()
        token = secrets.token_urlsafe(8)
        for _ in range(5):  # collision is unlikely; retry defensively
            if db.get_quiz_by_token(conn, token) is None:
                break
            token = secrets.token_urlsafe(8)
        db.create_quiz(conn, manuscript_id, token, title)
    flash("已创建答题链接；发布题目后把链接发给学生即可", "ok")
    return redirect(url_for(".manuscript", manuscript_id=manuscript_id), code=303)


@bp.route("/quizzes/<int:quiz_id>/publish", methods=["POST"])
def publish_quiz(quiz_id):
    with db.get_conn(immediate=True) as conn:
        quiz = db.get_quiz(conn, quiz_id)
        if quiz is None:
            abort(404)
        try:
            payload = _build_publication_payload(conn, quiz, request.form)
        except ValueError as exc:
            flash(str(exc), "error")
            return redirect(
                url_for(".manuscript", manuscript_id=quiz["manuscript_id"]),
                code=303,
            )
        replacing = db.current_publication(conn, quiz_id) is not None
        db.save_publication(conn, quiz_id, payload)
    flash(
        ("已换题：" if replacing else "已发布题目：")
        + f"图「{payload['chart_name']}」第 {payload['x_index']} 个横点，"
        + f"线「{payload['series_a']['name']}」对"
          f"「{payload['series_b']['name']}」。"
        + "链接不变；已领题学生仍按原题作答，此后领题的学生拿到本题。",
        "ok",
    )
    return redirect(
        url_for(".manuscript", manuscript_id=quiz["manuscript_id"]), code=303
    )


# ---------------------------------------------------------------- quiz (student)

def _load_quiz_or_404(conn, token):
    quiz = db.get_quiz_by_token(conn, token)
    if quiz is None:
        abort(404)
    return quiz


def _load_claim_or_404(conn, quiz, claim_id):
    claim = db.get_claim(conn, claim_id)
    if claim is None or claim["quiz_id"] != quiz["id"]:
        abort(404)
    return claim


def _choice_labels(payload):
    return {
        "a": f"线「{payload['series_a']['name']}」更高",
        "b": f"线「{payload['series_b']['name']}」更高",
        "equal": "两线等高",
    }


@bp.route("/quiz/<token>")
def quiz_landing(token):
    with db.get_conn() as conn:
        quiz = _load_quiz_or_404(conn, token)
        manuscript = db.get_manuscript(conn, quiz["manuscript_id"])
        published = db.current_publication(conn, quiz["id"]) is not None
    return render_template(
        "quiz_landing.html", quiz=quiz, m=manuscript, published=published
    )


@bp.route("/quiz/<token>/claim", methods=["POST"])
def quiz_claim(token):
    student_id = request.form.get("student_id", "").strip()
    with db.get_conn(immediate=True) as conn:
        quiz = _load_quiz_or_404(conn, token)
        if not student_id:
            flash("请填写学号", "error")
            return redirect(url_for(".quiz_landing", token=token), code=303)
        if len(student_id) > 64:
            flash("学号过长（最多 64 个字符）", "error")
            return redirect(url_for(".quiz_landing", token=token), code=303)
        # Atomic get-or-create: two pages claiming the same student id at the
        # same moment collapse onto one row and read back the same question.
        claim = db.claim_for_student(conn, quiz["id"], student_id)
        if claim is None:
            flash("助教还没有发布题目，请稍后再领", "error")
            return redirect(url_for(".quiz_landing", token=token), code=303)
    return redirect(
        url_for(".quiz_answer", token=token, claim_id=claim["id"]), code=303
    )


@bp.route("/quiz/<token>/claims/<int:claim_id>")
def quiz_answer(token, claim_id):
    with db.get_conn() as conn:
        quiz = _load_quiz_or_404(conn, token)
        claim = _load_claim_or_404(conn, quiz, claim_id)
        publication = db.get_publication(conn, claim["publication_id"])
        submission = db.get_submission(conn, claim_id)
        manuscript = db.get_manuscript(conn, quiz["manuscript_id"])
    payload = publication["payload"]
    return render_template(
        "quiz_answer.html",
        quiz=quiz, m=manuscript, claim=claim, pub=publication,
        svg=render_quiz_svg(payload),
        labels=_choice_labels(payload),
        submission=submission,
    )


@bp.route("/quiz/<token>/claims/<int:claim_id>/submit", methods=["POST"])
def quiz_submit(token, claim_id):
    choice = request.form.get("choice", "")
    with db.get_conn(immediate=True) as conn:
        quiz = _load_quiz_or_404(conn, token)
        claim = _load_claim_or_404(conn, quiz, claim_id)
        if choice not in db.QUIZ_CHOICES:
            flash("请选择一个选项再交卷", "error")
            return redirect(
                url_for(".quiz_answer", token=token, claim_id=claim_id),
                code=303,
            )
        publication = db.get_publication(conn, claim["publication_id"])
        correct = choice == publication["payload"]["correct"]
        already = db.get_submission(conn, claim_id) is not None
        # First valid submission wins; resubmissions keep the original grade.
        db.record_submission(conn, claim_id, choice, correct)
    if already:
        flash("已交过卷：只记首次有效提交，以下为原判分，重交不改分", "error")
    else:
        flash("已交卷，判分如下（只记首次有效提交）", "ok")
    return redirect(
        url_for(".quiz_answer", token=token, claim_id=claim_id), code=303
    )
