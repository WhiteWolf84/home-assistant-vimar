"""Main Vimar Link module - refactored to use modular components."""

from __future__ import annotations

import contextlib
import logging
import time
from collections.abc import Callable
from typing import NamedTuple
from xml.etree import ElementTree
from xml.sax.saxutils import escape

from .connection import VimarConnection
from .device_queries import (
    VimarDevice,
    get_device_status_query,
    get_remote_devices_query,
    get_room_devices_query,
    get_room_ids_query,
    get_sai2_area_values_query,
    get_sai2_groups_query,
    get_sai2_zone_to_group_query,
    get_sai2_zones_query,
    get_status_only_query,
)
from .device_types import (
    CLIMATE_OBJECT_TYPES,
    COVER_OBJECT_TYPES,
    DEVICE_CLASS_OUTLET,
    DEVICE_CLASS_POWER,
    DEVICE_CLASS_SHUTTER,
    DEVICE_CLASS_SWITCH,
    DEVICE_CLASS_TEMPERATURE,
    DEVICE_CLASS_WIND_SPEED,
    DEVICE_CLASS_WINDOW,
    DEVICE_TYPE_CLIMATES,
    DEVICE_TYPE_COVERS,
    DEVICE_TYPE_LIGHTS,
    DEVICE_TYPE_MEDIA_PLAYERS,
    DEVICE_TYPE_OTHERS,
    DEVICE_TYPE_SCENES,
    DEVICE_TYPE_SENSORS,
    DEVICE_TYPE_SWITCHES,
    DIMMER_OBJECT_TYPES,
    ENERGY_METER_OBJECT_TYPES,
    KNX_SWITCH_OBJECT_TYPES,
    KNX_TEMPERATURE_OBJECT_TYPES,
    KNX_WINDSPEED_OBJECT_TYPES,
)
from .exceptions import VimarApiError
from .sql_parser import (
    LOG_EXCERPT,
    parse_sql_payload,
    read_sql_payload,
    report_response_line,
)

_LOGGER = logging.getLogger(__name__)

# Every SAI2 area CURRENT_VALUE seen so far is an 8-character bitmask. Anything
# else - NULL/empty, a missing row, '0' (read on 2026-10-05 after a web server
# restart, while the control unit had the areas armed), another length, other
# characters - is not a reading: decoding it would report "disarmed" for an
# area whose state nobody read.
SAI2_BITMASK_LENGTH = 8


def parse_sai2_index(value: object) -> int | None:
    """Return a SAI2 area/zone number (the object's MSP), or None if unusable."""
    try:
        index = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return index if index > 0 else None


def sai2_row(row: dict) -> dict:
    """Return a SAI2 result row keyed by bare, upper-case column names.

    Defence in depth for the structure queries: should the web server name a
    column after its table qualifier ("G.GID") despite the aliases, the row
    still reads as "GID" instead of raising KeyError.
    """
    return {str(key).rsplit(".", 1)[-1].upper(): value for key, value in row.items()}


def is_valid_sai2_bitmask(value: str | None) -> bool:
    """Return True if `value` is a well-formed SAI2 area CURRENT_VALUE."""
    return value is not None and len(value) == SAI2_BITMASK_LENGTH and set(value) <= {"0", "1"}


MAX_ROWS_PER_REQUEST = 300

# <result> of a SQL answer that went through. Confirmed on the plant on
# 2026-11-10: a restart and the polls that followed logged no "unexpected
# result code". Before that it was inferred - commit de2967d (2026-06-10)
# shows that successful answers do not carry a DBMG-* code there. One plant
# and one firmware, so _request_vimar_sql still tolerates another code when
# the rows are readable.
#
# It is also the <result> of a SELECT on a table that does not exist: the web
# server answers that exactly like a SELECT that matches nothing (see
# sql_parser), so a failed SELECT cannot be told from an empty one.
SQL_RESULT_OK = "DPCM-0000"


# <result> of a command (SETVALUE, GETVALUE, the SAI2 services) the web server
# accepted. Unlike SQL_RESULT_OK this one is captured: every write measured on
# the plant on 2026-11-10 logged "-> result=DPCM-0000".
COMMAND_RESULT_OK = "DPCM-0000"
# Prefix of the codes that mean "no valid session" (LGMG-3019 on the plant).
SESSION_EXPIRED_PREFIX = "LGMG"


def xml_text(value: object) -> str:
    """Return `value` as the text of an XML element.

    The envelopes are built by formatting strings, so anything put into one
    without this can end its own element and start others. That matters most
    for the SAI2 PIN, which reaches VimarLink from a service call's `code`.
    """
    return escape(str(value))


class CommandOutcome(NamedTuple):
    """How a command sent to the web server went.

    `code` is the <result> of the last answer received, or None when there
    was none to read: no answer at all, or no session to send the command with.
    """

    code: str | None
    #: True when the command was sent a second time, after a new login.
    resent: bool = False
    #: time.monotonic() right before the request this outcome is about.
    sent_at: float | None = None
    #: True when no request left at all (the login before it failed).
    not_sent: bool = False

    @property
    def accepted(self) -> bool:
        """The web server accepted the command."""
        return self.code == COMMAND_RESULT_OK

    @property
    def rejected(self) -> bool:
        """The command is known NOT to have been carried out.

        Refused for lack of a session, or never sent. A command that got no
        answer is neither accepted nor rejected: it may have been executed.
        """
        return self.not_sent or (
            self.code is not None and self.code.startswith(SESSION_EXPIRED_PREFIX)
        )


class VimarLink:
    """Link to communicate with the Vimar webserver."""

    # SAI2 authenticate result codes (confirmed on real hardware).
    _SAI2_AUTH_OK = "DPCM-0000"  # PIN valid
    _SAI2_AUTH_WRONG_PIN = "SAI2-3127"  # PIN rejected (usercode UnknownUserCode)

    def __init__(
        self,
        schema=None,
        host=None,
        port=None,
        username=None,
        password=None,
        certificate=None,
        timeout=None,
    ):
        """Initialize Vimar link with connection parameters."""
        _LOGGER.info("Vimar link initialized")

        self._connection = VimarConnection(
            schema=schema or "https",
            host=host or "",
            port=port or 443,
            username=username or "",
            password=password or "",
            certificate=certificate,
            timeout=timeout or 6,
        )

        self._room_ids = None
        self._rooms = None
        # Unexpected SQL <result> codes already reported (see _request_vimar_sql).
        self._reported_sql_results: set[str | None] = set()

    @property
    def _session_id(self):
        """Get session ID from connection."""
        return self._connection.session_id

    @property
    def request_last_exception(self):
        """Get last request exception."""
        return self._connection.request_last_exception

    @property
    def connection(self) -> VimarConnection:
        """Read-only access to the underlying connection (host, port, ...)."""
        return self._connection

    def install_certificate(self):
        """Download CA certificate from web server."""
        return self._connection.install_certificate()

    def close(self):
        """Release the pooled HTTP connections (called when unloading)."""
        self._connection.close()

    def login(self):
        """Authenticate and get session ID."""
        return self._connection.login()

    def is_logged(self):
        """Check if session is available."""
        return self._connection.is_logged()

    def check_login(self):
        """Ensure valid session exists."""
        return self._connection.check_login()

    def check_session(self):
        """Check if session is valid."""
        headers = {
            "Content-Type": "application/x-www-form-urlencoded",
            "Expect": "",
        }
        post = f"sessionid={self._session_id}&op=getjScriptEnvironment&context=runtime"
        return self._request_vimar(post, "vimarbyweb/modules/system/dpadaction.php", headers)

    def _build_runonelement(self, object_id, payload, optionals, operation):
        """Build a service-runonelement SOAP envelope (SETVALUE/GETVALUE)."""
        return (
            '<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/">'
            '<soapenv:Body><service-runonelement xmlns="urn:xmethods-dpadws">'
            f"<payload>{xml_text(payload)}</payload>"
            "<hashcode>NO-HASHCODE</hashcode>"
            f"<optionals>{xml_text(optionals)}</optionals>"
            "<callsource>WEB-DOMUSPAD_SOAP</callsource>"
            f"<sessionid>{self._session_id}</sessionid><waittime>10</waittime>"
            f"<idobject>{xml_text(object_id)}</idobject>"
            f"<operation>{operation}</operation>"
            "</service-runonelement></soapenv:Body></soapenv:Envelope>"
        )

    def _ensure_session(self) -> bool:
        """Log in if there is no session; False if that did not work.

        Only the SQL path used to do this. After an LGMG-* answer dropped the
        session, a command issued before the next poll was sent with the
        literal session id "None" and refused.
        """
        if self.is_logged():
            return True
        try:
            return bool(self.check_login())
        except VimarApiError as err:
            _LOGGER.warning("Login before a command failed: %s", err)
            return False

    def _send_command(
        self, build_envelope: Callable[[], str], what: str, *, resend: bool
    ) -> tuple[ElementTree.Element | None, CommandOutcome]:
        """Send a command with a valid session; return (answer, outcome).

        `build_envelope` is called for every request, because the envelope
        carries the session id and a new login changes it.

        An LGMG-* answer means the web server refused the command for lack of
        a session. The session is dropped either way, so the next request logs
        in again. With `resend`, the command is sent ONCE more after a new
        login: that is for SETVALUE and GETVALUE only. The SAI2 services are
        never sent twice from here - a command to the control unit that may
        or may not have been taken must not be repeated on a guess.

        That an LGMG-refused command was not executed is inferred from what
        the code means, not observed: none of the writes measured on the plant
        ever got one.
        """
        if not self._ensure_session():
            _LOGGER.warning("%s not sent: no session with the web server", what)
            return None, CommandOutcome(None, not_sent=True)

        resent = False
        while True:
            sent_at = time.monotonic()
            response = self._request_vimar_soap(build_envelope())
            if response is None or response is False:
                return None, CommandOutcome(None, resent, sent_at)

            result = response.find(".//result")
            code = (result.text or "").strip() if result is not None else None
            if code is None or not code.startswith(SESSION_EXPIRED_PREFIX):
                return response, CommandOutcome(code, resent, sent_at)

            self._connection.invalidate_session()
            if not resend or resent:
                _LOGGER.warning(
                    "%s refused by the web server for lack of a session (result=%s)%s",
                    what,
                    code,
                    ", also after a new login: given up" if resent else "; not sent again",
                )
                return response, CommandOutcome(code, resent, sent_at)

            _LOGGER.warning(
                "%s refused by the web server for lack of a session (result=%s): "
                "logging in again and sending it once more",
                what,
                code,
            )
            if not self._ensure_session():
                return response, CommandOutcome(code, resent, sent_at)
            resent = True

    def set_device_status(self, object_id, status, optionals="NO-OPTIONALS") -> CommandOutcome:
        """Set status for one device; see CommandOutcome for what comes back.

        It used to return the answer's payload run through the SQL row parser,
        which is not what a SETVALUE answers with, and nobody read it: a write
        the web server refused looked exactly like one it accepted.
        """
        _LOGGER.debug(
            "set_device_status: sending SETVALUE idobject=%s value=%s optionals=%s",
            object_id,
            status,
            optionals,
        )
        what = f"SETVALUE idobject={object_id} value={status}"

        # States flagged SYNCDB by get_optionals_param get a GETVALUE on the
        # object right before the write. It was introduced on 2026-05-31 for
        # the thermostat setpoint, which has since moved to NO-OPTIONALS (see
        # get_optionals_param): today it concerns 'unita' and the media player
        # states only. Covers and thermostat writes are unaffected.
        if optionals == "SYNCDB":
            _LOGGER.debug(
                "set_device_status: priming device session with GETVALUE idobject=%s",
                object_id,
            )
            self._send_command(
                lambda: self._build_runonelement(object_id, "0", "NO-OPTIONALS", "GETVALUE"),
                f"GETVALUE idobject={object_id}",
                resend=True,
            )

        response, outcome = self._send_command(
            lambda: self._build_runonelement(object_id, status, optionals, "SETVALUE"),
            what,
            resend=True,
        )
        if response is None:
            if not outcome.not_sent:
                _LOGGER.warning(
                    "set_device_status: no/failed response for idobject=%s value=%s optionals=%s",
                    object_id,
                    status,
                    optionals,
                )
            return outcome

        _LOGGER.debug(
            "set_device_status: idobject=%s value=%s -> result=%s%s",
            object_id,
            status,
            outcome.code,
            " (sent again after a new login)" if outcome.resent else "",
        )
        if not outcome.accepted and not outcome.rejected:
            _LOGGER.warning("%s answered with result=%s", what, outcome.code)
        return outcome

    def set_sai2_status(self, command: int, area_index: int, pin: str) -> str | None:
        """Send a SAI2 command to one area; see set_sai2_areas_status."""
        return self.set_sai2_areas_status(command, [area_index], pin)

    def set_sai2_areas_status(self, command: int, area_indexes: list[int], pin: str) -> str | None:
        """Send one SAI2 command to one or more areas via the dedicated SOAP service.

        <groups> is a bitmask, one bit per area, and the control unit carries
        the command out on every area whose bit is set. Confirmed on hardware
        on 2026-12-25: groups=00000111 armed (INT) and then disarmed three
        areas with one PIN check and one command each time, and all three read
        the new state 3.2 s after it.

        Uses service-vimarsai2allgroupsset, forwarding the PIN in each request.
        IMPORTANT (confirmed on hardware): this service returns DPCM-0000 even
        when the PIN is wrong, so the result does NOT prove the PIN was valid or
        that the command took effect. Validate the PIN first with
        authenticate_sai2_pin(); each user may have a different PIN.

        Args:
            command: 0=OFF (disarm), 1=ON, 2=INT, 3=PAR
            area_indexes: 1-based area numbers (1, 2, 3, ...)
            pin: SAI alarm PIN code (forwarded to the control unit)

        Returns:
            The result code string ("DPCM-0000" when accepted), or None if the
            server gave no usable response.
        """
        # Build bitmask: area 1 = "00000001", area 2 = "00000010", etc.
        bitmask = 0
        for area_index in area_indexes:
            bitmask |= 1 << (area_index - 1)
        groups_str = format(bitmask, "08b")
        areas = ", ".join(str(area_index) for area_index in area_indexes)

        def envelope() -> str:
            return (
                '<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/">'
                '<soapenv:Body><service-vimarsai2allgroupsset xmlns="urn:xmethods-dpadws">'
                f"<command>{xml_text(command)}</command>"
                f"<groups>{groups_str}</groups>"
                f"<pin>{xml_text(pin)}</pin>"
                "<callsource>WEB-DOMUSPAD_SOAP</callsource>"
                f"<sessionid>{self._session_id}</sessionid>"
                "<waittime>10</waittime>"
                "</service-vimarsai2allgroupsset></soapenv:Body></soapenv:Envelope>"
            )

        _LOGGER.debug(
            "SAI2 SOAP: command=%d groups=%s (area %s)",
            command,
            groups_str,
            areas,
        )

        # Never sent twice: see _send_command.
        response, _outcome = self._send_command(
            envelope, f"SAI2 command {command} on area {areas}", resend=False
        )
        if response is None:
            _LOGGER.error("SAI2: no response from server")
            return None

        if _LOGGER.isEnabledFor(logging.DEBUG):
            _LOGGER.debug(
                "SAI2 SOAP response: %s", ElementTree.tostring(response, encoding="unicode")
            )

        # Parse the result code. "DPCM-0000" means the web server accepted the
        # request. NOTE (confirmed on real hardware): this service returns
        # DPCM-0000 even when the PIN is wrong, so it does NOT validate the PIN.
        # Validate the PIN up-front with authenticate_sai2_pin() instead.
        result = response.find(".//result")
        result_code = (result.text or "").strip() if result is not None else None
        if result_code != "DPCM-0000":
            _LOGGER.error(
                "SAI2: command %d on area %s rejected, result=%s",
                command,
                areas,
                result_code,
            )
        return result_code

    def authenticate_sai2_pin(self, pin: str) -> str | None:
        """Validate a SAI2 user PIN via service-vimarsai2authenticate.

        Unlike the set service, this endpoint validates the PIN explicitly and
        immediately. Confirmed on real hardware:
            correct PIN -> result "DPCM-0000", usercode is the user index
            wrong PIN   -> result "SAI2-3127", usercode "UnknownUserCode"

        Only DPCM-0000 (valid) and SAI2-3127 (wrong PIN) are DEFINITIVE answers.
        Any other non-None code means the SAI2 sub-service / session was
        transiently unhappy (e.g. a stale session id): historically this surfaced
        as bursts of bogus "Wrong PIN" errors that resolved themselves once the
        session was renewed. To heal that transparently we drop the session,
        re-login and retry the authenticate ONCE before giving up, so a flaky
        session no longer masquerades as a wrong PIN.

        Args:
            pin: SAI alarm user PIN to validate.

        Returns:
            The result code string ("DPCM-0000" when the PIN is valid), or
            None if the server gave no usable response.
        """
        result_code = self._authenticate_sai2_once(pin)

        if result_code is not None and result_code not in (
            self._SAI2_AUTH_OK,
            self._SAI2_AUTH_WRONG_PIN,
        ):
            _LOGGER.warning(
                "SAI2 authenticate returned %s (not a definitive PIN result); "
                "invalidating session and retrying once after re-login",
                result_code,
            )
            self._connection.invalidate_session()
            if self.check_login():
                result_code = self._authenticate_sai2_once(pin)

        return result_code

    def _authenticate_sai2_once(self, pin: str) -> str | None:
        """Single service-vimarsai2authenticate call; returns the raw result code."""

        def envelope() -> str:
            return (
                '<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/">'
                '<soapenv:Body><service-vimarsai2authenticate xmlns="urn:xmethods-dpadws">'
                "<payload>NO-PAYLOAD</payload><hashcode>NO-HASCHODE</hashcode>"
                "<optionals>NO-OPTIONAL</optionals><callsource>WEB-DOMUSPAD_SOAP</callsource>"
                f"<sessionid>{self._session_id}</sessionid><waittime>5</waittime>"
                f"<pin>{xml_text(pin)}</pin>"
                "</service-vimarsai2authenticate></soapenv:Body></soapenv:Envelope>"
            )

        response, _outcome = self._send_command(envelope, "SAI2 authenticate", resend=False)
        if response is None:
            _LOGGER.error("SAI2: no response from authenticate")
            return None

        result = response.find(".//result")
        result_code = (result.text or "").strip() if result is not None else None
        usercode = response.find(".//usercode")
        _LOGGER.debug(
            "SAI2 authenticate: result=%s usercode=%s",
            result_code,
            usercode.text if usercode is not None else "n/a",
        )
        return result_code

    def request_value_refresh(self, object_ids):
        """Trigger a GETVALUE on each status object id.

        The VIMAR firmware updates DPADD_OBJECT.CURRENT_VALUE for energy
        meter statuses (e.g. potenza_attiva, energia_*) only when a client
        issues a service-runonelement GETVALUE on the status object id.
        The response carries no value (DPCM-0000 = OK); the refreshed
        CURRENT_VALUE lands in the DB within ~1-2 seconds and is then
        picked up by the next slim poll SELECT.

        Returns the number of object ids that returned DPCM-0000.
        """
        ok = 0
        for object_id in object_ids:
            response, outcome = self._send_command(
                lambda oid=object_id: self._build_runonelement(
                    oid, "NO-PAYLOAD", "NO-OPTIONALS", "GETVALUE"
                ),
                f"GETVALUE idobject={object_id}",
                resend=True,
            )
            if response is None:
                continue
            if outcome.accepted:
                ok += 1
            else:
                _LOGGER.debug(
                    "request_value_refresh: GETVALUE on %s returned %s", object_id, outcome.code
                )
        return ok

    def get_optionals_param(self, state):
        """Return the SETVALUE optionals flag for a given state.

        NOTE on 'setpoint': the native VIMAR web UI writes the thermostat
        setpoint with NO-OPTIONALS (confirmed by sniffing the By-web UI:
        service-runonelement SETVALUE idobject=<setpoint> optionals=NO-OPTIONALS).
        With NO-OPTIONALS the firmware re-evaluates the thermostat and pushes the
        recomputed output state (stato_principale_condizionamento/riscaldamento)
        back into the DB within a few seconds. With SYNCDB the value is written
        to the webserver DB only and the outputs are NOT recomputed, so HA shows
        the new setpoint while the thermostat stays latched on its previous
        output state ("stuck cooling/heating"). Verified on hardware (01945)
        2026-06-14 by A/B testing both flags on a stuck thermostat: SYNCDB left
        the output flag unchanged, NO-OPTIONALS flipped it within ~7s. This
        supersedes the 2026-05-31 SYNCDB+GETVALUE-prime approach (see
        set_device_status), which did not actually recompute the outputs.

        NOTE on 'stagione': this is the heat/cool season key for Type I
        (heat_cool) thermostats, the exact analogue of 'regolazione' on Type II
        (heat_cool_fancoil) thermostats. 'regolazione' already uses NO-OPTIONALS
        and is confirmed to drive the physical outputs correctly, so 'stagione'
        uses NO-OPTIONALS too for consistency (a season change is a control write
        that must reach the device and recompute outputs, like the setpoint).
        Not A/B tested on hardware here: this installation has only Type II
        thermostats, so no 'stagione' device was available.
        """
        if state in [
            "unita",
            "temporizzazione",
            "channel",
            "source",
            "global_channel",
            "centralizzato",
        ]:
            return "SYNCDB"
        return "NO-OPTIONALS"

    def execute_sql(self, select: str):
        """Run a raw SELECT and return the parsed payload (public entry point).

        Exposed so callers (the admin-only `vimar.exec_vimar_sql` service) do
        not have to reach into the private `_request_vimar_sql`.
        """
        return self._request_vimar_sql(select)

    def get_device_status(self, object_id):
        """Get attribute status for a single device."""
        status_list = {}
        select = get_device_status_query(object_id)
        payload = self._request_vimar_sql(select)

        if payload is not None:
            for device in payload:
                if device["status_name"] != "":
                    status_list[device["status_name"]] = {
                        "status_id": device["status_id"],
                        "status_value": device["status_value"],
                    }
        return status_list

    def get_status_only(self, status_ids: list[int]) -> list[dict] | None:
        """Slim poll: fetch only CURRENT_VALUE for known status IDs.

        PATCH #1: Optimized polling method that avoids expensive JOINs.
        """
        if not status_ids:
            return []
        select = get_status_only_query(status_ids)
        return self._request_vimar_sql(select)

    def get_paged_results(
        self,
        method: Callable[
            [dict[str, VimarDevice], int | None, int | None],
            tuple[dict[str, VimarDevice], int] | None,
        ],
        objectlist: dict[str, VimarDevice] | None = None,
        start: int = 0,
    ):
        """Page results from a method automatically.

        FIX #7: iterative instead of recursive (no stack overflow risk).
        """
        if objectlist is None:
            objectlist = {}
        limit = MAX_ROWS_PER_REQUEST

        if not callable(method):
            raise VimarApiError(f"Invalid method for paged results: {method}")

        total_count = 0
        while True:
            result = method(objectlist, start, limit)
            if result is None:
                raise VimarApiError(f"Invalid method results: {method}")

            objectlist, state_count = result
            total_count += state_count

            if state_count < limit:
                break

            start += state_count

        return objectlist, total_count

    def get_room_devices(
        self,
        devices: dict[str, VimarDevice] | None = None,
        start: int | None = None,
        limit: int | None = None,
    ):
        """Load all devices that belong to a room."""
        if devices is None:
            devices = {}
        if self._room_ids is None:
            return None

        start, limit = self._sanitize_limits(start, limit)
        _LOGGER.debug("get_room_devices started - from %d to %d", start, start + limit)

        select = get_room_devices_query(self._room_ids, start, limit)
        payload = self._request_vimar_sql(select)
        if payload is None:
            return None

        # Rooms only. This pass used to go through _generate_device_list,
        # which rebuilt every status dict from what the room query returned -
        # ID and value, no range - so each device sitting in a room lost the
        # status_range the discovery had read a moment before.
        for row in payload:
            device = devices.get(row["object_id"])
            if device is not None:
                self._assign_rooms(device, row.get("room_ids"))

        return devices, len(payload)

    def _assign_rooms(self, device: VimarDevice, room_ids_csv: str | None) -> None:
        """Set a device's rooms from a comma-separated list of room IDs."""
        if not room_ids_csv:
            return
        room_ids = []
        room_names = []
        for room_id in room_ids_csv.split(","):
            if room_id and self._rooms and room_id in self._rooms:
                room_ids.append(room_id)
                room_names.append(self._rooms[room_id]["name"])

        device["room_ids"] = room_ids
        device["room_names"] = room_names
        device["room_name"] = room_names[0] if room_names else ""

    def get_remote_devices(
        self,
        devices: dict[str, VimarDevice] | None = None,
        start: int | None = None,
        limit: int | None = None,
    ):
        """Get all devices that can be triggered remotely (includes scenes)."""
        if devices is None:
            devices = {}
        if len(devices) == 0:
            _LOGGER.debug(
                "get_remote_devices started - from %d to %d",
                start,
                (start or 0) + (limit or 0),
            )

        start, limit = self._sanitize_limits(start, limit)
        select = get_remote_devices_query(start, limit)
        return self._generate_device_list(select, devices)

    def _sanitize_limits(self, start: int | None, limit: int | None):
        """Check for sane values in start and limit."""
        if limit is None or limit > MAX_ROWS_PER_REQUEST or limit <= 0:
            limit = MAX_ROWS_PER_REQUEST
        if start is None or start < 0:
            start = 0
        return start, limit

    def _generate_device_list(
        self,
        select: str,
        devices: dict[str, VimarDevice] | None = None,
    ):
        """Generate device list from SQL query."""
        if devices is None:
            devices = {}

        payload = self._request_vimar_sql(select)
        if payload is None:
            return None

        for device in payload:
            object_id = device["object_id"]

            if object_id not in devices:
                deviceItem: VimarDevice = {
                    "room_ids": [],
                    "room_names": [],
                    "room_name": "",
                    "object_id": object_id,
                    "object_name": device["object_name"],
                    "object_type": device["object_type"],
                    "status": {},
                    "device_type": "",
                    "device_class": "",
                    "device_friendly_name": "",
                    "icon": "",
                }
                devices[object_id] = deviceItem
            else:
                deviceItem = devices[object_id]

            if device["status_name"] != "":
                deviceItem["status"][device["status_name"]] = {
                    "status_id": device["status_id"],
                    "status_value": device["status_value"],
                }
                if "status_range" in device:
                    deviceItem["status"][device["status_name"]]["status_range"] = device[
                        "status_range"
                    ]

            self._assign_rooms(deviceItem, device.get("room_ids"))

        return devices, len(payload)

    def get_room_ids(self):
        """Load main rooms - later used in get_room_devices."""
        if self._room_ids is not None:
            return self._room_ids

        _LOGGER.debug("get_main_groups start")
        select = get_room_ids_query()
        payload = self._request_vimar_sql(select)

        if payload is None:
            return None

        _LOGGER.debug("get_room_ids ends - payload: %s", str(payload))
        roomIds = []
        rooms = {}

        for group in payload:
            room_id = str(group["id"])
            roomIds.append(room_id)
            rooms[room_id] = {
                "id": room_id,
                "name": str(group["name"]),
            }

        self._rooms = rooms
        self._room_ids = ",".join(roomIds)
        _LOGGER.info("get_room_ids ends - found %d rooms", len(roomIds))

        return self._room_ids

    # ------------------------------------------------------------------
    # SAI2 alarm data retrieval
    # ------------------------------------------------------------------

    def get_sai2_devices(self) -> dict | None:
        """Fetch SAI2 alarm areas (groups) with their child states.

        Returns dict keyed by group ID:
        {
            "7560": {
                "name": "Reparto Giorno",
                "index": 1,   # area number on the control unit, None if unknown
                "children": {
                    "Disinserito": {"cid": "7561", "value": "0"},
                    "Inserito INT": {"cid": "7562", "value": "0"},
                    ...
                }
            }
        }
        """
        select = get_sai2_groups_query()
        payload = self._request_vimar_sql(select)
        if not payload:
            _LOGGER.debug("SAI2: no group data returned")
            return None

        groups: dict = {}
        for row in map(sai2_row, payload):
            gid = row["GID"]
            gname = row["GNAME"]
            if not gname:  # skip unnamed groups
                continue
            if gid not in groups:
                groups[gid] = {
                    "name": gname,
                    "index": parse_sai2_index(row.get("GINDEX")),
                    "children": {},
                }
            # Extract state label from CNAME: "Reparto Giorno (Disinserito)" -> "Disinserito"
            cname = row["CNAME"]
            label = cname.split("(")[-1].rstrip(")").strip() if "(" in cname else cname
            groups[gid]["children"][label] = {
                "cid": row["CID"],
                "value": row["CURRENT_VALUE"],
            }

        _LOGGER.info("SAI2: found %d named alarm areas", len(groups))
        return groups if groups else None

    def get_sai2_zones(self) -> dict | None:
        """Fetch SAI2 alarm zones with their child states.

        Returns dict keyed by zone ID with same structure as groups.
        """
        select = get_sai2_zones_query()
        payload = self._request_vimar_sql(select)
        if not payload:
            _LOGGER.debug("SAI2: no zone data returned")
            return None

        zones: dict = {}
        for row in map(sai2_row, payload):
            zid = row["ZID"]
            zname = row["GNAME"]
            if not zname:
                continue
            if zid not in zones:
                zones[zid] = {
                    "name": zname,
                    "index": parse_sai2_index(row.get("ZINDEX")),
                    "children": {},
                }
            cname = row["CNAME"]
            label = cname.split("(")[-1].rstrip(")").strip() if "(" in cname else cname
            zones[zid]["children"][label] = {
                "cid": row["CID"],
                "value": row["CURRENT_VALUE"],
            }

        _LOGGER.info("SAI2: found %d alarm zones", len(zones))
        return zones if zones else None

    def get_sai2_zone_to_group(self, groups: dict | None = None) -> dict[str, str] | None:
        """Fetch mapping of SAI2 zone IDs to their parent group IDs.

        Returns dict {zone_id: group_id} or None on error.
        Uses DPAD_SAI2GATEWAY_SAI2ZONEINTOGROUPS view.

        A zone can belong to several areas. One that belongs to every named
        area of `groups` (when there are at least two) belongs to the control
        unit itself - e.g. the siren tamper - and is left out: its entity name
        gets no area prefix. Otherwise the area with the lowest number wins,
        so adding an area that combines others (e.g. "Buona Notte") does not
        move the existing zones to it. This used to keep the last row's area,
        i.e. the one with the highest web server ID: a newly added area took
        every zone it shared with another one.
        """
        select = get_sai2_zone_to_group_query()
        payload = self._request_vimar_sql(select)
        if not payload:
            _LOGGER.debug("SAI2: no zone-to-group mapping returned")
            return None

        zone_groups: dict[str, set[str]] = {}
        for row in map(sai2_row, payload):
            zid = str(row.get("ZID", ""))
            gid = str(row.get("GID", ""))
            if zid and gid and (groups is None or gid in groups):
                zone_groups.setdefault(zid, set()).add(gid)

        def _area_order(gid: str) -> tuple[int, int]:
            index = (groups or {}).get(gid, {}).get("index")
            return (index if index is not None else 1_000_000, int(gid) if gid.isdigit() else 0)

        mapping: dict[str, str] = {}
        for zid, gids in zone_groups.items():
            if groups and len(groups) > 1 and gids >= set(groups):
                _LOGGER.debug("SAI2: zone %s is in every area: no area prefix", zid)
                continue
            mapping[zid] = min(gids, key=_area_order)

        _LOGGER.info("SAI2: mapped %d zones to groups", len(mapping))
        return mapping if mapping else None

    def get_sai2_status_ids(self, sai2_groups: dict | None, sai2_zones: dict | None) -> list[int]:
        """Collect all SAI2 child CIDs for slim polling."""
        ids = []
        for source in (sai2_groups, sai2_zones):
            if source:
                for item in source.values():
                    for child in item.get("children", {}).values():
                        with contextlib.suppress(ValueError, KeyError):
                            ids.append(int(child["cid"]))
        return ids

    def get_sai2_area_values(self, group_ids: list[str]) -> dict[str, str] | None:
        """Fetch live SAI2 area state from DPADD_OBJECT.CURRENT_VALUE.

        Unlike DPAD_SAI2GATEWAY_SAI2GROUPCHILDREN (whose CURRENT_VALUE does
        not update after commands), the SAI2 group object rows in DPADD_OBJECT
        reflect the real-time alarm state immediately after a command.

        Returns dict {group_id: current_value_bitmask_string} or None on error.
        e.g. {'7560': '00000000', '7615': '00000000', '7663': '00001001'}
        An empty/NULL CURRENT_VALUE reads as '00000000' (disarmed). Only the
        SAI2 zones use it now; the areas use get_sai2_area_checked_values(),
        which never mistakes a missing or malformed value for a disarm.
        """
        raw_values = self.get_sai2_area_raw_values(group_ids)
        if raw_values is None:
            return None
        return {gid: value or "00000000" for gid, value in raw_values.items()}

    def get_sai2_area_raw_values(self, group_ids: list[str]) -> dict[str, str | None] | None:
        """Like get_sai2_area_values(), but an empty/NULL CURRENT_VALUE is None.

        A NULL turned into '00000000' would report the area as disarmed when
        the web server said nothing at all.
        """
        if not group_ids:
            return {}
        select = get_sai2_area_values_query(group_ids)
        payload = self._request_vimar_sql(select)
        if payload is None:
            return None
        return {str(row["gid"]): (str(row.get("current_value") or "") or None) for row in payload}

    def get_sai2_area_checked_values(self, group_ids: list[str]) -> dict[str, str | None] | None:
        """Every requested area's CURRENT_VALUE, or None where it is not valid.

        None for an area means "not readable" (see is_valid_sai2_bitmask): a
        NULL/empty or malformed value, or no row at all. The whole result is
        None when the query failed.
        """
        raw_values = self.get_sai2_area_raw_values(group_ids)
        if raw_values is None:
            return None
        return {
            gid: value if is_valid_sai2_bitmask(value := raw_values.get(gid)) else None
            for gid in group_ids
        }

    def update_sai2_from_slim(
        self, sai2_groups: dict | None, sai2_zones: dict | None, slim_results: list[dict]
    ) -> None:
        """Update SAI2 data from slim poll results."""
        if not slim_results:
            return
        # Build lookup: status_id -> value
        lookup = {}
        for row in slim_results:
            sid = str(row.get("status_id", ""))
            val = row.get("status_value", "")
            if sid:
                lookup[sid] = val

        for source in (sai2_groups, sai2_zones):
            if source:
                for item in source.values():
                    for child in item.get("children", {}).values():
                        cid = child.get("cid", "")
                        if cid in lookup:
                            child["value"] = lookup[cid]

    def _request_vimar_sql(self, select: str):
        """Build and execute SQL request."""
        # An LGMG-* reply below drops the session. Callers outside the
        # coordinator poll (the SAI2 confirmation loop reads once a second)
        # never log in again by themselves: without this they kept sending
        # sessionid "None" and got LGMG-3019 for the whole 20s window.
        if not self.is_logged():
            try:
                if not self.check_login():
                    return None
            except VimarApiError as err:
                _LOGGER.warning("Re-login before SQL request failed: %s", err)
                return None
        # One line, double quotes turned into single ones (as always), then
        # escaped as XML text. Only the quotes used to be replaced, so a
        # statement with <, > or & - a plain "WHERE ID < 100" through
        # vimar.exec_vimar_sql - broke the envelope. For a statement without
        # those characters the result is byte for byte what it was.
        select = escape(
            select.replace("\r\n", " ").replace("\n", " ").replace('"', "'"),
            {"'": "&apos;"},
        )

        post = (
            '<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/">'
            '<soapenv:Body><service-databasesocketoperation xmlns="urn:xmethods-dpadws">'
            "<payload>NO-PAYLOAD</payload>"
            "<hashcode>NO-HASCHODE</hashcode>"
            "<optionals>NO-OPTIONAL</optionals>"
            "<callsource>WEB-DOMUSPAD_SOAP</callsource>"
            f"<sessionid>{self._session_id}</sessionid>"
            "<waittime>5</waittime>"
            "<function>DML-SQL</function><type>SELECT</type>"
            f"<statement>{select}</statement><statement-len>{len(select)}</statement-len>"
            "</service-databasesocketoperation></soapenv:Body></soapenv:Envelope>"
        )

        response = self._request_vimar_soap(post)
        if response is None:
            _LOGGER.warning("Unparseable response from SQL")
            _LOGGER.info("Erroneous SQL: %.*s", LOG_EXCERPT, select)
            return None

        if response is False:
            return None

        result = response.find(".//result")
        result_code = (result.text or "").strip() if result is not None else None
        # LGMG-* codes (e.g. LGMG-3019) mean the session expired server-side:
        # the payload is "Unknown-Payload" and unparseable, so drop the stale
        # session so the next coordinator cycle re-authenticates instead of
        # failing and spamming the log every poll.
        if result_code is not None and result_code.startswith("LGMG"):
            _LOGGER.warning(
                "SQL request rejected by webserver (result=%s); "
                "invalidating session to force re-login",
                result_code,
            )
            self._connection.invalidate_session()
            return None

        payload = response.find(".//payload")
        if payload is None:
            _LOGGER.warning("Empty payload from SQL (result=%s)", result_code)
            return None

        if result_code == SQL_RESULT_OK:
            parsed_data = parse_sql_payload(payload.text)
            if parsed_data is None:
                # Neither the statement nor the envelope that carried it: the
                # envelope holds the session id, a bearer credential, and this
                # used to print both in a line users attach to issues.
                _LOGGER.warning(
                    "Received invalid data from SQL (result=%s): %.*r",
                    result_code,
                    LOG_EXCERPT,
                    payload.text,
                )
            return parsed_data

        # <result> is looked at BEFORE the payload. A refused request carries
        # its reason there and a payload that is not rows at all - on the plant,
        # 2026-10-05: <result>DBMG-308</result> with the literal payload
        # "Unknown-Payload". That used to be handed to the row parser, which
        # failed on it and logged a parse error, never naming the refusal.
        #
        # SQL_RESULT_OK is confirmed on one plant and one firmware (see its
        # definition), and rejecting what another firmware answers would fail
        # every poll. So a code that is not the known one fails the query ONLY
        # when the payload cannot be read either; with readable rows it is
        # reported, once per code, and the rows are used.
        parsed = read_sql_payload(payload.text)
        if parsed.rows is None:
            _LOGGER.warning(
                "SQL request refused by the web server (result=%s, payload %.*r)",
                result_code,
                LOG_EXCERPT,
                payload.text,
            )
            return None

        if result_code not in self._reported_sql_results:
            self._reported_sql_results.add(result_code)
            _LOGGER.warning(
                "SQL answer with an unexpected result code %.*r (known: %s) but "
                "readable rows: they are used as received. Logged once per code. "
                "Please report it",
                LOG_EXCERPT,
                result_code,
                SQL_RESULT_OK,
            )
        report_response_line(parsed.response_line)
        return parsed.rows

    def _request_vimar_soap(self, post: str):
        """Execute SOAP request."""
        headers = {
            "SOAPAction": "dbSoapRequest",
            "SOAPServer": "",
            "Content-Type": 'text/xml; charset="UTF-8"',
            "Expect": "",
        }
        return self._request_vimar(post, "cgi-bin/dpadws", headers)

    def _request_vimar(self, post: str, path: str, headers: dict):
        """Prepare call to Vimar webserver."""
        url = (
            f"{self._connection._schema}://{self._connection._host}:{self._connection._port}/{path}"
        )
        response = self._connection._request(url, post, headers)

        if response is None or response is False:
            return response

        return self._connection._parse_xml(response)


class VimarProject:
    """Container that holds all Vimar devices and states."""

    def __init__(self, link: VimarLink, device_customizer_action=None):
        """Create new container to hold all states."""
        self._link = link
        self._device_customizer_action = device_customizer_action
        # FIX: class-level mutable defaults rimossi; inizializzati per-istanza
        self._devices: dict[str, VimarDevice] = {}
        self._platforms_exists: dict[str, int] = {}
        self.global_channel_id = None
        # SAI2 alarm data
        self.sai2_groups: dict | None = None
        self.sai2_zones: dict | None = None
        # Mapping: {zone_id: group_id} - which area each zone belongs to
        self.sai2_zone_to_group: dict[str, str] | None = None
        # Live SAI2 area/zone bitmask values from DPADD_OBJECT. An area whose
        # value could not be read validly is present with None: its state is
        # unknown, never "disarmed".
        self.sai2_area_values: dict[str, str | None] | None = None
        self.sai2_zone_values: dict[str, str] | None = None
        # Guard: {group_id: monotonic_deadline} - prevents slim poll from
        # overwriting optimistic values while a command is being processed.
        self.sai2_optimistic_until: dict[str, float] = {}
        # Set (to the error) when the last SAI2 load failed: see _load_sai2.
        self.sai2_error: str | None = None

    @property
    def devices(self):
        """Return all devices in current project."""
        return self._devices

    def update(self, forced=False):
        """Get all devices from Vimar webserver, update states only."""
        if self._devices is None:
            self._devices = {}

        devices_count = len(self._devices)

        self._devices, state_count = self._link.get_paged_results(
            self._link.get_remote_devices, self._devices
        )

        if devices_count != len(self._devices) or forced:
            self._link.get_room_ids()
            self._link.get_paged_results(self._link.get_room_devices, self._devices)
            self._load_sai2()
            self.check_devices()

        return self._devices

    def _load_sai2(self) -> None:
        """Fetch the SAI2 alarm structure (areas, zones) and its live values.

        Isolated from the rest of the discovery: a SAI2 failure must never take
        the lights, covers and climate down with it, as an unexpected column
        name did in 2026.10.0b4. On failure the alarm is left empty and
        `sai2_error` is set, so the areas and zones are unavailable - and kept
        in the entity registry (see VimarDataUpdateCoordinator
        .async_remove_old_devices) - until a discovery succeeds.
        """
        try:
            groups = self._link.get_sai2_devices()
            zones = self._link.get_sai2_zones()
            zone_to_group = self._link.get_sai2_zone_to_group(groups)
            area_values = (
                self._link.get_sai2_area_checked_values(list(groups.keys())) if groups else None
            )
            zone_values = self._link.get_sai2_area_values(list(zones.keys())) if zones else None
        except Exception as err:  # noqa: BLE001 - SAI2 must not break the rest
            _LOGGER.error(
                "SAI2: could not load the alarm areas and zones, they are unavailable "
                "until the next discovery (lights, covers, climate are not affected): %r",
                err,
                exc_info=True,
            )
            self.sai2_error = repr(err)
            self.sai2_groups = None
            self.sai2_zones = None
            self.sai2_zone_to_group = None
            self.sai2_area_values = None
            self.sai2_zone_values = None
            return
        self.sai2_error = None
        self.sai2_groups = groups
        self.sai2_zones = zones
        self.sai2_zone_to_group = zone_to_group
        if groups:
            self.sai2_area_values = area_values
        if zones:
            self.sai2_zone_values = zone_values

    def check_devices(self):
        """Parse device types and names to determine correct platform."""
        if not self._devices:
            return False

        for device_id, device in self._devices.items():
            self.parse_device_type(device)

        if _LOGGER.isEnabledFor(logging.DEBUG):
            _LOGGER.debug("check_devices end. Devices: %s", str(self._devices))
        return True

    def get_by_device_type(self, platform):
        """Filter devices by platform type."""
        return {k: v for (k, v) in self._devices.items() if v["device_type"] == platform}

    def platform_exists(self, platform):
        """Check if there are devices for a given platform."""
        return self._platforms_exists.get(platform, False)

    def parse_device_type(self, device):
        """Classify devices into supported groups based on types and names."""
        device_type = DEVICE_TYPE_OTHERS
        device_class = None
        icon = "mdi:home-assistant"
        obj_type = device["object_type"]
        obj_name = device["object_name"].upper()

        if obj_type == "CH_Main_Automation":
            if any(x in obj_name for x in ["VENTILATOR", "FANCOIL"]):
                device_type = DEVICE_TYPE_SWITCHES
                device_class = DEVICE_CLASS_SWITCH
                icon = ["mdi:fan", "mdi:fan-off"]
            elif "LAMPE" in obj_name:
                device_type = DEVICE_TYPE_LIGHTS
                device_class = DEVICE_CLASS_SWITCH
                icon = ["mdi:lightbulb-on", "mdi:lightbulb-off"]
            elif any(x in obj_name for x in ["STECKDOSE", "PULSANTE"]):
                device_type = DEVICE_TYPE_SWITCHES
                device_class = DEVICE_CLASS_OUTLET
                icon = ["mdi:power-plug", "mdi:power-plug-off"]
            elif any(x in obj_name for x in ["HEIZUNG", "HEIZK\u00d6RPER"]):
                device_type = DEVICE_TYPE_SWITCHES
                device_class = DEVICE_CLASS_SWITCH
                icon = ["mdi:radiator", "mdi:radiator-off"]
            elif " IR " in obj_name:
                device_type = DEVICE_TYPE_SWITCHES
                device_class = DEVICE_CLASS_SWITCH
                icon = ["mdi:motion-sensor", "mdi:motion-sensor-off"]
                _LOGGER.debug("IR Sensor: %s / %s", obj_type, device["object_name"])
            else:
                device_type = DEVICE_TYPE_LIGHTS
                icon = "mdi:ceiling-light"

        elif obj_type in KNX_SWITCH_OBJECT_TYPES:
            device_type = DEVICE_TYPE_SWITCHES
            device_class = DEVICE_CLASS_SWITCH
            icon = ["mdi:toggle-switch", "mdi:toggle-switch-off"]

        elif obj_type in DIMMER_OBJECT_TYPES:
            device_type = DEVICE_TYPE_LIGHTS
            icon = ["mdi:speedometer", "mdi:speedometer-slow"]

        elif obj_type in COVER_OBJECT_TYPES:
            if "FERNBEDIENUNG" in obj_name:
                device_type = DEVICE_TYPE_COVERS
                device_class = DEVICE_CLASS_WINDOW
                icon = ["mdi:window-closed-variant", "mdi:window-open-variant"]
            else:
                device_type = DEVICE_TYPE_COVERS
                device_class = DEVICE_CLASS_SHUTTER
                icon = ["mdi:window-shutter", "mdi:window-shutter-open"]

        elif obj_type in CLIMATE_OBJECT_TYPES:
            device_type = DEVICE_TYPE_CLIMATES
            icon = "mdi:thermometer-lines"
            _LOGGER.debug("Climate: %s / %s", obj_type, device["object_name"])

        elif obj_type == "CH_Scene":
            device_type = DEVICE_TYPE_SCENES
            icon = "hass:palette"
            _LOGGER.debug("Scene: %s / %s", obj_type, device["object_name"])

        elif obj_type in ENERGY_METER_OBJECT_TYPES:
            device_type = DEVICE_TYPE_SENSORS
            device_class = DEVICE_CLASS_POWER
            icon = "mdi:chart-bell-curve-cumulative"

        elif "CH_CONTATORE_" in obj_type.upper():
            device_type = DEVICE_TYPE_SENSORS
            icon = "mdi:pulse"

        elif obj_type in KNX_TEMPERATURE_OBJECT_TYPES:
            device_type = DEVICE_TYPE_SENSORS
            device_class = DEVICE_CLASS_TEMPERATURE
            icon = "mdi:thermometer"

        elif obj_type in KNX_WINDSPEED_OBJECT_TYPES:
            device_type = DEVICE_TYPE_SENSORS
            # Was DEVICE_CLASS_PRESSURE: an anemometer reported as a pressure
            # sensor. Home Assistant validates the unit against the device
            # class, so m/s on a "pressure" sensor logged a warning on every
            # startup and offered the wrong unit conversions in the UI.
            device_class = DEVICE_CLASS_WIND_SPEED
            icon = "mdi:windsock"

        elif obj_type == "CH_WEATHERSTATION":
            device_type = DEVICE_TYPE_SENSORS
            icon = "mdi:weather-partly-snowy-rainy"

        elif obj_type == "CH_Audio":
            device_type = DEVICE_TYPE_MEDIA_PLAYERS
            icon = ["mdi:radio", "mdi:radio-off"]
            _LOGGER.debug("Audio: %s / %s", obj_type, device["object_name"])

        elif obj_type in ["CH_SAI", "CH_Event", "CH_KNX_GENERIC_TIMEPERIODMIN"]:
            _LOGGER.debug(
                "SAI_DEBUG: %s / %s / states: %s",
                obj_type,
                device["object_name"],
                device.get("status", {}),
            )
        else:
            _LOGGER.debug("Unknown: %s / %s", obj_type, device["object_name"])

        friendly_name = self.device_name_from_object_name(
            device["object_name"], device.get("room_names")
        )
        device["device_type"] = device_type
        device["device_class"] = device_class
        device["device_friendly_name"] = friendly_name
        device["icon"] = icon

        if self._device_customizer_action:
            self._device_customizer_action(device)

        device_type = device["device_type"]
        self._platforms_exists[device_type] = self._platforms_exists.get(device_type, 0) + 1

    def device_name_from_object_name(self, name, room_names):
        """Name a device after what it IS, with the room it sits in removed.

        Home Assistant composes what the user reads from area + device +
        entity, so a device carrying its own room in its name says it twice:
        area "Bagnetto" plus device "Bagnetto" gives cover.bagnetto_bagnetto,
        and no amount of fixing the ENTITY name can help - the duplicate is
        between the area and the device.

        format_name(), which used to produce this string, made that certain
        rather than likely. It reordered the bus name to put the location
        first and DELETED the word naming the function ("TAPPARELLA BAGNETTO"
        -> "Bagnetto"), because back when this string was also the entity's
        whole friendly name the domain already said "cover" and the room was
        the only thing distinguishing one shutter from another. Under the
        has_entity_name model both halves of that reasoning invert: the room
        is the area's job, and the function is precisely what a device should
        be called.

        The room is subtracted using the rooms the web server itself assigns
        to the object, never guessed from where the words sit in the string:
        the VIMAR bus name has no structure that holds across installations,
        which is what made the positional parsing produce "Carichi Globale
        Controllo" out of "CONTROLLO CARICHI GLOBALE". Every whole word
        belonging to any of the object's rooms is dropped, so a floor modelled
        as a second room goes too: "LUCE 11 CUCINA PIANO TERRA" in
        Cucina/Piano Terra becomes "Luce 11", which Home Assistant then shows
        as "Cucina Luce 11".

        Falls back to format_name() when the object has no room, where there
        is no duplication to fix and the old output is left exactly as it was,
        and when subtracting the room leaves nothing at all - an object named
        after its room and nothing else ("BAGNETTO" in Bagnetto) still has to
        be called something.
        """
        words = name.split()
        if words and room_names:
            room_words = {word.casefold() for room_name in room_names for word in room_name.split()}
            kept = [word for word in words if word.casefold() not in room_words]
            if kept:
                return " ".join(kept).title().strip()
        return self.format_name(name)

    def format_name(self, name):
        """Format device name to remove unused terms.

        Only reached now for objects the web server places in no room at all,
        and as the fallback of device_name_from_object_name(); see there for
        why putting the location first is the wrong shape for a device name.

        FIX #21: la logica precedente con loop replace() e continue per
        LUCE/LICHT era sbagliata: il continue saltava solo l'iterazione LUCE
        ma non proteggeva il replace LICHT->''. Ripristinata la catena
        replace() sequenziale del master con guard esplicito per LICHT.
        """
        parts = name.split(" ")

        if len(parts) >= 4:
            device_type = parts[0]
            entity_number = parts[1]
            room_name = parts[2]
            level_name = " ".join(parts[3:])
        elif len(parts) >= 2:
            device_type = parts[0]
            entity_number = ""
            room_name = ""
            level_name = " ".join(parts[1:])
        else:
            device_type = parts[0] if parts else ""
            entity_number = ""
            room_name = ""
            level_name = ""

        device_type = device_type.replace("LUCE", "")
        device_type = device_type.replace("TAPPARELLA", "")
        if device_type != "LICHT":
            device_type = device_type.replace("LICHT", "")
        device_type = device_type.replace("ROLLLADEN", "")
        device_type = device_type.replace("F-FERNBEDIENUNG", "FENSTER")
        device_type = device_type.replace("VENTILATORE", "")
        device_type = device_type.replace("VENTILATOR", "")
        device_type = device_type.replace("STECKDOSE", "")
        device_type = device_type.replace("THERMOSTAT", "")

        parts_out = [level_name, room_name, device_type, entity_number]
        name = " ".join(p for p in parts_out if p)
        return name.title().strip()
