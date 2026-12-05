from __future__ import annotations

from datetime import date
import hashlib
import hmac
import os
import secrets
from typing import Any

from sqlalchemy import func, select
import streamlit as st

from core_logic.deck_sync import DeckOfflineOutbox
from db.repository import (
    ADMIN_ROLES,
    COACH_ROLES,
    MEET_OP_ROLES,
    OFFICIAL_ROLES,
    SwimRepository,
    build_engine,
    create_session_factory,
)
from db.schema import (
    Athlete,
    AuditLog,
    Meet,
    Organization,
    RoleAssignment,
    RoleCode,
    Season,
    SeasonRoster,
    Team,
    User,
)
from views.coach_center import render_coach_center_view
from views.league_center import render_league_center_view
from views.live_center import render_live_center_view
from views.meet_center import render_meet_center_view
from views.officials_center import render_officials_center_view
from views.performance_center import render_performance_center_view
from views.spectator_live import render_spectator_page
from views.team_center import render_team_center_view

NAV_CENTERS: list[tuple[str, str]] = [
    ("Dashboard", "Role-specific overview & quick actions"),
    ("Team Center", "Athletes, rosters, eligibility & team records"),
    ("Meet Center", "Meet setup, entries, seeding, timing, diving & scoring"),
    ("Coach Center", "Practices, lineups & projected meet scoring"),
    ("Performance Center", "Verified times, personal bests & MIAA standards"),
    ("Officials Center", "Rules versions, DQs, verification & sign-off"),
    ("Live Center", "Read-only public meet results & scoreboards"),
    ("League Center", "Multi-team schedules, standings & championships"),
    ("Administration Center", "Organizations, users, roles & audit logs"),
]


def _hash_password(raw_password: str) -> str:
    """Produces a salted PBKDF2-SHA256 password hash string."""
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        raw_password.encode("utf-8"),
        salt.encode("utf-8"),
        100_000,
    ).hex()
    return f"pbkdf2_sha256$100000${salt}${digest}"


def _verify_password(raw_password: str, stored_hash: str | None) -> bool:
    """Verifies a plaintext password against a stored PBKDF2-SHA256 hash."""
    if not stored_hash or not raw_password:
        return False
    parts = stored_hash.split("$")
    if len(parts) == 4 and parts[0] == "pbkdf2_sha256":
        _, iter_str, salt, expected_hex = parts
        try:
            iterations = int(iter_str)
        except ValueError:
            return False
        computed = hashlib.pbkdf2_hmac(
            "sha256",
            raw_password.encode("utf-8"),
            salt.encode("utf-8"),
            iterations,
        ).hex()
        return hmac.compare_digest(computed, expected_hex)
    return hmac.compare_digest(raw_password, stored_hash)


@st.cache_resource
def get_repository() -> SwimRepository:
    db_url = os.environ.get("DATABASE_URL") or "sqlite:///./miaa_swim_platform.db"
    engine = build_engine(db_url)
    repo = SwimRepository(create_session_factory(engine))
    repo.init_schema(engine)
    repo.seed_initial_program()
    return repo


@st.cache_resource
def get_deck_outbox() -> DeckOfflineOutbox:
    outbox_path = os.environ.get("DECK_OUTBOX_DB") or "./deck_local_outbox.db"
    return DeckOfflineOutbox(outbox_path)


def apply_theme() -> None:
    st.markdown(
        """
        <style>
            .main .block-container {
                padding-top: 1.25rem;
                padding-bottom: 2rem;
                max-width: 1280px;
            }
            .swim-banner {
                background: linear-gradient(90deg, #0b2545 0%, #134074 100%);
                color: #ffffff;
                padding: 0.85rem 1.2rem;
                border-radius: 10px;
                margin-bottom: 1rem;
                display: flex;
                justify-content: space-between;
                align-items: center;
            }
            .swim-banner-title {
                font-size: 1.15rem;
                font-weight: 700;
                letter-spacing: 0.03em;
            }
            .swim-banner-meta {
                font-size: 0.88rem;
                opacity: 0.92;
            }
            .status-pill {
                display: inline-block;
                padding: 0.2rem 0.55rem;
                border-radius: 999px;
                font-size: 0.78rem;
                font-weight: 600;
                background-color: #e6f4ea;
                color: #137333;
            }
        </style>
        """,
        unsafe_allow_html=True,
    )


def get_allowed_centers(roles: set[RoleCode]) -> list[str]:
    if roles & ADMIN_ROLES:
        return [name for name, _ in NAV_CENTERS]

    allowed = {"Live Center"}
    if roles:
        allowed.add("Dashboard")
    if roles & COACH_ROLES:
        allowed |= {"Team Center", "Coach Center", "Performance Center", "Meet Center"}
    if roles & MEET_OP_ROLES:
        allowed |= {"Team Center", "Meet Center", "Officials Center", "Performance Center"}
    if roles & OFFICIAL_ROLES:
        allowed |= {"Meet Center", "Officials Center", "Performance Center"}
    if RoleCode.ATHLETE in roles or RoleCode.PARENT in roles:
        allowed |= {"Team Center", "Performance Center"}

    return [name for name, _ in NAV_CENTERS if name in allowed]


def load_context_options(repo: SwimRepository) -> dict[str, Any]:
    with repo.session() as session:
        orgs = session.scalars(select(Organization).where(Organization.is_active.is_(True)).order_by(Organization.name)).all()
        teams = session.scalars(select(Team).where(Team.is_active.is_(True)).order_by(Team.code)).all()
        seasons = session.scalars(select(Season).order_by(Season.label.desc())).all()
        meets = session.scalars(select(Meet).order_by(Meet.meet_date.desc())).all()
        users = session.scalars(select(User).where(User.is_active.is_(True)).order_by(User.id)).all()

        assignments = session.scalars(select(RoleAssignment)).all()
        user_role_map: dict[int, list[RoleCode]] = {u.id: [] for u in users}
        user_assignments_map: dict[int, list[RoleAssignment]] = {u.id: [] for u in users}
        for ra in assignments:
            if ra.user_id in user_role_map:
                user_role_map[ra.user_id].append(ra.role)
                user_assignments_map[ra.user_id].append(ra)

    return {
        "orgs": orgs,
        "teams": teams,
        "seasons": seasons,
        "meets": meets,
        "users": users,
        "user_role_map": user_role_map,
        "user_assignments_map": user_assignments_map,
    }


def render_dashboard(
    repo: SwimRepository,
    *,
    active_user: User | None,
    roles: set[RoleCode],
    selected_team: Team | None,
    selected_season: Season | None,
    selected_meet: Meet | None,
) -> None:
    primary_role = (
        "Platform / Org Admin"
        if (roles & ADMIN_ROLES)
        else "Coach"
        if (roles & COACH_ROLES)
        else "Meet Director / Scorer"
        if (roles & MEET_OP_ROLES)
        else "Official / Referee"
        if (roles & OFFICIAL_ROLES)
        else "Parent / Athlete"
        if (roles & {RoleCode.PARENT, RoleCode.ATHLETE})
        else "Spectator"
    )

    st.markdown(f"## {primary_role} Dashboard")
    if selected_team and selected_season:
        div_text = f" · {selected_team.division_label}" if selected_team.division_label else ""
        st.caption(f"{selected_team.name} ({selected_team.code}){div_text} · Season {selected_season.label}")

    with repo.session() as session:
        roster_count = 0
        if selected_team and selected_season:
            roster_count = session.scalar(
                select(func.count(SeasonRoster.id)).where(
                    SeasonRoster.team_id == selected_team.id,
                    SeasonRoster.season_id == selected_season.id,
                    SeasonRoster.status == "active",
                )
            ) or 0

        upcoming_meets_count = session.scalar(
            select(func.count(Meet.id)).where(Meet.meet_date >= date.today())
        ) or 0
        total_athletes = session.scalar(select(func.count(Athlete.id))) or 0

    c1, c2, c3, c4 = st.columns(4)
    with c1:
        st.metric("Active Roster", roster_count)
    with c2:
        st.metric("Upcoming Meets", upcoming_meets_count)
    with c3:
        st.metric("Tracked Athletes", total_athletes)
    with c4:
        st.metric("Active Season", selected_season.label if selected_season else "—")

    st.divider()
    left_col, right_col = st.columns([1.4, 1])

    with left_col:
        st.subheader("Active Meet & Program Context")
        if selected_meet:
            st.info(
                f"**Active Meet:** {selected_meet.name} ({selected_meet.meet_date}) · "
                f"Course: {selected_meet.course.value} · Lanes: {selected_meet.lane_count} · "
                f"Status: `{selected_meet.status.value}`"
            )
        else:
            st.info("No active meet selected yet.")

    with right_col:
        st.subheader("Quick Actions")
        allowed = get_allowed_centers(roles)
        if "Meet Center" in allowed and st.button("Open Meet Center", width="stretch", type="primary"):
            st.session_state["active_center"] = "Meet Center"
            st.rerun()
        if "Live Center" in allowed and st.button("Open Live Scoreboard", width="stretch"):
            st.session_state["active_center"] = "Live Center"
            st.rerun()
        if "Performance Center" in allowed and st.button("View Times & Standards", width="stretch"):
            st.session_state["active_center"] = "Performance Center"
            st.rerun()
        if active_user:
            st.caption(f"Signed in as `{active_user.display_name}` ({active_user.email})")


def _create_season_record(
    repo: SwimRepository,
    *,
    org_id: int,
    actor_user_id: int | None,
    label: str,
    start_date: date,
    end_date: date,
) -> Season:
    cleaned_label = label.strip()
    if hasattr(repo, "create_season"):
        return repo.create_season(
            actor_user_id=actor_user_id,
            org_id=org_id,
            label=cleaned_label,
            start_date=start_date,
            end_date=end_date,
        )

    with repo.session() as session:
        existing = session.scalar(
            select(Season).where(Season.org_id == org_id, Season.label == cleaned_label)
        )
        if existing is not None:
            return existing

        season_kwargs: dict[str, Any] = {
            "org_id": org_id,
            "label": cleaned_label,
        }
        if hasattr(Season, "start_date"):
            season_kwargs["start_date"] = start_date
        if hasattr(Season, "end_date"):
            season_kwargs["end_date"] = end_date
        if hasattr(Season, "is_active"):
            season_kwargs["is_active"] = True

        new_season = Season(**season_kwargs)
        session.add(new_season)
        session.flush()
        repo.record_audit(
            session,
            action="season.created",
            entity_type="season",
            entity_id=new_season.id,
            org_id=org_id,
            actor_user_id=actor_user_id,
            details={
                "label": cleaned_label,
                "start_date": start_date.isoformat(),
                "end_date": end_date.isoformat(),
            },
        )
        session.commit()
        session.refresh(new_season)
        return new_season


def render_admin_center(
    repo: SwimRepository,
    selected_org: Organization | None,
    active_user: User | None = None,
    selected_season: Season | None = None,
) -> None:
    st.markdown("## Administration Center")
    if not selected_org:
        st.warning("Select an Organization in the top context bar first.")
        return

    with repo.session() as session:
        org_seasons = list(
            session.scalars(
                select(Season)
                .where(Season.org_id == selected_org.id)
                .order_by(Season.label.desc())
            ).all()
        )
        org_teams = list(
            session.scalars(
                select(Team)
                .where(Team.org_id == selected_org.id, Team.is_active.is_(True))
                .order_by(Team.code)
            ).all()
        )
        if not org_teams:
            org_teams = list(
                session.scalars(select(Team).where(Team.is_active.is_(True)).order_by(Team.code)).all()
            )
        all_users = list(session.scalars(select(User).order_by(User.id)).all())
        all_assignments = list(session.scalars(select(RoleAssignment).order_by(RoleAssignment.id)).all())
        logs = list(
            session.scalars(
                select(AuditLog)
                .where(AuditLog.org_id == selected_org.id)
                .order_by(AuditLog.id.desc())
                .limit(35)
            ).all()
        )

    team_by_id = {t.id: t for t in org_teams}
    season_by_id = {s.id: s for s in org_seasons}
    user_by_id = {u.id: u for u in all_users}

    st.subheader("Users & Role Assignments")
    user_table_rows: list[dict[str, Any]] = []
    for u in all_users:
        u_roles = [ra for ra in all_assignments if ra.user_id == u.id]
        role_summaries = []
        for ra in u_roles:
            scope_parts: list[str] = []
            if ra.team_id and ra.team_id in team_by_id:
                scope_parts.append(team_by_id[ra.team_id].code)
            if ra.season_id and ra.season_id in season_by_id:
                scope_parts.append(season_by_id[ra.season_id].label)
            scope_txt = f" ({', '.join(scope_parts)})" if scope_parts else " (Org-wide)"
            role_summaries.append(f"{ra.role.value}{scope_txt}")

        user_table_rows.append(
            {
                "ID": u.id,
                "Display Name": u.display_name,
                "Email": u.email,
                "Active": u.is_active,
                "Assigned Roles": "; ".join(role_summaries) if role_summaries else "—",
            }
        )

    if user_table_rows:
        st.dataframe(user_table_rows, width="stretch", hide_index=True)
    else:
        st.info("No users found.")

    add_user_col, assign_role_col = st.columns(2)

    with add_user_col:
        st.markdown("#### Add New User")
        with st.form("admin_add_user_form"):
            new_u_name = st.text_input("Display Name", placeholder="e.g., Coach Freel")
            new_u_email = st.text_input("Email Address", placeholder="e.g., coach.freel@gardnerswim.org")
            new_u_password = st.text_input(
                "Password",
                type="password",
                placeholder="Set user login password",
            )
            u_c1, u_c2 = st.columns(2)
            new_u_role = u_c1.selectbox(
                "Initial Role",
                options=[r for r in RoleCode],
                format_func=lambda r: r.value,
                index=list(RoleCode).index(RoleCode.HEAD_COACH) if RoleCode.HEAD_COACH in RoleCode else 0,
            )
            new_u_team_id = u_c2.selectbox(
                "Scope to Team (Optional)",
                options=[None] + [t.id for t in org_teams],
                format_func=lambda tid: "All Teams (Org-wide)" if tid is None else f"{team_by_id[tid].code} — {team_by_id[tid].name}",
            )
            new_u_active = st.checkbox("Active Account", value=True)

            if st.form_submit_button("Create User", type="primary"):
                cleaned_email = new_u_email.strip().lower()
                cleaned_name = new_u_name.strip()
                if not cleaned_name or not cleaned_email:
                    st.error("Both Display Name and Email Address are required.")
                elif not new_u_password.strip():
                    st.error("A password is required so the user can sign in.")
                else:
                    try:
                        hashed_pw = _hash_password(new_u_password.strip())
                        with repo.session() as session:
                            existing_u = session.scalar(select(User).where(func.lower(User.email) == cleaned_email))
                            if existing_u is not None:
                                st.error(f"A user with email `{cleaned_email}` already exists.")
                            else:
                                created_u = User(
                                    email=cleaned_email,
                                    display_name=cleaned_name,
                                    password_hash=hashed_pw,
                                    is_active=bool(new_u_active),
                                )
                                session.add(created_u)
                                session.flush()

                                session.add(
                                    RoleAssignment(
                                        user_id=created_u.id,
                                        org_id=selected_org.id,
                                        team_id=new_u_team_id,
                                        season_id=selected_season.id if selected_season else None,
                                        role=new_u_role,
                                    )
                                )
                                repo.record_audit(
                                    session,
                                    action="admin.user_created",
                                    entity_type="user",
                                    entity_id=created_u.id,
                                    org_id=selected_org.id,
                                    actor_user_id=active_user.id if active_user else None,
                                    details={
                                        "email": cleaned_email,
                                        "display_name": cleaned_name,
                                        "role": new_u_role.value,
                                        "team_id": new_u_team_id,
                                    },
                                )
                                session.commit()
                                st.success(f"Created user **{cleaned_name}** (`{cleaned_email}`) with role `{new_u_role.value}`.")
                                st.rerun()
                    except Exception as exc:
                        st.error(f"Could not create user: {exc}")

    with assign_role_col:
        st.markdown("#### Assign Role, Reset Password, or Toggle Status")
        if all_users:
            with st.form("admin_assign_role_form"):
                target_u_id = st.selectbox(
                    "Select User",
                    options=[u.id for u in all_users],
                    format_func=lambda uid: f"{user_by_id[uid].display_name} ({user_by_id[uid].email})",
                )
                r_c1, r_c2 = st.columns(2)
                role_to_add = r_c1.selectbox(
                    "Role to Assign",
                    options=[r for r in RoleCode],
                    format_func=lambda r: r.value,
                )
                team_scope_id = r_c2.selectbox(
                    "Team Scope",
                    options=[None] + [t.id for t in org_teams],
                    format_func=lambda tid: "All Teams (Org-wide)" if tid is None else f"{team_by_id[tid].code} — {team_by_id[tid].name}",
                    key="assign_role_team_scope",
                )
                reset_pw_input = st.text_input(
                    "New Password (Optional — leave blank to keep current)",
                    type="password",
                )
                target_u_obj = user_by_id[target_u_id]
                new_status_active = st.checkbox("User Active", value=bool(target_u_obj.is_active))

                b_c1, b_c2 = st.columns(2)
                add_role_clicked = b_c1.form_submit_button("Add Role Assignment", type="primary")
                save_status_clicked = b_c2.form_submit_button("Save Status / Password")

                if add_role_clicked or save_status_clicked:
                    try:
                        with repo.session() as session:
                            db_u = session.get(User, target_u_id)
                            if db_u is None:
                                st.error("Selected user no longer exists.")
                            else:
                                if save_status_clicked:
                                    db_u.is_active = bool(new_status_active)
                                    if reset_pw_input.strip():
                                        db_u.password_hash = _hash_password(reset_pw_input.strip())
                                    repo.record_audit(
                                        session,
                                        action="admin.user_updated",
                                        entity_type="user",
                                        entity_id=db_u.id,
                                        org_id=selected_org.id,
                                        actor_user_id=active_user.id if active_user else None,
                                        details={
                                            "is_active": bool(new_status_active),
                                            "password_reset": bool(reset_pw_input.strip()),
                                        },
                                    )
                                if add_role_clicked:
                                    dup_ra = session.scalar(
                                        select(RoleAssignment).where(
                                            RoleAssignment.user_id == db_u.id,
                                            RoleAssignment.org_id == selected_org.id,
                                            RoleAssignment.team_id.is_(team_scope_id) if team_scope_id is None else RoleAssignment.team_id == team_scope_id,
                                            RoleAssignment.role == role_to_add,
                                        )
                                    )
                                    if dup_ra is None:
                                        session.add(
                                            RoleAssignment(
                                                user_id=db_u.id,
                                                org_id=selected_org.id,
                                                team_id=team_scope_id,
                                                season_id=selected_season.id if selected_season else None,
                                                role=role_to_add,
                                            )
                                        )
                                        repo.record_audit(
                                            session,
                                            action="admin.role_assigned",
                                            entity_type="user",
                                            entity_id=db_u.id,
                                            org_id=selected_org.id,
                                            actor_user_id=active_user.id if active_user else None,
                                            details={"role": role_to_add.value, "team_id": team_scope_id},
                                        )
                                session.commit()
                                st.success(f"Updated **{db_u.display_name}**.")
                                st.rerun()
                    except Exception as exc:
                        st.error(f"Could not update user/role: {exc}")

        if all_assignments:
            with st.expander("Remove Existing Role Assignment", expanded=False):
                ra_by_id = {ra.id: ra for ra in all_assignments}
                ra_to_remove_id = st.selectbox(
                    "Select Role Assignment to Remove",
                    options=[ra.id for ra in all_assignments],
                    format_func=lambda rid: (
                        f"#{rid} · {user_by_id[ra_by_id[rid].user_id].display_name if ra_by_id[rid].user_id in user_by_id else ra_by_id[rid].user_id} "
                        f"→ {ra_by_id[rid].role.value}"
                        + (
                            f" ({team_by_id[ra_by_id[rid].team_id].code})"
                            if (ra_by_id[rid].team_id and ra_by_id[rid].team_id in team_by_id)
                            else ""
                        )
                    ),
                    key="remove_role_assignment_sel",
                )
                if st.button("Remove Selected Role", key="remove_role_assignment_btn"):
                    with repo.session() as session:
                        db_ra = session.get(RoleAssignment, ra_to_remove_id)
                        if db_ra is not None:
                            removed_uid = db_ra.user_id
                            removed_role = db_ra.role.value
                            session.delete(db_ra)
                            repo.record_audit(
                                session,
                                action="admin.role_removed",
                                entity_type="user",
                                entity_id=removed_uid,
                                org_id=selected_org.id,
                                actor_user_id=active_user.id if active_user else None,
                                details={"assignment_id": ra_to_remove_id, "role": removed_role},
                            )
                            session.commit()
                    st.success("Role assignment removed.")
                    st.rerun()

    st.divider()

    st.subheader(f"Seasons — {selected_org.name}")
    existing_labels = {s.label.strip() for s in org_seasons}

    if org_seasons:
        season_rows = []
        for s in org_seasons:
            s_start = getattr(s, "start_date", None)
            s_end = getattr(s, "end_date", None)
            season_rows.append(
                {
                    "ID": s.id,
                    "Season": s.label,
                    "Start Date": s_start.isoformat() if s_start else "—",
                    "End Date": s_end.isoformat() if s_end else "—",
                }
            )
        st.dataframe(season_rows, width="stretch", hide_index=True)
    else:
        st.info("No seasons configured for this organization yet.")

    batch_col, single_col = st.columns([1.15, 1.85])

    with batch_col:
        st.markdown("#### Quick-Fill Multi-Year Seasons")
        st.caption(
            "One-click setup for **2025-26** through **2031-32** (MIAA winter window: late Nov – Mar 1). "
            "Existing seasons are skipped automatically."
        )
        preset_years = list(range(2025, 2032))
        missing_presets = [
            f"{yr}-{str(yr + 1)[-2:]}"
            for yr in preset_years
            if f"{yr}-{str(yr + 1)[-2:]}" not in existing_labels
        ]
        if st.button(
            f"Create Missing Seasons ({len(missing_presets)} available)",
            type="primary",
            disabled=(len(missing_presets) == 0),
            key="batch_create_seasons_btn",
        ):
            created_labels: list[str] = []
            for yr in preset_years:
                lbl = f"{yr}-{str(yr + 1)[-2:]}"
                if lbl in existing_labels:
                    continue
                _create_season_record(
                    repo,
                    org_id=selected_org.id,
                    actor_user_id=active_user.id if active_user else None,
                    label=lbl,
                    start_date=date(yr, 11, 24),
                    end_date=date(yr + 1, 3, 1),
                )
                created_labels.append(lbl)
            st.success(f"Added {len(created_labels)} season(s): {', '.join(created_labels)}.")
            st.rerun()

    with single_col:
        st.markdown("#### Add Individual Season")
        with st.form("admin_create_single_season_form"):
            sc1, sc2, sc3 = st.columns([1.2, 1.0, 1.0])
            new_label = sc1.text_input("Season Label", placeholder="e.g., 2027-28")
            new_start = sc2.date_input("Start Date", value=date(2027, 11, 29))
            new_end = sc3.date_input("End Date", value=date(2028, 3, 1))
            if st.form_submit_button("Add Season"):
                if not new_label.strip():
                    st.error("Season label is required (for example, `2027-28`).")
                elif new_label.strip() in existing_labels:
                    st.warning(f"Season `{new_label.strip()}` already exists.")
                elif new_end < new_start:
                    st.error("End Date must be on or after Start Date.")
                else:
                    created = _create_season_record(
                        repo,
                        org_id=selected_org.id,
                        actor_user_id=active_user.id if active_user else None,
                        label=new_label.strip(),
                        start_date=new_start,
                        end_date=new_end,
                    )
                    st.session_state["selected_season_id"] = created.id
                    st.success(f"Created season **{created.label}**.")
                    st.rerun()

    st.divider()
    rows = [
        {
            "id": log.id,
            "action": log.action,
            "entity_type": log.entity_type,
            "entity_id": log.entity_id,
            "actor_user_id": log.actor_user_id,
            "created_at": log.created_at.isoformat() if log.created_at else "",
        }
        for log in logs
    ]
    st.subheader("Recent Audit Log")
    if rows:
        st.dataframe(rows, width="stretch", hide_index=True)
    else:
        st.info("No audit records found.")


def main() -> None:
    st.set_page_config(
        page_title="Swim Management Platform",
        page_icon="🏊",
        layout="wide",
        initial_sidebar_state="expanded",
    )
    apply_theme()

    repo = get_repository()
    qp_view = str(st.query_params.get("view", "")).strip().lower()
    if qp_view == "parents":
        qp_meet = str(st.query_params.get("meet") or st.query_params.get("meet_id") or "").strip()
        meet_id = int(qp_meet) if qp_meet.isdigit() else None
        render_spectator_page(repo=repo, meet_id=meet_id)
        st.stop()

    outbox = get_deck_outbox()
    ctx = load_context_options(repo)

    orgs: list[Organization] = ctx["orgs"]
    teams: list[Team] = ctx["teams"]
    seasons: list[Season] = ctx["seasons"]
    meets: list[Meet] = ctx["meets"]
    users: list[User] = ctx["users"]
    user_role_map: dict[int, list[RoleCode]] = ctx["user_role_map"]
    user_assignments_map: dict[int, list[RoleAssignment]] = ctx["user_assignments_map"]

    if "active_center" not in st.session_state:
        st.session_state["active_center"] = "Dashboard"

    # Authentication state (never defaults to an admin account automatically)
    auth_uid = st.session_state.get("authenticated_user_id")
    active_user = next((u for u in users if u.id == auth_uid), None)
    if auth_uid is not None and active_user is None:
        st.session_state["authenticated_user_id"] = None
        active_user = None

    wants_login = str(st.query_params.get("login", "")).strip().lower() in {"1", "true", "yes"}

    # Default unauthenticated visitors straight to the Facility Scoreboard / Lobby Display
    if active_user is None and not wants_login:
        st.markdown(
            """
            <style>
                section[data-testid="stSidebar"] { display: none !important; }
                button[data-testid="collapsedControl"] { display: none !important; }
                .main .block-container {
                    padding-top: 0.75rem !important;
                    max-width: 1280px;
                }
            </style>
            """,
            unsafe_allow_html=True,
        )

        qp_meet = str(st.query_params.get("meet") or st.query_params.get("meet_id") or "").strip()
        if qp_meet.isdigit():
            lobby_meet = next((m for m in meets if m.id == int(qp_meet)), None)
        else:
            today = date.today()
            today_meets = [m for m in meets if m.meet_date == today]
            upcoming = sorted((m for m in meets if m.meet_date > today), key=lambda m: (m.meet_date, m.id))
            past = sorted((m for m in meets if m.meet_date < today), key=lambda m: (m.meet_date, m.id), reverse=True)
            lobby_meet = (
                today_meets[0]
                if today_meets
                else (upcoming[0] if upcoming else (past[0] if past else None))
            )

        _, sign_in_col = st.columns([8.5, 1.5])
        with sign_in_col:
            if st.button("Staff Sign In", key="lobby_staff_signin_btn", width="stretch"):
                st.query_params["login"] = "1"
                st.rerun()

        render_live_center_view(
            repo,
            active_user=None,
            active_roles=set(),
            selected_meet=lobby_meet,
            kiosk_mode=True,
        )
        st.stop()

    with st.sidebar:
        st.markdown("### SWIM MANAGEMENT")
        if active_user is not None:
            st.success(f"Signed in: **{active_user.display_name}**")
            st.caption(active_user.email)
            if st.button("Sign Out", width="stretch", key="sidebar_sign_out_btn"):
                st.session_state["authenticated_user_id"] = None
                st.session_state["active_center"] = "Live Center"
                st.rerun()
        else:
            st.info("Viewing as **Guest Spectator** (Read-Only)")
            with st.expander("Staff / Coach / Parent Sign In", expanded=True):
                with st.form("sidebar_login_form"):
                    login_email = st.text_input("Email", placeholder="you@school.org")
                    login_pw = st.text_input("Password", type="password")
                    if st.form_submit_button("Sign In", type="primary", width="stretch"):
                        cleaned_login_email = login_email.strip().lower()
                        matched_u = next(
                            (u for u in users if u.email.strip().lower() == cleaned_login_email),
                            None,
                        )
                        if matched_u is not None and _verify_password(
                            login_pw, getattr(matched_u, "password_hash", None)
                        ):
                            st.session_state["authenticated_user_id"] = matched_u.id
                            st.session_state["active_center"] = "Dashboard"
                            st.query_params.pop("login", None)
                            st.rerun()
                        else:
                            st.error("Invalid email or password.")

    c_org, c_team, c_season, c_meet = st.columns([1.4, 1.3, 1.0, 1.5])

    selected_org = next((o for o in orgs if o.id == st.session_state.get("selected_org_id")), orgs[0] if orgs else None)
    with c_org:
        if orgs:
            org_choice = st.selectbox(
                "Organization",
                options=orgs,
                index=orgs.index(selected_org) if selected_org in orgs else 0,
                format_func=lambda o: o.name,
                key="top_org_select",
            )
            st.session_state["selected_org_id"] = org_choice.id
            selected_org = org_choice

    org_teams = [t for t in teams if selected_org is None or t.org_id == selected_org.id] or teams

    # Scope visible teams if the signed-in user only has team-scoped assignments
    if active_user is not None:
        u_assigns = user_assignments_map.get(active_user.id, [])
        has_global_org_role = any(ra.team_id is None for ra in u_assigns)
        scoped_tids = {ra.team_id for ra in u_assigns if ra.team_id is not None}
        if not has_global_org_role and scoped_tids:
            scoped_list = [t for t in org_teams if t.id in scoped_tids]
            if scoped_list:
                org_teams = scoped_list

    team_by_id = {t.id: t for t in org_teams}

    pending_tid = st.session_state.pop("pending_top_team_id", None)
    if pending_tid in team_by_id:
        st.session_state["top_team_id_select"] = pending_tid
        st.session_state["selected_team_id"] = pending_tid

    if (
        "top_team_id_select" not in st.session_state
        or st.session_state["top_team_id_select"] not in team_by_id
    ):
        saved_tid = st.session_state.get("selected_team_id")
        st.session_state["top_team_id_select"] = (
            saved_tid if saved_tid in team_by_id else (org_teams[0].id if org_teams else None)
        )

    with c_team:
        if org_teams:
            chosen_tid = st.selectbox(
                "Team",
                options=[t.id for t in org_teams],
                format_func=lambda tid: f"{team_by_id[tid].name} ({team_by_id[tid].code})",
                key="top_team_id_select",
            )
            st.session_state["selected_team_id"] = chosen_tid
            selected_team = team_by_id[chosen_tid]
        else:
            selected_team = None

    org_seasons = [s for s in seasons if selected_org is None or s.org_id == selected_org.id] or seasons
    default_season_obj = next((s for s in org_seasons if s.label == "2026-27"), org_seasons[0] if org_seasons else None)
    selected_season = next(
        (s for s in org_seasons if s.id == st.session_state.get("selected_season_id")),
        default_season_obj,
    )
    with c_season:
        if org_seasons:
            season_choice = st.selectbox(
                "Season",
                options=org_seasons,
                index=org_seasons.index(selected_season) if selected_season in org_seasons else 0,
                format_func=lambda s: s.label,
                key="top_season_select",
            )
            st.session_state["selected_season_id"] = season_choice.id
            selected_season = season_choice

    season_meets = [m for m in meets if selected_season is None or m.season_id == selected_season.id]
    selected_meet = next((m for m in season_meets if m.id == st.session_state.get("selected_meet_id")), season_meets[0] if season_meets else None)
    with c_meet:
        meet_options: list[Meet | None] = [None] + season_meets
        current_idx = meet_options.index(selected_meet) if selected_meet in meet_options else 0
        meet_choice = st.selectbox(
            "Active Meet",
            options=meet_options,
            index=current_idx,
            format_func=lambda m: "None selected" if m is None else f"{m.name} ({m.meet_date})",
            key="top_meet_select",
        )
        st.session_state["selected_meet_id"] = meet_choice.id if meet_choice else None
        selected_meet = meet_choice

    if active_user is not None:
        with repo.session() as session:
            org_roles = repo.get_user_roles(
                session,
                active_user.id,
                org_id=selected_org.id if selected_org else None,
                team_id=None,
                season_id=selected_season.id if selected_season else None,
            )
            team_roles = repo.get_user_roles(
                session,
                active_user.id,
                org_id=selected_org.id if selected_org else None,
                team_id=selected_team.id if selected_team else None,
                season_id=selected_season.id if selected_season else None,
            )
            active_roles = set(org_roles) | set(team_roles) | set(user_role_map.get(active_user.id, []))
    else:
        active_roles = set()

    # Determine whether the signed-in user has write permissions in Team/Performance centers
    can_write_team_data = bool(active_roles & (ADMIN_ROLES | COACH_ROLES | MEET_OP_ROLES))
    writer_user_for_views = active_user if can_write_team_data else None

    allowed_centers = get_allowed_centers(active_roles)
    if st.session_state["active_center"] not in allowed_centers:
        st.session_state["active_center"] = allowed_centers[0]

    with st.sidebar:
        st.markdown("**WORKSPACE**")
        for center_name, _ in NAV_CENTERS:
            if center_name in allowed_centers:
                is_current = st.session_state["active_center"] == center_name
                if st.button(
                    center_name,
                    key=f"nav_{center_name}",
                    width="stretch",
                    type="primary" if is_current else "secondary",
                ):
                    st.session_state["active_center"] = center_name
                    st.rerun()

        if active_user is not None:
            role_labels = ", ".join(sorted(r.value for r in active_roles)) or "spectator"
            st.caption(f"Roles: `{role_labels}`")

    pending_count = len(outbox.list_items(statuses=("PENDING",)))
    sync_pill = f"Queue: {pending_count} pending" if pending_count else "DB & Outbox Ready"

    st.markdown(
        f"""
        <div class="swim-banner">
            <div class="swim-banner-title">{st.session_state["active_center"]}</div>
            <div class="swim-banner-meta">
                {selected_team.code if selected_team else "NO TEAM"} ·
                {selected_season.label if selected_season else "NO SEASON"} ·
                <span class="status-pill">{sync_pill}</span>
            </div>
        </div>
        """,
        unsafe_allow_html=True,
    )

    current_center = st.session_state["active_center"]
    if current_center == "Dashboard":
        render_dashboard(
            repo,
            active_user=active_user,
            roles=active_roles,
            selected_team=selected_team,
            selected_season=selected_season,
            selected_meet=selected_meet,
        )
    elif current_center == "Team Center":
        render_team_center_view(
            repo,
            active_user=writer_user_for_views,
            selected_org=selected_org,
            selected_team=selected_team,
            selected_season=selected_season,
        )
    elif current_center == "Meet Center":
        render_meet_center_view(
            repo,
            outbox=outbox,
            active_user=active_user,
            selected_org=selected_org,
            selected_season=selected_season,
            selected_team=selected_team,
            selected_meet=selected_meet,
        )
    elif current_center == "Coach Center":
        render_coach_center_view(
            repo,
            active_user=writer_user_for_views,
            selected_org=selected_org,
            selected_team=selected_team,
            selected_season=selected_season,
            selected_meet=selected_meet,
        )
    elif current_center == "Performance Center":
        render_performance_center_view(
            repo,
            active_user=writer_user_for_views,
            selected_org=selected_org,
            selected_team=selected_team,
            selected_season=selected_season,
        )
    elif current_center == "Officials Center":
        render_officials_center_view(
            repo,
            active_user=active_user,
            selected_org=selected_org,
            selected_season=selected_season,
            selected_meet=selected_meet,
        )
    elif current_center == "Live Center":
        render_live_center_view(
            repo,
            active_user=active_user,
            active_roles=active_roles,
            selected_meet=selected_meet,
        )
    elif current_center == "League Center":
        render_league_center_view(
            repo,
            active_user=active_user,
            active_roles=active_roles,
            selected_org=selected_org,
            selected_season=selected_season,
        )
    elif current_center == "Administration Center":
        render_admin_center(repo, selected_org, active_user, selected_season)


if __name__ == "__main__":
    main()
