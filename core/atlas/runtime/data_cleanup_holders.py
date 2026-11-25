"""Runtime holders that must be gone before a profile's data is erased.

Planning says *what* may be deleted; this module answers *whether anyone is still using it*, and it
answers in one direction only — any uncertainty refuses the wipe.

Six gates, evaluated in an order that avoids doing harm while checking:

1. **control identity** — the control socket's ``identify`` answer must name this home.  A pid file
   with no answering socket is refused, not assumed dead;
2. **supervisor** — a gateway owned by systemd, launchd, the desktop app or another external
   supervisor is refused: it would be relaunched immediately;
5. **profile scope** — a gateway serving more than this home is refused *before* any drain request,
   so a multi-profile process is never paused on behalf of one profile;
3. **process identity** — the recorded pid and its create time must both be readable and must match
   the live process (pid reuse is a real hazard), and the gateway must accept the drain request
   with an answer naming that same pid;
4. **drain confirmation** — within a bounded window the pid must be gone (or replaced by a process
   with a different create time), the control socket must not answer, and the pid file must be
   gone;
6. **spawn ledger** — a ``serve``/``dashboard`` backend recorded in the ledger and still running
   refuses the wipe; an unreadable ledger refuses it too.

The sixth gate follows the reference semantics: a backend's recorded profile is its initial UI
selection, not its write scope, so any running backend refuses every profile wipe.
"""

from __future__ import annotations

import json
import logging
import os
import socket
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

__all__ = [
    "ControlError",
    "GateOutcome",
    "HolderDecision",
    "check_holders",
    "identify_control_socket",
    "process_alive",
    "process_create_time",
    "read_pid_file",
    "request_drain",
]

log = logging.getLogger(__name__)

GATE_NAMES = (
    "1-control-identity",
    "2-supervisor",
    "3-process-identity",
    "4-drain-confirmation",
    "5-profile-scope",
    "6-spawn-ledger",
)
_BACKEND_PURPOSES = frozenset({"serve", "dashboard"})
_CREATE_TIME_TOLERANCE = 1.0
_DRAIN_TIMEOUT_DEFAULT = 30.0
_IDENTITY_TIMEOUT_DEFAULT = 2.0
_POLL_INTERVAL_DEFAULT = 0.05

ProcessProbe = Callable[[int], bool]
CreateTimeProbe = Callable[[int], float | None]
SupervisorProbe = Callable[[Path], str | None]


class ControlError(RuntimeError):
    """The control channel (or a record read from the home) cannot be trusted."""


@dataclass(frozen=True)
class GateOutcome:
    """One gate's verdict and the human-readable reason for it."""

    name: str
    ok: bool
    detail: str


@dataclass(frozen=True)
class HolderDecision:
    """The six gate outcomes; ``ok`` is true only when every gate passed."""

    home: str
    ok: bool
    gates: tuple[GateOutcome, ...]

    def gate(self, name: str) -> GateOutcome | None:
        for outcome in self.gates:
            if outcome.name == name:
                return outcome
        return None


# --------------------------------------------------------------------------- configuration


def _config_float(key: str, default: float) -> float:
    try:
        from atlas.config import get_config

        return float(get_config().get(key, default))
    except Exception:  # noqa: BLE001 - configuration must never bypass a safety gate
        return default


# --------------------------------------------------------------------------- control channel


def _control_endpoint(home: Path) -> tuple[str, object] | None:
    """``("tcp", (host, port))`` from ``control.json`` or ``("unix", path)`` from ``control.sock``."""  # noqa: E501
    unix_path = home / "control.sock"
    if unix_path.exists():
        return "unix", unix_path
    config_path = home / "control.json"
    try:
        document = json.loads(config_path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise ControlError(f"unreadable control endpoint {config_path}: {exc}") from exc
    if not isinstance(document, dict):
        raise ControlError(f"control endpoint {config_path} is not an object")
    host = document.get("host")
    port = document.get("port")
    if not isinstance(host, str) or not isinstance(port, int) or isinstance(port, bool):
        raise ControlError(f"control endpoint {config_path} lacks host/port")
    return "tcp", (host, port)


def _connect(endpoint: tuple[str, object], timeout: float) -> socket.socket:
    kind, target = endpoint
    if kind == "tcp":
        host, port = target  # type: ignore[misc]
        return socket.create_connection((host, port), timeout=timeout)
    if not hasattr(socket, "AF_UNIX"):
        raise ControlError("a unix control socket exists but this interpreter has no AF_UNIX")
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect(str(target))
    except OSError:
        sock.close()
        raise
    return sock


def _exchange(home: Path, payload: dict, timeout: float) -> dict | None:
    """Send one request over the control channel; ``None`` when no control endpoint exists."""
    endpoint = _control_endpoint(home)
    if endpoint is None:
        return None
    try:
        with _connect(endpoint, timeout) as sock:
            sock.sendall((json.dumps(payload) + "\n").encode("utf-8"))
            chunks: list[bytes] = []
            while True:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                chunks.append(chunk)
                if b"\n" in chunk:
                    break
    except OSError as exc:
        raise ControlError(f"control channel {home} failed: {exc}") from exc
    raw = b"".join(chunks).split(b"\n", 1)[0]
    if not raw:
        raise ControlError(f"control channel {home} closed without an answer")
    try:
        answer = json.loads(raw.decode("utf-8", "replace"))
    except ValueError as exc:
        raise ControlError(f"control channel {home} answered with invalid JSON: {exc}") from exc
    if not isinstance(answer, dict):
        raise ControlError(f"control channel {home} answered with a non-object")
    return answer


def identify_control_socket(
    home: str | Path, timeout: float = _IDENTITY_TIMEOUT_DEFAULT
) -> dict | None:
    """The ``identify`` answer of the gateway owning *home*, or None when none is running."""
    return _exchange(Path(home), {"op": "identify"}, timeout)


def request_drain(
    home: str | Path, pid: int, timeout: float = _IDENTITY_TIMEOUT_DEFAULT
) -> dict | None:
    """Ask the gateway to stop accepting work; returns its answer (None when none runs)."""
    return _exchange(Path(home), {"op": "drain", "pid": pid}, timeout)


def read_pid_file(home: str | Path) -> tuple[int, float | None] | None:
    """``(pid, create_time)`` from ``gateway.pid``; raises when the file exists but is unusable."""
    path = Path(home) / "gateway.pid"
    try:
        text = path.read_text(encoding="utf-8-sig", errors="replace").strip()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ControlError(f"cannot read {path}: {exc}") from exc
    if not text:
        raise ControlError(f"{path} is empty")
    try:
        document = json.loads(text)
    except ValueError:
        document = text
    if isinstance(document, dict):
        pid = document.get("pid")
        created = document.get("create_time", document.get("start_time"))
    else:
        pid = document
        created = None
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        raise ControlError(f"{path} does not name a valid pid")
    if created is None:
        return pid, None
    try:
        return pid, float(created)
    except (TypeError, ValueError) as exc:
        raise ControlError(f"{path} has an invalid create_time: {exc}") from exc


# --------------------------------------------------------------------------- process probes


def process_alive(pid: int, probe: ProcessProbe | None = None) -> bool:
    """Whether *pid* is live; an unverifiable answer counts as alive."""
    if probe is not None:
        try:
            return bool(probe(pid))
        except Exception:  # noqa: BLE001 - an injected probe is untrusted; fail closed
            return True
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    try:
        import psutil
    except ImportError:
        if os.name != "posix":
            return True
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except OSError:
            return True
        return True
    try:
        return bool(psutil.pid_exists(pid))
    except Exception:  # noqa: BLE001 - psutil.Error subclasses are not importable lazily
        return True


def _posix_create_time(pid: int) -> float | None:
    try:
        stat_line = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        fields = stat_line.rsplit(")", 1)[1].split()
        start_ticks = float(fields[19])
        clock = float(os.sysconf("SC_CLK_TCK"))
        boot_time = None
        for line in Path("/proc/stat").read_text(encoding="utf-8").splitlines():
            if line.startswith("btime "):
                boot_time = float(line.split()[1])
                break
        if boot_time is None:
            return None
        return boot_time + start_ticks / clock
    except (IndexError, ValueError, OSError):
        return None


def process_create_time(pid: int) -> float | None:
    """The process creation time in epoch seconds, or None when it cannot be read."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return None
    try:
        import psutil
    except ImportError:
        return _posix_create_time(pid) if os.name == "posix" else None
    try:
        return float(psutil.Process(pid).create_time())
    except Exception:  # noqa: BLE001 - NoSuchProcess/AccessDenied both mean "not verifiable"
        return None


# --------------------------------------------------------------------------- gate helpers


def _purpose_rows(path: Path) -> list[dict]:
    try:
        document = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as exc:
        raise ControlError(f"spawn ledger {path} is unreadable: {exc}") from exc
    rows = document.get("entries") if isinstance(document, dict) else document
    if rows is None:
        return []
    if not isinstance(rows, list):
        raise ControlError(f"spawn ledger {path} has no entry list")
    entries: list[dict] = []
    for row in rows:
        if not isinstance(row, dict):
            raise ControlError(f"spawn ledger {path} contains a non-object entry")
        entries.append(row)
    return entries


def _entry_running(
    row: dict, probe: ProcessProbe | None, create_probe: CreateTimeProbe | None
) -> bool:
    pid = row.get("pid")
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        raise ControlError(f"spawn ledger entry has an invalid pid: {pid!r}")
    alive = probe(pid) if probe is not None else process_alive(pid)
    if not alive:
        return False
    recorded = row.get("create_time", row.get("start_time"))
    if recorded is None:
        return True
    try:
        recorded_value = float(recorded)
    except (TypeError, ValueError):
        return True
    actual = create_probe(pid) if create_probe is not None else process_create_time(pid)
    if actual is None:
        return True
    return abs(actual - recorded_value) <= _CREATE_TIME_TOLERANCE


def _same_home(candidate: object, home: Path) -> bool:
    if not isinstance(candidate, (str, os.PathLike)):
        return False
    try:
        return Path(candidate).expanduser().resolve() == home
    except (OSError, ValueError):
        return False


def _supervisor_owner(
    home: Path, identity: dict | None, probe: SupervisorProbe | None
) -> str | None:
    if probe is not None:
        owner = probe(home)
        if owner:
            return str(owner)
    for key in ("supervisor", "owner"):
        value = identity.get(key) if identity else None
        if isinstance(value, str) and value.strip() and value.strip().lower() != "manual":
            return value.strip()
    for name in ("supervisor.json", ".supervisor"):
        marker = home / name
        try:
            text = marker.read_text(encoding="utf-8-sig", errors="replace").strip()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise ControlError(f"cannot read supervisor marker {marker}: {exc}") from exc
        if not text:
            continue
        owner = text
        try:
            document = json.loads(text)
        except ValueError:
            document = None
        if isinstance(document, dict):
            candidate = document.get("owner", document.get("supervisor"))
            owner = str(candidate) if candidate else ""
        if owner and owner.lower() != "manual":
            return owner
    for key in ("ATLAS_GATEWAY_SUPERVISOR", "ATLAS_SUPERVISOR"):
        value = os.environ.get(key, "").strip()
        if value and value.lower() != "manual":
            return value
    return None


def _profile_scope_conflict(home: Path, identity: dict | None) -> str | None:
    """Why the gateway's profile scope forbids this wipe, or None."""
    if identity is None:
        marker = home / "served-profiles.json"
        try:
            document = json.loads(marker.read_text(encoding="utf-8-sig"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            return f"served-profiles marker is unreadable: {exc}"
        profiles = document.get("profiles") if isinstance(document, dict) else document
        if not isinstance(profiles, list):
            return "served-profiles marker has no profile list"
        others = [profile for profile in profiles if not _same_home(profile, home)]
        return f"profiles are served from this home: {profiles}" if others else None
    served = identity.get("served_profiles")
    if served is None:
        return None
    if not isinstance(served, list):
        return "gateway reported a non-list served_profiles"
    others = [profile for profile in served if not _same_home(profile, home)]
    if others or len(served) > 1:
        return f"gateway serves multiple profiles: {served}"
    return None


def poll_until(predicate: Callable[[], bool], timeout: float, interval: float) -> bool:
    """Poll *predicate* until it is true or *timeout* elapses; an error counts as "not yet"."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            if predicate():
                return True
        except Exception:  # noqa: BLE001 - an unverifiable state is not a confirmed exit
            return False
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(interval, remaining))


def _decision(home: Path, outcomes: dict[str, GateOutcome]) -> HolderDecision:
    gates = tuple(outcomes[name] for name in GATE_NAMES if name in outcomes)
    return HolderDecision(home=str(home), ok=all(gate.ok for gate in gates) and len(gates) == len(
        GATE_NAMES
    ), gates=gates)


# --------------------------------------------------------------------------- the six gates


def check_holders(
    home: str | Path,
    *,
    drain_timeout_seconds: float | None = None,
    identity_timeout_seconds: float | None = None,
    poll_interval_seconds: float | None = None,
    process_probe: ProcessProbe | None = None,
    create_time_probe: CreateTimeProbe | None = None,
    supervisor_probe: SupervisorProbe | None = None,
    ledger_path: str | Path | None = None,
) -> HolderDecision:
    """Run all six holder gates for *home*; false on the first uncertainty, without draining then.

    ``drain_timeout_seconds`` is bounded to ``[5, 120]`` when taken from configuration and used
    as given when the caller passes it explicitly (the test seam for the drain window).
    """
    home_path = Path(home).expanduser().resolve()
    outcomes: dict[str, GateOutcome] = {}
    identity_timeout = (
        _config_float("worktree.data_removal.identity_timeout_seconds", _IDENTITY_TIMEOUT_DEFAULT)
        if identity_timeout_seconds is None
        else float(identity_timeout_seconds)
    )
    interval = (
        _config_float("worktree.data_removal.poll_interval_seconds", _POLL_INTERVAL_DEFAULT)
        if poll_interval_seconds is None
        else float(poll_interval_seconds)
    )
    if drain_timeout_seconds is not None:
        window = max(0.05, float(drain_timeout_seconds))
    else:
        window = min(
            120.0,
            max(
                5.0,
                _config_float(
                    "worktree.data_removal.drain_timeout_seconds", _DRAIN_TIMEOUT_DEFAULT
                ),
            ),
        )

    def skip(reason: str) -> HolderDecision:
        for name in GATE_NAMES:
            outcomes.setdefault(name, GateOutcome(name, False, f"skipped: {reason}"))
        gates = tuple(outcomes[name] for name in GATE_NAMES)
        return HolderDecision(
            home=str(home_path),
            ok=all(gate.ok for gate in gates),
            gates=gates,
        )

    identity: dict | None = None
    pid_record: tuple[int, float | None] | None = None
    try:
        identity = identify_control_socket(home_path, identity_timeout)
        pid_record = read_pid_file(home_path)
    except ControlError as exc:
        outcomes[GATE_NAMES[0]] = GateOutcome(GATE_NAMES[0], False, str(exc))
        return skip("control identity is unverifiable")

    if identity is None:
        if pid_record is not None:
            detail = "a gateway pid file exists but no control socket answers"
            outcomes[GATE_NAMES[0]] = GateOutcome(GATE_NAMES[0], False, detail)
            return skip(detail)
        outcomes[GATE_NAMES[0]] = GateOutcome(GATE_NAMES[0], True, "no gateway is running")
    else:
        identified_home = identity.get("home", identity.get("atlas_home"))
        if not _same_home(identified_home, home_path):
            detail = f"control identity names {identified_home!r}, not {home_path}"
            outcomes[GATE_NAMES[0]] = GateOutcome(GATE_NAMES[0], False, detail)
            return skip(detail)
        outcomes[GATE_NAMES[0]] = GateOutcome(GATE_NAMES[0], True, "control identity matches home")

    try:
        owner = _supervisor_owner(home_path, identity, supervisor_probe)
    except ControlError as exc:
        outcomes[GATE_NAMES[1]] = GateOutcome(GATE_NAMES[1], False, str(exc))
        return skip("supervisor ownership is unverifiable")
    if owner is not None:
        detail = f"gateway is owned by {owner!r}; stop it through that supervisor first"
        outcomes[GATE_NAMES[1]] = GateOutcome(GATE_NAMES[1], False, detail)
        return skip("the gateway is supervised")
    outcomes[GATE_NAMES[1]] = GateOutcome(GATE_NAMES[1], True, "no supervisor owns the gateway")

    scope_reason = _profile_scope_conflict(home_path, identity)
    if scope_reason is not None:
        outcomes[GATE_NAMES[4]] = GateOutcome(GATE_NAMES[4], False, scope_reason)
        return skip("the gateway's profile scope is uncertain")
    outcomes[GATE_NAMES[4]] = GateOutcome(GATE_NAMES[4], True, "the gateway serves this home only")

    if identity is None:
        outcomes[GATE_NAMES[2]] = GateOutcome(GATE_NAMES[2], True, "no running gateway")
        outcomes[GATE_NAMES[3]] = GateOutcome(GATE_NAMES[3], True, "nothing to drain")
    else:
        identity_pid = identity.get("pid")
        identity_start = identity.get("start_time")
        mismatched = (
            pid_record is not None
            and isinstance(identity_pid, int)
            and identity_pid != pid_record[0]
        )
        if mismatched:
            detail = f"pid file names {pid_record[0]} while the socket names {identity_pid}"
            outcomes[GATE_NAMES[2]] = GateOutcome(GATE_NAMES[2], False, detail)
            return skip(detail)
        pid = pid_record[0] if pid_record is not None else identity_pid
        if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
            outcomes[GATE_NAMES[2]] = GateOutcome(GATE_NAMES[2], False, "no usable gateway pid")
            return skip("the gateway pid is unknown")
        recorded = (
            pid_record[1]
            if pid_record is not None and pid_record[1] is not None
            else (float(identity_start) if isinstance(identity_start, (int, float)) else None)
        )
        if pid == os.getpid():
            outcomes[GATE_NAMES[2]] = GateOutcome(
                GATE_NAMES[2], False, "the gateway is this process"
            )
            return skip("the gateway cannot drain itself")
        if not process_alive(pid, process_probe):
            detail = f"pid {pid} is not running while its control socket answers"
            outcomes[GATE_NAMES[2]] = GateOutcome(GATE_NAMES[2], False, detail)
            return skip(detail)
        if recorded is None:
            outcomes[GATE_NAMES[2]] = GateOutcome(
                GATE_NAMES[2], False, "no create_time record: pid+create_time cannot be verified"
            )
            return skip("the gateway's create time is unknown")
        actual = (
            create_time_probe(pid) if create_time_probe is not None else process_create_time(pid)
        )
        if actual is None:
            outcomes[GATE_NAMES[2]] = GateOutcome(
                GATE_NAMES[2], False, f"create time of pid {pid} cannot be read"
            )
            return skip("the gateway's create time cannot be read")
        if abs(actual - recorded) > _CREATE_TIME_TOLERANCE:
            detail = f"pid {pid} was reused (recorded {recorded}, live {actual})"
            outcomes[GATE_NAMES[2]] = GateOutcome(GATE_NAMES[2], False, detail)
            return skip(detail)
        try:
            answer = request_drain(home_path, pid, identity_timeout)
        except ControlError as exc:
            outcomes[GATE_NAMES[2]] = GateOutcome(GATE_NAMES[2], False, str(exc))
            return skip("the drain request failed")
        if answer is None:
            outcomes[GATE_NAMES[2]] = GateOutcome(GATE_NAMES[2], False, "no drain answer")
            return skip("the gateway did not answer the drain request")
        if answer.get("pid") != pid:
            detail = f"drain answer names pid {answer.get('pid')!r}, not {pid}"
            outcomes[GATE_NAMES[2]] = GateOutcome(GATE_NAMES[2], False, detail)
            return skip(detail)
        if not (answer.get("pausing") or answer.get("already_stopping")):
            detail = "the gateway refused to pause"
            outcomes[GATE_NAMES[2]] = GateOutcome(GATE_NAMES[2], False, detail)
            return skip(detail)
        outcomes[GATE_NAMES[2]] = GateOutcome(
            GATE_NAMES[2], True, f"pid {pid} verified by create time and drain acknowledgement"
        )

        requested = answer.get("drain_timeout")
        if isinstance(requested, (int, float)) and requested > 0:
            window = max(window, min(120.0, float(requested) + 5.0))

        def drained() -> bool:
            try:
                current = (
                    create_time_probe(pid) if create_time_probe is not None
                    else process_create_time(pid)
                )
                alive = process_alive(pid, process_probe)
            except Exception:  # noqa: BLE001 - an unverifiable pid is not a confirmed exit
                return False
            if alive and (current is None or abs(current - recorded) <= _CREATE_TIME_TOLERANCE):
                return False
            if (home_path / "gateway.pid").exists():
                return False
            try:
                return identify_control_socket(home_path, min(identity_timeout, 0.5)) is None
            except ControlError:
                return False

        if poll_until(drained, window, interval):
            outcomes[GATE_NAMES[3]] = GateOutcome(
                GATE_NAMES[3], True, f"pid, socket and pid file are gone within {window:g}s"
            )
        else:
            outcomes[GATE_NAMES[3]] = GateOutcome(
                GATE_NAMES[3],
                False,
                f"the gateway still holds the home after {window:g}s "
                "(pid, control socket or pid file still present)",
            )
            return skip("the gateway did not finish draining")

    ledger = Path(ledger_path) if ledger_path is not None else home_path / "spawn-ledger.json"
    try:
        rows = _purpose_rows(ledger)
    except ControlError as exc:
        outcomes[GATE_NAMES[5]] = GateOutcome(GATE_NAMES[5], False, str(exc))
        return skip("backend ownership is unreadable")
    holders: list[str] = []
    try:
        for row in rows:
            if row.get("purpose") not in _BACKEND_PURPOSES:
                continue
            if _entry_running(row, process_probe, create_time_probe):
                holders.append(f"pid {row.get('pid')} ({row.get('purpose')})")
    except ControlError as exc:
        outcomes[GATE_NAMES[5]] = GateOutcome(GATE_NAMES[5], False, str(exc))
        return skip("backend ownership is uncertain")
    if holders:
        detail = f"backends still own the home: {', '.join(sorted(holders))}"
        outcomes[GATE_NAMES[5]] = GateOutcome(GATE_NAMES[5], False, detail)
        return skip(detail)
    outcomes[GATE_NAMES[5]] = GateOutcome(GATE_NAMES[5], True, "no running backend holds the home")
    return _decision(home_path, outcomes)
