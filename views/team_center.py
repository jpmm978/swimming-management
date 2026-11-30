from __future__ import annotations

import pandas as pd
from sqlalchemy import delete, func, select
import streamlit as st

from db.repository import SwimRepository
from db.schema import Athlete, Entry, Organization, Season, SeasonRoster, Team, User
from importers.roster_importer import parse_hytek_sdif_roster, parse_roster_csv


def _sync_active_team_state(new_team: Team) -> None:
    """Updates session state so both the top bar and Team Center switch to new_team."""
    st.session_state["selected_team_id"] = new_team.id
    st.session_state["team_center_active_team_id"] = new_team.id
    for key, val in list(st.session_state.items()):
        if isinstance(val, Team) and ("team" in key.lower()):
            st.session_state[key] = new_team
        elif isinstance(val, int) and key.endswith("_team_id"):
            st.session_state[key] = new_team.id


def render_team_center_view(
    repo: SwimRepository,
    *,
    active_user: User | None,
    selected_org: Organization | None,
    selected_team: Team | None,
    selected_season: Season | None,
) -> None:
    st.markdown("## Team Center")
    if not (selected_org and selected_season):
        st.warning("Select an Organization and Season in the top context bar.")
        return

    with repo.session() as session:
        org_teams = list(
            session.scalars(
                select(Team)
                .where(Team.org_id == selected_org.id, Team.is_active.is_(True))
                .order_by(Team.name)
            ).all()
        )
        if not org_teams:
            org_teams = list(
                session.scalars(select(Team).where(Team.is_active.is_(True)).order_by(Team.name)).all()
            )

    team_by_id = {t.id: t for t in org_teams}
    if not team_by_id and selected_team is None:
        st.warning("No active teams found. Create a team below to get started.")
        return

    last_top_key = "team_center_last_top_team_id"
    active_tc_key = "team_center_active_team_id"

    top_team_id = selected_team.id if (selected_team and selected_team.id in team_by_id) else None
    if active_tc_key not in st.session_state or st.session_state[active_tc_key] not in team_by_id:
        st.session_state[active_tc_key] = top_team_id or (org_teams[0].id if org_teams else None)
    elif top_team_id is not None and st.session_state.get(last_top_key) != top_team_id:
        st.session_state[active_tc_key] = top_team_id

    st.session_state[last_top_key] = top_team_id

    team_ids = [t.id for t in org_teams]
    current_target_id = st.session_state[active_tc_key]
    default_idx = team_ids.index(current_target_id) if current_target_id in team_ids else 0

    hdr_c1, hdr_c2 = st.columns([2.2, 1.8])
    chosen_team_id = hdr_c1.selectbox(
        "Active Team for Roster & Import",
        options=team_ids,
        index=default_idx,
        format_func=lambda tid: f"{team_by_id[tid].name} ({team_by_id[tid].code})",
        key="team_center_target_team_select",
    )
    st.session_state[active_tc_key] = chosen_team_id
    st.session_state["selected_team_id"] = chosen_team_id
    active_team = team_by_id[chosen_team_id]

    with hdr_c2:
        st.markdown("<br>", unsafe_allow_html=True)
        st.caption(
            f"Division: `{active_team.division_label or 'Unassigned'}` · "
            f"Season: **{selected_season.label}**"
        )

    if active_user is not None:
        with st.expander("Create New Team", expanded=False):
            with st.form("team_center_create_team"):
                t1, t2, t3 = st.columns([2, 1, 1.2])
                new_team_name = t1.text_input("Team Name", placeholder="e.g., Opposing High School")
                new_team_code = t2.text_input("Code / Abbr", placeholder="e.g., OPP", max_chars=10)
                new_division = t3.text_input("Division", value="Division 1")
                if st.form_submit_button("Create Team", type="primary"):
                    if not new_team_name.strip() or not new_team_code.strip():
                        st.error("Team Name and Code / Abbr are required.")
                    else:
                        try:
                            created = repo.create_team(
                                actor_user_id=active_user.id,
                                org_id=selected_org.id,
                                name=new_team_name.strip(),
                                code=new_team_code.strip().upper(),
                                division_label=new_division.strip() or None,
                            )
                            _sync_active_team_state(created)
                            st.session_state["team_center_created_banner"] = (
                                f"Created and switched to **{created.name} ({created.code})** — ready for roster upload."
                            )
                            st.rerun()
                        except Exception as exc:
                            st.error(f"Could not create team: {exc}")

    created_msg = st.session_state.pop("team_center_created_banner", None)
    if created_msg:
        st.success(created_msg)

    tab_roster, tab_import, tab_rollover = st.tabs(
        ["Active Roster & Add", "Import CSV / HY-TEK", "Season Rollover & Export"]
    )

    with tab_roster:
        roster = repo.list_active_roster(active_team.id, selected_season.id)
        eligible_count = sum(1 for r in roster if r["eligibility_verified"])
        m1, m2, m3 = st.columns(3)
        m1.metric("Active Athletes", len(roster))
        m2.metric("Eligibility Verified", eligible_count)
        m3.metric("Pending Eligibility", len(roster) - eligible_count)

        if roster:
            st.dataframe(
                [
                    {
                        "First Name": r["first_name"],
                        "Last Name": r["last_name"],
                        "Preferred": r["preferred_name"] or "",
                        "Grad Year": r["grad_year"] or "",
                        "Gender": r["gender"] or "",
                        "Eligibility Verified": r["eligibility_verified"],
                    }
                    for r in roster
                ],
                width="stretch",
                hide_index=True,
            )
        else:
            st.info(f"No active athletes on **{active_team.name} ({active_team.code})** for this season yet.")

        if active_user is not None:
            with st.expander("Add Single Athlete", expanded=False):
                with st.form(f"team_center_add_athlete_{active_team.id}"):
                    c1, c2, c3 = st.columns(3)
                    first_name = c1.text_input("First Name")
                    last_name = c2.text_input("Last Name")
                    preferred_name = c3.text_input("Preferred Name (Optional)")
                    c4, c5, c6 = st.columns(3)
                    grad_year = c4.number_input("Graduation Year", min_value=2025, max_value=2035, value=2028)
                    gender = c5.selectbox("Category / Gender", options=["", "M", "F", "X"])
                    eligible = c6.checkbox("Eligibility Verified", value=True)
                    if st.form_submit_button("Add Athlete", type="primary"):
                        if not first_name.strip() or not last_name.strip():
                            st.error("First and last name are required.")
                        else:
                            try:
                                athlete = repo.add_athlete_to_roster(
                                    actor_user_id=active_user.id,
                                    org_id=selected_org.id,
                                    team_id=active_team.id,
                                    season_id=selected_season.id,
                                    first_name=first_name,
                                    last_name=last_name,
                                    preferred_name=preferred_name or None,
                                    grad_year=int(grad_year),
                                    gender=gender or None,
                                    eligibility_verified=eligible,
                                )
                                st.success(
                                    f"Added {athlete.first_name} {athlete.last_name} to {active_team.name} ({active_team.code})."
                                )
                                st.rerun()
                            except Exception as exc:
                                st.error(f"Could not add athlete: {exc}")

            if roster:
                with st.expander("Edit Swimmer Details", expanded=False):
                    roster_by_id = {int(r["athlete_id"]): r for r in roster}
                    selected_edit_id = st.selectbox(
                        "Select Swimmer to Edit",
                        options=[int(r["athlete_id"]) for r in roster],
                        format_func=lambda aid: (
                            f"{roster_by_id[aid]['last_name']}, {roster_by_id[aid]['first_name']} "
                            f"({roster_by_id[aid].get('grad_year') or '—'} · {roster_by_id[aid].get('gender') or '?'})"
                        ),
                        key=f"edit_swimmer_sel_{active_team.id}_{selected_season.id}",
                    )
                    cur_row = roster_by_id[selected_edit_id]

                    ec1, ec2, ec3 = st.columns([1.4, 1.4, 1.2])
                    ed_first = ec1.text_input(
                        "First Name",
                        value=cur_row.get("first_name") or "",
                        key=f"ed_fname_{selected_edit_id}",
                    )
                    ed_last = ec2.text_input(
                        "Last Name",
                        value=cur_row.get("last_name") or "",
                        key=f"ed_lname_{selected_edit_id}",
                    )
                    ed_pref = ec3.text_input(
                        "Preferred Name",
                        value=cur_row.get("preferred_name") or "",
                        key=f"ed_pref_{selected_edit_id}",
                    )

                    ec4, ec5, ec6, ec7 = st.columns([1.0, 1.0, 1.1, 1.1])
                    ed_grad = ec4.number_input(
                        "Grad Year",
                        min_value=2020,
                        max_value=2035,
                        value=int(cur_row["grad_year"]) if cur_row.get("grad_year") else 2028,
                        key=f"ed_grad_{selected_edit_id}",
                    )
                    gender_opts = ["", "M", "F", "X"]
                    cur_gender = cur_row.get("gender") or ""
                    ed_gender = ec5.selectbox(
                        "Gender",
                        options=gender_opts,
                        index=gender_opts.index(cur_gender) if cur_gender in gender_opts else 0,
                        key=f"ed_gender_{selected_edit_id}",
                    )
                    ed_elig = ec6.checkbox(
                        "Eligibility Verified",
                        value=bool(cur_row.get("eligibility_verified", False)),
                        key=f"ed_elig_{selected_edit_id}",
                    )
                    status_opts = ["active", "inactive", "ineligible"]
                    ed_status = ec7.selectbox(
                        "Roster Status",
                        options=status_opts,
                        index=0,
                        key=f"ed_status_{selected_edit_id}",
                    )

                    if st.button("Save Swimmer Changes", type="primary", key=f"save_swimmer_edit_{selected_edit_id}"):
                        try:
                            repo.update_athlete(
                                actor_user_id=active_user.id,
                                org_id=selected_org.id,
                                athlete_id=selected_edit_id,
                                first_name=ed_first,
                                last_name=ed_last,
                                grad_year=int(ed_grad),
                                gender=ed_gender or None,
                                preferred_name=ed_pref or None,
                                team_id=active_team.id,
                                season_id=selected_season.id,
                                eligibility_verified=ed_elig,
                                roster_status=ed_status,
                            )
                            st.success(f"Updated {ed_first} {ed_last}.")
                            st.rerun()
                        except Exception as exc:
                            st.error(f"Could not update swimmer: {exc}")

                with st.expander("Bulk Remove Athletes from Roster", expanded=False):
                    st.caption(
                        f"Check **Remove** next to any athletes to remove them from **{active_team.name} ({active_team.code})** "
                        f"for **{selected_season.label}**, or use **Select All** below."
                    )
                    select_all_key = f"bulk_rm_select_all_{active_team.id}_{selected_season.id}"
                    select_all_flag = st.checkbox(
                        "Select All Athletes in Table",
                        value=False,
                        key=select_all_key,
                    )

                    bulk_rm_source = pd.DataFrame(
                        [
                            {
                                "Remove": bool(select_all_flag),
                                "athlete_id": int(r["athlete_id"]),
                                "First Name": r["first_name"],
                                "Last Name": r["last_name"],
                                "Grad Year": r["grad_year"] or "",
                                "Gender": r["gender"] or "",
                            }
                            for r in roster
                        ]
                    )

                    with st.form(key=f"bulk_remove_roster_form_{active_team.id}_{selected_season.id}"):
                        edited_rm_df = st.data_editor(
                            bulk_rm_source,
                            hide_index=True,
                            width="stretch",
                            disabled=["athlete_id", "First Name", "Last Name", "Grad Year", "Gender"],
                            column_config={
                                "Remove": st.column_config.CheckboxColumn("Remove", default=False),
                                "athlete_id": st.column_config.NumberColumn("ID", width="small"),
                            },
                            key=f"bulk_rm_editor_{active_team.id}_{selected_season.id}_{select_all_flag}",
                        )
                        delete_orphans = st.checkbox(
                            "Also delete swimmer profile if not on any other team/season and has no meet entries",
                            value=True,
                        )
                        submitted_bulk_rm = st.form_submit_button(
                            f"Remove Checked Athletes from {active_team.code}",
                            type="primary",
                        )

                    if submitted_bulk_rm:
                        target_ids = [
                            int(row["athlete_id"])
                            for _, row in edited_rm_df.iterrows()
                            if bool(row["Remove"])
                        ]
                        if not target_ids:
                            st.info("Check at least one athlete in the **Remove** column first.")
                        else:
                            removed_roster_rows = 0
                            deleted_athlete_profiles = 0
                            try:
                                with repo.session() as session:
                                    res_del = session.execute(
                                        delete(SeasonRoster).where(
                                            SeasonRoster.team_id == active_team.id,
                                            SeasonRoster.season_id == selected_season.id,
                                            SeasonRoster.athlete_id.in_(target_ids),
                                        )
                                    )
                                    removed_roster_rows = int(res_del.rowcount or len(target_ids))

                                    if delete_orphans:
                                        remaining_rosters = {
                                            aid
                                            for (aid,) in session.execute(
                                                select(SeasonRoster.athlete_id).where(
                                                    SeasonRoster.athlete_id.in_(target_ids)
                                                )
                                            ).all()
                                        }
                                        existing_entries = {
                                            aid
                                            for (aid,) in session.execute(
                                                select(Entry.athlete_id).where(
                                                    Entry.athlete_id.in_(target_ids)
                                                )
                                            ).all()
                                            if aid is not None
                                        }
                                        orphan_ids = [
                                            aid
                                            for aid in target_ids
                                            if aid not in remaining_rosters and aid not in existing_entries
                                        ]
                                        if orphan_ids:
                                            ath_del = session.execute(
                                                delete(Athlete).where(Athlete.id.in_(orphan_ids))
                                            )
                                            deleted_athlete_profiles = int(ath_del.rowcount or len(orphan_ids))

                                    repo.record_audit(
                                        session,
                                        action="roster.bulk_removed",
                                        entity_type="team",
                                        entity_id=active_team.id,
                                        org_id=selected_org.id,
                                        actor_user_id=active_user.id,
                                        details={
                                            "team_id": active_team.id,
                                            "team_code": active_team.code,
                                            "season_id": selected_season.id,
                                            "removed_count": removed_roster_rows,
                                            "deleted_profiles": deleted_athlete_profiles,
                                            "athlete_ids": target_ids,
                                        },
                                    )
                                    session.commit()

                                st.success(
                                    f"Removed {removed_roster_rows} athlete(s) from **{active_team.name} ({active_team.code})**"
                                    + (
                                        f" and cleaned up {deleted_athlete_profiles} unused athlete profile(s)."
                                        if deleted_athlete_profiles
                                        else "."
                                    )
                                )
                                st.rerun()
                            except Exception as exc:
                                st.error(f"Bulk remove failed: {exc}")

    with tab_import:
        st.info(
            f"Importing roster into: **{active_team.name} ({active_team.code})** · "
            f"Season: **{selected_season.label}**"
        )
        st.markdown("Upload a CSV roster (`first_name, last_name, grad_year, gender, eligibility_verified`) or HY-TEK `.sd3` file.")
        source_format = st.radio(
            "Import Format",
            options=["CSV Roster", "HY-TEK SDIF (.sd3)"],
            horizontal=True,
            key=f"import_fmt_{active_team.id}",
        )
        uploaded = st.file_uploader(
            "Select Roster File",
            type=["csv", "sd3", "txt"],
            key=f"roster_uploader_{active_team.id}",
        )

        if uploaded is not None:
            raw_text = uploaded.getvalue().decode("utf-8", errors="replace")
            preview = (
                parse_roster_csv(raw_text)
                if source_format == "CSV Roster"
                else parse_hytek_sdif_roster(raw_text)
            )
            if preview.errors:
                st.warning(f"Found {len(preview.errors)} validation issue(s):")
                for err in preview.errors[:15]:
                    st.write(f"- {err}")

            if preview.valid_rows:
                st.success(
                    f"Validated {len(preview.valid_rows)} athlete row(s) ready for import into "
                    f"**{active_team.name} ({active_team.code})**."
                )
                st.dataframe(
                    [
                        {
                            "row": r.row_number,
                            "first_name": r.first_name,
                            "last_name": r.last_name,
                            "grad_year": r.grad_year,
                            "gender": r.gender,
                            "eligible": r.eligibility_verified,
                        }
                        for r in preview.valid_rows
                    ],
                    width="stretch",
                    hide_index=True,
                )
                if active_user and st.button(
                    f"Commit Roster Import to {active_team.code}",
                    type="primary",
                    key=f"commit_import_{active_team.id}",
                ):
                    try:
                        summary = repo.bulk_import_roster(
                            actor_user_id=active_user.id,
                            org_id=selected_org.id,
                            team_id=active_team.id,
                            season_id=selected_season.id,
                            rows=preview.valid_rows,
                        )
                        st.success(
                            f"Imported into **{active_team.name} ({active_team.code})** — "
                            f"Created: {summary['created_athletes']}, "
                            f"Matched existing: {summary['matched_athletes']}, "
                            f"Added to season: {summary['added_rosters']}, "
                            f"Updated: {summary['updated_rosters']}."
                        )
                        st.rerun()
                    except Exception as exc:
                        st.error(f"Import failed: {exc}")

    with tab_rollover:
        st.subheader("Export Current Roster")
        csv_data = repo.export_roster_csv(active_team.id, selected_season.id)
        st.download_button(
            label=f"Download {active_team.code} {selected_season.label} Roster CSV",
            data=csv_data,
            file_name=f"{active_team.code.lower()}_{selected_season.label}_roster.csv",
            mime="text/csv",
        )

        st.divider()
        st.subheader("Season Rollover")
        with repo.session() as session:
            all_seasons = list(
                session.scalars(
                    select(Season).where(Season.org_id == selected_org.id).order_by(Season.id.desc())
                ).all()
            )
        other_seasons = [s for s in all_seasons if s.id != selected_season.id]
        if not other_seasons:
            st.info("Create a second season in Administration Center to roll over returning athletes.")
        elif active_user:
            target_season = st.selectbox(
                "Target Season",
                options=other_seasons,
                format_func=lambda s: s.label,
            )
            cutoff_year = st.number_input(
                "Skip Graduated Class Year (<=)",
                min_value=2025,
                max_value=2035,
                value=2027,
            )
            if st.button("Promote Returning Athletes"):
                try:
                    res = repo.rollover_season_roster(
                        actor_user_id=active_user.id,
                        org_id=selected_org.id,
                        team_id=active_team.id,
                        source_season_id=selected_season.id,
                        target_season_id=target_season.id,
                        graduating_cutoff_year=int(cutoff_year),
                    )
                    st.success(
                        f"Rollover complete for **{active_team.code}** — Promoted: {res['promoted']}, "
                        f"Graduated skipped: {res['graduated_skipped']}, "
                        f"Already enrolled: {res['already_enrolled']}."
                    )
                except Exception as exc:
                    st.error(f"Rollover failed: {exc}")
