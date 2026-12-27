"""The one place that reads and writes a key file (ADR-0017).

``<app-data base>/keys/`` holds one owner-only file per key kind. Publication
never replaces an existing file. POSIX refuses group/other bits, a foreign owner
and ACL allow entries; Windows checks the owner and the DACL. Every refusal is a
:class:`KeystoreError` that names the file or folder. Only the stdlib plus the
already-required ``cryptography`` (to validate a signing key).
"""
from __future__ import annotations

import base64
import contextlib
import ctypes
import errno
import hashlib
import importlib
import json
import logging
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Generator, Optional

from . import vault_paths as _vp
from .key_support import (FILE_NAMES, STAGING_PREFIX, KeystoreError, brainiac_home, is_key_file_name,
                          registry_rows)
from .key_support import key_use_records as _records, recorded_key_folders
from .vault_paths import refuse_key_folder_overlap

__all__ = ["KeystoreError", "create_key", "fingerprint", "is_key_file_name", "key_dir", "key_path",
           "key_use_findings", "read_key", "recorded_key_folders",
           "refuse_key_folder_overlap"]

logger = logging.getLogger("brain.audit")

PENDING_NAME = "import-pending.json"
IDENTITY_NAME = "legacy-identity.json"
LEGACY_PREFIX = {"signing": "BRAIN_AUDIT_KEYCHAIN", "encryption": "BRAIN_ENCRYPTION_KEYCHAIN"}
LEGACY_SERVICE = {"signing": "profile-a-brain-audit-key",
                  "encryption": "profile-a-brain-encryption-key"}

_SYSTEM_SID, _ADMINS_SID = "S-1-5-18", "S-1-5-32-544"
_MAX_KEY_BYTES = 65536


def key_dir() -> Path:
    return _vp.key_folder()


def key_path(kind: str) -> Path:
    return key_dir() / FILE_NAMES[kind]


def source_label(kind: str) -> str:
    return "file:" + FILE_NAMES[kind]


# --------------------------------------------------------------------------
# payloads
# --------------------------------------------------------------------------
def _material(kind: str, payload: bytes) -> bytes:
    """Validate a file payload; return the signing PEM or the 32 key bytes."""
    if kind == "signing":
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from cryptography.hazmat.primitives.serialization import load_pem_private_key

        if not isinstance(load_pem_private_key(payload, password=None), Ed25519PrivateKey):
            raise ValueError("not an Ed25519 private key")
        return payload
    decoded = base64.b64decode(payload.strip(), validate=True)
    if len(decoded) != 32:
        raise ValueError(f"decodes to {len(decoded)} bytes, need 32")
    return decoded


def fingerprint(kind: str, material: bytes) -> str:
    if kind == "signing":
        from cryptography.hazmat.primitives import serialization

        key = serialization.load_pem_private_key(material, password=None)
        data = key.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    else:
        data = material if len(material) == 32 else _material(kind, material)
    return hashlib.sha256(data).hexdigest()


# --------------------------------------------------------------------------
# POSIX seams and checks
# --------------------------------------------------------------------------
def _acl_allow_entries(path) -> list[str]:
    """ACL allow entries on ``path`` for anyone but its owner (macOS only; a Linux
    ACL grant already shows in the group bits through the ACL mask)."""
    if os.name == "nt" or os.uname().sysname != "Darwin":
        return []
    libc = ctypes.CDLL(None, use_errno=True)
    libc.acl_get_file.restype = ctypes.c_void_p
    libc.acl_get_file.argtypes = [ctypes.c_char_p, ctypes.c_int]
    libc.acl_to_text.restype = ctypes.c_void_p
    libc.acl_to_text.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    libc.acl_free.argtypes = [ctypes.c_void_p]
    acl = libc.acl_get_file(os.fsencode(path), 0x100)  # ACL_TYPE_EXTENDED
    if not acl:
        err = ctypes.get_errno()
        # ENOENT on an existing path means "no ACL"; ENOTSUP: no ACLs here.
        if (err == errno.ENOENT and os.path.lexists(path)) or err == errno.ENOTSUP:
            return []
        raise OSError(err, "cannot read the access control list", str(path))
    try:
        text = libc.acl_to_text(acl, None)
        if not text:
            raise OSError(ctypes.get_errno(), "cannot read the access control list", str(path))
        try:
            lines = ctypes.string_at(text).decode("utf-8", "replace").splitlines()
        finally:
            libc.acl_free(text)
    finally:
        libc.acl_free(acl)
    uid = str(os.stat(path).st_uid)
    found = []
    for line in lines:
        # tag:uuid:name:id:allow[,flags]:perms
        f = line.split(":")
        if len(f) >= 5 and f[4].split(",")[0] == "allow" and not (f[0] == "user" and f[3] == uid):
            found.append(line)
    return found


def _check_posix(st: os.stat_result, path: Path) -> None:
    problem = None
    if st.st_mode & 0o077:
        problem = f"mode {stat.S_IMODE(st.st_mode):o} grants group or other access"
    elif st.st_uid != os.geteuid():
        problem = "another user owns it"
    else:
        try:
            if _acl_allow_entries(path):
                problem = "an access control list grants someone else access"
        except OSError as exc:
            problem = str(exc)
    if problem:
        raise KeystoreError(
            f"refusing {path}: {problem}. Check who could have read it, then fix it by "
            f"hand (chmod 700 the folder, 600 the file, chmod -N on macOS).")


# --------------------------------------------------------------------------
# Windows seams (ADR-0017 §4.7). Proven on Windows by the keystore-smoke job.
# --------------------------------------------------------------------------
def _is_windows() -> bool:
    return os.name == "nt"


def _run_icacls(*args: str) -> None:
    exe = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "icacls.exe")
    try:
        # argv list, no shell; SystemRoot is the OS's own variable, and whoever sets
        # this process's environment can already supply the key itself.
        # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-tainted-env-args.dangerous-subprocess-use-tainted-env-args  # noqa: ERA001
        out = subprocess.run([exe, *args], capture_output=True, timeout=30)  # noqa: S603
    except (OSError, subprocess.SubprocessError) as exc:
        raise KeystoreError(f"icacls failed to run on {args[0]}: {exc}") from exc
    if out.returncode != 0:
        raise KeystoreError(
            f"icacls failed on {args[0]} (exit {out.returncode}); fix the permissions by hand")


def _win_dll(name: str) -> Any:
    return getattr(ctypes, "WinDLL")(name, use_last_error=True)


def _win_error() -> OSError:
    return getattr(ctypes, "WinError")(getattr(ctypes, "get_last_error")())


def _sid_string(psid) -> str:
    advapi, kernel = _win_dll("advapi32"), _win_dll("kernel32")
    out = ctypes.c_wchar_p()
    if not advapi.ConvertSidToStringSidW(ctypes.c_void_p(psid), ctypes.byref(out)):
        raise _win_error()
    try:
        return str(out.value)
    finally:
        kernel.LocalFree(out)


def _token_sid() -> str:
    """The SID of the process token (never ``USERNAME``)."""
    advapi, kernel = _win_dll("advapi32"), _win_dll("kernel32")
    kernel.GetCurrentProcess.restype = ctypes.c_void_p
    token = ctypes.c_void_p()
    if not advapi.OpenProcessToken(ctypes.c_void_p(kernel.GetCurrentProcess()),
                                   0x0008, ctypes.byref(token)):  # TOKEN_QUERY
        raise _win_error()
    try:
        size = ctypes.c_uint32()
        advapi.GetTokenInformation(token, 1, None, 0, ctypes.byref(size))  # TokenUser
        buf = ctypes.create_string_buffer(size.value)
        if not advapi.GetTokenInformation(token, 1, buf, size, ctypes.byref(size)):
            raise _win_error()
        return _sid_string(ctypes.c_void_p.from_buffer(buf).value)
    finally:
        kernel.CloseHandle(token)


def _read_security_descriptor(handle: Optional[int], path) -> dict:
    """``{"owner": sid, "dacl": [{"sid", "type"}] | None}`` of the object open on
    ``handle`` (a file descriptor), or of the folder ``path`` when it is None."""
    import importlib

    advapi, kernel = _win_dll("advapi32"), _win_dll("kernel32")
    if handle is None:
        kernel.CreateFileW.restype = ctypes.c_void_p
        # READ_CONTROL, share all, OPEN_EXISTING, FILE_FLAG_BACKUP_SEMANTICS
        h = kernel.CreateFileW(str(path), 0x20000, 7, None, 3, 0x02000000, None)
        if h in (None, ctypes.c_void_p(-1).value):
            raise _win_error()
    else:
        msvcrt: Any = importlib.import_module("msvcrt")
        h = msvcrt.get_osfhandle(handle)
    owner, dacl, sd = ctypes.c_void_p(), ctypes.c_void_p(), ctypes.c_void_p()
    try:
        # SE_FILE_OBJECT, OWNER | DACL security information
        rc = advapi.GetSecurityInfo(ctypes.c_void_p(h), 1, 0x5, ctypes.byref(owner), None,
                                    ctypes.byref(dacl), None, ctypes.byref(sd))
        if rc != 0:
            raise OSError(f"GetSecurityInfo failed ({rc}) for {path}")
        try:
            return {"owner": _sid_string(owner.value),
                    "dacl": None if not dacl.value else _aces(advapi, dacl)}
        finally:
            kernel.LocalFree(sd)
    finally:
        if handle is None:
            kernel.CloseHandle(ctypes.c_void_p(h))


def _aces(advapi, dacl) -> list[dict]:
    count = ctypes.c_uint16.from_address(dacl.value + 4).value  # ACL.AceCount
    aces = []
    for i in range(count):
        ace = ctypes.c_void_p()
        if not advapi.GetAce(dacl, i, ctypes.byref(ace)):
            raise _win_error()
        # Any type but a plain deny counts as a grant (fail closed).
        address = ace.value or 0  # GetAce succeeded, so never null
        kind = "deny" if ctypes.c_uint8.from_address(address).value == 1 else "allow"
        aces.append({"sid": _sid_string(address + 8), "type": kind})
    return aces


def _check_windows(handle: Optional[int], path: Path) -> None:
    try:
        allowed = {_token_sid(), _SYSTEM_SID, _ADMINS_SID}
        desc = _read_security_descriptor(handle, path)
    except OSError as exc:
        raise KeystoreError(f"refusing {path}: cannot read its security descriptor: {exc}") from exc
    dacl = desc.get("dacl")
    if (desc.get("owner") not in allowed or dacl is None
            or any(a["type"] == "allow" and a["sid"] not in allowed for a in dacl)):
        raise KeystoreError(
            f"refusing {path}: its owner or DACL lets another account in. Fix it with icacls "
            "so only your account, SYSTEM and Administrators have access.")


# --------------------------------------------------------------------------
# protected roots (§4.12)
# --------------------------------------------------------------------------
def _protected_roots(rows: list[dict]) -> list[str]:
    roots = [os.environ.get("BRAIN_DELIVERABLES_DIR", "").strip()]
    for row in rows:
        vault = str(row.get("vault_path") or "")
        if vault:
            roots += [vault, str(Path(vault).parent / "brain-deliverables")]
        if row.get("target") != "host":
            roots.append(str(row.get("workspace_path") or ""))
    return [r for r in roots if r]


def _refuse_protected(folder: Path, *, strict: bool) -> None:
    try:
        rows = registry_rows()
    except (OSError, ValueError) as exc:
        if strict:
            raise KeystoreError(
                f"cannot check {folder} against the workspace registry: {exc}") from exc
        rows = []  # a corrupt registry must not stop an existing key from signing
    for root in _protected_roots(rows):
        if _vp.paths_overlap(root, folder):
            raise KeystoreError(
                f"refusing the key folder {folder}: it overlaps {root}, a vault, "
                "deliverables or VM-visible root. Move that root or $BRAIN_APP_DATA_DIR.")


# --------------------------------------------------------------------------
# read and create
# --------------------------------------------------------------------------
def read_key(kind: str) -> Optional[bytes]:
    """The validated file payload; ``None`` when no key file exists. Never repairs."""
    path = key_path(kind)
    try:
        os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise KeystoreError(f"cannot read the key file {path}: {exc}") from exc
    _refuse_protected(key_dir(), strict=False)
    flags = os.O_RDONLY
    for name in ("O_CLOEXEC", "O_NOFOLLOW", "O_NONBLOCK", "O_BINARY"):
        flags |= getattr(os, name, 0)
    try:
        if not _is_windows():
            _check_posix(os.stat(key_dir()), key_dir())
        fd = os.open(str(path), flags)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise KeystoreError(f"refusing {path}: not a regular file")
            if _is_windows():
                _check_windows(fd, path)
            else:
                _check_posix(st, path)
            data = os.read(fd, _MAX_KEY_BYTES)  # same handle as the check
        finally:
            os.close(fd)
    except OSError as exc:
        raise KeystoreError(f"cannot read the key file {path}: {exc}") from exc
    try:
        _material(kind, data)
    except Exception as exc:
        raise KeystoreError(
            f"the key file {path} is unusable ({exc}). Restore it from your offline copy; "
            "Brainiac never repairs or overwrites it.") from exc
    return data


def ensure_key_dir() -> Path:
    """Create the key folder if absent and pass the owner-only check. Never chmods
    an existing folder."""
    folder = key_dir()
    _refuse_protected(folder, strict=True)
    try:
        folder.parent.mkdir(parents=True, exist_ok=True)
        if _is_windows():
            # No mode=0o700 here: CPython 3.12.4+ then locks an elevated user out.
            folder.mkdir(exist_ok=True)
            grants = [f"*{sid}:(OI)(CI)F" for sid in (_token_sid(), _SYSTEM_SID, _ADMINS_SID)]
            _run_icacls(str(folder), "/inheritance:r", "/grant:r", *grants)
            _check_windows(None, folder)
        else:
            with contextlib.suppress(FileExistsError):
                os.mkdir(folder, 0o700)
            _check_posix(os.stat(folder), folder)
    except OSError as exc:
        raise KeystoreError(f"cannot prepare the key folder {folder}: {exc}") from exc
    return folder


def _publish(folder: Path, final: Path, payload: bytes) -> bool:
    """Stage, fsync, then publish without replace. False when another won."""
    staging = folder / (STAGING_PREFIX + secrets.token_hex(8))
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    for name in ("O_CLOEXEC", "O_NOFOLLOW", "O_BINARY"):
        flags |= getattr(os, name, 0)
    try:
        fd = os.open(str(staging), flags, 0o600)
        try:
            if _is_windows():
                _check_windows(fd, staging)  # before the first key byte
            else:
                _check_posix(os.fstat(fd), staging)
            view = payload
            while view:
                view = view[os.write(fd, view):]
            os.fsync(fd)
        finally:
            os.close(fd)
        try:
            if _is_windows():
                os.rename(staging, final)  # refuses an existing target
            else:
                os.link(staging, final)
        except FileExistsError:
            return False
        if not _is_windows():
            dir_fd = os.open(str(folder), os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        return True
    except OSError as exc:
        raise KeystoreError(
            f"cannot publish a key in {folder}: {exc}. The folder needs a file system "
            "with hard links (not FAT, exFAT or some network shares).") from exc
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(staging)


def create_key(kind: str, payload: bytes) -> tuple[bytes, bool]:
    """Publish ``payload`` exclusively; return the WINNER's re-read material."""
    try:
        _material(kind, payload)
    except Exception as exc:
        raise KeystoreError(f"refusing to write an invalid {kind} key to {key_dir()}: {exc}") from exc
    folder = ensure_key_dir()
    final = key_path(kind)
    created = False if os.path.lexists(final) else _publish(folder, final, payload)
    data = read_key(kind)
    if data is None:
        raise KeystoreError(f"the key file {final} vanished after publication")
    record_key_use(kind, source_label(kind))
    return _material(kind, data), created


# --------------------------------------------------------------------------
# small owner-only JSON files and locks
# --------------------------------------------------------------------------
@contextlib.contextmanager
def locked(path: Path) -> Generator[None, None, None]:
    """Exclusive cross-process lock on ``path``. Not re-entrant."""
    fd = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            import fcntl
        except ImportError:  # pragma: no cover - Windows
            import importlib

            msvcrt: Any = importlib.import_module("msvcrt")
            msvcrt.locking(fd, msvcrt.LK_LOCK, 1)  # raises after 10 s: fail closed
            try:
                yield
            finally:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def write_json(path: Path, data: dict) -> None:
    """Atomic owner-only JSON write (never used for a key file)."""
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    fd = os.open(str(tmp), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, sort_keys=True)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def read_json(path: Path) -> Optional[dict]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


# --------------------------------------------------------------------------
# legacy OS store: read only, for the one-time import
# --------------------------------------------------------------------------
_NO_STORE_HINT = ("If this account has no usable key store and never held a Brainiac key, "
                  "set BRAIN_NO_LEGACY_KEYSTORE=1 for that one command.")


def _no_legacy_store() -> bool:
    """The operator's word that there is no old store (never in managed mode)."""
    # The same test as config.is_managed, which this leaf cannot import (cycle).
    managed = os.environ.get("BRAIN_MANAGED", "").strip().lower() in ("1", "true", "yes", "on")
    return os.environ.get("BRAIN_NO_LEGACY_KEYSTORE") == "1" and not managed


def legacy_keychain(service: str, account: str) -> Optional[bytes]:
    """The macOS Keychain item as ``security -w`` prints it; None only when absent."""
    if sys.platform != "darwin" or _no_legacy_store():
        return None
    if not shutil.which("security"):  # a stripped PATH is not an empty Keychain
        raise KeystoreError(
            "cannot read the macOS Keychain: the `security` program is not on PATH. "
            "Add /usr/bin to PATH and retry.")
    try:
        out = subprocess.run(
            ["security", "find-generic-password", "-s", service, "-a", account, "-w"],
            capture_output=True, timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise KeystoreError(f"cannot read the macOS Keychain item {service}: {exc}") from exc
    if out.returncode == 44:  # errSecItemNotFound: the one answer that means "no key"
        return None
    if out.returncode != 0:
        raise KeystoreError(
            f"cannot read the macOS Keychain item {service} (security exit {out.returncode}). "
            "Unlock the Keychain or allow access, then retry. " + _NO_STORE_HINT)
    return out.stdout


def legacy_credential_manager(service: str, account: str) -> Optional[bytes]:
    """Windows Credential Manager through the optional ``keyring`` package."""
    if not sys.platform.startswith("win") or _no_legacy_store():
        return None
    try:
        # import_module, not `import`: keyring is a Windows-only extra, so a static
        # `import` needs a suppression that is unused wherever keyring is installed.
        keyring = importlib.import_module("keyring")
    except ImportError as exc:  # a Windows dependency: its absence hides the old key
        raise KeystoreError(
            "cannot read Credential Manager: the `keyring` package is missing. "
            "Run `pip install keyring`. " + _NO_STORE_HINT) from exc
    try:
        secret = keyring.get_password(service, account)
    except Exception as exc:  # an unreadable store is not an empty one
        raise KeystoreError(f"cannot read Credential Manager item {service}: {exc}") from exc
    return secret.encode("utf-8") if secret else None


# --------------------------------------------------------------------------
# legacy identity (§4.10)
# --------------------------------------------------------------------------
def legacy_identity(kind: str) -> dict:
    """The (service, account) the legacy OS store is addressed with right now."""
    prefix = LEGACY_PREFIX[kind]
    account = os.environ.get(prefix + "_ACCOUNT")
    return {
        "service": os.environ.get(prefix + "_SERVICE", LEGACY_SERVICE[kind]),
        "account": (account or os.environ.get("USER")
                    or os.environ.get("USERNAME") or "default"),
        "account_explicit": bool(account),
    }


def record_legacy_identity(kind: str, identity: dict) -> None:
    """Call under ``keys/.lock``, before the key file is published."""
    path = key_dir() / IDENTITY_NAME
    data = read_json(path) or {}
    data[kind] = identity
    write_json(path, data)


def identity_mismatch(kind: str) -> Optional[tuple[dict, dict]]:
    """``(recorded, current)`` when an explicit service/account differs from the
    imported pair. The ``$USER`` fallback is never compared."""
    path = key_dir() / IDENTITY_NAME
    if not os.path.lexists(path):
        return None
    data = read_json(path)
    if data is None:
        raise KeystoreError(f"{path} is unreadable; restore or remove it by hand")
    recorded = data.get(kind)
    if not recorded:
        return None
    current = legacy_identity(kind)
    differs = recorded.get("service") != current["service"] or (
        (current["account_explicit"] or recorded.get("account_explicit"))
        and not (current["account_explicit"] and current["account"] == recorded.get("account")))
    return (recorded, current) if differs else None


# --------------------------------------------------------------------------
# key-use records (§4.11) and doctor findings
# --------------------------------------------------------------------------
def _job_label() -> str:
    xpc = os.environ.get("XPC_SERVICE_NAME", "")  # "0" in an interactive macOS shell
    label = os.environ.get("BRAIN_JOB_LABEL") or ("" if xpc == "0" else xpc) or "interactive"
    return re.sub(r"[^A-Za-z0-9._-]", "_", label)[:120]


def record_key_use(kind: str, source: str) -> None:
    """Remember which source and key folder this job used. Best-effort: a failed
    record never fails the signing it describes."""
    try:
        folder = str(key_dir())
        seen = brainiac_home() / "keystore-seen"
        seen.mkdir(parents=True, exist_ok=True)
        label = _job_label()
        path = seen / f"{label}--{hashlib.sha256(folder.encode()).hexdigest()[:12]}.json"
        with locked(seen / ".lock"):
            data = read_json(path) or {}
            data.update(label=label, key_folder=folder)
            data.setdefault("keys", {})[kind] = {
                "source": source,
                "time": datetime.now(timezone.utc).isoformat(timespec="seconds")}
            write_json(path, data)
    except Exception:  # fail-open: the record is a diagnostic, not custody  # noqa: BLE001 — logs a warning and returns; the signing is not failed
        logger.warning("key-use record not written", exc_info=True)


def _record_findings() -> list[dict]:
    try:
        records = _records()
    except KeystoreError as exc:
        return [{"finding": "unusable-key-file", "kind": "record", "path": str(exc)}]
    found = []
    several = len({r["key_folder"] for r in records}) > 1
    for r in records:
        base = {"label": r.get("label"), "key_folder": r["key_folder"]}
        if several:
            found.append({"finding": "second-key-folder", **base})
        for kind, use in (r.get("keys") or {}).items():
            if not str(use.get("source", "")).startswith("file:"):
                found.append({"finding": "non-file-source", "kind": kind,
                              "source": use.get("source"), **base})
    return found


def _registry_findings() -> list[dict]:
    try:
        rows = registry_rows()
    except (OSError, ValueError):
        rows = []
    recorded = {r.get("vault_path") for r in rows if r.get("audit_log")}
    return [{"finding": "registry-row-without-audit-log", "vault": v}
            for v in sorted({str(r.get("vault_path")) for r in rows} - recorded)]


def record_findings() -> list[dict]:
    """The findings that need no key file read: key-use records and the registry."""
    return _record_findings() + _registry_findings()


def key_use_findings() -> list[dict]:
    """Every key-store doctor finding (ADR-0017 §4.1)."""
    found = _record_findings()
    for kind in FILE_NAMES:
        try:
            read_key(kind)
            mismatch = identity_mismatch(kind)
        except KeystoreError:
            found.append({"finding": "unusable-key-file", "kind": kind,
                          "path": str(key_path(kind))})
            continue
        if mismatch:
            found.append({"finding": "legacy-identity-mismatch", "kind": kind,
                          "recorded": mismatch[0], "current": mismatch[1]})
    return found + _registry_findings()
