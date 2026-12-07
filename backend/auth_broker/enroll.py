"""
Delegated stake onboarding (#51): persist a leader's captured LCR session as their stake's
credential so the daily sync can keep that stake current.

Reuses the proven client parsing — LcrClient.user_context() for the stake, and
covenant_path_access() for what the session can pull (coverage) — encrypts the session with
envelope encryption (credentials._encrypt_envelope), and stores it via the SECURITY DEFINER
enroll_stake_credential RPC (so the service-role broker writes the RLS-locked tables without
broad grants). The caller guards every call — a failure here must never break login.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path

import requests

from lcr_client.logging_setup import get_logger
from backend.auth_broker import identity_cache

logger = get_logger()
SUPABASE_URL = os.environ.get("SUPABASE_URL", "").rstrip("/")
SERVICE_KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "")


def _client_from_cookies(cookies: list[dict]):
    """Build an LcrClient from captured cookies (no auto-login, no shared state file)."""
    from lcr_client import LcrClient
    from lcr_client.auth import LcrSession
    fd, path = tempfile.mkstemp(suffix=".json")
    os.close(fd)
    p = Path(path)
    p.write_text(json.dumps({"cookies": cookies}), encoding="utf-8")
    try:
        session = LcrSession(storage_state_path=p, auto_login=False)  # loads cookies into memory
    finally:
        p.unlink(missing_ok=True)  # cookies are in-memory now; don't leave the file around
    return LcrClient(session=session)


# The profile-fillable gated columns to fetch + check for emptiness. Selected for building the member
# and for the "any of these is NULL" worklist filter.
_PROFILE_REFRESH_COLUMNS = (
    "baptism_date", "temple_recommend", "patriarchal_blessing", "ministering_assignment",
    "ministering_brothers_sisters", "calling", "aaronic_priesthood", "melchizedek_priesthood",
    "living_ordinance",
)

# Live progress of the per-stake profile-refresh worker, keyed by unit number — the
# GET /auth/profile-refresh/status route reads this so the fill-data sheet can show a progress bar
# and know when to reload members. In-memory is enough: the worker runs on THIS broker process, and
# a lost restart just means the sheet re-checks the missing counts (the durable signal). The final
# outcome is also persisted to sync_diagnostics (kind='profile_refresh') for the ops console.
_REFRESH_PROGRESS: dict[int, dict] = {}
_REFRESH_LOCK = threading.Lock()


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sb_h() -> dict:
    return {"apikey": SERVICE_KEY, "Authorization": f"Bearer {SERVICE_KEY}",
            "Content-Type": "application/json"}


def _profile_worklist(stake_id: str) -> list[dict]:
    """Real members (not investigators — they have no /mlt record) with ANY profile-gated field
    still empty (NULL after the sentinel scrub). Selects everything refresh_profile_fields needs,
    plus field_meta so a fill stamps per-field freshness.

    `person_uuid` must be present: the profile fetch is keyed by it, so a row without one can never
    be filled by any session. Counting those as "members with gaps" made every fill finish below its
    own total and — since the dead-session check keys off filled==0 — could report a perfectly good
    re-authorization as "sign in again" (2026-08-30, Raleigh: 8 of 9 worklist rows had no uuid)."""
    select = ("person_uuid,name,unit_name,birth_date,sex,friends,field_meta,"
              + ",".join(_PROFILE_REFRESH_COLUMNS))
    any_null = "(" + ",".join(f"{c}.is.null" for c in _PROFILE_REFRESH_COLUMNS) + ")"
    mr = requests.get(f"{SUPABASE_URL}/rest/v1/members", headers=_sb_h(),
                      params={"stake_id": f"eq.{stake_id}", "kind": "neq.investigator",
                              "person_uuid": "not.is.null",
                              "or": any_null, "select": select, "limit": "1000"}, timeout=30)
    return mr.json() if mr.status_code == 200 else []


def _stake_id_for_unit_rest(unit_number: int) -> str | None:
    sr = requests.get(f"{SUPABASE_URL}/rest/v1/stakes", headers=_sb_h(),
                      params={"unit_number": f"eq.{unit_number}", "select": "id"}, timeout=30)
    rows = sr.json() if sr.status_code == 200 else []
    return rows[0]["id"] if rows else None


def _is_known_subunit(unit_number: int | None) -> bool:
    """True when `unit_number` is ALREADY recorded in `units` as a WARD/BRANCH of some stake — the
    exact authoritative signal the enroll-RPC guard (migration 0052) uses. A ward leader of an
    already-synced stake trips this even when their calling grants full ward data access
    (`can_pull_all=True`) — which the structural child-units test alone misses, because a BISHOP has
    both full covenant-path access to his ward AND a non-empty child-units list (his ward's
    organizations), so nothing structural distinguished him from a stake president and the enroll RPC
    hit the DB guard with a raw 400 (Bond Park bishop, 2026-07-20). Best-effort: a lookup hiccup
    returns False so the caller falls back to the structural test."""
    if not (unit_number and SUPABASE_URL and SERVICE_KEY):
        return False
    try:
        r = requests.get(f"{SUPABASE_URL}/rest/v1/units", headers=_sb_h(),
                         params={"unit_number": f"eq.{unit_number}",
                                 "unit_type": "in.(WARD,BRANCH)", "select": "unit_number",
                                 "limit": "1"}, timeout=8)
        return r.status_code == 200 and bool(r.json())
    except Exception as exc:  # noqa: BLE001 — never let a lookup hiccup break a login
        logger.warning("subunit lookup skipped (%s)", exc)
        return False


# Markers of the real /mlt member-profile page vs. what a DEAD session serves at 200. LCR renders
# the profile through a React/RSC shell, so we can't require specific member data — but a sign-in
# page, a consent interstitial, or an error shell are all clearly distinguishable, and a genuine
# profile response is substantial. Deliberately permissive about what counts as a profile and strict
# only about what is definitely NOT one: a false "dead" here costs a needless re-auth prompt, while a
# false "alive" is the bug we are fixing (a silent 0-of-N fill).
_NOT_PROFILE_MARKERS = (
    "sign in", "signin", "log in to continue", "password", "okta",
    "session has expired", "session expired", "access denied", "not authorized",
)


def _looks_like_member_profile(page: str | None) -> bool:
    """Does this page body look like LCR's member-profile page (i.e. is the session really live)?

    `get_text` raises only on 4xx/5xx or a redirect to the identity host, so a dead session that
    answers 200 from the LCR host slips through — which is exactly how the on-demand fill ran against
    a dead session and reported "0/8 members updated" as a success (2026-08-26)."""
    body = (page or "").strip()
    if len(body) < 512:                       # an app shell / stub, never a real profile response
        return False
    low = body.lower()
    if any(m in low for m in _NOT_PROFILE_MARKERS):
        return False
    return "member-profile" in low or "mlt" in low or "<!doctype html" in low


def _refresh_profile_async(cookies: list[dict], unit_number: int, source: str = "reauth") -> None:
    """Spawn the profile-refresh worker on a daemon thread so it NEVER delays or fails the login
    response. The just-captured session's cookies stay valid for `/mlt` for the worker's lifetime."""
    with _REFRESH_LOCK:
        cur = _REFRESH_PROGRESS.get(unit_number)
        if cur and cur.get("state") == "running":
            logger.info("profile refresh already running for stake %s — not spawning another",
                        unit_number)
            return
        _REFRESH_PROGRESS[unit_number] = {"state": "running", "source": source, "total": 0,
                                          "done": 0, "filled": 0, "started_at": _now_iso(),
                                          "finished_at": None, "error": None}
    threading.Thread(target=_refresh_profile_worker, args=(cookies, unit_number),
                     kwargs={"source": source},
                     daemon=True, name=f"profilerefresh-{unit_number}").start()


def _refresh_profile_worker(cookies: list[dict], unit_number: int, source: str = "reauth") -> None:
    """Fill EVERY empty profile-sourced field for the stake's members, using the LIVE just-captured
    session (the only one authenticated for `/mlt`) — so one re-authorization catches up everything a
    dead-session daily sync can't (the /mlt 307). Patriarchal is the only genuinely-profile-only field,
    but a member missing from the bulk directory recovers the rest here too. Best-effort: any failure (a
    307 on `/mlt`, a member with no record, a REST hiccup) just leaves that value NULL → the app shows a
    ⚠ and the next re-auth retries. `report.refresh_profile_fields` applies the SAME eligibility gating
    as the sync; the gated merge preserves the filled value through later sentinel syncs (last-good).
    Progress is published to _REFRESH_PROGRESS (the status route) and the outcome to sync_diagnostics
    (kind='profile_refresh') so the fill-data sheet and the ops console can report it."""
    def _prog(**kw) -> None:
        with _REFRESH_LOCK:
            _REFRESH_PROGRESS.setdefault(unit_number, {}).update(kw)

    try:
        from covenant_path import report
        if not (SUPABASE_URL and SERVICE_KEY):
            _prog(state="failed", error="broker not configured", finished_at=_now_iso())
            return
        h = _sb_h()
        stake_id = _stake_id_for_unit_rest(unit_number)
        if not stake_id:
            _prog(state="failed", error="stake not found", finished_at=_now_iso())
            return
        members = _profile_worklist(stake_id)
        if not members:
            logger.info("profile refresh: nothing to fill for stake %s", unit_number)
            _prog(state="done", total=0, done=0, filled=0, finished_at=_now_iso())
            return
        _prog(total=len(members))
        client = _client_from_cookies(cookies)
        filled = 0
        # Why each member ended up unfilled — the difference between "nothing left to read" and "the
        # session is dead" is the difference between a truthful summary and telling a leader who just
        # re-authorized to re-authorize again.
        reasons: dict[str, int] = {}
        for i, row in enumerate(members):
            patch, reason = report.refresh_profile_fields_ex(client, row)
            reasons[reason] = reasons.get(reason, 0) + 1
            if patch:
                # Stamp per-field freshness for what we just fetched, so the ops freshness view and
                # the app's "last updated" reflect the fill (the daily sync stamps its own fields).
                now = _now_iso()
                meta = dict(row.get("field_meta") or {})
                for col in patch:
                    entry = dict(meta.get(col) or {})
                    entry["f"] = entry["t"] = now
                    meta[col] = entry
                pr = requests.patch(f"{SUPABASE_URL}/rest/v1/members",
                                    headers={**h, "Prefer": "return=minimal"},
                                    params={"stake_id": f"eq.{stake_id}",
                                            "person_uuid": f"eq.{row['person_uuid']}"},
                                    json={**patch, "field_meta": meta}, timeout=30)
                if pr.status_code < 300:
                    filled += 1
            _prog(done=i + 1, filled=filled)
        # Ask for a re-auth only on EVIDENCE that the session is the problem. `fetch_failed` (a 307
        # to the login host, a stale action id, a timeout) is that evidence; `not_found` (LCR 404s
        # the person's profile page) and `no_uuid` are permanent facts about the member that no
        # sign-in can change. Keying purely off filled==0 conflated them, so a fill whose whole
        # worklist was unfillable answered "sign in again" to a leader who just had (2026-08-30) —
        # while the original bug it replaced, a genuinely dead session reporting a cheerful
        # "0/8 members updated", stays fixed because fetch_failed still trips this.
        dead_session = reasons.get("fetch_failed", 0) > 0 and filled == 0
        # "Unfillable" is a verdict about THIS run's worklist only: every member's profile
        # 404'd (`not_found`) or has no uuid (`no_uuid`) — permanent facts no sign-in can
        # change. An all-`empty` run (profile fetched fine, nothing new to write) is NOT
        # unfillable: it is a data/permission question, not a dead end, and must never hide
        # the Fill button. (2026-11-08: an Oct 12 run's unfillable verdict was carried to a
        # different, 80-member worklist and the sheet told the leader "nothing left to fill"
        # while 80 patriarchal blessings were still missing.)
        unfillable = bool(members) and filled == 0 and not dead_session and bool(reasons) and \
            all(r in ("not_found", "no_uuid") for r in reasons)
        state = "needs_reauth" if dead_session else "done"
        logger.info("profile refresh: filled fields for %d/%d members with gaps in stake %s -> %s "
                    "(%s)", filled, len(members), unit_number, state,
                    ", ".join(f"{k}={v}" for k, v in sorted(reasons.items())) or "no members")
        _prog(state=state, finished_at=_now_iso(), reasons=reasons, unfillable=unfillable,
              error="session could not reach /mlt" if dead_session else None)
        # Email the provider (once per streak — see _notify_profile_refresh): a needs_reauth
        # outcome is otherwise silent — the daily sync still succeeds on the Member Tools token,
        # so nobody hears about the dead /mlt session until a leader happens to open the sheet.
        # A successful fill after a needs_reauth streak closes the loop the same way.
        # The previous outcome is only read when email is configured (no network in tests/dev).
        _prev_outcome = (_last_profile_refresh_outcome(stake_id)
                         if os.environ.get("RESEND_API_KEY") else None)
        _record_profile_refresh(stake_id, {"source": source, "total": len(members),
                                           "filled": filled, "outcome": state,
                                           "reasons": reasons,
                                           **({"unfillable": True} if unfillable else {})})
        if state == "needs_reauth" and _prev_outcome != "needs_reauth":
            _notify_profile_refresh(stake_id, outcome="needs_reauth", filled=filled,
                                    total=len(members), missing=missing_counts(members))
        elif state == "done" and filled > 0 and _prev_outcome == "needs_reauth":
            _notify_profile_refresh(stake_id, outcome="done", filled=filled,
                                    total=len(members), missing=missing_counts(members))
    except Exception as exc:  # noqa: BLE001 — strictly best-effort; a login must never be affected
        logger.warning("profile refresh worker failed for stake %s: %s", unit_number, exc)
        _prog(state="failed", error=str(exc)[:300], finished_at=_now_iso())


def _record_profile_refresh(stake_id: str, payload: dict) -> None:
    """Durable outcome row for the ops console (kind='profile_refresh'). Best-effort — needs the
    service-role INSERT grant from migration 0057; a 42501 before it's applied is just logged."""
    try:
        r = requests.post(f"{SUPABASE_URL}/rest/v1/sync_diagnostics",
                          headers={**_sb_h(), "Prefer": "return=minimal"},
                          json={"stake_id": stake_id, "kind": "profile_refresh",
                                "payload": payload}, timeout=15)
        if r.status_code >= 300:
            logger.warning("profile refresh: diagnostics row not recorded (%s %s)",
                           r.status_code, r.text[:120])
    except requests.RequestException as exc:
        logger.warning("profile refresh: diagnostics row not recorded: %s", exc)


def _last_profile_refresh_outcome(stake_id: str) -> str | None:
    """Outcome ('done' / 'needs_reauth' / ...) of the most recent durable profile-refresh run,
    from sync_diagnostics — the signal that survives a broker restart, unlike the in-memory
    _REFRESH_PROGRESS. Best-effort: any failure returns None (never block a fill)."""
    try:
        r = requests.get(f"{SUPABASE_URL}/rest/v1/sync_diagnostics", headers=_sb_h(),
                         params={"stake_id": f"eq.{stake_id}", "kind": "eq.profile_refresh",
                                 "select": "payload", "order": "run_at.desc",
                                 "limit": "1"}, timeout=8)
        rows = r.json() if r.status_code == 200 else []
        return (rows[0].get("payload") or {}).get("outcome") if rows else None
    except Exception:  # noqa: BLE001 — durable history is a nicety, not the fill
        return None


def missing_counts(members: list[dict]) -> dict[str, int]:
    """Per-field missing counts for a profile-refresh worklist (same definition as
    profile_refresh_status: a field is missing when it is NULL / empty)."""
    out: dict[str, int] = {}
    for row in members:
        for c in _PROFILE_REFRESH_COLUMNS:
            v = row.get(c)
            if v is None or (isinstance(v, str) and not v):
                out[c] = out.get(c, 0) + 1
    return {c: n for c, n in out.items() if n}


def _notify_profile_refresh(stake_id: str, *, outcome: str, filled: int, total: int,
                            missing: dict[str, int]) -> bool:
    """Email the stake's credential provider about a profile-refresh outcome — once per streak.

    * needs_reauth: the stored Church session can't reach /mlt any more, so the missing profile
      fields (patriarchal blessing above all) can't fill until the provider re-authorizes. This
      is otherwise silent: the daily sync still succeeds on the Member Tools token, so no sync
      failure ever fires the stale-credential email.
    * done (after a needs_reauth streak): the fill worked — close the loop with the counts.

    Best-effort and never raises: email must never break a fill or a login. No RESEND_API_KEY
    (e.g. tests, local dev) → no-op, before any network. The caller dedupes by previous outcome
    so repeated runs in one streak send at most one email."""
    if not os.environ.get("RESEND_API_KEY"):
        return False
    try:
        from backend.auth_broker import admin
        # The EFFECTIVE provider (0068): highest live rank — the re-auth nudge goes to the leader
        # whose session actually drives the sync.
        cred = requests.get(f"{SUPABASE_URL}/rest/v1/stake_credentials", headers=_sb_h(),
                            params={"stake_id": f"eq.{stake_id}",
                                    "select": "principal_email,principal_name,revoked",
                                    "revoked": "is.false",
                                    "order": "access_rank.desc.nullslast,updated_at.desc",
                                    "limit": "1"}, timeout=8).json()
        to = ((cred[0].get("principal_email") or "").strip() if cred else "")
        if not to:
            return False
        stake = requests.get(f"{SUPABASE_URL}/rest/v1/stakes", headers=_sb_h(),
                             params={"id": f"eq.{stake_id}", "select": "name",
                                     "limit": "1"}, timeout=8).json()
        name = (stake[0].get("name") if stake else None) or "your stake"
        from html import escape
        safe = escape(str(name))
        reauth_url = os.environ.get("APP_URL", "https://app.membercovenantpath.org").rstrip("/") + "/reauth"
        if outcome == "needs_reauth":
            missing_list = ", ".join(f"{c} ({n})" for c, n in sorted(missing.items())) or "profile details"
            admin._send_email(
                to,
                f"Covenant Path — re-authorize to fill missing profile details for {safe}",
                (f"<p>The daily sync for <b>{safe}</b> is still working, but the Church session "
                 f"behind it has expired for member-profile reads, so <b>{total} member(s)</b> still "
                 f"have missing profile details that the daily sync can't pull: {escape(missing_list)}.</p>"
                 f'<p style="margin:18px 0"><a href="{escape(reauth_url)}" '
                 f'style="background:#7c5cff;color:#fff;padding:11px 20px;border-radius:8px;'
                 f'text-decoration:none;font-weight:600">Re-authorize &amp; fill</a></p>'
                 f"<p>It takes under a minute — sign in once on the Church page and the fill runs "
                 f"automatically afterwards. (You can also do it in the app → <b>Fill missing data</b> "
                 f"→ <b>Re-authorize &amp; fill</b>.) You'll get this nudge once until the fill "
                 f"succeeds.</p>"))
        else:
            admin._send_email(
                to,
                f"Covenant Path — profile details filled for {safe}",
                (f"<p>Good news — the missing profile details for <b>{safe}</b> are filled: "
                 f"<b>{filled} of {total} members</b> updated on the latest re-authorization.</p>"
                 f"<p>No action needed. The daily sync keeps the rest current.</p>"))
        logger.info("profile refresh %s email sent to provider for stake %s", outcome, stake_id)
        return True
    except Exception as exc:  # noqa: BLE001 — email is a notification, never the fill
        logger.warning("profile refresh email skipped for stake %s: %s", stake_id, exc)
        return False


def profile_refresh_status(unit_number: int, stake_id: str) -> dict:
    """What the fill-data sheet polls: the live worker progress (if any) + the per-field missing
    counts straight from the members table (the durable truth the UI shows and re-checks after a
    fill). `missing` counts REAL members (investigators excluded — they have no /mlt record)."""
    with _REFRESH_LOCK:
        progress = dict(_REFRESH_PROGRESS.get(unit_number) or {})
    members = _profile_worklist(stake_id)
    missing: dict[str, int] = {c: 0 for c in _PROFILE_REFRESH_COLUMNS}
    for row in members:
        for c in _PROFILE_REFRESH_COLUMNS:
            v = row.get(c)
            if v is None or (isinstance(v, str) and not v):
                missing[c] += 1
    last = None
    try:
        r = requests.get(f"{SUPABASE_URL}/rest/v1/sync_diagnostics", headers=_sb_h(),
                         params={"stake_id": f"eq.{stake_id}", "kind": "eq.profile_refresh",
                                 "select": "run_at,payload", "order": "run_at.desc",
                                 "limit": "1"}, timeout=15)
        rows = r.json() if r.status_code == 200 else []
        last = rows[0] if rows else None
    except requests.RequestException:
        pass
    # Durable truth: the in-memory progress above is wiped by a broker restart (Render free tier
    # sleeps), so a needs_reauth outcome recorded in sync_diagnostics must still surface after
    # one — otherwise the sheet opens looking fillable and only a Fill Now click discovers the
    # dead session. Same for unfillable: a run that filled nothing because no member has a
    # readable record stays finished, not broken, across restarts.
    # SCOPED to the same worklist, though: the verdict only covers the members THAT run tried
    # (its `total`). A stale run's verdict must never label a DIFFERENT worklist — e.g. an
    # Oct 12 run over 9 members must not tell today's 80-member worklist "nothing left to
    # fill" (2026-11-08).
    last_payload = (last or {}).get("payload") or {}
    last_outcome = last_payload.get("outcome")
    last_total = last_payload.get("total") or 0
    # needs_reauth is SESSION-scoped (the stored session is dead), so it survives a worklist
    # change. Unfillable is MEMBER-scoped (those members have no readable record), so it only
    # covers the worklist that run actually tried — hence the same_worklist gate below.
    durable_needs_reauth = (not progress) and last_outcome == "needs_reauth"
    same_worklist = last_total > 0 and last_total == len(members)
    durable_unfillable = ((not progress) and same_worklist and (
        last_payload.get("unfillable") is True
        or (last_outcome == "done" and (last_payload.get("filled") or 0) == 0
            and (last_payload.get("reasons") or {}).get("fetch_failed", 0) == 0
            and (last_payload.get("reasons") or {})
            and all(r in ("not_found", "no_uuid")
                    for r in (last_payload.get("reasons") or {})))))
    return {"running": progress.get("state") == "running",
            "progress": progress or None,
            # The last run couldn't reach /mlt -> the client should offer re-auth rather than
            # present a completed-looking "0 of N updated". Durable (last_refresh) so it survives
            # a broker restart, not just the in-memory worker state.
            "needs_reauth": progress.get("state") == "needs_reauth" or durable_needs_reauth,
            # ...but a run that filled nothing because every remaining member has NO readable LCR
            # record is finished, not broken. The sheet says so instead of offering a re-auth that
            # would change nothing.
            "unfillable": progress.get("unfillable") is True or durable_unfillable,
            "reasons": progress.get("reasons") or {},
            "members_with_gaps": len(members),
            "missing": {c: n for c, n in missing.items() if n},
            "last_refresh": last}


def _email_needs_reauth_once(stake_id: str, members: list[dict]) -> None:
    """Email the credential provider about a dead /mlt session, once per streak. The viewer in the
    app sees a needs_reauth answer — but the provider (who must do the re-authorizing) may be a
    different leader, and may never open the sheet. No-op without RESEND_API_KEY, and no-op when
    the last recorded outcome is already needs_reauth (the streak is open; the nudge went out)."""
    if not os.environ.get("RESEND_API_KEY"):
        return
    if _last_profile_refresh_outcome(stake_id) == "needs_reauth":
        return
    _notify_profile_refresh(stake_id, outcome="needs_reauth", filled=0,
                            total=len(members), missing=missing_counts(members))


def _probe_stored_session(unit_number: int, stake_id: str,
                          members: list[dict]) -> tuple[list[dict] | None, str | None]:
    """Liveness probe of the STORED delegated session against /mlt. Returns (cookies, None) when
    the session reaches a real member-profile page, else (None, reason) with reason in
    no_credential / credential_unreadable / session_expired. Shared by the on-demand start and the
    sync's proactive probe — one probe definition, two callers. Loads the EFFECTIVE credential
    (REST — the broker has no psycopg2): highest live rank (0068), so the probe runs on the
    broadest session, never a narrower standby's."""
    r = requests.get(f"{SUPABASE_URL}/rest/v1/stake_credentials", headers=_sb_h(),
                     params={"stake_id": f"eq.{stake_id}", "select": "credential_enc,revoked",
                             "revoked": "is.false",
                             "order": "access_rank.desc.nullslast,updated_at.desc",
                             "limit": "1"}, timeout=30)
    rows = r.json() if r.status_code == 200 else []
    if not rows or rows[0].get("revoked") or not rows[0].get("credential_enc"):
        return None, "no_credential"
    try:
        from backend import credentials
        secret = json.loads(credentials._decrypt_envelope(rows[0]["credential_enc"]).decode("utf-8"))
        cookies = secret.get("cookies") or []
    except Exception as exc:  # noqa: BLE001 — an undecryptable blob = effectively no credential
        logger.warning("profile refresh: stored credential unreadable for stake %s: %s",
                       unit_number, exc)
        return None, "credential_unreadable"
    # Fast liveness probe: GET the first gap member's /mlt profile PAGE. Live session → 200 HTML;
    # dead session → redirect to the identity host (AuthExpiredError) or a 404 on the RSC route
    # (observed in the 2026-07-06 sync logs) — both raise. This is the exact route the worker's
    # profile actions replay, so a passing probe means the fill will actually work (a generic LCR
    # page probe can pass while /mlt still bounces). NOT report.refresh_profile_fields: on a dead
    # session that walks the ~75s action-id auto-discovery before giving up — far too slow for a
    # synchronous POST.
    try:
        client = _client_from_cookies(cookies)
        page = client.session.get_text(
            f"https://lcr.churchofjesuschrist.org/mlt/records/member-profile/{members[0]['person_uuid']}")
    except Exception:  # noqa: BLE001 — any failure = the stored session can't reach /mlt
        return None, "session_expired"
    # `get_text` only raises on 4xx/5xx or a redirect to the IDENTITY host. A dead LCR session can
    # still answer 200 from lcr.churchofjesuschrist.org with a sign-in / empty app shell, which is
    # how this probe passed on a dead session and let the worker grind through every member and fill
    # nothing (2026-08-26). So check the page actually looks like a member profile.
    if not _looks_like_member_profile(page):
        logger.info("profile refresh: /mlt probe returned a non-profile page for stake %s "
                    "(dead session answering 200)", unit_number)
        return None, "session_expired"
    return cookies, None


def probe_profile_session(unit_number: int, stake_id: str) -> dict:
    """Proactive needs-reauth probe for the daily sync (2026-11-08): the sync succeeds on the
    Member Tools token while the stored LCR session is dead, so the profile fill silently stops
    and nobody hears until a leader opens the app. After a healthy sync, the sync asks the broker
    to probe the stored session; when it's dead and members still have profile gaps, email the
    provider once per streak (missing counts + /reauth link) and record the needs_reauth outcome
    so the app banner and the sync's own guard see the same streak. When the session is alive (or
    there is nothing to fill) answer that and send nothing — the fill itself stays on-demand /
    re-auth. Best-effort: never raises."""
    try:
        members = _profile_worklist(stake_id)
        if not members:
            return {"status": "nothing_to_fill", "members_with_gaps": 0}
        if _last_profile_refresh_outcome(stake_id) == "needs_reauth":
            return {"status": "needs_reauth", "reason": "already_notified",
                    "members_with_gaps": len(members)}
        _, reason = _probe_stored_session(unit_number, stake_id, members)
        if reason is not None:
            _email_needs_reauth_once(stake_id, members)
            _record_profile_refresh(stake_id, {"source": "probe", "total": len(members),
                                               "filled": 0, "outcome": "needs_reauth",
                                               "reasons": {"session": reason}})
            return {"status": "needs_reauth", "reason": reason,
                    "members_with_gaps": len(members)}
        return {"status": "alive", "members_with_gaps": len(members)}
    except Exception as exc:  # noqa: BLE001 — a probe must never take down its caller
        logger.warning("profile probe failed for stake %s: %s", unit_number, exc)
        return {"status": "failed", "error": str(exc)[:200]}


def start_profile_refresh(unit_number: int, stake_id: str) -> dict:
    """On-demand fill: try the STORED delegated credential first — if its LCR session can still
    reach `/mlt` (rare: the Okta sid usually dies within days), fill everything right now with no
    user friction. If it can't, answer `needs_reauth` honestly so the client opens the re-auth
    dialog (whose enroll path spawns this same worker off the freshly-captured live session)."""
    with _REFRESH_LOCK:
        cur = _REFRESH_PROGRESS.get(unit_number)
        if cur and cur.get("state") == "running":
            return {"status": "running", "progress": dict(cur)}
    members = _profile_worklist(stake_id)
    if not members:
        return {"status": "nothing_to_fill", "members_with_gaps": 0}

    def _needs(reason: str) -> dict:
        _email_needs_reauth_once(stake_id, members)
        # Record the discovery so the status (and the sync's guard) see the dead session: the
        # client derives its re-auth banner from the status, and a notice with no record behind
        # it can never clear — the sheet latched the Oct 12 notice because no run had recorded
        # the discovery, then kept showing it after the 9:41pm fill completed (2026-11-08). A
        # later successful fill records outcome 'done' and supersedes this row, so the banner
        # clears on its own. (The worker's own needs_reauth outcome is recorded by the worker;
        # this is the on-demand start's equivalent.)
        _record_profile_refresh(stake_id, {"source": "on_demand", "total": len(members),
                                           "filled": 0, "outcome": "needs_reauth",
                                           "reasons": {"session": reason}})
        return {"status": "needs_reauth", "reason": reason,
                "members_with_gaps": len(members)}
    cookies, reason = _probe_stored_session(unit_number, stake_id, members)
    if reason is not None:
        return _needs(reason)
    _refresh_profile_async(cookies, unit_number, source="on_demand")
    return {"status": "started", "members_with_gaps": len(members)}


def _stored_credential_summary(unit_number: int) -> dict | None:
    """The stake's EFFECTIVE credential — coverage + access_rank + provider — or None when there's
    no credential at all (or all are revoked). Effective = HIGHEST access_rank among live rows
    (0068: a stake may hold several enrolled leaders; the sync runs on the broadest one). Drives
    `can_enroll` (offer to SET UP sync) and `can_improve`.

    A STALE-but-present credential is NOT None here — re-authorization is surfaced by the dashboard
    "re-authorize" BANNER (from enrollment_status state='stale'), NOT the "set up sync" prompt, so a
    healthy/enrolled stake never wrongly shows "isn't set up yet".

    BUG FIXED (2026-06-09): PostgREST returns a to-one embedded resource as a JSON OBJECT, not a list.
    `for c in {dict}` iterates the KEYS (strings) → `c.get(...)` raised 'str has no attribute get' → the
    except returned None → can_enroll was True on EVERY login (the long-standing 'always prompted to set
    up sync even though my credential is stored' bug). Normalize the embed to a list."""
    try:
        sb = {"apikey": SERVICE_KEY, "Authorization": f"Bearer {SERVICE_KEY}"}
        r = requests.get(
            f"{SUPABASE_URL}/rest/v1/stakes", headers=sb,
            params={"select": "id,stake_credentials(coverage,access_rank,revoked,"
                              "principal_name,principal_email,updated_at)",
                    "unit_number": f"eq.{unit_number}", "limit": "1"}, timeout=30)
        rows = r.json() if r.status_code == 200 else []
        if not rows:
            return None
        creds = _usable_credentials(rows[0].get("stake_credentials"))
        if not creds:
            return None
        cred = _highest_credential(creds)
        # provider_name/email power the "your stake's sync is already provided by X" message and the
        # revoke-risk warning (R3); coverage/access_rank power the downgrade warning (R4).
        return {"coverage": cred.get("coverage") or {}, "access_rank": cred.get("access_rank"),
                "provider_name": cred.get("principal_name"),
                "provider_email": cred.get("principal_email"),
                "holders": len(creds)}
    except Exception as exc:  # noqa: BLE001
        logger.warning("stored-credential lookup skipped: %s", exc)
        return None


def _usable_credentials(embed) -> list[dict]:
    """The NON-REVOKED credentials from a PostgREST embed that may be a list, a single object
    (to-one relationship), or None. Shared so the dict-vs-list normalization lives in one place."""
    creds = embed if isinstance(embed, list) else ([embed] if isinstance(embed, dict) else [])
    return [c for c in creds if isinstance(c, dict) and not c.get("revoked")]


def _highest_credential(creds: list[dict]) -> dict | None:
    """The EFFECTIVE credential (0068): highest access_rank, freshest winning a tie. A narrower
    standby row never shadows the broadest live one."""
    if not creds:
        return None
    return max(enumerate(creds), key=lambda t: (
        t[1].get("access_rank") if t[1].get("access_rank") is not None else -1,
        t[1].get("updated_at") or "",
        t[0]))[1]


def _first_usable_credential(embed) -> dict | None:
    """Back-compat alias: the highest live credential (was: the first non-revoked row)."""
    return _highest_credential(_usable_credentials(embed))


def _user_context_with_establish(cookies: list[dict]):
    """`user_context()` from captured cookies; if the cookies carry only an Okta session (no LCR SSO
    yet — the cached fast-lane shape), establish LCR and retry once. Returns (ctx, cookies, client)
    with the possibly-refreshed cookie list AND the working client — the eval reuses it for the
    access scrape (the 2026-06-10 regression: this refactor dropped the `client` variable the scrape
    still referenced, so EVERY consented enroll died with NameError). Shared by the full eval and
    the synchronous first-login gate so the establish-retry lives in one place."""
    client = _client_from_cookies(cookies)
    try:
        return client.user_context(), cookies, client
    except Exception:  # noqa: BLE001
        from lcr_client.okta_login import establish_lcr_session, session_from_cookies
        s = session_from_cookies(cookies)
        establish_lcr_session(s)
        cookies = [{"name": c.name, "value": c.value, "domain": c.domain, "path": c.path or "/"}
                   for c in s.cookies]
        client = _client_from_cookies(cookies)
        return client.user_context(), cookies, client


def calling_gate_check(cookies: list[dict], identity: dict, *,
                       request_id: str | None = None, t_start: float | None = None) -> dict | None:
    """SYNCHRONOUS, user_context-only calling gate for a FIRST (uncached) login — so a no-calling
    member is blocked in the login RESPONSE, not after the deferred full eval (which lands ~30s late
    on a cold login and let them in once). Same signal + caching + err-toward-allow rules as the full
    eval's gate, minus the slow access scrape (one LCR call, not dozens).

    Returns {"authorized": False, ...} when the account CLEARLY holds no calling (block); else None —
    the account has a calling, OR the read was undetermined / LCR errored → let the full eval proceed
    (never block a real leader on a slow/down LCR). Caches has_calling so the cheap zero-LCR fast
    block applies on later logins. Best-effort: any failure returns None (allow)."""
    if not (SUPABASE_URL and SERVICE_KEY):
        return None
    import time as _time
    t0 = _time.monotonic()
    try:
        ctx, _, _ = _user_context_with_establish(cookies)
    except Exception as exc:  # noqa: BLE001 — LCR error → allow (the deferred full eval still audits)
        logger.info("first-login calling gate skipped (LCR error → allow): %s", exc)
        return None
    no_calling = _clearly_no_calling(ctx)
    if no_calling and _holds_roles(identity.get("email")):
        # Roles guard: provisioned roles outrank a calling-less parse (LCR shape drift).
        logger.warning("first-login gate: no-calling parse but %s holds roles — not blocking",
                       identity.get("email"))
        no_calling = False
    identity_cache.set_unit(identity.get("login_username") or identity.get("username") or "",
                            identity, ctx.unit_number, ctx.unit_name, has_calling=not no_calling)
    if not no_calling:
        return None  # has a calling → proceed to the (deferred) full eval as usual
    ms = int((_time.monotonic() - (t_start if t_start is not None else t0)) * 1000)
    _audit_login(identity.get("email"), identity.get("name"), ctx, {}, False, None,
                 "blocked", None, request_id=request_id, duration_ms=ms, phase="gate-sync")
    logger.info("first-login calling gate: no calling (unit=%s) — blocking in response", ctx.unit_number)
    return {"stake": ctx.unit_name, "unit_number": ctx.unit_number,
            "authorized": False, "access_rank": None, "complete": None, "missing": [],
            "can_improve": False, "can_enroll": False, "stored": False}


def _clearly_no_calling(ctx) -> bool:
    """True only when LCR POSITIVELY told us this account holds no calling at all: user-context
    succeeded and shows no active position, no positions, and no child units. HAR-verified
    (2026-06-10) against a real no-calling member: activePosition/activePositionEnglish/positions
    are all null, while anyone LCR grants leader access has at least an active position.

    This is the cheap calling gate for the fast paths, which previously returned authorized:true
    for ANY valid Church account once their stake had a credential on file. It runs on the
    user-context response the eval already fetched — zero added LCR calls. Deliberately
    conservative, preserving the err-toward-allow rule that protects real leaders: an LCR
    hiccup/outage raises before this point (login proceeds undetermined), and a leader with ANY
    of the three signals present passes. CP_DISABLE_CALLING_GATE=1 is the ops kill switch if a
    legitimate leader shape we haven't seen ever trips it."""
    if os.environ.get("CP_DISABLE_CALLING_GATE") == "1":
        return False
    return not (getattr(ctx, "active_position", None)
                or getattr(ctx, "positions", None)
                or getattr(ctx, "child_units", None))


def _bind_identity_email(identity: dict) -> None:
    """Stamp this login's VERIFIED email onto the person's calling-provisioned user_roles rows
    (matched by lcr_person_uuid == auth/me churchCMISUUID — probe-verified to be the same uuid).

    This is the missing link that made provisioned leaders (e.g. every high councilor) see an
    EMPTY app: their stake-wide rows exist nightly, but RLS matches by auth_id (never the LCR
    uuid) or by email (NULL since the member-list enrichment endpoint died). One Church login
    binds them forever — afterwards plain Google/OTP sign-ins with the same address match too.

    Runs on EVERY login and is idempotent: re-stamping heals a leader provisioned AFTER their
    first login and follows a verified email change (latest Church login wins). Only rows with
    a lcr_person_uuid are touchable — invite/manual grants (NULL uuid) can't be hit by the
    predicate. Best-effort: never raises, a failure just leaves the binding for the next login."""
    email = (identity.get("email") or "").lower()
    person_uuid = identity.get("cmis_uuid") or ""
    if not (email and person_uuid and SUPABASE_URL and SERVICE_KEY):
        return
    import uuid as _uuid
    try:
        _uuid.UUID(person_uuid)  # sanity: only ever a uuid in the REST predicate
    except ValueError:
        logger.info("identity bind skipped: cmis_uuid not a uuid")
        return
    try:
        r = requests.patch(
            f"{SUPABASE_URL}/rest/v1/user_roles",
            headers={"apikey": SERVICE_KEY, "Authorization": f"Bearer {SERVICE_KEY}",
                     "Content-Type": "application/json", "Prefer": "return=representation"},
            params={"lcr_person_uuid": f"eq.{person_uuid}", "select": "role"},
            json={"email": email}, timeout=8)
        if r.status_code < 300:
            bound = len(r.json()) if r.text else 0
            if bound:
                logger.info("identity bind: verified email stamped onto %d role row(s)", bound)
        else:
            logger.warning("identity bind failed (%s): %s", r.status_code, r.text[:160])
    except Exception as exc:  # noqa: BLE001 — binding must never break a login
        logger.warning("identity bind skipped: %s", exc)


def _role_scope(email) -> str:
    """What this sign-in will ACTUALLY see — their user_roles scope, the way RLS resolves it (by
    email). Flags the two failure modes: 'none' = logged in but sees an empty app (under-visibility,
    e.g. a leader whose role row never got their email); an unexpected stake = over-visibility."""
    if not (email and SUPABASE_URL and SERVICE_KEY):
        return "unknown"
    try:
        from collections import Counter
        r = requests.get(f"{SUPABASE_URL}/rest/v1/user_roles",
                         headers={"apikey": SERVICE_KEY, "Authorization": f"Bearer {SERVICE_KEY}"},
                         params={"email": f"eq.{email.lower()}", "select": "role"}, timeout=15)
        rows = r.json() if r.status_code == 200 else []
        if not rows:
            return "none"
        c = Counter(row.get("role") for row in rows)
        return ", ".join(f"{k}×{v}" for k, v in sorted(c.items()))
    except Exception:  # noqa: BLE001
        return "unknown"


def _holds_roles(email) -> bool:
    """True when the verified email already holds provisioned user_roles — the DB truth
    (nightly-synced from callings, RLS-matched by this email). The calling gate must
    never block such an account: its user-context read can lie when LCR reshapes the
    payload (2026-12-06: a sitting bishop parsed as calling-less and was blocked),
    while a role row cannot exist without a calling behind it."""
    return _role_scope(email) not in ("none", "unknown")


def _audit_login(email, name, ctx, access, authorized, rank, outcome, error=None,
                 request_id=None, duration_ms=None, phase=None) -> None:
    """Best-effort login-audit row (who / stake / callings / access / outcome) for admin debugging
    via the login_audit table (migration 0033, admin-only RLS). NEVER raises — observability must
    never affect the login that just happened."""
    if not (SUPABASE_URL and SERVICE_KEY):
        return
    try:
        auth_str = ("allowed" if authorized is True
                    else "blocked" if authorized is False else "undetermined")
        requests.post(
            f"{SUPABASE_URL}/rest/v1/login_audit",
            headers={"apikey": SERVICE_KEY, "Authorization": f"Bearer {SERVICE_KEY}",
                     "Content-Type": "application/json", "Prefer": "return=minimal"},
            json={"email": ((email or "").lower() or None), "name": name,
                  "stake_unit": getattr(ctx, "unit_number", None),
                  "stake_name": getattr(ctx, "unit_name", None),
                  "callings": [p.get("name") for p in (access.get("runner_positions") or [])],
                  "authorized": auth_str, "access_rank": rank,
                  "can_pull_all": bool(access.get("can_pull_all")),
                  "role_scope": _role_scope(email),
                  "outcome": outcome, "error": error, "request_id": request_id,
                  "duration_ms": duration_ms, "phase": phase},
            timeout=15)
    except Exception as exc:  # noqa: BLE001
        logger.warning("login audit write skipped (non-fatal): %s", exc)


def evaluate_and_maybe_store(cookies: list[dict], identity: dict, store: bool, *,
                             request_id: str | None = None, t_start: float | None = None,
                             membertools_refresh: str | None = None) -> dict:
    """The single login-time entry point. ALWAYS evaluates the captured session's covenant-path
    access — so the no-access gate (N2) and the higher-access "you can improve the sync" offer work
    on every Church login — but STORES the encrypted credential (and kicks off the first sync) ONLY
    when `store` is true, i.e. the leader EXPLICITLY authorized it. Signing in no longer captures a
    credential as a side effect; that now requires deliberate consent. Raises on hard failure (caller
    guards). Returns {stake, unit_number, authorized, access_rank, complete, missing, can_improve,
    stored[, initial_sync]}."""
    if not (SUPABASE_URL and SERVICE_KEY):
        raise RuntimeError("supabase not configured (SUPABASE_URL / SERVICE_ROLE_KEY)")
    import time as _time
    from lcr_client.access import covenant_path_access
    from backend import credentials, onboarding
    from backend.roles import _calling_always_allowed

    t0 = _time.monotonic()

    def _elapsed_ms() -> int:
        """ms since the REQUEST started (t_start from the API handler) — what login_audit records."""
        return int((_time.monotonic() - (t_start if t_start is not None else t0)) * 1000)

    # Bind FIRST (one indexed UPDATE, both lanes): the audit's role_scope below then reports
    # what this login will actually see post-bind, not the pre-bind 'none'.
    _bind_identity_email(identity)

    # ZERO-LCR FAST LANE: a cached-identity repeat login already knows its unit; when that stake has
    # a usable credential on file, authorization needs only this DB check (RLS is the real data
    # gate, same trust as the credential-on-file fast path below). No LcrClient, no user_context —
    # a routine repeat sign-in stops depending on LCR weather entirely.
    # has_calling must be EXPLICITLY true (0044): the cached row carries the last calling-gate
    # outcome; false or null (pre-0044 row) falls through to the LCR-backed path below, which
    # re-runs the gate and refreshes the flag — so a no-calling member can't ride the cache in.
    if (not store and identity.get("cached") and identity.get("unit_number")
            and identity.get("has_calling") is True):
        from types import SimpleNamespace
        active_fast = _stored_credential_summary(identity["unit_number"])
        if active_fast is not None:
            logger.info("login eval: FAST-LANE (cached identity + usable credential) %.2fs",
                        _time.monotonic() - t0)
            ctx_shim = SimpleNamespace(unit_number=identity["unit_number"],
                                       unit_name=identity.get("stake_name"))
            _audit_login(identity.get("email"), identity.get("name"), ctx_shim, {}, True, None,
                         "allowed", None, request_id=request_id,
                         duration_ms=_elapsed_ms(), phase="fast-lane")
            return {"stake": identity.get("stake_name"), "unit_number": identity["unit_number"],
                    "authorized": True, "access_rank": None, "complete": None, "missing": [],
                    "can_improve": False, "can_enroll": False, "stored": False, "fast": True}
        # No usable credential for the cached unit → the full eval below (it establishes LCR itself).

    ctx, cookies, client = _user_context_with_establish(cookies)
    logger.info("login eval: user_context %.1fs (unit=%s)", _time.monotonic() - t0, ctx.unit_number)
    # Record the unit now (this is what makes this user's NEXT login zero-LCR) plus the
    # calling-gate outcome the zero-LCR lane will require.
    no_calling = _clearly_no_calling(ctx)
    if no_calling and _holds_roles(identity.get("email")):
        # Roles guard (2026-12-07 bishop incident): never cache a calling-less verdict —
        # or block — over provisioned roles; the parse, not the leader, is wrong.
        logger.warning("login eval: no-calling parse but %s holds roles — not blocking",
                       identity.get("email"))
        no_calling = False
    identity_cache.set_unit(identity.get("login_username") or identity.get("username") or "",
                            identity, ctx.unit_number, ctx.unit_name,
                            has_calling=not no_calling)

    # CALLING GATE (the "my wife with no calling could sign in" report): user-context positively
    # shows this account holds NO calling → blocked, before any fast path can authorize and before
    # the expensive access scrape. Leaders are untouched: any active position / positions /
    # child_units passes, and an LCR failure raised above (login proceeds undetermined, as ever).
    if no_calling:
        logger.info("login eval: GATE — user-context shows no calling (unit=%s); blocking",
                    ctx.unit_number)
        _audit_login(identity.get("email"), identity.get("name"), ctx, {}, False, None,
                     "blocked", None, request_id=request_id,
                     duration_ms=_elapsed_ms(), phase="gate")
        return {"stake": ctx.unit_name, "unit_number": ctx.unit_number,
                "authorized": False, "access_rank": None, "complete": None, "missing": [],
                "can_improve": False, "can_enroll": False, "stored": False}

    # FAST PATH (the ">1 minute to sign in" fix): the full covenant_path_access scrape below hits
    # dozens of LCR endpoints and routinely took 30-60s+ on every Church login. It only EARNS that
    # cost when its output is used: enrolling (store=True, need coverage/rank) or when the stake has
    # no USABLE credential (need the authorized gate + the can_enroll/can_improve offers). A routine
    # sign-in to an already-synced stake skips it: RLS is the real data gate (a no-role member just
    # sees an empty app), and _revoke_if_ineligible re-verifies callings on every daily sync anyway.
    active_fast = _stored_credential_summary(ctx.unit_number)
    if not store and active_fast is not None:
        logger.info("login eval: FAST path (usable credential on file) %.1fs total", _time.monotonic() - t0)
        _audit_login(identity.get("email"), identity.get("name"), ctx, {}, True, None,
                     "allowed", None, request_id=request_id, duration_ms=_elapsed_ms(), phase="fast")
        return {"stake": ctx.unit_name, "unit_number": ctx.unit_number,
                "authorized": True, "access_rank": None, "complete": None, "missing": [],
                "can_improve": False, "can_enroll": False, "stored": False, "fast": True}

    t1 = _time.monotonic()
    access = covenant_path_access(client)  # best-effort name enrichment is internally guarded
    logger.info("login eval: access scrape %.1fs", _time.monotonic() - t1)
    coverage = onboarding.coverage_of(access)
    rank = onboarding.access_rank(access)

    # N2: does this login's calling grant ANY covenant-path data access? can_pull_all or >=1 granted
    # feature, OR a stake-stewardship calling (the always-allowed safety net mirrors backend/roles.py,
    # so a clerk/high-councilor with an incomplete LCR menu matrix is NOT false-blocked). A member
    # with no such calling is told at login they can't use the app (authorized:False blocks the client
    # pre-session). We deliberately err toward allowing (only block on a clear "no access").
    positions = access.get("runner_positions") or []
    has_access = (bool(access.get("can_pull_all")) or rank > 0
                  or any(_calling_always_allowed(p.get("name")) for p in positions))
    # Err toward allowing — N2 is a UX nicety; RLS is the real data gate, so a leader we let through
    # with no roles just sees an EMPTY app, never anyone else's data. Only block on a CLEAR no-access:
    # we positively read the runner's callings and none grant access. An EMPTY positions probe (LCR
    # user-context hiccup / unexpected shape) is NOT a clear no-access → return None so the client lets
    # them through, instead of false-blocking a legitimate leader (e.g. a stake president whose
    # positions didn't resolve). This was hard-blocking real stake presidents.
    authorized = True if has_access else (False if positions else None)

    # WARD-LEVEL GATE — the Green Level Ward incident (2026-06-13), reinforced for the Bond Park
    # bishop (2026-07-20). ONLY a STAKE leader enrolls (gives sync access); a ward leader is a pure
    # CONSUMER — they view their unit via their provisioned ward_leader RLS role and never set up sync
    # (user directive 2026-07-20). Enrollment is whole-stake: a ward leader's Member Tools org root is
    # the PARENT stake, so if they enrolled the daily sync would overwrite the whole stake with that
    # one ward and reconcile every other ward away (Raleigh 93 -> 7). THREE signals mark a sub-unit
    # session (any one is sufficient):
    #   (1) AUTHORITATIVE — the unit is already known in `units` as a WARD/BRANCH (the same check the
    #       enroll-RPC guard makes). Catches a BISHOP of an already-synced stake: his calling grants
    #       FULL ward data (can_pull_all=True) AND his user-context lists child organizations, so no
    #       structural signal alone distinguished him from a stake president and he hit the DB guard
    #       with a raw 400 ("enroll RPC failed").
    #   (2) ORG-ONLY CHILDREN — the context HAS children but NONE are wards/branches. A STAKE's
    #       children ARE its wards; a ward's children are its organizations (EQ/RS/Primary/classes).
    #       So "has children, none of them wards" is unambiguously a ward context — catching a bishop
    #       even for a stake we've NEVER synced (no `units` rows yet), who would otherwise create a
    #       phantom stake. Such a ward leader is told to ask their stake leader to set up sync.
    #   (3) CHILDLESS + NO FULL ACCESS — a Ward Mission Leader (no children, partial access) of a
    #       not-yet-synced stake; can_pull_all is the safety valve so a stake leader whose
    #       user-context momentarily degraded (childless but full access) is never mis-blocked.
    # (FIX A in backend/sync.py + the enroll-RPC sub-unit guard are the deeper backstops.)
    known_subunit = _is_known_subunit(getattr(ctx, "unit_number", None))
    child_units = getattr(ctx, "child_units", None) or []
    has_ward_children = any((getattr(u, "type", None) or "").upper() in ("WARD", "BRANCH")
                            for u in child_units)
    is_ward_context = bool(child_units) and not has_ward_children  # org-only children → a ward
    is_sub_unit = bool(getattr(ctx, "unit_number", None)) and (
        known_subunit or is_ward_context
        or (not child_units and not bool(access.get("can_pull_all"))))

    # Higher-access transfer offer: when the stake ALREADY has a credential that's insufficient
    # (incomplete or lower access) and THIS session would strictly improve it, tell the client so it
    # can offer this leader to take over the sync. (The enroll RPC enforces the same rule on write,
    # so authorizing actually replaces the weaker credential.)
    active = _stored_credential_summary(ctx.unit_number)
    can_improve = bool(authorized and active is not None and not is_sub_unit
                       and onboarding.should_take_over(active, access))
    # can_enroll: this authorized, STAKE-level leader could set up sync for a stake that has NO usable
    # credential yet (none stored, or the only one is revoked → _stored_credential_summary returns
    # None). The client uses this to OFFER enrollment AFTER login (consent moved off the login form,
    # #8) — never shown when the stake already has a sufficient credential, and never to a ward leader.
    can_enroll = bool(authorized and active is None and not is_sub_unit)

    # Warnings the client surfaces in Sync settings (R3 revoke-risk / R4 downgrade), computed once here
    # so web + native render the same copy. existing_* describe the credential currently keeping the
    # stake synced; would_downgrade is true when THIS session is strictly weaker than it (lower rank,
    # or incomplete-vs-complete) — re-authorizing with it would reduce coverage, so the UI warns first.
    existing_complete = bool((active or {}).get("coverage", {}).get("complete")) if active else False
    existing_rank = (active or {}).get("access_rank") if active else None
    would_downgrade = bool(active is not None and not can_improve
                           and (rank < (existing_rank or 0)
                                or (existing_complete and not coverage["complete"])))

    base = {"stake": ctx.unit_name, "unit_number": ctx.unit_number,
            "authorized": authorized, "access_rank": rank,
            "complete": coverage["complete"], "missing": coverage["missing"],
            "can_improve": can_improve, "can_enroll": can_enroll, "stored": False,
            # Ward-leader signal + the existing-credential warnings (see comments above).
            "ward_scoped": is_sub_unit,
            "existing_provider": (active or {}).get("provider_name") if active else None,
            "existing_complete": existing_complete,
            "would_downgrade": would_downgrade}

    def _audit(outcome: str, error: str | None = None) -> None:
        _audit_login(identity.get("email"), identity.get("name"), ctx, access, authorized, rank,
                     outcome, error, request_id=request_id, duration_ms=_elapsed_ms(), phase="full")

    if authorized is not True:
        reason = ("clearly lacks covenant-path access" if authorized is False
                  else "access UNDETERMINED (no positions read) — allowing through")
        logger.info("login %s (rank=%s unit=%s callings=%s); not enrolling",
                    reason, rank, ctx.unit_number, [p.get("name") for p in positions])
        _audit("blocked" if authorized is False else "undetermined")
        # 2026-11-08 re-auth incident: a CONSENTED enroll (store=True) that stores nothing must
        # ALWAYS say why — the dialog shows a bare "could not be set up" when `error` is absent,
        # and the leader can't tell a transient LCR hiccup from a real access problem. (A plain
        # login needs no error: nothing was supposed to be stored.)
        if store:
            base["error"] = (
                "This Church account doesn't have access to covenant-path data, so the daily "
                "sync couldn't be set up."
                if authorized is False else
                "LCR didn't return any callings for this sign-in, so we couldn't tell what the "
                "daily sync may access. Your sign-in worked — please try again in a few minutes.")
        return base
    if not store:
        logger.info("authorized login for %s (%s) without sync consent — not storing credential",
                    ctx.unit_name, ctx.unit_number)
        _audit("allowed")
        return base

    # WARD-LEVEL REFUSAL (defense in depth behind can_enroll=False above): never store a ward/branch
    # leader's session as a stake credential, even if a client asked to. Doing so created the phantom
    # "Green Level Ward" stake and let one ward overwrite the whole stake's roster. The ward's leader
    # already sees their unit via their provisioned ward_leader RLS role — no credential needed.
    if is_sub_unit:
        logger.warning("REFUSING to store a ward/branch-level credential for %s (%s): enrollment is a "
                       "stake concept; this leader sees their unit via their ward_leader role",
                       ctx.unit_name, ctx.unit_number)
        base["enroll_blocked"] = "ward_scoped"
        # Tailor the message to whether the STAKE is already synced. If the ward is known in `units`
        # (known_subunit), the stake syncs today → the leader already has ward data to view. If not,
        # the stake isn't set up yet → point them to a stake leader (user directive 2026-07-20).
        base["enroll_block_reason"] = (
            "Daily sync is set up per stake, by a stake-level leader. Your access covers your own "
            "unit, which you can already view here — there's nothing to set up."
            if known_subunit else
            "Daily sync is set up by a stake-level leader, and your stake isn't set up yet. Please ask "
            "your stake president or a stake clerk to sign in and enable it for the stake.")
        # 'enroll_blocked', NOT 'blocked': this leader SIGNED IN FINE (authorized above) and sees their
        # unit via their ward_leader role — only the sync SETUP was refused. Auditing it as 'blocked'
        # made the admin console report a healthy ward-leader login as a denied one (Reed Hunsaker,
        # Elders Quorum President, Seabrook Branch (Spanish), 2026-08-05).
        _audit("enroll_blocked", error="ward-scoped session cannot enroll a stake")
        return base

    # Explicit consent → store the credential. The RPC keeps "most-elevated-wins-if-incomplete".
    role_ids = sorted({p["id"] for p in positions if isinstance(p.get("id"), int)})
    blob = credentials._encrypt_envelope(
        json.dumps({"cookies": cookies, "refresh_token": identity.get("refresh_token")}).encode("utf-8"))
    r = requests.post(
        f"{SUPABASE_URL}/rest/v1/rpc/enroll_stake_credential",
        headers={"apikey": SERVICE_KEY, "Authorization": f"Bearer {SERVICE_KEY}",
                 "Content-Type": "application/json"},
        json={
            "p_unit_number": ctx.unit_number,
            "p_stake_name": ctx.unit_name,
            "p_principal_name": identity.get("name") or identity.get("email"),
            "p_principal_email": (identity.get("email") or "").lower(),
            "p_granting_role_ids": role_ids,
            "p_credential_enc": blob,
            "p_coverage": coverage,
            "p_access_rank": rank,
            "p_expires_at": None,
            # cadence visibility: a credential WITH a refresh token self-renews (re-auth rare);
            # without one it dies with its Okta session (~days). The blob is encrypted, so record
            # the boolean at enroll time.
            "p_has_refresh_token": bool(identity.get("refresh_token")),
        },
        timeout=60)
    if r.status_code >= 300:
        raise RuntimeError(f"enroll RPC failed ({r.status_code}): {r.text[:160]}")
    # HIGHEST-WINS (migration 0068): the RPC stores EVERY enrollment under its own email — it never
    # refuses a narrower one. Re-read the EFFECTIVE holder: if it is NOT us, a broader leader still
    # provides the sync and our credential is kept as a standby (it becomes effective automatically
    # if theirs is revoked or lapses). Report that honestly — the client shows "stored as a backup;
    # sync keeps running on X" instead of the old "no change is needed" dead-end, which refused the
    # provider's own re-auth outright (2026-11-08: ILYA's fresh session scraped a lower rank than his
    # stored credential and nothing was stored at all). A LOWER-access leader still never appears to
    # have taken over a higher one's credential — and must not trigger a kickoff sync (below).
    post = _stored_credential_summary(ctx.unit_number)
    stored_email = ((post or {}).get("provider_email") or "").lower()
    my_email = (identity.get("email") or "").lower()
    is_effective = bool(stored_email and stored_email == my_email)
    base["effective_provider"] = (post or {}).get("provider_name")
    base["is_effective"] = is_effective
    base["stored_as_backup"] = bool(post is not None and not is_effective)
    if post is not None and not is_effective:
        logger.info("enroll: stored %s (rank %s) as a BACKUP for stake %s — sync stays with %s "
                    "(rank %s)", identity.get("email"), rank, ctx.unit_number,
                    (post or {}).get("provider_name"), (post or {}).get("access_rank"))
    logger.info("enrolled stake %s (%s): coverage_complete=%s rank=%s",
                ctx.unit_name, ctx.unit_number, coverage["complete"], rank)
    # The Member Tools 45-day token is minted by the credential-capture login flow (web_session.py) —
    # one MFA yields the LCR session AND a mintable Okta session. Persist it alongside the credential
    # so the daily sync renews the /api/v5/sync bearer with NO Okta session for 45 days. Best-effort:
    # a missing token (e.g. the leader has never used Member Tools) doesn't fail the enroll.
    if membertools_refresh:
        try:
            persist_membertools_refresh_rest(ctx.unit_number, membertools_refresh,
                                             identity.get("email"))
            logger.info("enroll: stored Member Tools 45-day token for stake %s (len=%d) — daily sync "
                        "is now self-renewing for ~45 days", ctx.unit_number, len(membertools_refresh))
        except Exception as exc:  # noqa: BLE001
            # The token MINTED but didn't PERSIST → the daily sync won't find it → silent sync failure.
            # ERROR, not warning: this is exactly the kind of capture gap we must catch immediately.
            logger.error("enroll: Member Tools token MINTED but FAILED TO PERSIST for stake %s — the "
                         "daily sync will NOT find it and will report needs-reauth. Fix the persist "
                         "path (Supabase REST PATCH of stake_credentials.membertools_refresh_enc) and "
                         "have the leader re-authorize. Cause: %r", ctx.unit_number, exc)
    else:
        # No token came back from the capture flow. For the /auth/web/* lane this is abnormal (it should
        # always mint) — the broker's web_session._finish already logged the mint failure with its cause.
        # Record the consequence at the enroll layer too so the stake's state is unambiguous.
        logger.error("enroll: stored a credential for stake %s WITHOUT a Member Tools 45-day token — "
                     "the daily sync will report needs-reauth until a successful re-authorization mints "
                     "one. (A token-less capture means the login session couldn't SSO to Member Tools; "
                     "see the broker's '[web …] Member Tools mint FAILED' line for the exact cause.)",
                     ctx.unit_number)
    initial_sync = _kickoff_initial_sync(ctx.unit_number)
    base["stored"] = True
    base["initial_sync"] = initial_sync
    # Catch up EVERY empty profile-sourced field off the session we JUST captured — the only one
    # authenticated for `/mlt`. The daily sync's aged delegated credential gets a 307→login on `/mlt`
    # (the Okta `sid` dies even though appSession lingers), so the per-member profile fields (patriarchal
    # is the only genuinely-profile-only one, but anything a member missed in the bulk directory too) can
    # ONLY refresh at re-auth. Background, best-effort; never blocks or fails the login. Gated on this
    # calling being able to read member profiles.
    if "menu.view.member.profiles" in (coverage.get("features") or []):
        _refresh_profile_async(cookies, ctx.unit_number)
    # Only email the "daily sync enabled" confirmation when this enroll ESTABLISHES sync that wasn't
    # there before (no usable credential, or the prior one was revoked → active is None). A redundant
    # re-auth of an existing/stale credential is silent — the in-app toast already confirms it. This
    # stopped the 3-emails-in-40-min spam when an OTP enroll kept failing to sync and the leader
    # re-authorized over and over (Ken Packer + the secretary, 2026-06-12).
    if active is None:
        _notify_enrolled(identity, ctx, coverage, initial_sync)
    else:
        logger.info("enroll: re-authorization of an existing credential for stake %s — "
                    "skipping the (redundant) confirmation email", ctx.unit_number)
    _audit("enrolled")
    return base


def persist_membertools_refresh_rest(unit_number: int, refresh_token: str,
                                     principal_email: str | None = None) -> None:
    """Persist the Member Tools refresh token via Supabase REST (the broker has no psycopg2):
    resolve the stake id, then PATCH stake_credentials with the Fernet-encrypted token. Mirrors the
    psycopg2 path in backend.credentials.save_membertools_refresh (same envelope + column). Called by
    the credential-capture flow (web_session.py) right after a one-MFA login mints the 45-day token.

    The token is minted off THIS leader's session, so it lands on THIS leader's row (0068) — never
    on the effective provider's row. The daily sync reads the token off the effective row; a standby
    holder's token simply waits on their row until they become effective (e.g. the top credential
    is revoked), when the sync picks it up with no re-enroll."""
    from backend import credentials
    h = {"apikey": SERVICE_KEY, "Authorization": f"Bearer {SERVICE_KEY}", "Content-Type": "application/json"}
    s = requests.get(f"{SUPABASE_URL}/rest/v1/stakes",
                     headers=h, params={"unit_number": f"eq.{unit_number}", "select": "id"}, timeout=30)
    rows = s.json() if s.status_code == 200 else []
    if not rows:
        logger.warning("enroll: no stake row for unit %s — Member Tools token not persisted", unit_number)
        return
    stake_id = rows[0]["id"]
    blob = credentials._encrypt_envelope(
        json.dumps({"refresh_token": refresh_token}).encode("utf-8"))
    from datetime import datetime, timezone
    r = requests.patch(
        f"{SUPABASE_URL}/rest/v1/stake_credentials",
        headers={**h, "Prefer": "return=minimal"},
        params={"stake_id": f"eq.{stake_id}",
                "principal_email": f"eq.{(principal_email or '').lower()}"},
        # A fresh bootstrap mint legitimately starts a new 45-day clock; the daily-sync refresh path
        # preserves this anchor across renewals (it never re-mints unless the token actually expires).
        json={"membertools_refresh_enc": blob,
              "membertools_minted_at": datetime.now(timezone.utc).isoformat()}, timeout=30)
    if r.status_code >= 300:
        raise RuntimeError(f"Member Tools token PATCH failed ({r.status_code}): {r.text[:160]}")
    # Verify-after-persist (#0 fix F4): a PATCH that matches NO row (RLS, or the stake_id raced away)
    # returns 200 with an empty body — the write silently vanished and the daily sync would later
    # report needs-reauth for a stake we *thought* we'd armed. Read the column back and fail loudly if
    # it's still empty, so the caller's ERROR path fires immediately instead of days later.
    chk = requests.get(
        f"{SUPABASE_URL}/rest/v1/stake_credentials", headers=h,
        params={"stake_id": f"eq.{stake_id}",
                "principal_email": f"eq.{(principal_email or '').lower()}",
                "select": "membertools_refresh_enc"}, timeout=30)
    saved = chk.json() if chk.status_code == 200 else []
    if not saved or not (saved[0] or {}).get("membertools_refresh_enc"):
        raise RuntimeError(
            f"Member Tools token PATCH verified empty for stake {stake_id} (no row updated — RLS or "
            f"missing credential row); the daily sync would report needs-reauth")


def persist(cookies: list[dict], identity: dict) -> dict:
    """Back-compat shim: enroll WITH consent (always stores). Prefer evaluate_and_maybe_store."""
    return evaluate_and_maybe_store(cookies, identity, store=True)


# --- background identity refresh (ADR-009 amendment: B) ----------------------------------------

# Per-username throttle: a login burst (autofill retries, back-to-back e2e runs) triggers ONE
# refresh, not one per login. In-process state is fine — the broker is a single instance, and a
# restart just means one extra refresh.
_REFRESH_TTL_S = 600.0
_REFRESH_AT: dict[str, float] = {}


def _refresh_due(username: str) -> bool:
    """Consume the per-username refresh slot (True = caller should refresh now)."""
    import time as _time
    now = _time.monotonic()
    if len(_REFRESH_AT) > 256:  # opportunistic prune — the map must not grow unbounded
        cutoff = now - _REFRESH_TTL_S
        for k in [k for k, v in _REFRESH_AT.items() if v < cutoff]:
            _REFRESH_AT.pop(k, None)
    last = _REFRESH_AT.get(username)
    if last is not None and now - last < _REFRESH_TTL_S:
        return False
    _REFRESH_AT[username] = now
    return True


def refresh_cached_identity(cookies: list[dict], login_username: str) -> None:
    """Background refresh of a cached-lane login's church_identities row — email/name (the
    changed-email case) AND unit/stake (the moved-stakes case, which the old stale-only refresher
    missed: unit comes from user_context, not /api/auth/me). Runs AFTER the login has already
    answered, on the broker's dedicated refresh pool; throttled per username; never raises."""
    from backend import observability as obs
    key = (login_username or "").strip().lower()
    if not key or not _refresh_due(key):
        return
    import time as _time
    t0 = _time.monotonic()
    try:
        from backend.auth_broker import okta_flow
        from lcr_client.okta_login import session_from_cookies
        s = session_from_cookies(cookies)
        ident = okta_flow._identity(s, "bg-refresh")  # establishes LCR + reads /api/auth/me
        ident["login_username"] = login_username
        ctx = _client_from_cookies(okta_flow.serialize_cookies(s)).user_context()
        # Refresh the calling-gate flag too: a released leader stops riding the zero-LCR lane by
        # their next login; a newly-called leader heals the other way. Roles guard: never
        # cache calling-less over provisioned roles (a parse lie would re-poison the flag).
        has_calling = not _clearly_no_calling(ctx)
        if not has_calling and _holds_roles(ident.get("email")):
            has_calling = True
        identity_cache.put(login_username or ident.get("username") or "", ident,
                           unit_number=ctx.unit_number, stake_name=ctx.unit_name,
                           has_calling=has_calling)
        obs.event("identity.refresh", status="ok",
                  duration_ms=round((_time.monotonic() - t0) * 1000, 1))
        logger.info("identity cache refreshed for login=%s (%.1fs, unit=%s)",
                    key, _time.monotonic() - t0, ctx.unit_number)
    except Exception as exc:  # noqa: BLE001 — must never matter to the login that spawned it
        obs.event("identity.refresh", status="error", message=str(exc)[:200])
        logger.info("identity cache refresh skipped: %s", exc)


def _notify_enrolled(identity: dict, ctx, coverage: dict, initial_sync: bool) -> None:
    """Email the leader confirming their stake's daily sync is now set up (the "then notify them"
    step). Best-effort — a notification problem must never affect the enrollment that just succeeded."""
    email = (identity.get("email") or "").strip()
    if not email:
        return
    try:
        from backend.auth_broker import admin
        from html import escape  # BACKEND-02: name/unit come from LCR — escape before the HTML body
        name = escape(identity.get("name") or "there")
        unit_name = escape(ctx.unit_name or "your unit")
        cov_line = ("Your access can pull the full covenant-path dataset."
                    if coverage.get("complete")
                    else "Some fields need a leader with broader access — the app shows who to ask, "
                         "and a leader with more access can take over the sync.")
        sync_line = ("The first sync is running now — your stake's data will appear in a few minutes."
                     if initial_sync else "Your stake will refresh on the daily schedule.")
        html = (f"<p>Hi {name},</p>"
                f"<p>You authorized <b>Covenant Path</b> to keep <b>{unit_name}</b> synced daily "
                f"using your Church (LCR) session. It is encrypted server-side — your password is "
                f"never stored — and you can pause or revoke it anytime in the app under "
                f"<b>Settings → Sync settings</b>.</p>"
                f"<p>{cov_line} {sync_line}</p>")
        admin._send_email(email, f"Covenant Path — daily sync enabled for {ctx.unit_name}", html)
        logger.info("sent enroll confirmation to %s", email)
    except Exception as exc:  # noqa: BLE001
        logger.warning("enroll notification skipped (non-fatal): %s", exc)


def _kickoff_initial_sync(unit_number: int) -> bool:
    """For a brand-new stake (no data scraped yet), mark it 'running' and dispatch the
    daily-sync workflow so the leader doesn't wait for the next scheduled run. The app then
    shows the "setting up your stake" syncing state until the run lands. Best-effort: if
    GitHub isn't configured or the stake already has data, this is a no-op."""
    from datetime import datetime, timezone
    try:
        from backend.auth_broker import admin
        if not admin.github_configured():
            return False
        sb = {"apikey": SERVICE_KEY, "Authorization": f"Bearer {SERVICE_KEY}"}
        r = requests.get(f"{SUPABASE_URL}/rest/v1/stakes", headers=sb,
                         params={"select": "id", "unit_number": f"eq.{unit_number}", "limit": "1"},
                         timeout=30)
        rows = r.json() if r.status_code == 200 else []
        if not rows:
            return False
        stake_id = rows[0]["id"]
        if (admin._count_where("members", {"stake_id": f"eq.{stake_id}"}) or 0) > 0:
            return False  # already has data — the daily run keeps it fresh
        requests.patch(f"{SUPABASE_URL}/rest/v1/stakes",
                       headers={**sb, "Content-Type": "application/json", "Prefer": "return=minimal"},
                       params={"id": f"eq.{stake_id}"},
                       json={"sync_state": "running",
                             "sync_started_at": datetime.now(timezone.utc).isoformat()},
                       timeout=30)
        # PER-STAKE: scope the kickoff to THIS stake only (the `stake` input → prepare `--only`).
        # Without it the dispatch fanned out the whole matrix, so one leader's enroll re-synced every
        # other stake too (the "my father's sync hit my stake" bug).
        admin.dispatch("daily-sync.yml", inputs={"targets": "supabase", "stake": str(unit_number)})
        logger.info("kicked off initial sync for new stake unit=%s (scoped --stake %s)",
                    unit_number, unit_number)
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("initial-sync kickoff skipped (non-fatal): %s", exc)
        return False
