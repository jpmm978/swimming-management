from typing import Any, Dict, List, Optional
import streamlit as st


def inject_event_rail_css() -> None:
    st.markdown("""
    <style>
        div[data-testid="stVerticalBlock"] .sc-rail-item button {
            width: 100%;
            text-align: left !important;
            justify-content: flex-start !important;
            padding: 8px 12px !important;
            border-radius: 6px !important;
            font-size: 0.85rem !important;
            font-weight: 500 !important;
            margin-bottom: 4px !important;
            transition: all 0.12s ease;
        }
        /* Completed / Has Entered Data -> Green */
        .sc-rail-entered button {
            background-color: #DCFCE7 !important;
            border: 1px solid #86EFAC !important;
            color: #14532D !important;
        }
        .sc-rail-entered button:hover {
            background-color: #BBF7D0 !important;
        }
        /* Seeded / In Progress -> Amber */
        .sc-rail-seeded button {
            background-color: #FEF3C7 !important;
            border: 1px solid #FDE68A !important;
            color: #78350F !important;
        }
        /* Empty / Upcoming -> Neutral */
        .sc-rail-empty button {
            background-color: #F8FAFC !important;
            border: 1px solid #E2E8F0 !important;
            color: #475569 !important;
        }
        /* Active Selected Event Ring */
        .sc-rail-active button {
            box-shadow: 0 0 0 2px #1D6CE0 !important;
            font-weight: 700 !important;
        }
    </style>
    """, unsafe_allow_html=True)


def classify_event_state(ev: Dict[str, Any]) -> str:
    """Returns 'entered', 'seeded', or 'empty' based on meet event data."""
    if ev.get("is_scored") or ev.get("entered_count", 0) > 0:
        return "entered"
    if ev.get("seeded_count", 0) > 0:
        return "seeded"
    return "empty"


def render_event_rail(
    events: List[Dict[str, Any]],
    state_key: str = "mc_selected_event_code",
) -> Optional[Dict[str, Any]]:
    """Renders the right-hand Swimcloud-style Event Navigator Rail."""
    inject_event_rail_css()

    if not events:
        st.info("No events loaded for this meet.")
        return None

    valid_codes = [e["event_code"] for e in events]
    if state_key not in st.session_state or st.session_state[state_key] not in valid_codes:
        st.session_state[state_key] = valid_codes[0]

    entered_total = sum(1 for e in events if classify_event_state(e) == "entered")

    with st.container(border=True):
        st.markdown(
            f"**Meet Events** &nbsp; "
            f"<span style='background:#DCFCE7;color:#15803D;padding:2px 8px;"
            f"border-radius:999px;font-size:0.75rem;font-weight:600;'>"
            f"{entered_total}/{len(events)} Entered</span>",
            unsafe_allow_html=True,
        )

        search_q = st.text_input(
            "Filter events",
            placeholder="Search event code or name...",
            label_visibility="collapsed",
            key=f"{state_key}_search",
        ).strip().lower()

        filter_mode = st.segmented_control(
            "Status",
            options=["All", "Pending", "Entered"],
            default="All",
            label_visibility="collapsed",
            key=f"{state_key}_filter",
        )

        next_pending = next(
            (e for e in events if classify_event_state(e) != "entered"),
            None,
        )
        if next_pending and next_pending["event_code"] != st.session_state[state_key]:
            if st.button(
                f"⏭ Next Pending: {next_pending['event_name']}",
                use_container_width=True,
                key=f"{state_key}_jump_next",
            ):
                st.session_state[state_key] = next_pending["event_code"]
                st.rerun()

        st.divider()

        with st.container(height=540, border=False):
            for ev in events:
                ev_code = ev["event_code"]
                ev_name = ev.get("event_name", ev_code)
                state = classify_event_state(ev)

                if search_q and search_q not in f"{ev_code} {ev_name}".lower():
                    continue
                if filter_mode == "Pending" and state == "entered":
                    continue
                if filter_mode == "Entered" and state != "entered":
                    continue

                is_active = ev_code == st.session_state[state_key]
                icon = "✅" if state == "entered" else ("🟡" if state == "seeded" else "⚪")
                count_badge = (
                    f" ({ev.get('entered_count', 0)})"
                    if state == "entered"
                    else (f" [{ev.get('seeded_count', 0)} seeded]" if state == "seeded" else "")
                )

                active_cls = " sc-rail-active" if is_active else ""
                st.markdown(
                    f'<div class="sc-rail-item sc-rail-{state}{active_cls}">',
                    unsafe_allow_html=True,
                )
                if st.button(
                    f"{icon} {ev_name}{count_badge}",
                    key=f"{state_key}_btn_{ev_code}",
                    use_container_width=True,
                ):
                    st.session_state[state_key] = ev_code
                    st.rerun()
                st.markdown("</div>", unsafe_allow_html=True)

    return next(
        (e for e in events if e["event_code"] == st.session_state[state_key]),
        events[0],
    )
