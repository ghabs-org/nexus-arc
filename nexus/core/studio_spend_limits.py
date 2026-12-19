"""Monthly spending limits: a workspace limit, per-account limits, a warning level, an owner override.

Spend is this UTC month's invocation traces priced with the router's tariff table
(``studio_routing.estimate_cost``). Subscription CLIs cost nothing. A call with no
tariff, or one whose provider reported no tokens, is counted as unknown cost: it is
never priced as zero and never trips a limit.

A reached limit refuses new model calls and new linked-agent tasks with a clear
error; calls already running finish. An owner can lift the limits for the rest of
the month.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime

SPEND_CACHE_SECONDS = 30
MAX_USD = 1_000_000


class SpendLimitReachedError(ValueError):
    """A monthly spending limit is reached; the call was not made."""


def _month():
    return datetime.now(UTC).strftime("%Y-%m")


def _usd(value, label):
    if value is None:
        return None
    if type(value) not in (int, float) or not 0 < value <= MAX_USD:
        raise ValueError(f"{label} is a dollar amount from 0.01 to {MAX_USD:,}, or empty")
    return round(float(value), 2)


class StudioSpendLimits:
    def __init__(self, studio):
        self.studio = studio
        self._cache = None

    # Configuration

    def _path(self):
        return self.studio._path("spend-limits", "workspace")

    def config(self):
        path = self._path()
        saved = self.studio._read(path) if path.exists() else {}
        return {
            "revision": 0,
            "monthly_usd": None,
            "warn_percent": 80,
            "account_usd": None,
            "accounts": {},
            "override_month": None,
            **saved,
        }

    def _assert_owner(self, actor):
        if self.studio.team and (not actor or actor["role"] != "owner"):
            raise PermissionError("Only a workspace owner changes spending limits")

    def save(self, payload, actor):
        self._assert_owner(actor)
        with self.studio.lock:
            current = self.config()
            if payload.get("revision") != current["revision"]:
                raise ValueError("Spending limits changed. Refresh before saving")
            warn = payload.get("warn_percent", 80)
            if type(warn) is not int or not 1 <= warn <= 100:
                raise ValueError("Warning level is a percentage from 1 to 100")
            accounts = payload.get("accounts", {})
            if not isinstance(accounts, dict):
                raise ValueError("Account limits map account IDs to dollar amounts")
            if not self.studio.team and (accounts or payload.get("account_usd") is not None):
                raise ValueError("Account limits apply to team workspaces only")
            members = set(self.studio.team.bindings) if self.studio.team else set()
            if set(accounts) - members:
                raise ValueError("Account limits name workspace members only")
            record = {
                **current,
                "revision": current["revision"] + 1,
                "monthly_usd": _usd(payload.get("monthly_usd"), "Workspace limit"),
                "warn_percent": warn,
                "account_usd": _usd(payload.get("account_usd"), "Default account limit"),
                "accounts": {key: _usd(value, "Account limit") for key, value in accounts.items()},
                "updated_at": datetime.now(UTC).isoformat(),
            }
            self.studio._write(self._path(), record)
            return self.status(actor)

    def override(self, payload, actor):
        """Lift every limit for the rest of this month, or end an override."""
        self._assert_owner(actor)
        if type(payload.get("enabled")) is not bool:
            raise ValueError("Override is on or off")
        with self.studio.lock:
            record = self.config()
            record.update(
                revision=record["revision"] + 1,
                override_month=_month() if payload["enabled"] else None,
                override_by=(actor or {}).get("nexus_id") if payload["enabled"] else None,
                updated_at=datetime.now(UTC).isoformat(),
            )
            self.studio._write(self._path(), record)
            return self.status(actor)

    # Spend

    def spend(self):
        """This month's priced spend and unknown-cost calls, for the workspace and each account."""
        month = _month()
        cached = self._cache
        # ponytail: re-reads every trace, cached 30 s; keep a running monthly total if traces grow large.
        if cached and cached[0] == month and time.monotonic() - cached[1] < SPEND_CACHE_SECONDS:
            return cached[2]
        from nexus.core.studio_routing import estimate_cost

        table = self.studio.telemetry.pricing_table()
        totals = {"usd": 0.0, "unknown": 0, "accounts": {}}
        for row in self.studio.records("invocation-traces", limit=None):
            if not str(row.get("created_at") or "").startswith(month):
                continue
            usage = row.get("usage") or {}
            usd, source = estimate_cost(
                table,
                row.get("provider"),
                row.get("model"),
                usage.get("prompt_tokens", 0),
                usage.get("completion_tokens", 0),
            )
            if source == "tariff" and not usage:
                usd = None  # tokens not reported: the cost is unknown, not zero
            account = totals["accounts"].setdefault(
                row.get("owner_id") or "desktop", {"usd": 0.0, "unknown": 0}
            )
            for bucket in (totals, account):
                if usd is None:
                    bucket["unknown"] += 1
                else:
                    bucket["usd"] = round(bucket["usd"] + usd, 6)
        self._cache = (month, time.monotonic(), totals)
        return totals

    def _account_limit(self, config, owner):
        if not self.studio.team or not owner:
            return None
        return config["accounts"].get(owner, config["account_usd"])

    @staticmethod
    def _scope(limit, spent, unknown, warn):
        if limit is None:
            state = "none"
        elif spent >= limit:
            state = "reached"
        elif spent >= limit * warn / 100:
            state = "warning"
        else:
            state = "ok"
        return {
            "limit_usd": limit,
            "spent_usd": round(spent, 2),
            "unknown_calls": unknown,
            "state": state,
        }

    def status(self, actor):
        config, spend = self.config(), self.spend()
        owner = self.studio.workbench.owner(actor)
        mine = spend["accounts"].get(owner or "desktop", {"usd": 0.0, "unknown": 0})
        warn = config["warn_percent"]
        result = {
            "month": _month(),
            "revision": config["revision"],
            "warn_percent": warn,
            "override": config.get("override_month") == _month(),
            "can_edit": not self.studio.team or bool(actor and actor["role"] == "owner"),
            "priced": self.studio.telemetry.pricing_table() is not None,
            "workspace": self._scope(config["monthly_usd"], spend["usd"], spend["unknown"], warn),
            "account": self._scope(
                self._account_limit(config, owner), mine["usd"], mine["unknown"], warn
            )
            if self.studio.team
            else None,
            "account_usd": config["account_usd"],
        }
        if result["can_edit"]:
            result["accounts"] = config["accounts"]
        return result

    # Enforcement

    def check(self, owner):
        """Refuse a new model call or linked task once a limit this month is reached."""
        config = self.config()
        account = self._account_limit(config, owner)
        if config["monthly_usd"] is None and account is None:
            return
        if config.get("override_month") == _month():
            return
        spend = self.spend()
        if config["monthly_usd"] is not None and spend["usd"] >= config["monthly_usd"]:
            raise SpendLimitReachedError(
                f"The workspace's monthly spending limit of ${config['monthly_usd']:,.2f} is "
                f"reached (${spend['usd']:,.2f} this month). New model calls resume next month "
                "or when an owner lifts the limit."
            )
        mine = spend["accounts"].get(owner, {}).get("usd", 0.0)
        if account is not None and mine >= account:
            raise SpendLimitReachedError(
                f"Your monthly spending limit of ${account:,.2f} is reached "
                f"(${mine:,.2f} this month). New model calls resume next month or when an "
                "owner lifts the limit."
            )

    def inbox_items(self, actor):
        """(scope, state, title, status) for limits at their warning level or reached."""
        status = self.status(actor)
        if status["override"]:
            return []
        scopes = []
        if status["can_edit"]:
            scopes.append(("workspace", status["workspace"], "Workspace monthly spending"))
        if status["account"]:
            scopes.append(("account", status["account"], "Your monthly spending"))
        return [
            (
                scope,
                values["state"],
                f"{title}: ${values['spent_usd']:,.2f} of ${values['limit_usd']:,.2f}",
                status,
            )
            for scope, values, title in scopes
            if values["state"] in {"warning", "reached"}
        ]
