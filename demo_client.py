"""
Interactive demo client for testing a live Winnow instance (Docker Compose
stack + optional ``webhook_receiver.py``).

Not part of the application — standalone local development utility alongside
``webhook_receiver.py``. Uses ``httpx`` and ``rich`` (both already installed in
the project environment; zero extra dependencies).

Quick start
-----------
1. Start the dev stack and (optionally) the local webhook receiver::

       docker compose -f compose.dev.yaml up -d
       uv run python webhook_receiver.py

2. Point ``tree-app`` at the receiver and issue a fresh API key::

       docker compose -f compose.dev.yaml exec api winnow project update tree-app \
           --webhook-url http://host.docker.internal:8001/api/webhooks/winnow
       docker compose -f compose.dev.yaml exec api winnow project rotate-key tree-app

3. Launch the interactive menu (sandbox + repeatable guided presets)::

       uv run python demo_client.py --api-key wnw_...

   Or run non-interactive automated smoke scenarios::

       uv run python demo_client.py --api-key wnw_... --auto
       uv run python demo_client.py --api-key wnw_... --auto --scenario community-approve,edit-supersede
"""
from __future__ import annotations

import argparse
import json
import os
import random
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable
from urllib.parse import urlparse
from uuid import uuid4

import httpx
from rich import box
from rich.console import Console
from rich.panel import Panel
from rich.prompt import Prompt
from rich.syntax import Syntax
from rich.table import Table

console = Console()

PRESET_SPECS: tuple[tuple[str, str], ...] = (
    ("auto-approve", "High-confidence submission -> immediate auto_approve"),
    ("community-approve", "Medium score -> task queue -> 2 citizen approvals -> approved"),
    ("expert-reject", "Low outlier score -> citizen 403 -> expert rejection -> rejected"),
    ("mixed-votes", "Conflicting votes + reviewer changes mind (append-only latest-wins)"),
    ("edit-supersede", "Pending edit on same triplet -> superseded -> finalized -> 409 conflict"),
    ("withdraw-override", "Withdraw (voided + 409) and double admin override (reversible trust delta)"),
    ("errors", "RFC 9457 errors: Stage 1 422, invalid entity_type, missing API key 401"),
)
PRESET_NAMES: tuple[str, ...] = tuple(name for name, _ in PRESET_SPECS)

_STATUS_STYLE: dict[str, str] = {
    "pending_review": "yellow",
    "approved": "green",
    "rejected": "red",
    "voided": "bright_black",
}


class AbortRun(Exception):
    """Raised when the operator exits the current preset back to the menu."""


@dataclass
class ReviewerIdentity:
    """Tracks a reviewer created during an interactive sandbox session."""

    label: str
    user_id: str
    role: str
    trust_level: int


class DemoClient:
    """Interactive and automated HTTP client for exercising a live Winnow server."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        project_slug: str,
        interactive: bool,
        verbose: bool,
        verify_tls: bool,
        rng: random.Random,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.project_slug = project_slug
        self.interactive = interactive
        self.verbose = verbose
        self.rng = rng
        self.client = httpx.Client(
            base_url=self.base_url,
            headers={"X-API-Key": api_key},
            timeout=15.0,
            verify=verify_tls,
        )
        self.anon_client = httpx.Client(
            base_url=self.base_url,
            timeout=15.0,
            verify=verify_tls,
        )

    def close(self) -> None:
        self.client.close()
        self.anon_client.close()

    # ── Rich Rendering Helpers ────────────────────────────────────────────────

    @staticmethod
    def _styled_status(status: str) -> str:
        color = _STATUS_STYLE.get(status, "white")
        return f"[bold {color}]{status}[/bold {color}]"

    @staticmethod
    def _styled_delta(delta: int) -> str:
        if delta > 0:
            return f"[bold green]+{delta}[/bold green]"
        if delta < 0:
            return f"[bold red]{delta}[/bold red]"
        return "[dim]0[/dim]"

    def section_banner(self, title: str, subtitle: str, *, style: str = "cyan") -> None:
        console.print()
        console.print(
            Panel(
                subtitle,
                title=f"[bold {style}]{title}[/bold {style}]",
                border_style=style,
                box=box.ROUNDED,
            )
        )

    def pause(self, *, what_happened: str | None = None, check_hint: str | None = None) -> None:
        """Pause between steps in guided mode with a clean, readable inspection note."""
        if not self.interactive:
            return
        lines: list[str] = []
        if what_happened:
            lines.append(f"[bold]What happened:[/bold]  {what_happened}")
        if check_hint:
            lines.append(f"[bold]Worth checking:[/bold] {check_hint}")
        if lines:
            console.print(
                Panel(
                    "\n".join(lines),
                    border_style="dim",
                    box=box.SIMPLE,
                    padding=(0, 1),
                )
            )
        try:
            answer = console.input(
                "[dim]Press [bold]Enter[/bold] to continue, or [bold]m[/bold] for menu > [/dim]"
            ).strip().lower()
        except (EOFError, KeyboardInterrupt):
            raise AbortRun from None
        if answer in {"m", "q"}:
            raise AbortRun

    def _print_json(self, label: str, payload: Any) -> None:
        formatted = json.dumps(payload, indent=2, ensure_ascii=False)
        console.print(f"  [dim]{label}:[/dim]")
        console.print(Syntax(formatted, "json", theme="monokai", padding=(0, 2)))

    def request(
        self,
        step_title: str,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        authenticated: bool = True,
        show_breakdown: bool = False,
    ) -> httpx.Response:
        url_display = path
        if params:
            qs = "&".join(f"{k}={v}" for k, v in params.items())
            url_display = f"{path}?{qs}"
        auth_tag = "" if authenticated else " [red](no X-API-Key)[/red]"

        console.print(f"\n[bold blue]▸ {step_title}[/bold blue]")
        console.print(f"  [bold]{method.upper()}[/bold] [dim]{url_display}[/dim]{auth_tag}")

        if json_body is not None:
            self._render_request(json_body)

        client = self.client if authenticated else self.anon_client
        resp = client.request(method, path, json=json_body, params=params)
        self._render_response(resp, show_breakdown=show_breakdown)
        return resp

    def _render_request(self, body: dict[str, Any]) -> None:
        if self.verbose:
            self._print_json("Request JSON", body)
            return

        if "metadata" in body and "payload" in body:
            meta = body["metadata"]
            user = body["user_context"]
            meas = body["payload"].get("measurement", {})
            tbl = Table(show_header=False, box=None, padding=(0, 2, 0, 2))
            tbl.add_column("K", style="dim", no_wrap=True)
            tbl.add_column("V")
            tbl.add_row(
                "Envelope",
                f"submission=[cyan]{meta['submission_id']}[/cyan]  "
                f"entity_type=[bold]{meta['entity_type']}[/bold]  "
                f"triplet=({meta['entity_id'][:8]}…, {meta['measurement_id'][:8]}…)",
            )
            tbl.add_row(
                "Submitter",
                f"{user['username']} (role={user['role']}, trust={user['trust_level']})",
            )
            tbl.add_row(
                "Measurement",
                f"height={meas.get('height')}m  incl={meas.get('inclination')}°  "
                f"dbh={meas.get('trunk_diameter')}cm  "
                f"measured={body['payload'].get('step_length_measured')}  "
                f"note={meas.get('note') or '—'}",
            )
            console.print(tbl)
        elif "vote" in body:
            console.print(
                f"  [dim]Vote payload:[/dim] vote=[bold]{body['vote']}[/bold]  "
                f"role={body['user_role']}  trust={body['user_trust_level']}  "
                f"reviewer={body['user_id'][:8]}…  note={body.get('note') or '—'}"
            )

    def _render_response(self, resp: httpx.Response, *, show_breakdown: bool = False) -> None:
        is_ok = 200 <= resp.status_code < 300
        badge_style = "bold green" if is_ok else "bold red"
        badge = f"[{badge_style}]HTTP {resp.status_code}[/{badge_style}]"

        try:
            data = resp.json()
        except ValueError:
            console.print(f"  {badge}  {resp.text[:300]}")
            return

        if self.verbose:
            console.print(f"  {badge}")
            self._print_json("Response JSON", data)
            return

        # RFC 9457 Problem Details
        if resp.status_code >= 400 and "type" in data:
            tbl = Table(show_header=False, box=box.SIMPLE, pad_edge=False, padding=(0, 2, 0, 0))
            tbl.add_column("Field", style="dim", no_wrap=True)
            tbl.add_column("Value")
            tbl.add_row("Response", f"{badge}  [bold red]{data.get('title')}[/bold red]")
            tbl.add_row("Error URI", f"[dim]{data.get('type')}[/dim]")
            tbl.add_row("Detail", str(data.get("detail", "—")))
            if data.get("errors"):
                err_lines = "\n".join(
                    f"[yellow]{e['field']}[/yellow]: {e['message']}" for e in data["errors"]
                )
                tbl.add_row("Fields", err_lines)
            console.print(Panel(tbl, border_style="red", box=box.ROUNDED, expand=False))
            return

        # ScoringResultResponse
        if "confidence_score" in data:
            tiers = ", ".join(t["review_tier"] for t in data.get("required_validations", [])) or "—"
            tbl = Table(show_header=False, box=None, pad_edge=False, padding=(0, 2, 0, 0))
            tbl.add_column("Field", style="dim", no_wrap=True)
            tbl.add_column("Value")
            tbl.add_row("Response", f"{badge}  status={self._styled_status(data['status'])}")
            tbl.add_row("Submission ID", f"[cyan]{data['submission_id']}[/cyan]")
            tbl.add_row(
                "Score / Tiers",
                f"[bold]{data['confidence_score']:.2f}[/bold] / 100   "
                f"review_tiers=[magenta]{tiers}[/magenta]",
            )
            tbl.add_row(
                "Trust Delta",
                f"{self._styled_delta(data.get('trust_delta', 0))}   "
                f"[dim]reason={data.get('supersede_reason') or 'initial'}[/dim]",
            )
            if data.get("supersedes"):
                tbl.add_row("Supersedes", f"[dim]{data['supersedes']}[/dim]")
            if data.get("votes"):
                votes_str = ", ".join(
                    f"{v['user_role']}({v['user_id'][:6]}…):[bold]{v['vote']}[/bold]"
                    for v in data["votes"]
                )
                tbl.add_row("Active Votes", votes_str)
            console.print(Panel(tbl, border_style="green", box=box.ROUNDED, expand=False))

            if show_breakdown and data.get("breakdown"):
                self._render_breakdown(data["breakdown"])
            return

        # VoteResponse
        if "vote_registered" in data:
            tally = data.get("current_votes", {})
            tbl = Table(show_header=False, box=None, pad_edge=False, padding=(0, 2, 0, 0))
            tbl.add_column("Field", style="dim", no_wrap=True)
            tbl.add_column("Value")
            tbl.add_row("Response", f"{badge}  vote_registered=[bold]{data['vote_registered']}[/bold]")
            tbl.add_row(
                "Weighted Tally",
                f"[green]approve={tally.get('approve', 0)}[/green]  /  "
                f"[red]reject={tally.get('reject', 0)}[/red]",
            )
            final = data.get("final_status")
            final_str = self._styled_status(final) if final else "[dim]still pending[/dim]"
            tbl.add_row(
                "Threshold Met",
                f"[bold]{data['threshold_met']}[/bold]  →  {final_str}",
            )
            tbl.add_row("Message", str(data.get("message", "—")))
            console.print(Panel(tbl, border_style="green", box=box.ROUNDED, expand=False))
            return

        # TaskListResponse
        if "tasks" in data:
            tasks = data["tasks"]
            tbl = Table(
                title=f"Available Review Tasks ({data['total']} total)",
                box=box.ROUNDED,
                border_style="cyan",
            )
            tbl.add_column("Submission ID", style="cyan", no_wrap=True)
            tbl.add_column("Entity", no_wrap=True)
            tbl.add_column("Score", justify="right")
            tbl.add_column("Review Tiers", style="magenta")
            tbl.add_column("Votes")
            if not tasks:
                tbl.add_row("[dim](none)[/dim]", "—", "—", "—", "—")
            else:
                for task in tasks[:10]:
                    tiers = ", ".join(t["review_tier"] for t in task.get("review_tiers", []))
                    votes = ", ".join(
                        f"{v['user_role']}:{v['vote']}" for v in task.get("votes", [])
                    ) or "—"
                    tbl.add_row(
                        task["submission_id"],
                        task["entity_type"],
                        f"{task['confidence_score']:.1f}",
                        tiers,
                        votes,
                    )
            console.print(f"  {badge}")
            console.print(tbl)
            return

        # Generic (e.g. /health)
        console.print(f"  {badge}  {json.dumps(data, ensure_ascii=False)}")

    @staticmethod
    def _render_breakdown(breakdown: list[dict[str, Any]]) -> None:
        tbl = Table(title="Scoring Breakdown", box=box.SIMPLE, border_style="dim")
        tbl.add_column("Rule", style="bold")
        tbl.add_column("Weight", justify="right")
        tbl.add_column("Score", justify="right")
        tbl.add_column("Weighted", justify="right", style="cyan")
        tbl.add_column("Details", style="dim")
        for row in breakdown:
            tbl.add_row(
                row["rule"],
                f"{row['weight']:.2f}",
                f"{row['score']:.3f}",
                f"{row['weighted_score']:.2f}",
                str(row.get("details") or "—"),
            )
        console.print(tbl)

    # ── Randomized tree-app Envelope Factory ──────────────────────────────────

    def make_tree_envelope(
        self,
        *,
        profile: str,
        entity_id: str | None = None,
        measurement_id: str | None = None,
        entity_type: str = "tree",
        user_id: str | None = None,
        override_height: float | None = None,
    ) -> dict[str, Any]:
        """Generate a randomized ``tree-app`` SubmissionEnvelope calibrated to a score band."""
        now = datetime.now(timezone.utc)
        created_at = now - timedelta(days=self.rng.randint(30, 900))
        species_id = str(uuid4())

        mean_h = round(self.rng.uniform(16.0, 24.0), 1)
        std_h = 4.0
        mean_inc = self.rng.randint(4, 10)
        std_inc = 2.5
        mean_dbh = self.rng.randint(28, 45)
        std_dbh = 8.0

        if profile == "high":
            # Target: >= 80 (auto_approve)
            mean_h = round(self.rng.uniform(46.0, 62.0), 1)
            height = round(mean_h + self.rng.uniform(-0.8, 0.8), 1)
            inclination = mean_inc
            dbh = mean_dbh
            measured = True
            note = None
            trust = self.rng.randint(88, 100)
            role = "expert"
        elif profile == "medium":
            # Target: 55..73 (community_review + expert_review, pending_review)
            mean_h = round(self.rng.uniform(22.0, 30.0), 1)
            height = round(mean_h + self.rng.uniform(1.5, 3.0), 1)
            inclination = min(90, mean_inc + self.rng.randint(1, 2))
            dbh = mean_dbh + self.rng.randint(2, 5)
            measured = True
            note = None
            trust = self.rng.randint(40, 55)
            role = "citizen"
        elif profile == "low":
            # Target: 25..46 (expert_review ONLY, pending_review)
            height = round(mean_h + self.rng.uniform(14.0, 20.0), 1)
            inclination = min(90, mean_inc + self.rng.randint(18, 28))
            dbh = mean_dbh + self.rng.randint(35, 50)
            measured = False
            note = "Uncertain measurement (strong wind)"
            trust = self.rng.randint(40, 55)
            role = "citizen"
        else:
            raise ValueError(f"Unknown profile: {profile}")

        if override_height is not None:
            height = override_height

        tag = uuid4().hex[:8]
        return {
            "metadata": {
                "project_slug": self.project_slug,
                "submission_id": str(uuid4()),
                "entity_type": entity_type,
                "entity_id": entity_id or str(uuid4()),
                "measurement_id": measurement_id or str(uuid4()),
                "submitted_at": now.isoformat(),
            },
            "user_context": {
                "user_id": user_id or str(uuid4()),
                "username": f"{role}_{tag}",
                "role": role,
                "trust_level": trust,
                "account_created_at": created_at.isoformat(),
            },
            "payload": {
                "species_id": species_id,
                "measurement": {
                    "height": height,
                    "inclination": inclination,
                    "trunk_diameter": dbh,
                    "note": note,
                },
                "photos": [
                    {"path": f"uploads/{tag}_side.jpg", "note": None},
                    {"path": f"uploads/{tag}_angle45.jpg", "note": None},
                ],
                "step_length_measured": measured,
                "species_stats": {
                    "mean_height": mean_h,
                    "std_height": std_h,
                    "mean_inclination": float(mean_inc),
                    "std_inclination": std_inc,
                    "mean_trunk_diameter": float(mean_dbh),
                    "std_trunk_diameter": std_dbh,
                },
            },
        }

    # ── Interactive Branching Sandbox ─────────────────────────────────────────

    def _pick_reviewer(self, previous: list[ReviewerIdentity]) -> ReviewerIdentity | None:
        """Let the operator choose a fresh reviewer preset or reuse a prior reviewer."""
        tbl = Table(show_header=False, box=box.SIMPLE, pad_edge=False)
        tbl.add_column("Key", style="bold cyan", no_wrap=True)
        tbl.add_column("Reviewer")
        tbl.add_row("1", "New Citizen (role=citizen, trust=60) — eligible for community_review (weight=1)")
        tbl.add_row("2", "New Expert  (role=expert,  trust=90) — eligible for all tiers (weight=2 or 3)")
        tbl.add_row("3", "Low-trust Citizen (role=citizen, trust=15) — tests 403 not-eligible")
        tbl.add_row("4", "Blocked Guest (role=guest, trust=100) — tests 403 blocked_roles")

        choices = ["1", "2", "3", "4", "c"]
        for idx, rev in enumerate(previous, start=5):
            tbl.add_row(
                str(idx),
                f"Reuse {rev.label} ({rev.role}, trust={rev.trust_level}, id={rev.user_id[:8]}…) — tests latest-wins",
            )
            choices.append(str(idx))
        tbl.add_row("c", "Cancel")

        console.print(Panel(tbl, title="[bold]Select Reviewer[/bold]", border_style="blue", expand=False))
        pick = Prompt.ask("Reviewer", choices=choices, default="1")
        if pick == "c":
            return None
        if pick == "1":
            rev = ReviewerIdentity(f"Citizen #{len(previous) + 1}", str(uuid4()), "citizen", 60)
            previous.append(rev)
            return rev
        if pick == "2":
            rev = ReviewerIdentity(f"Expert #{len(previous) + 1}", str(uuid4()), "expert", 90)
            previous.append(rev)
            return rev
        if pick == "3":
            return ReviewerIdentity("Low-trust Citizen", str(uuid4()), "citizen", 15)
        if pick == "4":
            return ReviewerIdentity("Blocked Guest", str(uuid4()), "guest", 100)
        return previous[int(pick) - 5]

    def run_interactive_sandbox(self) -> None:
        """Create a submission and branch freely through votes, edits, overrides, or withdraw."""
        self.section_banner(
            "Interactive Submission Sandbox",
            "Create a fresh submission and decide step-by-step what happens to it next.",
            style="magenta",
        )

        profile_tbl = Table(show_header=False, box=box.SIMPLE, pad_edge=False)
        profile_tbl.add_column("Key", style="bold cyan", no_wrap=True)
        profile_tbl.add_column("Profile")
        profile_tbl.add_row("1", "[bold yellow]medium[/bold yellow] — score ~55–73 (community_review + expert_review, pending)")
        profile_tbl.add_row("2", "[bold red]low[/bold red]    — score ~25–46 (expert_review only, pending)")
        profile_tbl.add_row("3", "[bold green]high[/bold green]   — score >= 80  (auto_approve immediately)")
        profile_tbl.add_row("b", "Back to main menu")
        console.print(profile_tbl)

        choice = Prompt.ask("Choose initial submission profile", choices=["1", "2", "3", "b"], default="1")
        if choice == "b":
            return
        profile = {"1": "medium", "2": "low", "3": "high"}[choice]

        entity_id = str(uuid4())
        measurement_id = str(uuid4())
        submitter_id = str(uuid4())
        env = self.make_tree_envelope(
            profile=profile,
            entity_id=entity_id,
            measurement_id=measurement_id,
            user_id=submitter_id,
        )
        resp = self.request(
            f"Create '{profile}' submission",
            "POST",
            "/api/v1/submissions",
            json_body=env,
            show_breakdown=True,
        )
        if resp.status_code != 201:
            return

        current = resp.json()
        sid = current["submission_id"]
        reviewers: list[ReviewerIdentity] = []
        version = 1

        while True:
            status = current["status"]
            action_tbl = Table(show_header=False, box=None, pad_edge=False, padding=(0, 2, 0, 0))
            action_tbl.add_column("Key", style="bold cyan", no_wrap=True)
            action_tbl.add_column("Action")
            action_tbl.add_row("1", "Cast [green]APPROVE[/green] vote (pick role / reuse reviewer)")
            action_tbl.add_row("2", "Cast [red]REJECT[/red] vote (pick role / reuse reviewer)")
            action_tbl.add_row("3", "Edit submission on same triplet (auto-supersede or 409 if finalized)")
            action_tbl.add_row("4", "Withdraw submission (PATCH /withdraw -> voided)")
            action_tbl.add_row("5", "Admin override (approve / reject / voided — tests reversible trust delta)")
            action_tbl.add_row("6", "Inspect Task Queue (GET /tasks/available)")
            action_tbl.add_row("7", "Refresh full result + scoring breakdown (GET /results)")
            action_tbl.add_row("b", "Back to main menu")

            console.print()
            console.print(
                Panel(
                    action_tbl,
                    title=(
                        f"[bold]Active Submission v{version}[/bold]  "
                        f"[cyan]{sid[:8]}…[/cyan]  status={self._styled_status(status)}  "
                        f"score=[bold]{current['confidence_score']:.1f}[/bold]"
                    ),
                    border_style="magenta",
                    box=box.ROUNDED,
                    expand=False,
                )
            )
            action = Prompt.ask(
                "Next action",
                choices=["1", "2", "3", "4", "5", "6", "7", "b"],
                default="1" if status == "pending_review" else "7",
            )

            if action == "b":
                return

            if action in {"1", "2"}:
                decision = "approve" if action == "1" else "reject"
                reviewer = self._pick_reviewer(reviewers)
                if reviewer is None:
                    continue
                r_vote = self.request(
                    f"Cast '{decision}' vote as {reviewer.label}",
                    "POST",
                    f"/api/v1/submissions/{sid}/votes",
                    json_body={
                        "user_id": reviewer.user_id,
                        "vote": decision,
                        "user_trust_level": reviewer.trust_level,
                        "user_role": reviewer.role,
                        "note": f"Sandbox {decision} vote by {reviewer.label}",
                    },
                )
                if r_vote.status_code == 201 and r_vote.json().get("final_status"):
                    r_res = self.client.get(f"/api/v1/results/{sid}")
                    if r_res.status_code == 200:
                        current = r_res.json()

            elif action == "3":
                edit_profile = Prompt.ask(
                    "Quality profile for the edited version",
                    choices=["medium", "low", "high"],
                    default="medium",
                )
                edit_env = self.make_tree_envelope(
                    profile=edit_profile,
                    entity_id=entity_id,
                    measurement_id=measurement_id,
                    user_id=submitter_id,
                )
                r_edit = self.request(
                    f"Submit edited version v{version + 1} for the same triplet",
                    "POST",
                    "/api/v1/submissions",
                    json_body=edit_env,
                )
                if r_edit.status_code == 201:
                    current = r_edit.json()
                    sid = current["submission_id"]
                    version += 1
                    reviewers.clear()
                    console.print(
                        f"  [dim]Switched active sandbox target to new submission v{version} ({sid[:8]}…).[/dim]"
                    )

            elif action == "4":
                r_wd = self.request(
                    "Withdraw active submission",
                    "PATCH",
                    f"/api/v1/submissions/{sid}/withdraw",
                )
                if r_wd.status_code == 200:
                    current = r_wd.json()

            elif action == "5":
                override_vote = Prompt.ask(
                    "Admin override decision",
                    choices=["approve", "reject", "voided"],
                    default="approve",
                )
                r_ov = self.request(
                    f"Admin override -> '{override_vote}'",
                    "PATCH",
                    f"/api/v1/submissions/{sid}/override",
                    json_body={
                        "user_id": str(uuid4()),
                        "vote": override_vote,
                        "user_trust_level": 100,
                        "user_role": "admin",
                        "note": f"Sandbox admin override -> {override_vote}",
                    },
                )
                if r_ov.status_code == 200:
                    current = r_ov.json()

            elif action == "6":
                viewer = Prompt.ask("Inspect queue as", choices=["citizen", "expert"], default="expert")
                trust = 60 if viewer == "citizen" else 90
                self.request(
                    f"Inspect available tasks as {viewer} (trust={trust})",
                    "GET",
                    "/api/v1/tasks/available",
                    params={
                        "project_slug": self.project_slug,
                        "user_trust": trust,
                        "user_role": viewer,
                        "entity_type": "tree",
                    },
                )

            elif action == "7":
                r_ref = self.request(
                    "Fetch latest result & scoring breakdown",
                    "GET",
                    f"/api/v1/results/{sid}",
                    show_breakdown=True,
                )
                if r_ref.status_code == 200:
                    current = r_ref.json()

    # ── Guided Presets (also used by --auto) ──────────────────────────────────

    def preset_auto_approve(self) -> None:
        self.section_banner(
            "Preset: auto-approve",
            "High-confidence measurement + high trust -> immediate auto-approval and webhook.",
        )
        env = self.make_tree_envelope(profile="high")
        r = self.request(
            "Step 1/2 — Submit high-confidence measurement",
            "POST",
            "/api/v1/submissions",
            json_body=env,
            show_breakdown=True,
        )
        if r.status_code != 201:
            return
        sid = r.json()["submission_id"]
        self.pause(
            what_happened=f"Score >= 80 auto-approved submission {sid[:8]}… immediately (+1 trust_delta).",
            check_hint="webhook_receiver.py should show 'submission.auto_approved'.",
        )
        self.request("Step 2/2 — Query final state via GET /results", "GET", f"/api/v1/results/{sid}")

    def preset_community_approve(self) -> None:
        self.section_banner(
            "Preset: community-approve",
            "Medium score -> check task queue -> 2 citizen approvals -> auto-finalized as approved.",
        )
        env = self.make_tree_envelope(profile="medium")
        r = self.request(
            "Step 1/5 — Submit medium-confidence measurement",
            "POST",
            "/api/v1/submissions",
            json_body=env,
        )
        if r.status_code != 201:
            return
        sid = r.json()["submission_id"]
        self.pause(
            what_happened="Submission entered 'pending_review' (community_review requires weight 2).",
            check_hint="webhook_receiver.py should show 'submission.created'.",
        )

        self.request(
            "Step 2/5 — Query available review tasks as citizen (trust=60, entity_type=tree)",
            "GET",
            "/api/v1/tasks/available",
            params={
                "project_slug": self.project_slug,
                "user_trust": 60,
                "user_role": "citizen",
                "entity_type": "tree",
            },
        )
        self.pause(what_happened=f"Submission {sid[:8]}… is visible in the citizen review queue.")

        self.request(
            "Step 3/5 — Citizen #1 casts 'approve' vote (weight 1/2)",
            "POST",
            f"/api/v1/submissions/{sid}/votes",
            json_body={
                "user_id": str(uuid4()),
                "vote": "approve",
                "user_trust_level": 60,
                "user_role": "citizen",
                "note": "Looks plausible",
            },
        )
        self.pause(what_happened="First vote recorded (1/2) — submission stays pending_review.")

        self.request(
            "Step 4/5 — Citizen #2 casts 'approve' vote (weight 2/2 -> finalization)",
            "POST",
            f"/api/v1/submissions/{sid}/votes",
            json_body={
                "user_id": str(uuid4()),
                "vote": "approve",
                "user_trust_level": 70,
                "user_role": "citizen",
                "note": "Confirmed",
            },
        )
        self.pause(
            what_happened="Threshold met -> submission auto-finalized as 'approved'.",
            check_hint="webhook_receiver.py should show 'submission.approved' with trust_delta=+1.",
        )

        self.request("Step 5/5 — Query finalized result", "GET", f"/api/v1/results/{sid}")

    def preset_expert_reject(self) -> None:
        self.section_banner(
            "Preset: expert-reject",
            "Outlier measurement (expert_review only) -> citizen rejected with 403 -> expert rejects.",
        )
        env = self.make_tree_envelope(profile="low")
        r = self.request(
            "Step 1/4 — Submit low-confidence outlier",
            "POST",
            "/api/v1/submissions",
            json_body=env,
        )
        if r.status_code != 201:
            return
        sid = r.json()["submission_id"]
        self.pause(
            what_happened="Only 'expert_review' tier applies (requires expert with trust >= 75).",
            check_hint="Next step tests that Winnow blocks an ineligible citizen with HTTP 403.",
        )

        self.request(
            "Step 2/4 — Citizen (trust=60) attempts to vote -> expects 403 not-eligible",
            "POST",
            f"/api/v1/submissions/{sid}/votes",
            json_body={
                "user_id": str(uuid4()),
                "vote": "reject",
                "user_trust_level": 60,
                "user_role": "citizen",
            },
        )
        self.pause(what_happened="Governance rejected the citizen vote with RFC 9457 403.")

        self.request(
            "Step 3/4 — Expert (trust=90, weight 3/3) rejects -> finalizes as 'rejected'",
            "POST",
            f"/api/v1/submissions/{sid}/votes",
            json_body={
                "user_id": str(uuid4()),
                "vote": "reject",
                "user_trust_level": 90,
                "user_role": "expert",
                "note": "Height implausible for species",
            },
        )
        self.pause(
            what_happened="Expert vote finalized submission as 'rejected'.",
            check_hint="webhook_receiver.py should show 'submission.rejected' with trust_delta=-3.",
        )

        self.request("Step 4/4 — Query finalized result", "GET", f"/api/v1/results/{sid}")

    def preset_mixed_votes(self) -> None:
        self.section_banner(
            "Preset: mixed-votes",
            "Mixed reject/approve votes followed by a vote change (append-only latest-wins).",
        )
        env = self.make_tree_envelope(profile="medium")
        r = self.request(
            "Step 1/5 — Submit medium-confidence measurement",
            "POST",
            "/api/v1/submissions",
            json_body=env,
        )
        if r.status_code != 201:
            return
        sid = r.json()["submission_id"]
        reviewer_a = str(uuid4())
        reviewer_b = str(uuid4())
        self.pause()

        self.request(
            "Step 2/5 — Reviewer A initially votes 'reject'",
            "POST",
            f"/api/v1/submissions/{sid}/votes",
            json_body={
                "user_id": reviewer_a,
                "vote": "reject",
                "user_trust_level": 65,
                "user_role": "citizen",
                "note": "Initial doubt",
            },
        )
        self.pause()

        self.request(
            "Step 3/5 — Reviewer B votes 'approve' (tally: 1 approve / 1 reject)",
            "POST",
            f"/api/v1/submissions/{sid}/votes",
            json_body={
                "user_id": reviewer_b,
                "vote": "approve",
                "user_trust_level": 65,
                "user_role": "citizen",
                "note": "Photos match",
            },
        )
        self.pause()

        self.request(
            "Step 4/5 — Reviewer A changes vote to 'approve' (latest-wins -> 2 approve -> approved)",
            "POST",
            f"/api/v1/submissions/{sid}/votes",
            json_body={
                "user_id": reviewer_a,
                "vote": "approve",
                "user_trust_level": 65,
                "user_role": "citizen",
                "note": "Reconsidered after second look",
            },
        )
        self.pause(
            what_happened="Reviewer A's new row superseded their old vote; tally became 2 approve / 0 reject.",
            check_hint="In Postgres, table 'submission_votes' retains all 3 append-only rows.",
        )

        self.request("Step 5/5 — Query result with resolved active votes", "GET", f"/api/v1/results/{sid}")

    def preset_edit_supersede(self) -> None:
        self.section_banner(
            "Preset: edit-supersede",
            "Pending submission -> edit on same triplet (auto-supersede) -> finalize -> 409 Conflict.",
        )
        entity_id = str(uuid4())
        measurement_id = str(uuid4())
        submitter_id = str(uuid4())

        r1 = self.request(
            "Step 1/5 — Submit version 1",
            "POST",
            "/api/v1/submissions",
            json_body=self.make_tree_envelope(
                profile="medium",
                entity_id=entity_id,
                measurement_id=measurement_id,
                user_id=submitter_id,
            ),
        )
        if r1.status_code != 201:
            return
        sid_v1 = r1.json()["submission_id"]
        self.pause()

        r2 = self.request(
            "Step 2/5 — Submit version 2 for the same triplet -> auto-supersede ('edited')",
            "POST",
            "/api/v1/submissions",
            json_body=self.make_tree_envelope(
                profile="medium",
                entity_id=entity_id,
                measurement_id=measurement_id,
                user_id=submitter_id,
            ),
        )
        if r2.status_code != 201:
            return
        sid_v2 = r2.json()["submission_id"]
        self.pause(
            what_happened=f"v2 ({sid_v2[:8]}…) linked backward to v1 ({sid_v1[:8]}…) with reason='edited'.",
            check_hint="webhook_receiver.py should show 'submission.superseded'; status_ledger links via 'supersedes'.",
        )

        r_tasks = self.request(
            "Step 3/5 — Check task queue (v1 must be hidden, v2 visible)",
            "GET",
            "/api/v1/tasks/available",
            params={"project_slug": self.project_slug, "user_trust": 80, "user_role": "expert"},
        )
        if r_tasks.status_code == 200:
            ids = {t["submission_id"] for t in r_tasks.json().get("tasks", [])}
            console.print(
                f"  [bold]Queue check:[/bold] v1 present = [cyan]{sid_v1 in ids}[/cyan] (expected False)  |  "
                f"v2 present = [cyan]{sid_v2 in ids}[/cyan] (expected True)"
            )
        self.pause()

        self.request(
            "Step 4/5 — Expert approves version 2",
            "POST",
            f"/api/v1/submissions/{sid_v2}/votes",
            json_body={
                "user_id": str(uuid4()),
                "vote": "approve",
                "user_trust_level": 90,
                "user_role": "expert",
            },
        )
        self.pause()

        self.request(
            "Step 5/5 — Submit version 3 after finalization -> expects 409 Conflict",
            "POST",
            "/api/v1/submissions",
            json_body=self.make_tree_envelope(
                profile="medium",
                entity_id=entity_id,
                measurement_id=measurement_id,
                user_id=submitter_id,
            ),
        )

    def preset_withdraw_override(self) -> None:
        self.section_banner(
            "Preset: withdraw-override",
            "Withdraw a pending submission (voided + 409) and demonstrate reversible admin overrides.",
        )
        r1 = self.request(
            "Step 1/5 — Submit pending measurement for withdrawal",
            "POST",
            "/api/v1/submissions",
            json_body=self.make_tree_envelope(profile="medium"),
        )
        if r1.status_code != 201:
            return
        sid_wd = r1.json()["submission_id"]
        self.pause()

        self.request("Step 2/5 — Withdraw submission -> status 'voided'", "PATCH", f"/api/v1/submissions/{sid_wd}/withdraw")
        self.pause(
            what_happened="Submission transitioned to terminal 'voided' (reason='deleted').",
            check_hint="webhook_receiver.py should show 'submission.withdrawn'.",
        )

        self.request(
            "Step 3/5 — Second withdraw -> expects 409 Conflict",
            "PATCH",
            f"/api/v1/submissions/{sid_wd}/withdraw",
        )
        self.pause()

        r2 = self.request(
            "Step 4/5 — Submit fresh measurement & admin-override to 'approve' (+1 trust_delta)",
            "POST",
            "/api/v1/submissions",
            json_body=self.make_tree_envelope(profile="medium"),
        )
        if r2.status_code != 201:
            return
        sid_ov = r2.json()["submission_id"]
        admin_id = str(uuid4())
        self.request(
            "Step 4b/5 — Admin override -> 'approve'",
            "PATCH",
            f"/api/v1/submissions/{sid_ov}/override",
            json_body={
                "user_id": admin_id,
                "vote": "approve",
                "user_trust_level": 100,
                "user_role": "admin",
                "note": "Manual approval",
            },
        )
        self.pause(
            what_happened="Admin override awarded +1 trust_delta.",
            check_hint="Next step reverses the decision to 'reject' — watch trust_delta become -4 (net -3).",
        )

        self.request(
            "Step 5/5 — Second admin override -> 'reject' (CTE reverses prior +1 -> delta = -4)",
            "PATCH",
            f"/api/v1/submissions/{sid_ov}/override",
            json_body={
                "user_id": admin_id,
                "vote": "reject",
                "user_trust_level": 100,
                "user_role": "admin",
                "note": "Correction: rejected on review",
            },
        )

    def preset_errors(self) -> None:
        self.section_banner(
            "Preset: errors",
            "RFC 9457 error contracts: Stage 1 validation (422), invalid entity_type (422), missing API key (401).",
        )
        self.request(
            "Step 1/4 — Negative height (-5.0m) -> expects 422 naming 'measurement.height'",
            "POST",
            "/api/v1/submissions",
            json_body=self.make_tree_envelope(profile="medium", override_height=-5.0),
        )
        self.pause()

        self.request(
            "Step 2/4 — Unregistered entity_type='shrub' -> expects 422 /errors/invalid-entity-type",
            "POST",
            "/api/v1/submissions",
            json_body=self.make_tree_envelope(profile="medium", entity_type="shrub"),
        )
        self.pause()

        self.request(
            "Step 3/4 — Unknown ?entity_type=shrub on /tasks/available -> expects 422 naming 'entity_type'",
            "GET",
            "/api/v1/tasks/available",
            params={
                "project_slug": self.project_slug,
                "user_trust": 80,
                "user_role": "expert",
                "entity_type": "shrub",
            },
        )
        self.pause()

        self.request(
            "Step 4/4 — Unauthenticated request -> expects 401 /errors/missing-api-key",
            "GET",
            "/api/v1/tasks/available",
            params={"project_slug": self.project_slug, "user_trust": 50},
            authenticated=False,
        )

    def _preset_dispatch(self) -> dict[str, Callable[[], None]]:
        return {
            "auto-approve": self.preset_auto_approve,
            "community-approve": self.preset_community_approve,
            "expert-reject": self.preset_expert_reject,
            "mixed-votes": self.preset_mixed_votes,
            "edit-supersede": self.preset_edit_supersede,
            "withdraw-override": self.preset_withdraw_override,
            "errors": self.preset_errors,
        }

    # ── Entry Points: Health, Menu Loop, Auto Runner ──────────────────────────

    def check_health(self) -> None:
        r = self.request("Preflight — Health Check", "GET", "/health", authenticated=False)
        if r.status_code != 200:
            console.print("[bold red]Aborting:[/bold red] /health did not return HTTP 200. Is Docker running?")
            sys.exit(1)

    def run_presets(self, names: list[str]) -> None:
        dispatch = self._preset_dispatch()
        for idx, name in enumerate(names, start=1):
            try:
                dispatch[name]()
                if self.interactive and idx < len(names):
                    self.pause(what_happened=f"Preset '{name}' completed.")
            except AbortRun:
                console.print(f"[dim]Stopped preset '{name}'.[/dim]")
                return

    def run_menu(self) -> None:
        """Interactive main menu allowing repeatable sandbox and preset runs."""
        dispatch = self._preset_dispatch()
        while True:
            tbl = Table(show_header=False, box=None, pad_edge=False, padding=(0, 2, 0, 0))
            tbl.add_column("Key", style="bold cyan", no_wrap=True)
            tbl.add_column("Mode / Preset", style="bold", no_wrap=True)
            tbl.add_column("Description", style="dim")

            tbl.add_row(
                "1",
                "[magenta]Interactive Sandbox[/magenta]",
                "Create a submission and branch freely (vote, edit, withdraw, override, queue)",
            )
            for idx, (name, desc) in enumerate(PRESET_SPECS, start=2):
                tbl.add_row(str(idx), name, desc)
            tbl.add_row("a", "Run all presets", "Execute all guided presets one after another")
            tbl.add_row(
                "v",
                f"Toggle verbose JSON [{'green' if self.verbose else 'dim'}]{'ON' if self.verbose else 'OFF'}[/{'green' if self.verbose else 'dim'}]",
                "Show full raw request/response JSON bodies",
            )
            tbl.add_row("q", "Quit", "Exit demo client")

            console.print()
            console.print(
                Panel(
                    tbl,
                    title=f"[bold cyan]Winnow Demo Client[/bold cyan]  [dim]{self.base_url}  ({self.project_slug})[/dim]",
                    border_style="cyan",
                    box=box.ROUNDED,
                    expand=False,
                )
            )

            valid_keys = ["1", *[str(i) for i in range(2, 2 + len(PRESET_SPECS))], "a", "v", "q"]
            try:
                pick = Prompt.ask("Select option", choices=valid_keys, default="1")
            except (EOFError, KeyboardInterrupt):
                console.print("\n[dim]Bye![/dim]")
                return

            if pick == "q":
                console.print("[dim]Bye![/dim]")
                return
            if pick == "v":
                self.verbose = not self.verbose
                continue
            if pick == "1":
                try:
                    self.run_interactive_sandbox()
                except AbortRun:
                    pass
                continue
            if pick == "a":
                self.run_presets(list(PRESET_NAMES))
                continue

            preset_name = PRESET_NAMES[int(pick) - 2]
            try:
                dispatch[preset_name]()
            except AbortRun:
                console.print(f"[dim]Returned to main menu from '{preset_name}'.[/dim]")


def _parse_scenarios(raw: list[str] | None) -> list[str]:
    if not raw:
        return list(PRESET_NAMES)
    selected: list[str] = []
    for item in raw:
        for part in item.split(","):
            name = part.strip()
            if not name:
                continue
            if name == "all":
                return list(PRESET_NAMES)
            if name not in PRESET_NAMES:
                raise SystemExit(
                    f"Unknown scenario {name!r}. Valid choices: all, {', '.join(PRESET_NAMES)}"
                )
            if name not in selected:
                selected.append(name)
    return selected or list(PRESET_NAMES)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Interactive demo client for exercising a live Winnow instance.",
    )
    parser.add_argument(
        "--base-url",
        default=os.environ.get("WINNOW_BASE_URL", "https://winnow.localhost"),
        help="Winnow base URL (default: https://winnow.localhost or $WINNOW_BASE_URL).",
    )
    parser.add_argument(
        "--api-key",
        default=os.environ.get("WINNOW_API_KEY"),
        help="Project API key (or set $WINNOW_API_KEY).",
    )
    parser.add_argument(
        "--project-slug",
        default="tree-app",
        help="Registered project slug to test against (default: tree-app).",
    )
    parser.add_argument(
        "--scenario",
        action="append",
        help=(
            "Run specific preset(s) directly instead of opening the menu "
            f"(repeatable or comma-separated). Choices: all, {', '.join(PRESET_NAMES)}."
        ),
    )
    parser.add_argument(
        "--auto",
        action="store_true",
        help="Run presets non-interactively without pausing for Enter.",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Print full syntax-highlighted JSON request and response bodies.",
    )
    parser.add_argument(
        "--strict-tls",
        action="store_true",
        help="Enforce TLS certificate verification even for *.localhost.",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=None,
        help="Optional RNG seed for reproducible randomized measurements.",
    )

    args = parser.parse_args()

    if not args.api_key:
        console.print(
            Panel(
                "Missing API key. Pass [bold]--api-key wnw_...[/bold] or set [bold]WINNOW_API_KEY[/bold].\n\n"
                "[dim]Tip (Docker dev stack):[/dim]\n"
                "  docker compose -f compose.dev.yaml exec api winnow project rotate-key tree-app",
                title="[bold red]API Key Required[/bold red]",
                border_style="red",
                expand=False,
            )
        )
        raise SystemExit(2)

    host = (urlparse(args.base_url).hostname or "").lower()
    is_local = host in {"localhost", "127.0.0.1"} or host.endswith(".localhost")
    verify_tls = args.strict_tls or not is_local
    if not verify_tls:
        console.print(
            f"[dim]Note: TLS verification disabled for local host '{host}' "
            "(Python httpx does not use the Windows CA store from 'caddy trust'; "
            "pass --strict-tls to enforce).[/dim]"
        )

    client = DemoClient(
        base_url=args.base_url,
        api_key=args.api_key,
        project_slug=args.project_slug,
        interactive=not args.auto,
        verbose=args.verbose,
        verify_tls=verify_tls,
        rng=random.Random(args.seed),
    )
    try:
        client.check_health()
        if args.auto or args.scenario:
            client.run_presets(_parse_scenarios(args.scenario))
        else:
            client.run_menu()
    except httpx.HTTPError as exc:
        console.print(f"\n[bold red]HTTP / connection error:[/bold red] {exc}")
        raise SystemExit(1)
    finally:
        client.close()


if __name__ == "__main__":
    main()
