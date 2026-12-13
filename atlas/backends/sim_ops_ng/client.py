"""Sim-Ops-Ng client: telemetry WebSocket plus direct telecommand sends."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from datetime import datetime, timezone
from typing import Any

import httpx
import websockets
from websockets.exceptions import ConnectionClosed, InvalidStatus

from atlas.triggers import Trigger, coerce_value

from .triggers import SimOpsNgTriggerManager

logger = logging.getLogger("atlas.client")

# WS auth goes in Sec-WebSocket-Protocol: WS_SUBPROTOCOL + prefix + unpadded base64url(password).
WS_SUBPROTOCOL = "sim-ops"
WS_PASSWORD_PREFIX = "sim-ops.password."

# Upper bound on packets one history query fetches, whatever max_points the LLM asks for.
MAX_HISTORY_POINTS = 500


def _ws_subprotocols(password: str) -> list[str]:
    token = base64.urlsafe_b64encode(password.encode()).decode().rstrip("=")
    return [WS_SUBPROTOCOL, WS_PASSWORD_PREFIX + token]


# With the TTC MCU in error the sim broadcasts scrubbed (fake-looking) telemetry.
MCU_ERROR_NOTE = (
    "The TTC MCU is in error (ttc_mcu = error): spacecraft telemetry is SCRUBBED. "
    "AOCS/EPS/DHS/payload values (e.g. eps_acu = control_err, eps_pdu = error, "
    "eps_power_status = power_critical, battery DoD / memory 0, chains '0') are "
    "placeholders, NOT real faults. Only high-priority commands (HPTC) are processed; "
    "others are released but unconfirmed (u:ACC u:EXE). Recover with TC_EPS_042 "
    "(eps_power_cycle_ttc)."
)

# Added to snapshots while the WebSocket is down, so stale values aren't reported as live.
STALE_TELEMETRY_NOTE = (
    "NOT connected to the telemetry stream: these are the LAST KNOWN values, not live "
    "telemetry, and may be out of date. Say so when reporting them, and do not treat the "
    "uplink as ready or rely on them for commanding until the connection is back."
)


def _ack_summary(status: str | None) -> str:
    """Translate a 3-part ack string (e.g. "g:REL w:ACC r:EXE") to plain language."""
    if not status or ":" not in status:
        return str(status) if status else "no acknowledgement"
    words = {"g": "successful", "w": "warning", "r": "failed", "u": "unconfirmed"}
    labels = {"REL": "Release", "ACC": "Accept", "EXE": "Execution"}
    parts = []
    for tok in status.split():
        prefix, _, name = tok.partition(":")
        label = labels.get(name.upper())
        if label:
            parts.append(f"{label}: {words.get(prefix.lower(), prefix)}")
    return ", ".join(parts) if parts else status


def _ack_failed(status: str | None) -> bool:
    """Whether any part of a 3-part ack failed."""
    return any(tok.lower().startswith("r:") for tok in str(status or "").split())


def _error_detail(resp: httpx.Response) -> str:
    """Best-effort reason (`detail`) from a non-2xx API response."""
    try:
        body = resp.json()
        if isinstance(body, dict) and body.get("detail"):
            return str(body["detail"])
    except Exception:  # noqa: BLE001 (non-JSON body), pylint: disable=broad-exception-caught
        pass
    text = (resp.text or "").strip()
    return text or f"HTTP {resp.status_code}"


class SimOpsNgClient:  # pylint: disable=too-many-instance-attributes
    # Owns connection, telemetry snapshot, trigger and TC-lock state for the backend.
    def __init__(
        self,
        ws_url: str,
        api_url: str,
        password: str,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.ws_url = ws_url
        self.api_url = api_url.rstrip("/")
        self.password = password
        # Optional httpx transport override (tests inject an httpx.MockTransport).
        self._transport = transport

        self.connected: bool = False
        # Set when the sim API refuses our password, so the UI can prompt for a new one.
        self.auth_rejected: bool = False
        # Latest values pulled from the broadcast state, matching MCS field names.
        self.latest: dict[str, Any] = {
            "ts": None,
            "running": None,
            "paused": None,
            "error": None,
            "scenario": None,
            "breakpoint": None,
            "spacecraft": None,
            "ground_station": None,
            "tc_stack": [],
            "tc_history": [],
            "data_proxy": None,
            "sle_connected": None,
        }
        self._stop = asyncio.Event()
        # Operator-defined telemetry event triggers, evaluated on each broadcast.
        self.triggers = SimOpsNgTriggerManager()
        # Serialises ATLAS's own sends so the ack read-back is unambiguous.
        self._tc_lock = asyncio.Lock()
        # Strong refs to trigger-action tasks; the loop only keeps weak ones.
        self._bg_tasks: set[asyncio.Task] = set()

    # -- telemetry ---------------------------------------------------------

    async def run(self) -> None:
        """Background loop: stay connected to the telemetry WebSocket."""
        while not self._stop.is_set():
            # Rebuilt per attempt so a set_password() change applies on reconnect.
            try:
                async with websockets.connect(
                    self.ws_url,
                    max_size=None,
                    subprotocols=_ws_subprotocols(self.password),
                ) as ws:
                    self.connected = True
                    self.auth_rejected = False
                    logger.info("Connected to telemetry WebSocket %s", self.ws_url)
                    async for raw in ws:
                        self._ingest(raw)
                        await self._check_triggers()
            # CancelledError is a BaseException, so the broad except below won't swallow it.
            except InvalidStatus as exc:
                # Handshake refused (sim API closes before accept on bad password → HTTP 403).
                code = getattr(getattr(exc, "response", None), "status_code", None)
                if code in (401, 403):
                    self.auth_rejected = True
                logger.warning("Telemetry WebSocket handshake refused (status %s)", code)
            except ConnectionClosed as exc:
                # Closed after accept: code 1008 is the auth rejection / forced disconnect.
                if exc.code == 1008:
                    self.auth_rejected = True
                logger.warning("Telemetry WebSocket closed: %s", exc)
            # Keep reconnecting on any failure.
            except Exception as exc:  # noqa: BLE001, pylint: disable=broad-exception-caught
                logger.warning("Telemetry WebSocket error: %s", exc)
            finally:
                self.connected = False
            if not self._stop.is_set():
                await asyncio.sleep(2)

    def set_password(self, password: str) -> None:
        """Update the telemetry password; the next reconnect uses it."""
        self.password = password
        self.auth_rejected = False

    def stop(self) -> None:
        """Stop the telemetry loop and cancel in-flight trigger sends."""
        self._stop.set()
        for task in list(self._bg_tasks):
            task.cancel()

    def health(self) -> dict[str, Any]:
        # `connected`/`status_text` feed the UI status dot; the rest is for web/extension.js.
        return {
            "connected": self.connected,
            "status_text": "telemetry live" if self.connected else "telemetry offline",
            "telemetry_connected": self.connected,
            "auth_rejected": self.auth_rejected,
        }

    def _ingest(self, raw: str | bytes) -> None:
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            return
        if not isinstance(data, dict):
            return
        # Only state broadcasts carry telemetry; mirror MCS's "set if present".
        for key in (
            "ts",
            "running",
            "paused",
            "error",
            "scenario",
            "breakpoint",
            "spacecraft",
            "ground_station",
            "tc_stack",
            "tc_history",
            "data_proxy",
            "sle_connected",
        ):
            if key in data:
                self.latest[key] = data[key]

    # -- event triggers ----------------------------------------------------

    async def _check_triggers(self) -> None:
        """Evaluate triggers on the latest state; dispatch fired actions in the background."""
        try:
            fired = self.triggers.evaluate(self.latest)
        # Never let a bad trigger break ingest.
        except Exception as exc:  # noqa: BLE001, pylint: disable=broad-exception-caught
            logger.warning("Trigger evaluation error: %s", exc)
            return
        for trig, event in fired:
            if trig.payload:
                task = asyncio.create_task(self._fire_action(trig, event))
                self._bg_tasks.add(task)
                task.add_done_callback(self._bg_tasks.discard)

    async def _fire_action(self, trig: Trigger, event: dict[str, Any]) -> None:
        """Auto-send a fired trigger's telecommand and record the outcome."""
        try:
            tc = trig.payload or {}
            result = await self.send_tc(
                tc["command"], tc.get("control") or "", tc.get("value") or ""
            )
        # Surface the failure, don't crash the loop.
        except Exception as exc:  # noqa: BLE001, pylint: disable=broad-exception-caught
            event["status"] = "failed"
            event["detail"] = str(exc)
            logger.warning("Trigger %s action failed: %s", trig.id, exc)
            return
        error = result.get("error")
        status_str = result.get("status")
        if error:
            event["status"] = "failed"
            event["detail"] = error
            return
        ack = _ack_summary(status_str)
        event["ack"] = ack
        # A telecommand with any failed part (r:REL / r:ACC / r:EXE) is a failed action.
        event["status"] = "failed" if _ack_failed(status_str) else "sent"

    def _no_spacecraft_reason(self) -> str:
        """Explain why spacecraft telemetry is null (disconnected, stopped, or no lock)."""
        if not self.connected:
            return (
                "Not connected to the telemetry stream, so no spacecraft telemetry is "
                "available. The sim API or the simulation may be down."
            )
        if self.latest.get("ts") is None:
            return (
                "No telemetry has been received yet; the simulation appears to be "
                "stopped or not broadcasting (no ts). It likely needs to be "
                "started before any telemetry (spacecraft or ground station) will flow."
            )
        if self.latest.get("error"):
            return (
                "The simulation loop crashed and stopped "
                f"({self.latest['error']}); it must be restarted by the instructor."
            )
        if self.latest.get("running") is False:
            return "The simulation is stopped; start it to get live spacecraft telemetry."
        gs = self.latest.get("ground_station") or {}
        status_dl = gs.get("status_dl")
        if status_dl and status_dl != "FRAME_LOCK":
            return (
                "No downlink frame lock (the spacecraft is between passes), so no "
                f"spacecraft telemetry is flowing (status_dl={status_dl!r}). It resumes "
                "at the next AOS; check next_pass_start via get_ground_station_status."
            )
        return "Spacecraft telemetry is currently unavailable (no downlink / not frame-locked)."

    def snapshot(self, section: str | None = None) -> dict[str, Any]:
        """Return current telemetry (optionally one section), flagged stale while disconnected."""
        out = self._snapshot(section)
        if not self.connected:
            out["connected"] = False
            out["telemetry_stale"] = STALE_TELEMETRY_NOTE
        return out

    def _snapshot(self, section: str | None) -> dict[str, Any]:
        sc = self.latest.get("spacecraft")
        if not section:
            snap = {
                "connected": self.connected,
                "ts": self.latest.get("ts"),
                **self._sim_status(),
                "data_proxy": self.latest.get("data_proxy"),
                "sle_connected": self.latest.get("sle_connected"),
                "spacecraft": sc,
                "ground_station": self.latest.get("ground_station"),
                "tc_stack": self.latest.get("tc_stack"),
                "tc_history": self.latest.get("tc_history"),
            }
            if sc is None:
                snap["spacecraft_unavailable"] = self._no_spacecraft_reason()
            elif self._mcu_in_error(sc):
                snap["telemetry_scrubbed"] = MCU_ERROR_NOTE
            return snap

        key = section.strip().lower()
        direct_key = {
            "ground_station": "ground_station",
            "gs": "ground_station",
            "tc_history": "tc_history",
            "history": "tc_history",
            "tc_stack": "tc_stack",
            "stack": "tc_stack",
        }.get(key)
        if direct_key:
            return {direct_key: self.latest.get(direct_key)}
        if key in ("sim", "sim_state"):
            return self._sim_status()

        # Spacecraft subsystem prefix.
        prefix = {"payload": "pl"}.get(key, key)
        if sc is None:
            return {
                "spacecraft": None,
                "spacecraft_unavailable": self._no_spacecraft_reason(),
            }
        subset = {k: v for k, v in sc.items() if k.startswith(prefix + "_")}
        if not subset:
            return {
                "note": f"No telemetry fields found for section {section!r}.",
                "available_prefixes": ["aocs", "ttc", "eps", "dhs", "pl"],
            }
        out: dict[str, Any] = {section: subset}
        if self._mcu_in_error(sc):
            out["telemetry_scrubbed"] = MCU_ERROR_NOTE
        return out

    def _sim_status(self) -> dict[str, Any]:
        """Simulation lifecycle fields: running/paused, crash error, scenario/breakpoint."""
        scenario = self.latest.get("scenario")
        breakpoint_ = self.latest.get("breakpoint")
        return {
            "running": self.latest.get("running"),
            "paused": self.latest.get("paused"),
            "sim_error": self.latest.get("error"),
            "scenario": scenario.get("name") if isinstance(scenario, dict) else None,
            "breakpoint": breakpoint_.get("name") if isinstance(breakpoint_, dict) else None,
        }

    @staticmethod
    def _mcu_in_error(sc: dict[str, Any]) -> bool:
        return str(sc.get("ttc_mcu", "")).lower() == "error"

    def _scenario_bucket_prefix(self) -> str | None:
        """Object-store bucket prefix for the active scenario (``sim-<name>-``)."""
        scenario = self.latest.get("scenario")
        name = scenario.get("name") if isinstance(scenario, dict) else None
        return f"sim-{name}-" if name else None

    # -- HTTP ----------------------------------------------------------------

    def _http(self, timeout: float) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self.api_url,
            timeout=timeout,
            transport=self._transport,
            headers={"x-user-password": self.password},
        )

    # -- telecommands ------------------------------------------------------

    @staticmethod
    async def _post_send(http: httpx.AsyncClient, body: dict[str, Any]) -> dict[str, Any]:
        """Execute one TC via POST /api/tc-stack/send; errors say if the outcome is unknown."""
        try:
            resp = await http.post("/api/tc-stack/send", json=body)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
            # The request never reached the sim API.
            return {"error": f"Not sent: could not reach the sim API ({exc!r})."}
        except httpx.HTTPError as exc:
            return {
                "error": f"Outcome unknown: the request to the sim API failed mid-way "
                f"({exc!r}). The telecommand MAY have executed; check tc_history "
                "before sending it again."
            }
        if resp.status_code >= 500:
            # e.g. a proxy's 502/504 while the sim was still running the command.
            return {
                "error": f"Outcome unknown: the sim API returned HTTP {resp.status_code} "
                f"({_error_detail(resp)}). The telecommand MAY have executed; check "
                "tc_history before sending it again."
            }
        if resp.status_code >= 400:
            return {"error": f"Not sent: {_error_detail(resp)}"}
        try:
            body_out = resp.json() or {}
        # Non-JSON body.
        except Exception:  # noqa: BLE001, pylint: disable=broad-exception-caught
            body_out = {}
        if not isinstance(body_out, dict):
            body_out = {}
        return {"status": body_out.get("status"), "command": body_out.get("command")}

    async def _await_tc_ack(
        self, prev_ts: Any, command: str, timeout: float
    ) -> dict[str, Any] | None:
        """Poll tc_history for our command's ack; None on timeout."""
        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline:
            history = self.latest.get("tc_history") or []
            head = history[0] if isinstance(history, list) and history else None
            # A malformed entry is skipped, never raised: send_tc must not raise.
            if isinstance(head, dict):
                if head.get("ts") != prev_ts and head.get("command") in (command, None):
                    return {
                        "command": head.get("command", command),
                        "status": head.get("status"),
                        "ts": head.get("ts"),
                    }
            await asyncio.sleep(0.2)
        return None

    async def send_tc(
        self, command: str, control: str, value: Any, timeout: float = 8.0
    ) -> dict[str, Any]:
        """Send one TC and return its ack; never raises on API or network failures."""
        # Serialise our sends so the tc_history fallback can't catch a concurrent ack.
        async with self._tc_lock:
            history = self.latest.get("tc_history") or []
            head = history[0] if isinstance(history, list) and history else None
            prev_ts = head.get("ts") if isinstance(head, dict) else None

            body = {
                "system": "spacecraft",
                "control": control,
                "value": coerce_value(value),
                "command": command,
            }
            async with self._http(timeout) as http:
                result = await self._post_send(http, body)
            if "error" in result:
                return {"command": command, "status": None, "error": result["error"]}
            exec_status = result["status"]

            # The response carries the ack inline; it is the source of truth.
            if exec_status and ":" in exec_status:
                return {"command": command, "status": exec_status}

            # Fallback: best-effort read of our ack from the telemetry tc_history.
            ack = await self._await_tc_ack(prev_ts, command, timeout)
            if ack is not None:
                return ack

            return {
                "command": command,
                "status": exec_status,
                "note": "Command executed; acknowledgement not yet confirmed in telemetry.",
            }

    # -- historical packets ------------------------------------------------

    def _resolve_packet_window(
        self, lookback_seconds: int | None, start_ts: int | None, end_ts: int | None
    ) -> dict[str, Any]:
        """Anchor and normalize the packet window to simulation time."""
        ref_ts = end_ts if end_ts is not None else self.latest.get("ts")
        if ref_ts is None:
            return {
                "note": "No simulation time available yet (no live telemetry); "
                "cannot anchor the history window. Provide explicit start_ts/end_ts.",
                "packets": [],
            }
        ref_ts = int(ref_ts)
        if start_ts is None:
            window = lookback_seconds if lookback_seconds is not None else 600
            start_ts = ref_ts - int(window)
        else:
            start_ts = int(start_ts)
        end_ts = ref_ts
        if start_ts > end_ts:
            start_ts, end_ts = end_ts, start_ts
        return {"ref_ts": ref_ts, "start_ts": start_ts, "end_ts": end_ts}

    async def _list_packets_in_window(
        self,
        http: httpx.AsyncClient,
        suffixes: tuple[str, ...],
        start_ts: float,
        end_ts: float,
    ) -> list[tuple[str, str, int]] | dict[str, Any]:
        """List in-window `(bucket, name, ts)` objects for the active scenario."""
        prefix = self._scenario_bucket_prefix()
        try:
            listing = await http.get("/api/obj-store/tm")
            listing.raise_for_status()
            buckets = listing.json()
        except Exception as exc:  # noqa: BLE001, pylint: disable=broad-exception-caught
            return {"error": f"Could not list packets from the object store: {exc}"}

        if not isinstance(buckets, list):
            return {"error": "Unexpected object-store listing (not a list of buckets)."}

        in_range: list[tuple[str, str, int]] = []
        for entry in buckets:
            # Skip malformed entries rather than fail the whole listing.
            if not isinstance(entry, dict):
                continue
            bucket = entry.get("bucket")
            if not isinstance(bucket, str) or not bucket.endswith(suffixes):
                continue
            if prefix and not bucket.startswith(prefix):
                continue
            names = entry.get("data")
            for name in names if isinstance(names, list) else []:
                try:
                    ts = int(str(name).partition("-")[0])
                except ValueError:
                    continue
                if start_ts <= ts <= end_ts:
                    in_range.append((bucket, str(name), ts))
        in_range.sort(key=lambda packet: packet[2])
        return in_range

    @staticmethod
    def _sample_window(
        in_range: list[tuple[str, str, int]], max_points: int
    ) -> tuple[list[tuple[str, str, int]], bool]:
        """Evenly down-sample to at most ``max_points``, keeping the endpoints."""
        total_in_range = len(in_range)
        if not 0 < max_points < total_in_range:
            return in_range, False
        step = (total_in_range - 1) / (max_points - 1) if max_points > 1 else total_in_range
        idxs = sorted({int(round(i * step)) for i in range(max_points)})
        return [in_range[i] for i in idxs], True

    @staticmethod
    async def _fetch_packet(
        http: httpx.AsyncClient,
        sem: asyncio.Semaphore,
        fields: list[str] | None,
        packet: tuple[str, str, int],
    ) -> dict[str, Any] | None:
        """Fetch and decode one stored packet, narrowing TM payloads to ``fields``."""
        bucket, name, ts = packet
        async with sem:
            try:
                resp = await http.get(f"/api/obj-store/sp/{bucket}/{name}")
                resp.raise_for_status()
                decoded = resp.json()
            # Skip individual bad packets.
            except Exception:  # noqa: BLE001, pylint: disable=broad-exception-caught
                return None
        payload = decoded.get("payload") if isinstance(decoded, dict) else None
        kind = "tc" if bucket.endswith("-tc") else "tm"
        if kind == "tm" and fields and isinstance(payload, dict):
            payload = {"ts": payload.get("ts", ts), **{f: payload.get(f) for f in fields}}
        return {"ts": ts, "type": kind, "payload": payload}

    # Orchestrates the helpers above; splitting further wouldn't reduce arguments.
    # pylint: disable-next=too-many-arguments,too-many-positional-arguments,too-many-locals
    async def get_packet_history(
        self,
        lookback_seconds: int | None = None,
        start_ts: int | None = None,
        end_ts: int | None = None,
        fields: list[str] | None = None,
        packet_type: str = "tm",
        max_points: int = 60,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        """Fetch sampled TM/TC packets from the object store (simulation time)."""
        ptype = (packet_type or "tm").strip().lower()
        if ptype not in ("tm", "tc", "both"):
            return {"error": f"Invalid packet_type {packet_type!r}; use 'tm', 'tc' or 'both'."}
        suffixes = {"tm": ("-tm",), "tc": ("-tc",), "both": ("-tm", "-tc")}[ptype]

        window = self._resolve_packet_window(lookback_seconds, start_ts, end_ts)
        if "ref_ts" not in window:
            return window
        ref_ts, start_ts, end_ts = window["ref_ts"], window["start_ts"], window["end_ts"]

        async with self._http(timeout) as http:
            in_range = await self._list_packets_in_window(http, suffixes, start_ts, end_ts)
            if isinstance(in_range, dict):
                return in_range
            total_in_range = len(in_range)
            # Clamp both ways: a zero/negative value can't disable the bound, nor a huge one.
            points = max(1, min(max_points, MAX_HISTORY_POINTS))
            selected, sampled = self._sample_window(in_range, points)

            # Fetch the selected packets concurrently (bounded).
            sem = asyncio.Semaphore(8)
            results = await asyncio.gather(
                *(self._fetch_packet(http, sem, fields, packet) for packet in selected)
            )

        packets = [r for r in results if r is not None]
        return {
            "reference_ts": ref_ts,
            "start_ts": start_ts,
            "end_ts": end_ts,
            "packet_type": ptype,
            "count": len(packets),
            "total_in_range": total_in_range,
            "sampled": sampled,
            "packets": packets,
        }

    @staticmethod
    def _group_into_passes(tss: list[int], max_gap_seconds: int) -> list[list[int]]:
        """Split sorted timestamps into contiguous runs separated by large gaps."""
        groups: list[list[int]] = [[tss[0]]]
        for prev, cur in zip(tss, tss[1:]):
            if cur - prev > max_gap_seconds:
                groups.append([cur])
            else:
                groups[-1].append(cur)
        return groups

    @staticmethod
    def _label_passes(passes: list[dict[str, Any]]) -> None:
        """Label passes in place, relative to "now": current, last, previous, ...."""
        completed = 0
        ordinal = ["last", "previous"]
        for p in passes:
            if p["is_current"]:
                p["label"] = "current"
            else:
                p["label"] = (
                    ordinal[completed]
                    if completed < len(ordinal)
                    else f"{completed + 1} passes ago"
                )
                completed += 1

    async def detect_passes(
        self,
        max_gap_seconds: int = 300,
        max_passes: int = 10,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        """Group stored TM packets into passes, split on timestamp gaps, newest first."""
        async with self._http(timeout) as http:
            listed = await self._list_packets_in_window(
                http, ("-tm",), float("-inf"), float("inf")
            )
        if isinstance(listed, dict):
            return listed
        tss = [ts for _, _, ts in listed]
        if not tss:
            return {"passes": [], "note": "No telemetry packets stored yet."}

        groups = self._group_into_passes(tss, max_gap_seconds)

        current_ts = self.latest.get("ts")
        current_ts = int(current_ts) if current_ts is not None else None

        passes = []
        for g in groups:
            begin, end = g[0], g[-1]
            is_current = current_ts is not None and begin <= current_ts <= end + max_gap_seconds
            passes.append(
                {
                    "begin_ts": begin,
                    "end_ts": end,
                    "begin_utc": datetime.fromtimestamp(begin, tz=timezone.utc).isoformat(),
                    "end_utc": datetime.fromtimestamp(end, tz=timezone.utc).isoformat(),
                    "duration_s": end - begin,
                    "packet_count": len(g),
                    "is_current": is_current,
                }
            )

        passes.reverse()  # most recent first
        passes = passes[:max_passes]
        self._label_passes(passes)

        return {
            "current_sim_ts": current_ts,
            "max_gap_seconds": max_gap_seconds,
            "count": len(passes),
            "passes": passes,
        }
