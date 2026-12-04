import streamlit as st

from core_logic.time_utils import (
    format_ms_to_time,
    get_miaa_qualifying_badge,
    parse_time_to_ms,
)
from db.schema import RoleCode
from ui.event_rail import classify_event_state, render_event_rail
from ui.theme import apply_swimcloud_theme, status_badge

EDIT_ROLES = {
    RoleCode.PLATFORM_ADMIN,
    RoleCode.LEAGUE_ADMIN,
    RoleCode.ORG_ADMIN,
    RoleCode.HEAD_COACH,
    RoleCode.ASSISTANT_COACH,
    RoleCode.MEET_DIRECTOR,
    RoleCode.SCORING_OPERATOR,
    RoleCode.REFEREE,
}


def _user_can_edit(user_ctx) -> bool:
    roles = getattr(user_ctx, "roles", None) or []
    return any(r in EDIT_ROLES for r in roles)


def render_meet_center(repo, user_ctx, active_team_id=None):
    apply_swimcloud_theme()

    meet_id = st.session_state.get("active_meet_id")
    if not meet_id:
        st.info("Select a meet to open Meet Center.")
        return

    meet_obj = repo.get_meet_by_id(meet_id)
    if not meet_obj:
        st.warning("Selected meet was not found.")
        return

    can_edit = _user_can_edit(user_ctx) and not bool(getattr(meet_obj, "is_locked", False))
    meet_name = getattr(meet_obj, "name", f"Meet #{meet_id}")
    course_val = getattr(meet_obj.course, "value", str(getattr(meet_obj, "course", "SCY")))

    st.markdown(f"""
    <div class="sc-topbar">
        <div class="sc-topbar-title">🏊 {meet_name}</div>
        <div>
            <span style="background:#1E40AF;padding:4px 10px;border-radius:999px;font-size:0.8rem;">
                MIAA • {course_val}
            </span>
        </div>
    </div>
    """, unsafe_allow_html=True)

    meet_events = repo.get_meet_event_summaries(meet_id)
    main_col, rail_col = st.columns([2.6, 1], gap="medium")

    with rail_col:
        selected_event = render_event_rail(meet_events, state_key="mc_selected_event_code")

    if not selected_event:
        return

    event_code = selected_event["event_code"]

    with main_col:
        state = classify_event_state(selected_event)
        badge_label = {
            "entered": "Completed / Entered",
            "seeded": "Seeded",
            "empty": "Upcoming",
        }[state]

        with st.container(border=True):
            c1, c2, c3 = st.columns([1.2, 2.6, 1.4])
            c1.metric("Event Code", event_code)
            c2.markdown(f"**Entries Seeded**<br>{selected_event['seeded_count']}", unsafe_allow_html=True)
            c3.markdown(f"**Status**<br>{status_badge(badge_label)}", unsafe_allow_html=True)

        entries = repo.get_event_entries_with_swimmers(
            meet_id=meet_id,
            event_code=event_code,
            team_id=None,
        )

        tab_entries, tab_heats, tab_results = st.tabs(["Entries", "Heats", "Results"])

        with tab_entries:
            if not entries:
                st.info("No entries found for this event.")
            else:
                with st.container(border=True):
                    for row in entries:
                        st.markdown(
                            f"**{row['swimmer_name']}** ({row['team_code']}) — "
                            f"Seed: <span class='sc-seed'>{format_ms_to_time(row['seed_time_ms'])}</span>",
                            unsafe_allow_html=True,
                        )

        with tab_heats:
            if not entries:
                st.info("No entries available for time entry.")
            else:
                with st.container(border=True):
                    h_cols = st.columns([2.4, 1.0, 1.1, 1.4, 0.7, 0.7])
                    h_cols[0].markdown("**Swimmer / Entry**")
                    h_cols[1].markdown("**Team**")
                    h_cols[2].markdown("**Seed**")
                    h_cols[3].markdown("**Final Time**")
                    h_cols[4].markdown("**DQ**")
                    h_cols[5].markdown("**EXH**")
                    st.divider()

                    with st.form(key=f"heat_form_{meet_id}_{event_code}", border=False):
                        pending_updates = []
                        for r in entries:
                            cols = st.columns([2.4, 1.0, 1.1, 1.4, 0.7, 0.7])
                            cols[0].markdown(
                                f"<span style='color:#1D6CE0;font-weight:600;'>{r['swimmer_name']}</span>",
                                unsafe_allow_html=True,
                            )
                            cols[1].write(r["team_code"])
                            cols[2].markdown(
                                f"<span class='sc-seed'>{format_ms_to_time(r['seed_time_ms'])}</span>",
                                unsafe_allow_html=True,
                            )

                            existing_str = (
                                format_ms_to_time(r["final_time_ms"])
                                if r["final_time_ms"] is not None
                                else ""
                            )
                            time_input = cols[3].text_input(
                                "Time",
                                value=existing_str,
                                placeholder="e.g. 58.42",
                                label_visibility="collapsed",
                                disabled=not can_edit,
                                key=f"t_in_{r['entry_id']}",
                            )
                            dq_val = cols[4].checkbox(
                                "DQ",
                                value=bool(r["is_dq"]),
                                label_visibility="collapsed",
                                disabled=not can_edit,
                                key=f"dq_in_{r['entry_id']}",
                            )
                            exh_val = cols[5].checkbox(
                                "EXH",
                                value=bool(r["is_exhibition"]),
                                label_visibility="collapsed",
                                disabled=not can_edit,
                                key=f"exh_in_{r['entry_id']}",
                            )

                            pending_updates.append({
                                "entry_id": r["entry_id"],
                                "raw_time": time_input,
                                "is_dq": dq_val,
                                "is_exhibition": exh_val,
                            })

                        if can_edit:
                            btn_c1, btn_c2 = st.columns([1.4, 1.6])
                            save_prelim = btn_c1.form_submit_button(
                                "💾 Save Times",
                                type="primary",
                                use_container_width=True,
                            )
                            save_official = btn_c2.form_submit_button(
                                "✅ Save & Mark Official",
                                use_container_width=True,
                            )

                            if save_prelim or save_official:
                                cleaned = []
                                invalid = []
                                for item in pending_updates:
                                    parsed_ms = parse_time_to_ms(item["raw_time"])
                                    if item["raw_time"].strip() and parsed_ms is None and not item["is_dq"]:
                                        invalid.append(item["raw_time"])
                                    cleaned.append({
                                        "entry_id": item["entry_id"],
                                        "final_time_ms": parsed_ms,
                                        "is_dq": item["is_dq"],
                                        "is_exhibition": item["is_exhibition"],
                                    })

                                if invalid:
                                    st.error(f"Invalid time format: {', '.join(invalid)} (use SS.cc or M:SS.cc)")
                                else:
                                    actor_id = getattr(user_ctx, "user_id", None)
                                    repo.save_event_results_batch(
                                        meet_id=meet_id,
                                        event_code=event_code,
                                        updates=cleaned,
                                        actor_user_id=actor_id,
                                        mark_official=save_official,
                                    )
                                    if hasattr(repo, "finalize_meet_results"):
                                        repo.finalize_meet_results(meet_id)
                                    st.rerun()

        with tab_results:
            completed = [
                r for r in entries
                if r["final_time_ms"] is not None or r["is_dq"]
            ]
            if not completed:
                st.info("No times recorded yet. Enter times in the **Heats** tab to populate results.")
            else:
                cuts = repo.get_event_miaa_cuts(event_code=event_code)
                completed.sort(
                    key=lambda r: (
                        1 if r["is_dq"] else 0,
                        1 if r["is_exhibition"] else 0,
                        r["final_time_ms"] if r["final_time_ms"] is not None else 999_999_999,
                    )
                )

                with st.container(border=True):
                    r_cols = st.columns([0.6, 2.3, 0.9, 1.1, 1.1, 0.7, 1.6])
                    r_cols[0].markdown("**Place**")
                    r_cols[1].markdown("**Swimmer**")
                    r_cols[2].markdown("**Team**")
                    r_cols[3].markdown("**Seed**")
                    r_cols[4].markdown("**Final**")
                    r_cols[5].markdown("**Pts**")
                    r_cols[6].markdown("**MIAA Cut**")
                    st.divider()

                    rank = 1
                    for r in completed:
                        cols = st.columns([0.6, 2.3, 0.9, 1.1, 1.1, 0.7, 1.6])

                        if r["is_dq"]:
                            place_str = "DQ"
                            time_html = "<span style='color:#B91C1C;font-weight:700;'>DQ</span>"
                        elif r["is_exhibition"]:
                            place_str = "EXH"
                            time_html = f"<span class='sc-time'>{format_ms_to_time(r['final_time_ms'])}</span>"
                        else:
                            place_str = str(r["place"] or rank)
                            rank += 1
                            time_html = f"<span class='sc-time'><b>{format_ms_to_time(r['final_time_ms'])}</b></span>"

                        cut_badge = get_miaa_qualifying_badge(
                            final_ms=r["final_time_ms"],
                            is_dq=bool(r["is_dq"]),
                            is_exhibition=bool(r["is_exhibition"]),
                            cuts=cuts,
                        )

                        cols[0].markdown(f"**{place_str}**")
                        cols[1].markdown(r["swimmer_name"])
                        cols[2].write(r["team_code"])
                        cols[3].markdown(
                            f"<span class='sc-seed'>{format_ms_to_time(r['seed_time_ms'])}</span>",
                            unsafe_allow_html=True,
                        )
                        cols[4].markdown(time_html, unsafe_allow_html=True)
                        cols[5].write(f"{r['points']:g}" if r.get("points") else "—")
                        cols[6].markdown(cut_badge, unsafe_allow_html=True)
