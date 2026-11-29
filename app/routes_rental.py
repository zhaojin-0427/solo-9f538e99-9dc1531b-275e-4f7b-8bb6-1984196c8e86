"""道具租赁网页 —— 拟拍日、报价、7 天排期、逐段签单与定档。"""
from __future__ import annotations

from flask import flash, redirect, render_template, request, url_for

from . import rental


def _int(form, name: str) -> int:
    try:
        return int(form[name])
    except (KeyError, TypeError, ValueError) as exc:
        raise rental.ServiceError(f"参数 {name} 不合法。") from exc


def register(app) -> None:
    @app.route("/rental")
    def rental_board():
        return render_template("rental.html", s=rental.rental_summary())

    # ---- 报价 -------------------------------------------------------------
    @app.route("/rental/quotes", methods=["POST"])
    def rental_quote_save():
        rental.upsert_quote(
            _int(request.form, "prop_id"),
            request.form.get("daily_rate", ""),
            request.form.get("service_fee", ""),
            request.form.get("deposit", ""),
        )
        flash("报价已保存。", "ok")
        return redirect(url_for("rental_board"))

    @app.route("/rental/quotes/<int:prop_id>/delete", methods=["POST"])
    def rental_quote_delete(prop_id: int):
        rental.delete_quote(prop_id)
        flash("已移出待租道具；相关分镜定档已撤回。", "ok")
        return redirect(url_for("rental_board"))

    # ---- 拟拍日（分镜页也可单独设置） -------------------------------------
    @app.route("/shots/<int:shot_id>/shoot-date", methods=["POST"])
    def shot_shoot_date(shot_id: int):
        rental.set_shoot_date(shot_id, request.form.get("shoot_date", ""))
        flash("拟拍日已保存；如日期有变，原定档已撤回，需拍摄统筹重新确认。",
              "ok")
        return redirect(url_for("shot_detail", shot_id=shot_id))

    # ---- 排期窗口与每日押金上限 -------------------------------------------
    @app.route("/rental/window", methods=["POST"])
    def rental_window():
        caps = [request.form.get(f"cap_{i}", "") for i in range(
            rental.WINDOW_DAYS)]
        rental.set_window(request.form.get("window_start", ""), caps)
        flash("排期窗口与每日押金上限已保存。", "ok")
        return redirect(url_for("rental_board"))

    # ---- 排期 -------------------------------------------------------------
    @app.route("/rental/plan", methods=["POST"])
    def rental_plan_generate():
        plan = rental.generate_plan(request.form.get("window_start") or None)
        if plan["feasible"]:
            flash(
                f"已排出总租金最低的租法：新租 {rental.money(plan['run']['total_rent'])}，"
                f"含已签单合计 {rental.money(plan['run']['total_cost'])}。",
                "ok")
        else:
            days = "、".join(i["day"] for i in plan["issues"])
            flash(
                f"排不齐：{days} 押金总额超出上限，详见下方超限明细。", "error")
        return redirect(url_for("rental_board"))

    # ---- 逐段签单 ---------------------------------------------------------
    @app.route("/rental/plan/<int:plan_id>/sign", methods=["POST"])
    def rental_sign_segment(plan_id: int):
        rental.sign_segment(plan_id)
        flash("该段已签单：起止日、租金和押金已固定，此后调期/改价仍按原单履行。",
              "ok")
        return redirect(url_for("rental_board"))

    @app.route("/rental/plan/prop/<int:prop_id>/sign", methods=["POST"])
    def rental_sign_prop(prop_id: int):
        count = rental.sign_prop_segments(prop_id)
        flash(f"该道具当前方案的 {count} 段已依次签单。", "ok")
        return redirect(url_for("rental_board"))

    # ---- 定档 -------------------------------------------------------------
    @app.route("/shots/<int:shot_id>/lock", methods=["POST"])
    def shot_lock(shot_id: int):
        rental.lock_shot(shot_id, request.form.get("confirmed_by", ""))
        flash("已定档：当天待租道具均有已签单覆盖。", "ok")
        return redirect(url_for("rental_board"))

    @app.route("/shots/<int:shot_id>/unlock", methods=["POST"])
    def shot_unlock(shot_id: int):
        rental.unlock_shot(shot_id)
        flash("已撤回定档，等待拍摄统筹重新确认。", "ok")
        return redirect(url_for("rental_board"))
