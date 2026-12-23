import base64, hmac, hashlib, time, uuid, aiohttp, logging, json

try:
    # Normal Home Assistant package import.
    from .const import (
        API_LIMIT_CODES,
        API_LIMIT_CODE_MESSAGES,
        API_LIMIT_PAUSE_S,
        API_LIMIT_PAUSE_DEFAULT_S,
    )
except ImportError:
    # Fallback for the test harness, which loads api.py standalone (no package
    # context) via importlib and therefore can't resolve a relative import.
    import importlib.util as _ilu
    import pathlib as _pl

    _spec = _ilu.spec_from_file_location(
        "aps_const", _pl.Path(__file__).resolve().parent / "const.py"
    )
    _const = _ilu.module_from_spec(_spec)
    _spec.loader.exec_module(_const)
    API_LIMIT_CODES = _const.API_LIMIT_CODES
    API_LIMIT_CODE_MESSAGES = _const.API_LIMIT_CODE_MESSAGES
    API_LIMIT_PAUSE_S = _const.API_LIMIT_PAUSE_S
    API_LIMIT_PAUSE_DEFAULT_S = _const.API_LIMIT_PAUSE_DEFAULT_S

_LOGGER = logging.getLogger(__name__)


class APSRateLimitError(Exception):
    """Raised when APsystems reports the API access/rate limit was exceeded.

    The API returns HTTP 200 with a non-zero ``code`` in the JSON body (e.g.
    2005 = monthly account quota exceeded, 7001/7002/7003 = server rate limit),
    so this condition is otherwise silently swallowed by callers that only
    inspect ``code == 0``.

    ``paused`` is True when no request was sent at all, because an earlier one
    hit the limit and the pause that followed is still running.
    """

    def __init__(self, code: int, path: str, paused: bool = False):
        self.code = code
        self.path = path
        self.paused = paused
        reason = API_LIMIT_CODE_MESSAGES.get(code, "access limit exceeded")
        super().__init__(f"APsystems API {reason} (code {code}) on {path}")


def _build_signature(app_id, app_secret, path, method):
    ts = str(int(time.time() * 1000))        # milliseconds
    nonce = uuid.uuid4().hex                 # 32-char hex
    sig_method = "HmacSHA256"
    # <-- sign ONLY the last path segment (e.g., "summary" or "energy")
    request_path_to_sign = path.rsplit("/", 1)[-1]
    s2s = "/".join([ts, nonce, app_id, request_path_to_sign, method.upper(), sig_method])
    sig = base64.b64encode(hmac.new(app_secret.encode(), s2s.encode(), hashlib.sha256).digest()).decode()
    headers = {
        "Content-Type": "application/json",
        "X-CA-AppId": app_id,
        "X-CA-Timestamp": ts,
        "X-CA-Nonce": nonce,
        "X-CA-Signature-Method": sig_method,
        "X-CA-Signature": sig,
    }
    return headers, s2s

class APSClient:
    def __init__(self, app_id, app_secret, sid, base_url, session: aiohttp.ClientSession | None = None):
        self.app_id = app_id
        self.app_secret = app_secret
        self.sid = sid
        self.base_url = base_url.rstrip("/")
        self._session = session or aiohttp.ClientSession()
        self._owns_session = session is None # track ownership
        # Optional callable(path) invoked once per request, before it is sent —
        # every request counts against the monthly quota, failed ones included.
        self.on_call = None
        # Set when the API reports a limit: no request is sent before
        # paused_until (epoch seconds). on_limit is an optional callable()
        # invoked when that happens, so the caller can persist the pause.
        self.paused_until = 0.0
        self.pause_code = None
        self.on_limit = None

    async def close(self):
        if self._owns_session and self._session and not self._session.closed:
            await self._session.close()

    async def _get(self, path: str, params: dict | None = None):
        if time.time() < self.paused_until:
            raise APSRateLimitError(self.pause_code, path, paused=True)
        url = self.base_url + path
        headers, s2s = _build_signature(self.app_id, self.app_secret, path, "GET")
        # Helpful debug line:
        _LOGGER.debug("APS GET %s params=%s s2s_preview=%s…", path, params, s2s[:60])
        if self.on_call is not None:
            try:
                self.on_call(path)
            except Exception:  # a counting bug must never block the request
                _LOGGER.exception("API call counter failed")
        async with self._session.get(url, headers=headers, params=params) as r:
            txt = await r.text()
            _LOGGER.debug("APS %s → %s %s", url, r.status, txt[:500])
            r.raise_for_status()
            # Parse the body ourselves rather than r.json(): the APsystems API
            # sometimes returns valid JSON with an unexpected content-type
            # (e.g. application/octet-stream), which aiohttp's r.json() rejects.
            data = json.loads(txt)
            code = data.get("code") if isinstance(data, dict) else None
            if code in API_LIMIT_CODES:
                self.pause_code = code
                self.paused_until = time.time() + API_LIMIT_PAUSE_S.get(
                    code, API_LIMIT_PAUSE_DEFAULT_S
                )
                if self.on_limit is not None:
                    self.on_limit()
                raise APSRateLimitError(code, path)
            return data

    async def get_system_summary(self):
        return await self._get(f"/user/api/v2/systems/summary/{self.sid}")

    async def get_system_energy_hourly(self, date_str: str):
        # NOTE: put query params in ?…, do NOT include them in signature
        return await self._get(
            f"/user/api/v2/systems/energy/{self.sid}",
            params={"energy_level": "hourly", "date_range": date_str},
        )

    async def get_inverters(self):
        """Get list of inverters (ECUs + nested inverter UIDs) for this system."""
        return await self._get(f"/user/api/v2/systems/inverters/{self.sid}")

    async def get_inverter_energy(self, uid: str, date_str: str, energy_level: str = "hourly"):
        """Get per-inverter energy/power data (dc_p1, dc_p2, ac_p, time series)."""
        return await self._get(
            f"/user/api/v2/systems/{self.sid}/devices/inverter/energy/{uid}",
            params={"energy_level": energy_level, "date_range": date_str},
        )

    async def get_inverter_batch_power(self, eid: str, date_str: str):
        """Get power telemetry for ALL inverters under an ECU in one call."""
        return await self._get(
            f"/user/api/v2/systems/{self.sid}/devices/inverter/batch/energy/{eid}",
            params={"energy_level": "power", "date_range": date_str},
        )

    async def get_storage_latest(self, eid: str):
        """Get latest storage state: mode, soc, charge/discharge power, and the
        instantaneous produced/consumed/imported/exported values."""
        return await self._get(
            f"/user/api/v2/systems/{self.sid}/devices/storage/latest/{eid}"
        )

    async def get_storage_summary(self, eid: str):
        """Get cumulative storage energy at today/month/year/lifetime."""
        return await self._get(
            f"/user/api/v2/systems/{self.sid}/devices/storage/summary/{eid}"
        )

    async def get_storage_period(self, eid: str, date_str: str, energy_level: str = "minutely"):
        """Get storage energy/power over a period.

        energy_level: "minutely" | "hourly" | "daily" | "monthly" | "yearly".
        With "minutely" this returns the whole day's battery and house balance
        (discharge/charge/produced/consumed/exported/imported) in ONE call.

        NOTE: the returned time list is NOT a fixed-length grid — a real day
        returned 223 points, not 288. Index by the `time` list, never by
        position.
        """
        return await self._get(
            f"/user/api/v2/systems/{self.sid}/devices/storage/period/{eid}",
            params={"energy_level": energy_level, "date_range": date_str},
        )
