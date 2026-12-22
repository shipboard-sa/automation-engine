"""
Purpose: SMS escalation through a cellular router with a SIM (written for GL.iNet 4.x firmware, e.g. GL-X3000).
Version: v1 (2026-12-12) - first public release
Scope: PRODUCTION on one boat; offered as is - see the warning in README.md.
Architecture: rules engine (spec/Engine-Design.md).
Invocation: imported by the engine; run with python -m engine.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import ssl
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable

log = logging.getLogger("engine.sms")

USER_AGENT = "boat-automation/sms"

try:
    import crypt as _crypt_mod
    _HAS_CRYPT = True
except ImportError:
    _crypt_mod = None
    _HAS_CRYPT = False

_RPC_ID_SEQ = 0


def _next_rpc_id() -> int:
    global _RPC_ID_SEQ
    _RPC_ID_SEQ += 1
    return _RPC_ID_SEQ


_B64 = "./0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"


def _b64_encode_24(a: int, b: int, c: int, n: int) -> str:
    v = (a << 16) | (b << 8) | c
    out = []
    for _ in range(n):
        out.append(_B64[v & 0x3F])
        v >>= 6
    return "".join(out)


def _sha_crypt(password: str, salt: str, algo: str, rounds: int = 5000) -> str:
    h = hashlib.sha256 if algo == "sha256" else hashlib.sha512
    dlen = 32 if algo == "sha256" else 64
    pwd = password.encode("utf-8")
    slt = salt.encode("utf-8")

    b = h(pwd + slt + pwd).digest()
    a = h()
    a.update(pwd + slt)
    plen = len(pwd)
    while plen > dlen:
        a.update(b)
        plen -= dlen
    a.update(b[:plen])
    i = len(pwd)
    while i:
        a.update(b if i & 1 else pwd)
        i >>= 1
    da = a.digest()

    dp_h = h()
    for _ in range(len(pwd)):
        dp_h.update(pwd)
    dp = dp_h.digest()
    p = (dp * ((len(pwd) // dlen) + 1))[:len(pwd)]

    ds_h = h()
    for _ in range(16 + da[0]):
        ds_h.update(slt)
    ds = ds_h.digest()
    s = (ds * ((len(slt) // dlen) + 1))[:len(slt)]

    dc = da
    for i in range(rounds):
        c = h()
        c.update(p if i & 1 else dc)
        if i % 3:
            c.update(s)
        if i % 7:
            c.update(p)
        c.update(dc if i & 1 else p)
        dc = c.digest()

    prefix = f"${'5' if algo == 'sha256' else '6'}${salt}$"
    if algo == "sha256":
        enc = (_b64_encode_24(dc[0], dc[10], dc[20], 4) + _b64_encode_24(dc[21], dc[1], dc[11], 4) +
               _b64_encode_24(dc[12], dc[22], dc[2], 4) + _b64_encode_24(dc[3], dc[13], dc[23], 4) +
               _b64_encode_24(dc[24], dc[4], dc[14], 4) + _b64_encode_24(dc[15], dc[25], dc[5], 4) +
               _b64_encode_24(dc[6], dc[16], dc[26], 4) + _b64_encode_24(dc[27], dc[7], dc[17], 4) +
               _b64_encode_24(dc[18], dc[28], dc[8], 4) + _b64_encode_24(dc[9], dc[19], dc[29], 4) +
               _b64_encode_24(0, dc[31], dc[30], 3))
    else:
        enc = (_b64_encode_24(dc[0], dc[21], dc[42], 4) + _b64_encode_24(dc[22], dc[43], dc[1], 4) +
               _b64_encode_24(dc[44], dc[2], dc[23], 4) + _b64_encode_24(dc[3], dc[24], dc[45], 4) +
               _b64_encode_24(dc[25], dc[46], dc[4], 4) + _b64_encode_24(dc[47], dc[5], dc[26], 4) +
               _b64_encode_24(dc[6], dc[27], dc[48], 4) + _b64_encode_24(dc[28], dc[49], dc[7], 4) +
               _b64_encode_24(dc[50], dc[8], dc[29], 4) + _b64_encode_24(dc[9], dc[30], dc[51], 4) +
               _b64_encode_24(dc[31], dc[52], dc[10], 4) + _b64_encode_24(dc[53], dc[11], dc[32], 4) +
               _b64_encode_24(dc[12], dc[33], dc[54], 4) + _b64_encode_24(dc[34], dc[55], dc[13], 4) +
               _b64_encode_24(dc[56], dc[14], dc[35], 4) + _b64_encode_24(dc[15], dc[36], dc[57], 4) +
               _b64_encode_24(dc[37], dc[58], dc[16], 4) + _b64_encode_24(dc[59], dc[17], dc[38], 4) +
               _b64_encode_24(dc[18], dc[39], dc[60], 4) + _b64_encode_24(dc[40], dc[61], dc[19], 4) +
               _b64_encode_24(dc[62], dc[20], dc[41], 4) + _b64_encode_24(0, 0, dc[63], 2))
    return prefix + enc


def _unix_crypt(password: str, salt_with_prefix: str) -> str:
    if _HAS_CRYPT:
        return _crypt_mod.crypt(password, salt_with_prefix)
    parts = salt_with_prefix.lstrip("$").split("$")
    alg_id, salt = parts[0], parts[1]
    algo = {"5": "sha256", "6": "sha512"}.get(alg_id)
    if algo is None:
        raise ValueError(f"unsupported crypt algorithm ${alg_id}$ (only $5$ and $6$ on Windows)")
    return _sha_crypt(password, salt, algo)


@dataclass
class SmsRecipient:
    name: str
    phone: str


class GlInetRpcError(Exception):
    def __init__(self, code: int, msg: str):
        self.code, self.msg = code, msg
        super().__init__(f"RPC error {code}: {msg}")


class GlInetApi:

    def __init__(self, base_url: str, password: str, *, username: str = "root",
                 timeout: float = 15.0, send_timeout: int = 60):
        self.base_url = base_url.rstrip("/")
        self.password = password
        self.username = username
        self.timeout = timeout
        self.send_timeout = send_timeout
        self.sid: str | None = None
        self.sid_ts: float = 0.0
        self.sid_ttl: float = 3600.0
        self.bus: str | None = None
        self._ctx = ssl.create_default_context()
        self._ctx.check_hostname = False
        self._ctx.verify_mode = ssl.CERT_NONE

    def _post_rpc(self, method: str, params: Any) -> dict:
        url = f"{self.base_url}/rpc"
        payload = {"jsonrpc": "2.0", "id": _next_rpc_id(), "method": method, "params": params}
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(url, data=body, method="POST",
                                     headers={"Content-Type": "application/json", "User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, context=self._ctx, timeout=self.timeout) as r:
            return json.load(r)


    def _challenge(self) -> dict:
        res = self._post_rpc("challenge", {"username": self.username})
        return res.get("result", res)

    def _compute_hash(self, challenge: dict) -> str:
        alg = challenge.get("alg", 1)
        salt = challenge["salt"]
        nonce = challenge["nonce"]
        crypt_prefix = {1: "$1$", 5: "$5$", 6: "$6$"}.get(alg, "$5$")
        hashed = _unix_crypt(self.password, f"{crypt_prefix}{salt}")
        login_str = f"{self.username}:{hashed}:{nonce}"
        return hashlib.sha256(login_str.encode("utf-8")).hexdigest()

    def login(self) -> bool:
        try:
            ch = self._challenge()
            login_hash = self._compute_hash(ch)
            res = self._post_rpc("login", {"username": self.username, "hash": login_hash})
            result = res.get("result", {})
            if isinstance(result, dict) and result.get("sid"):
                self.sid = result["sid"]
                self.sid_ts = time.monotonic()
                log.info("sms: GL.iNet login OK (session acquired)")
                return True
            log.error("sms: GL.iNet login failed: %s", res)
            return False
        except (OSError, KeyError, ValueError) as e:
            log.error("sms: GL.iNet login error: %s", e)
            return False

    def _ensure_session(self) -> bool:
        if self.sid and (time.monotonic() - self.sid_ts) < self.sid_ttl:
            return True
        return self.login()

    def _call(self, service: str, method: str, args: dict, *, retry_auth: bool = True) -> Any:
        if not self._ensure_session():
            raise GlInetRpcError(-1, "not authenticated")
        res = self._post_rpc("call", [self.sid, service, method, args])
        if "error" in res:
            err = res["error"]
            code = err.get("code", 0) if isinstance(err, dict) else 0
            if code == -32000 and retry_auth:
                self.sid = None
                return self._call(service, method, args, retry_auth=False)
            raise GlInetRpcError(code, str(err.get("message", err)))
        result = res.get("result", res)
        if isinstance(result, dict) and result.get("err_code"):
            raise GlInetRpcError(result["err_code"], result.get("err_msg", "unknown"))
        return result


    def get_modem_status(self) -> dict:
        return self._call("modem", "get_status", {})

    def _ensure_bus(self) -> str:
        if self.bus:
            return self.bus
        status = self.get_modem_status()
        modems = status.get("modems") or []
        if not modems:
            raise GlInetRpcError(-2, "no modem found in get_status")
        self.bus = modems[0]["bus"]
        log.info("sms: modem bus = %s", self.bus)
        return self.bus

    def send_sms(self, phone: str, message: str) -> Any:
        bus = self._ensure_bus()
        return self._call("modem", "send_sms", {
            "bus": bus,
            "phone_number": phone,
            "body": message,
            "timeout": self.send_timeout,
        })

    def check_reachable(self) -> dict:
        login_ok = self.login()
        bus = None
        sim_number = None
        new_sms = None
        if login_ok:
            try:
                status = self.get_modem_status()
                modems = status.get("modems") or []
                if modems:
                    bus = modems[0].get("bus")
                    sim = modems[0].get("simcard") or {}
                    sim_number = sim.get("phone_number")
                new_sms = status.get("new_sms_count")
            except Exception as e:
                log.warning("sms probe: login OK but get_status failed: %s", e)
        return {"login_ok": login_ok, "base_url": self.base_url, "bus": bus,
                "sim_number": sim_number, "new_sms_count": new_sms}


class SmsConnector:

    def __init__(
        self,
        recipients: list[SmsRecipient],
        api: GlInetApi,
        *,
        dry_run: bool = True,
        title: str = "Boat",
        clock: Callable[[], float] = time.monotonic,
    ):
        self.recipients = recipients
        self.api = api
        self.dry_run = dry_run
        self.title = title
        self.clock = clock
        self.stats = {"sent": 0, "failed": 0, "dry_run": 0}
        self.audit: Callable[..., None] | None = None

    def send_escalation(self, rule: str, severity: str, message: str, names: list[str] | None = None) -> None:
        who = self.recipients
        if names:
            who = [r for r in self.recipients if r.name in names]
        if not who:
            log.warning("sms: no recipients for %s escalation", rule)
            return

        text = f"{severity} {rule} - {self.title}: {message}"
        if len(text) > 160:
            text = text[:157] + "..."

        for r in who:
            if self.dry_run:
                self.stats["dry_run"] += 1
                log.info("sms DRY RUN: would send to %s (%s): %s", r.name, r.phone, text)
                self._do_audit(rule, r.name, "dry_run", {"phone": r.phone[:4] + "****"})
                continue
            try:
                self.api.send_sms(r.phone, text)
            except (OSError, GlInetRpcError) as e:
                self.stats["failed"] += 1
                log.error("sms: send to %s failed: %s", r.name, e)
                self._do_audit(rule, r.name, "failed", {"error": str(e)})
                continue
            self.stats["sent"] += 1
            log.info("sms: sent to %s for %s", r.name, rule)
            self._do_audit(rule, r.name, "sent")

    def _do_audit(self, rule: str, name: str, status: str, detail: dict | None = None) -> None:
        if self.audit is None:
            return
        try:
            self.audit(rule, "sms_escalation", name, status, detail)
        except Exception:
            log.exception("sms audit row failed")


def from_config(cfg: dict) -> tuple[GlInetApi | None, list[SmsRecipient], bool]:
    from .notifier import load_env_file

    secrets_file = cfg.get("secrets_file")
    env = {**load_env_file(secrets_file), **os.environ}

    password = env.get(cfg.get("password_env", "GLINET_ADMIN_PASSWORD"), "")
    if not password:
        log.warning("sms: no router password (%s) - SMS disabled", cfg.get("password_env", "GLINET_ADMIN_PASSWORD"))
        return None, [], True

    router_url = cfg.get("router_url", "https://192.0.2.1")
    username = cfg.get("username", "root")
    send_timeout = cfg.get("send_timeout", 60)
    api = GlInetApi(router_url, password, username=username,
                    timeout=cfg.get("timeout", 15.0), send_timeout=send_timeout)

    people: list[SmsRecipient] = []
    for r in cfg.get("recipients") or []:
        phone = env.get(r["phone_env"], "")
        if not phone:
            log.warning("sms: no phone for %s (%s) - skipped", r["name"], r["phone_env"])
            continue
        people.append(SmsRecipient(r["name"], phone))

    dry_run = cfg.get("dry_run", True)
    return api, people, dry_run
