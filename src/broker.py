"""Mirror the paper position onto an OANDA practice (demo) account.

Off unless BROKER_MODE=demo. There is no live mode: the practice server URL is
fixed below, and a live token is refused by that server. Pointing this at real
money needs a code change, on purpose.

The broker is the source of truth for what is actually open, so every call
starts by reading OANDA's open trades on the instrument. That makes a rerun
safe: it never opens a second position, and a close that failed last hour is
retried this hour.

Nothing in here may fail the hourly run. Every error becomes a note.

Environment:
    BROKER_MODE       off (default) | demo
    OANDA_API_TOKEN   personal access token from the OANDA hub (practice)
    OANDA_ACCOUNT_ID  e.g. 101-004-12345678-001, shown on the hub dashboard
    OANDA_INSTRUMENT  the market, default BCO_USD (Brent). See oanda_check.
    OANDA_UNITS       units per trade (barrels for BCO_USD), capped at
                      config.BROKER_MAX_UNITS
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime, time as dtime, timedelta, timezone
from typing import List, Optional
from zoneinfo import ZoneInfo

import requests

from . import config

PRACTICE_URL = "https://api-fxpractice.oanda.com/v3"
DEFAULT_INSTRUMENT = "BCO_USD"


# OANDA's Brent CFD follows ICE Brent, not the CME calendar the paper rules use.
# ICE Brent has a daily close from 23:00 to 01:00 London time, which is 23:00 to
# 01:00 UTC in winter (GMT) and 22:00 to 00:00 UTC in British summer time. OANDA
# rejects orders in that window with MARKET_HALTED (seen 2026-12-08 00:05 UTC).
# Derived from that rejection and ICE's published hours, not read from OANDA: its
# v20 API exposes only a per-quote `tradeable` flag, no schedule, and the pricing
# endpoint needs the account token.
LONDON = ZoneInfo("Europe/London")
HALT_START_HOUR = 23
HALT_END_HOUR = 1
RETRY_AFTER_REOPEN = timedelta(minutes=1)
UNKNOWN_HALT_RETRY = timedelta(minutes=10)
RETRY_WORKFLOW = "broker_retry.yml"


class BrokerError(Exception):
    pass


def halt_reopen(now_utc: datetime) -> Optional[datetime]:
    """When OANDA Brent reopens (UTC) if `now_utc` is inside the daily halt, else None."""
    local = now_utc.astimezone(LONDON)
    if local.hour >= HALT_START_HOUR:
        day = local.date() + timedelta(days=1)
    elif local.hour < HALT_END_HOUR:
        day = local.date()
    else:
        return None
    return datetime.combine(day, dtime(HALT_END_HOUR), tzinfo=LONDON).astimezone(timezone.utc)


def is_halt_note(note: str) -> bool:
    """True when a sync note says the order waited on, or was refused by, a market halt."""
    if note.startswith("oanda_demo=deferred_halt"):
        return True
    return note.startswith("oanda_demo_error") and (
        "MARKET_HALTED" in note or "not tradeable" in note)


def retry_time(note: str, now_utc: datetime) -> Optional[datetime]:
    """When a retry should run for this note, or None if none is needed."""
    if not is_halt_note(note):
        return None
    reopen = halt_reopen(now_utc)
    return reopen + RETRY_AFTER_REOPEN if reopen else now_utc + UNKNOWN_HALT_RETRY


def dispatch_retry(not_before: datetime, http=None) -> str:
    """Ask GitHub to run broker_retry.yml at `not_before`. Fail soft, returns a log line."""
    token = (os.environ.get("GITHUB_TOKEN") or "").strip()
    repo = (os.environ.get("GITHUB_REPOSITORY") or "").strip()
    if not (token and repo):
        return "oanda_retry=not_dispatched:no_github_token"
    ref = (os.environ.get("GITHUB_REF_NAME") or "main").strip()
    when = not_before.astimezone(timezone.utc)
    try:
        resp = (http or requests).post(
            "https://api.github.com/repos/%s/actions/workflows/%s/dispatches" % (repo, RETRY_WORKFLOW),
            json={"ref": ref, "inputs": {"not_before": when.isoformat()}},
            headers={"Authorization": "Bearer %s" % token, "Accept": "application/vnd.github+json"},
            timeout=config.HTTP_TIMEOUT_SECONDS,
        )
        if resp.status_code == 204:
            return "oanda_retry=dispatched:%s" % when.strftime("%H:%MZ")
        return "oanda_retry=not_dispatched:http_%s" % resp.status_code
    except Exception as exc:  # noqa: BLE001 - never fail the run
        return "oanda_retry=not_dispatched:%s" % type(exc).__name__


def mode() -> str:
    value = (os.environ.get("BROKER_MODE") or "off").strip().lower()
    return value if value in ("off", "demo") else "off"


@dataclass
class OpenPosition:
    deal_id: str  # OANDA trade id
    side: str  # long | short
    size: float  # units, always positive


class Oanda:
    """The handful of OANDA v20 REST calls this needs, nothing more."""

    def __init__(self, http=None, base_url: str = PRACTICE_URL):
        self.http = http or requests.Session()
        self.base = base_url
        self.token = (os.environ.get("OANDA_API_TOKEN") or "").strip()
        self.account = (os.environ.get("OANDA_ACCOUNT_ID") or "").strip()

    def _call(self, method: str, path: str, body=None) -> dict:
        resp = self.http.request(
            method, "%s/accounts/%s%s" % (self.base, self.account, path), json=body,
            headers={
                "Authorization": "Bearer %s" % self.token,
                "Content-Type": "application/json",
                "Accept-Datetime-Format": "RFC3339",
            },
            timeout=config.HTTP_TIMEOUT_SECONDS,
        )
        if resp.status_code >= 400:
            raise BrokerError("%s %s -> %s %s" % (method, path, resp.status_code, resp.text[:200]))
        try:
            return resp.json() if resp.text else {}
        except ValueError:
            return {}

    def login(self) -> None:
        """No session to open; check the settings and that the account answers."""
        if not (self.token and self.account):
            raise BrokerError("missing OANDA_API_TOKEN or OANDA_ACCOUNT_ID")
        self._call("GET", "/summary")

    def positions(self, instrument: str) -> List[OpenPosition]:
        data = self._call("GET", "/openTrades")
        out = []
        for trade in data.get("trades", []):
            if trade.get("instrument") != instrument:
                continue
            units = float(trade.get("currentUnits") or 0)
            if units == 0:
                continue
            out.append(OpenPosition(
                deal_id=str(trade.get("id", "")),
                side="long" if units > 0 else "short",
                size=abs(units),
            ))
        return out

    def instruments(self, names: Optional[str] = None) -> list:
        path = "/instruments" + ("?instruments=%s" % names if names else "")
        return self._call("GET", path).get("instruments", [])

    def quote(self, instrument: str) -> dict:
        prices = self._call("GET", "/pricing?instruments=%s" % instrument).get("prices", [])
        if not prices:
            raise BrokerError("no OANDA quote for %s" % instrument)
        price = prices[0]
        if price.get("tradeable") is False:
            raise BrokerError("%s not tradeable now" % instrument)
        try:
            return {"bid": float(price["bids"][0]["price"]), "ask": float(price["asks"][0]["price"])}
        except (KeyError, IndexError, ValueError, TypeError):
            raise BrokerError("no OANDA quote for %s" % instrument)

    @staticmethod
    def _filled(data: dict) -> dict:
        fill = data.get("orderFillTransaction")
        if not fill:
            cancel = data.get("orderCancelTransaction") or data.get("orderRejectTransaction") or {}
            raise BrokerError("rejected: %s" % (cancel.get("reason") or cancel.get("rejectReason") or "unknown"))
        return fill

    def open(self, instrument: str, side: str, units: float) -> dict:
        quote = self.quote(instrument)
        info = self.instruments(instrument)
        precision = int((info[0] if info else {}).get("displayPrecision", 3))
        band = config.BROKER_STOP_PCT / 100.0
        stop = quote["bid"] * (1 - band) if side == "long" else quote["ask"] * (1 + band)
        signed = units if side == "long" else -units
        fill = self._filled(self._call("POST", "/orders", {"order": {
            "type": "MARKET",
            "instrument": instrument,
            "units": _units_str(signed),
            "timeInForce": "FOK",
            "positionFill": "OPEN_ONLY",
            "stopLossOnFill": {"price": "%.*f" % (precision, stop), "timeInForce": "GTC"},
        }}))
        trade_id = (fill.get("tradeOpened") or {}).get("tradeID", "")
        return {"dealId": trade_id, "level": fill.get("price")}

    def close(self, position: OpenPosition) -> dict:
        fill = self._filled(self._call("PUT", "/trades/%s/close" % position.deal_id, {"units": "ALL"}))
        return {"dealId": position.deal_id, "level": fill.get("price")}


def _units_str(units: float) -> str:
    return str(int(units)) if float(units).is_integer() else str(units)


def stake() -> float:
    try:
        units = float(os.environ.get("OANDA_UNITS") or 1)
    except ValueError:
        raise BrokerError("OANDA_UNITS is not a number")
    if units <= 0 or units > config.BROKER_MAX_UNITS:
        raise BrokerError("OANDA_UNITS %s outside 0 to %s" % (units, config.BROKER_MAX_UNITS))
    return units


def sync(desired: str, allow_open: bool, client: Optional[Oanda] = None,
         halted_until: Optional[datetime] = None) -> str:
    """Make OANDA match the paper position and return a note for the signals row.

    Closes anything on the instrument that disagrees with `desired`. Opens only
    when the paper rules just entered (`allow_open`), so a missed entry is never
    chased at a worse price later.

    `halted_until` is set while OANDA is in its known daily halt: the reads still
    run, but an order that would be needed is not sent, the note says
    `deferred_halt`, and the caller schedules a retry for the reopen.
    """
    if mode() == "off":
        return ""
    tag = "oanda_demo"
    try:
        instrument = (os.environ.get("OANDA_INSTRUMENT") or DEFAULT_INSTRUMENT).strip()
        client = client or Oanda()
        client.login()

        held = client.positions(instrument)
        remaining = [p for p in held if p.side == desired]
        stale = [p for p in held if p.side != desired]
        needs_open = desired in ("long", "short") and not remaining and allow_open
        if halted_until and (stale or needs_open):
            return "%s=deferred_halt" % tag

        done = []
        for pos in stale:
            result = client.close(pos)
            done.append("closed:%s@%s" % (pos.deal_id, result.get("level")))

        if desired in ("long", "short") and not remaining:
            if allow_open:
                result = client.open(instrument, desired, stake())
                done.append("opened:%s:%s@%s" % (desired, result.get("dealId"), result.get("level")))
            else:
                done.append("out_of_sync_no_position")

        return "%s=%s" % (tag, ",".join(done) or "in_sync")
    except Exception as exc:  # noqa: BLE001 - the broker must never fail the run
        return ("%s_error=%s: %s" % (tag, type(exc).__name__, exc))[:240]
