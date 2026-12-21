"""SHARK CREW 勤務確認（月間カレンダー版）。Streamlit 1.41 以上。"""
import calendar
import re
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

import streamlit as st
from database import get_connection, init_db
from auth import login


JST = timezone(timedelta(hours=9))


def database_error(message, exc):
    st.error(message)
    # 接続URL・認証情報を出さず、原因の種類とSQLSTATEだけ表示する。
    code = getattr(exc, "pgcode", None)
    name = type(exc).__name__
    safe_code = code if isinstance(code, str) and re.fullmatch(r"[A-Z0-9]{5}", code) else None
    st.caption(f"エラー種別：{name}" + (f" ／ SQLSTATE：{safe_code}" if safe_code else ""))
    if safe_code == "42P01":
        st.info("勤務確認は public.crew_users／public.crew_work_logs を参照しています。接続先のテーブルを確認してください。")


def read_rows(sql, params=()):
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return [dict(row) for row in cur.fetchall()]
    finally:
        conn.close()


DETAIL_SQL = """
SELECT w.*, w.xmin::text AS row_version, u.display_name, c.display_name AS checked_name
FROM public.crew_work_logs w
LEFT JOIN public.crew_users u ON u.id = w.user_id
LEFT JOIN public.crew_users c ON c.id = w.checked_by
"""


def shift_month(month, delta):
    index = month.year * 12 + month.month - 1 + delta
    year, month_index = divmod(index, 12)
    return date(year, month_index + 1, 1)


def navigate(delta=None):
    st.session_state.crew_calendar_month = (
        datetime.now(JST).date().replace(day=1) if delta is None
        else shift_month(st.session_state.crew_calendar_month, delta)
    )


def save_change(row, action, amount=None):
    # ダイアログからの再実行時も管理者権限を確認する。
    if st.session_state.get("role") != "admin":
        raise PermissionError("管理者専用です")
    if action != "delete" and not 0 < amount <= 2147483647:
        raise ValueError("支給金額を入力してください")
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            target = (row["id"], row["row_version"], row["status"])
            where = " WHERE id = %s AND xmin::text = %s AND status = %s"
            if action == "delete":
                cur.execute("DELETE FROM public.crew_work_logs" + where, target)
            elif action == "edit" and row["status"] == "approved":
                cur.execute("UPDATE public.crew_work_logs SET amount = %s" + where,
                            (amount,) + target)
            elif action == "approve" and row["status"] == "pending":
                cur.execute("""
                    UPDATE public.crew_work_logs
                    SET amount = %s, status = 'approved', checked_by = %s, checked_at = %s
                """ + where, (amount, st.session_state.user_id,
                              datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S")) + target)
            else:
                raise ValueError("勤務状態と操作が一致しません")
            updated = cur.rowcount == 1
        conn.commit()
        return updated
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def apply_change(row, action, amount=None):
    try:
        updated = save_change(row, action, amount)
    except Exception as exc:
        database_error("勤務を変更できませんでした。", exc)
        return
    message = {"approve": "承認しました。", "edit": "支給金額を変更しました。",
               "delete": "勤務を削除しました。"}[action]
    st.session_state.crew_calendar_notice = (
        updated, message if updated else "他の操作で変更または削除されたため、処理を中止しました。"
    )
    st.rerun()


@st.dialog("勤務の詳細・編集", width="large")
def show_detail(log_id, version):
    if st.session_state.get("role") != "admin":
        st.error("管理者専用ページです。")
        return
    # 古い画面から開いた場合も、承認状態はDBから取り直す。
    try:
        records = read_rows(DETAIL_SQL + " WHERE w.id = %s", (log_id,))
    except Exception as exc:
        database_error("勤怠を取得できませんでした。閉じてもう一度お試しください。", exc)
        return
    if not records:
        st.warning("この勤怠は見つかりませんでした。")
        return
    row = records[0]
    if row["row_version"] != version:
        st.warning("この勤務は変更されました。最新の内容を確認してください。")
        if st.button("再読み込み"):
            st.rerun()
        return
    st.subheader(row.get("display_name") or "名前未登録")
    left, right = st.columns(2)
    with left:
        st.write("**現場**：", row["site_name"])
        st.write("**勤務日**：", str(row["work_date"]))
        st.write("**時間**：", f"{row['start_time']} ～ {row['end_time']}")
    with right:
        st.write("**一緒に働いた社員**：", row.get("partner_name") or "なし")
        st.write("**備考**：", row.get("memo") or "なし")
    if row["status"] == "approved":
        st.success("🟢 承認済み")
        amount = row.get("amount")
        st.write("**支給額**：", f"{amount:,} 円" if amount is not None else "未設定")
        st.write("**承認者**：", row.get("checked_name") or "不明")
        st.write("**承認日時**：", str(row.get("checked_at") or "なし"))
    elif row["status"] == "pending":
        st.warning("🟠 未承認")
    else:
        st.info(f"状態：{row['status']}")

    key = f"{log_id}_{version}"
    if row["status"] in ("approved", "pending"):
        approved = row["status"] == "approved"
        with st.form(f"crew_amount_form_{key}"):
            amount = st.number_input("支給金額（円）", min_value=0, max_value=2147483647,
                                     step=1000, value=int(row.get("amount") or 0),
                                     key=f"crew_amount_{key}")
            submitted = st.form_submit_button("金額を変更する" if approved else "承認する",
                                              type="primary")
        if submitted:
            if amount <= 0:
                st.error("支給金額は1円以上で入力してください。")
            elif approved and amount == row.get("amount"):
                st.info("金額に変更はありません。")
            else:
                apply_change(row, "edit" if approved else "approve", amount)

    with st.expander("勤務を削除"):
        st.warning("削除すると元に戻せません。集計と今後のCSV出力からも除外されます。")
        st.text(f"{row.get('display_name') or '名前未登録'} ／ {row['work_date']} "
                f"{row['start_time']}～{row['end_time']} ／ {row['site_name']}")
        confirm = st.checkbox("この勤務を削除することを確認しました", key=f"confirm_{key}")
        if st.button("削除を確定する", disabled=not confirm, key=f"delete_{key}") and confirm:
            apply_change(row, "delete")
    if st.button("閉じる", key=f"crew_close_{log_id}"):
        st.rerun()


st.set_page_config(page_title="勤務確認", page_icon="📅", layout="wide")
init_db()
login()
if st.session_state.get("role") != "admin":
    st.error("管理者専用ページです。")
    st.stop()

st.title("📅 勤務確認")
st.caption("氏名を押すと、勤務の承認・金額変更・削除ができます。")
if "crew_calendar_notice" in st.session_state:
    ok, message = st.session_state.pop("crew_calendar_notice")
    (st.success if ok else st.warning)(message)

today = datetime.now(JST).date()
st.session_state.setdefault("crew_calendar_month", today.replace(day=1))
try:
    counts = read_rows("SELECT status, COUNT(*) AS count FROM public.crew_work_logs GROUP BY status")
except Exception as exc:
    database_error("勤怠を取得できませんでした。エラー種別を確認してください。", exc)
    st.stop()
count_map = {r["status"]: r["count"] for r in counts}
with st.container(key="crew_summary"):
    left, right = st.columns(2)
    left.metric("未承認（全期間）", f"{count_map.get('pending', 0)} 件")
    right.metric("承認済（全期間）", f"{count_map.get('approved', 0)} 件")

month = st.session_state.crew_calendar_month
st.subheader(f"{month.year}年 {month.month}月")
with st.container(key="crew_nav"):
    prev, current, following = st.columns(3)
    prev.button("◀ 前月", on_click=navigate, args=(-1,), use_container_width=True)
    current.button("今月", on_click=navigate, use_container_width=True)
    following.button("翌月 ▶", on_click=navigate, args=(1,), use_container_width=True)
next_month = shift_month(month, 1)
try:
    rows = read_rows(DETAIL_SQL + """
        WHERE w.work_date >= %s AND w.work_date < %s
        ORDER BY w.work_date, w.start_time, u.display_name, w.id
    """, (month.isoformat(), next_month.isoformat()))
except Exception as exc:
    database_error("この月の勤怠を取得できませんでした。再読み込みしてください。", exc)
    st.stop()

st.caption(f"表示月：{len(rows)} 件　｜　🟠 未承認　🟢 承認済み")
if not rows:
    st.info("この月の勤務データはありません。前月・翌月から他の月を確認できます。")
by_day = defaultdict(list)
for row in rows:
    by_day[str(row["work_date"])[:10]].append(row)

# st.container のキーを利用し、カレンダー内だけに装飾を適用。
st.markdown("""
<style>
div[class*="st-key-crew_day_"] {
    min-height: 175px; border-radius: 10px;
}
div[class*="st-key-crew_event_"] button {
    text-align: left; justify-content: flex-start;
    min-height: 36px; border-radius: 7px; padding: 5px 9px;
}
div[class*="st-key-crew_event_"] button p { white-space: pre-line; }
div[class*="st-key-crew_event_pending_"] button {
    background: #fff2df; color: #713b0c; border: 1px solid #edb468;
    border-left: 5px solid #ed9427;
}
div[class*="st-key-crew_event_approved_"] button {
    background: #e7f5ec; color: #175437; border: 1px solid #8dcca5;
    border-left: 5px solid #329762;
}
div[class*="st-key-crew_event_"] button:hover { filter: brightness(.95); }
.st-key-crew_mobile { display: none !important; }
@media (max-width: 1050px) {
    .st-key-crew_desktop { display: none !important; }
    .st-key-crew_mobile { display: flex !important; flex-direction: column; }
    :is(.st-key-crew_grid,.st-key-crew_nav,.st-key-crew_summary) [data-testid="stHorizontalBlock"] {
        display: grid !important; grid-template-columns: repeat(7,minmax(0,1fr));
        gap: 3px !important;
    }
    .st-key-crew_nav [data-testid="stHorizontalBlock"] { grid-template-columns: repeat(3,minmax(0,1fr)); }
    .st-key-crew_summary [data-testid="stHorizontalBlock"] { grid-template-columns: repeat(2,minmax(0,1fr)); }
    :is(.st-key-crew_grid,.st-key-crew_nav,.st-key-crew_summary) [data-testid="stColumn"] {
        min-width: 0 !important; width: 100% !important;
    }
    .st-key-crew_grid [data-testid="stVerticalBlock"] { gap: 4px; }
    .st-key-crew_grid p { text-align: center; font-size: 14px; }
    .st-key-crew_grid button {
        min-height: 46px; min-width: 0; padding: 0; position: relative;
        border-radius: 7px;
    }
    .st-key-crew_grid button p { padding-bottom: 6px; }
    .st-key-crew_grid button::after {
        content: ""; position: absolute; bottom: 5px; width: 14px;
        height: 4px; border-radius: 2px;
    }
    [class*="st-key-compact_pending_"] button::after { background: #ef921e; }
    [class*="st-key-compact_approved_"] button::after { background: #329762; }
    [class*="st-key-compact_mixed_"] button::after {
        background: linear-gradient(to right,#ef921e 50%,#329762 50%);
    }
    .st-key-crew_grid [class*="_today_"] button { outline: 2px solid #488ad9; }
}
</style>
""", unsafe_allow_html=True)

weeks = calendar.Calendar(firstweekday=6).monthdatescalendar(month.year, month.month)
clicked_id = None
with st.container(key="crew_desktop"):
    for col, weekday in zip(st.columns(7), ["日", "月", "火", "水", "木", "金", "土"]):
        with col:
            color = "red" if weekday == "日" else "blue" if weekday == "土" else "gray"
            st.markdown(f":{color}[**{weekday}**]")

    for week in weeks:
        for col, day in zip(st.columns(7), week):
            with col:
                with st.container(border=True, key=f"crew_day_{day.isoformat()}"):
                    if day.month != month.month:
                        st.caption(f"{day.month}/{day.day}")
                        continue
                    day_label = f"**{day.day}**" + ("　今日" if day == today else "")
                    st.markdown(f":blue[{day_label}]" if day == today else day_label)
                    for row in by_day.get(day.isoformat(), []):
                        status = row["status"]
                        style = status if status in ("pending", "approved") else "other"

                        state_label = "承認済み" if status == "approved" else "未承認" if status == "pending" else str(status)
                        label = row.get("display_name") or "名前未登録"
                        with st.container(key=f"crew_event_{style}_{row['id']}"):
                            if st.button(label, key=f"crew_open_{row['id']}",
                                         help=f"{state_label}：押すと勤怠の詳細を開きます",
                                         use_container_width=True):
                                clicked_id = row["id"]

def select_day(day):
    st.session_state.crew_selected_day = day


with st.container(key="crew_mobile"):
    selected = st.session_state.get("crew_selected_day")
    if not selected or selected.replace(day=1) != month:
        selected = next((day for week in weeks for day in week if day.isoformat() in by_day),
                        today if today.replace(day=1) == month else month)
    st.caption("日付を押すと下に勤務一覧が表示されます。青枠は今日です。")
    with st.container(key="crew_grid"):
        for col, weekday in zip(st.columns(7), "日月火水木金土"):
            col.markdown(f"**{weekday}**")
        for week in weeks:
            for col, day in zip(st.columns(7), week):
                if day.month != month.month:
                    col.empty()
                    continue
                statuses = {r["status"] for r in by_day.get(day.isoformat(), [])}
                marker = "mixed" if {"approved", "pending"} <= statuses else (
                    "pending" if "pending" in statuses else
                    "approved" if "approved" in statuses else "empty")
                tag = "today" if day == today else "day"
                col.button(str(day.day), key=f"compact_{marker}_{tag}_{day.isoformat()}",
                           type="primary" if day == selected else "secondary",
                           use_container_width=True, on_click=select_day, args=(day,))
    shifts = by_day.get(selected.isoformat(), [])
    st.subheader(f"{selected.month}月{selected.day}日　{len(shifts)}件")
    for row in shifts:
        status = "🟢" if row["status"] == "approved" else "🟠" if row["status"] == "pending" else "⚪"
        name = row.get("display_name") or "名前未登録"
        if st.button(f"{status} {name}　{row['start_time']}～{row['end_time']}　{row['site_name']}",
                     key=f"crew_mobile_open_{row['id']}", use_container_width=True):
            clicked_id = row["id"]

if clicked_id is not None:
    record = next(r for r in rows if r["id"] == clicked_id)
    show_detail(clicked_id, record["row_version"])
