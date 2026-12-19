"""Explicit, hash-pinned adapter downloads; never invoked by observation tools."""

import hashlib
import json
from pathlib import Path
import re
import tempfile
import time
import urllib.parse
import urllib.request
import warnings

from .adapter_provenance import SOURCE_NOTE, source_note


class ModsHTTPSOnly(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urllib.parse.urlsplit(newurl).scheme != "https":
            raise ValueError("Adapter downloads cannot redirect away from HTTPS")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _mods_download(url, deadline, limit):
    if urllib.parse.urlsplit(url).scheme != "https":
        raise ValueError("Adapter downloads require HTTPS")
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Adapter download budget expired")
    opener = urllib.request.build_opener(ModsHTTPSOnly())
    with opener.open(url, timeout=min(10, remaining)) as response:
        data = bytearray()
        while True:
            if time.monotonic() >= deadline:
                raise TimeoutError("Adapter download budget expired")
            chunk = response.read1(min(65536, limit + 1 - len(data)))
            if not chunk:
                return bytes(data)
            data.extend(chunk)
            if len(data) > limit:
                raise ValueError("Adapter download exceeds size limit")


# A manifest `file` entry: a plain .rpy name, or one folder level (the mods
# repository keeps one folder per game).  No ".", "\" or leading "/" in a
# segment, so "..", absolute and backslash paths never match.  Shared by
# fetch-mods (before downloading) and the local resolver (before installing).
ADAPTER_FILE_RE = re.compile(r"[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)?\.rpy")


def _mods_digest(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", value):
        raise ValueError("A full SHA-256 digest is required")
    return value.lower()


def validate_shim_api(mod, shim_path=None, *, warn_legacy=True):
    """Check an adapter's declared minimum against the source shim, without executing it."""
    if "provides_ending_events" in mod:
        # Documents the runtime _vnf_declare_ending_events() call;
        # it never silences inference by itself.
        if type(mod["provides_ending_events"]) is not bool:
            raise ValueError("provides_ending_events must be a boolean")
        if mod["provides_ending_events"] and (
                type(mod.get("requires_shim_api")) is not int or mod["requires_shim_api"] < 1):
            raise ValueError("provides_ending_events requires requires_shim_api >= 1")
    if "requires_shim_api" not in mod:
        if warn_legacy:
            warnings.warn(
                "Adapter {!r} has no requires_shim_api declaration; assuming API 1. "
                "Verify that it belongs to the intended shim/adapter snapshot before use.".format(
                    mod.get("file") or mod.get("source") or mod.get("target") or "unknown"),
                RuntimeWarning, stacklevel=2)
        return  # Compatibility warning, not an invented upper-version limit.
    required = mod["requires_shim_api"]
    if type(required) is not int or required < 0:
        raise ValueError("requires_shim_api must be a non-negative integer")
    if shim_path is None:
        from .lib import shim_source_path
        shim_path = shim_source_path()
    source = Path(shim_path).read_text(encoding="utf-8")
    declarations = re.findall(r"(?m)^[ \t]*_vnf_shim_api[ \t]*=(.*)$", source)
    if not declarations:
        supported = 0  # Shims predating the helper API.
    elif len(declarations) == 1 and re.fullmatch(r"[ \t]*[0-9]{1,9}[ \t]*(?:#.*)?", declarations[0]):
        supported = int(declarations[0].split("#", 1)[0].strip())
    else:
        raise ValueError("Source shim has an invalid _vnf_shim_api declaration")
    if required > supported:
        raise ValueError(
            f"Adapter requires shim API {required}, but source shim supports {supported}; "
            "update vnflight and its source shim together before installing this adapter")


MANIFEST_VERSION = 1


def check_manifest_version(manifest):
    """The one manifest-format rule, for downloaded and local manifests alike.

    A manifest of another version may list games or adapters differently;
    reading it as this version could take every installed adapter for
    obsolete, so it is refused before anything is derived from it.
    """
    if not isinstance(manifest, dict):
        raise ValueError("Malformed adapter manifest: not a JSON object")
    version = manifest.get("manifest_version")
    if version != MANIFEST_VERSION or isinstance(version, bool):
        raise ValueError(f"Unsupported adapter manifest_version {version!r}; "
                         f"this vnflight reads version {MANIFEST_VERSION}")


def fetch_mods_manifest(url, expected_sha256, destination, *, shim_path=None):
    """Fetch a complete verified snapshot into a new directory, without installing."""
    expected_sha256 = _mods_digest(expected_sha256)
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username is not None or parsed.password is not None:
        raise ValueError("Use an HTTPS manifest URL without embedded credentials")
    destination = Path(destination).absolute()
    if destination.exists():
        raise ValueError("Destination already exists; choose a new snapshot directory")
    deadline = time.monotonic() + 60
    raw = _mods_download(url, deadline, 1024 * 1024)
    if hashlib.sha256(raw).hexdigest() != expected_sha256:
        raise ValueError("Manifest SHA-256 mismatch; no adapters downloaded")
    manifest = json.loads(raw.decode("utf-8"))
    check_manifest_version(manifest)
    if not isinstance(manifest.get("games"), dict):
        raise ValueError("Malformed adapter manifest: no 'games' object")
    license_entry = manifest.get("license")
    if not isinstance(license_entry, dict) or license_entry.get("file") != "LICENSE":
        raise ValueError("Remote manifest must include a hash-pinned LICENSE")
    files = {"LICENSE": _mods_digest(license_entry.get("sha256"))}
    file_names = {"license": "LICENSE"}
    for entry in manifest["games"].values():
        if not isinstance(entry, dict) or not isinstance(entry.get("mods"), list):
            raise ValueError("Malformed adapter list")
        for mod in entry["mods"]:
            if not isinstance(mod, dict):
                raise ValueError("Malformed adapter entry")
            validate_shim_api(mod, shim_path)
            name, target = mod.get("file"), mod.get("target")
            # A plain name, or one folder level (the mods repository keeps
            # one folder per game).  The charset excludes ".", "\" and
            # leading "/", so "..", absolute and backslash paths never match.
            if not isinstance(name, str) or not ADAPTER_FILE_RE.fullmatch(name):
                raise ValueError(
                    "Adapter file must be a plain .rpy filename, optionally "
                    "inside one folder (folder/name.rpy)")
            if not isinstance(target, str) or not re.fullmatch(r"vnf_[A-Za-z0-9_-]+\.rpy", target):
                raise ValueError("Adapter target must be a plain vnf_*.rpy filename")
            digest = _mods_digest(mod.get("sha256"))
            previous_name = file_names.setdefault(name.casefold(), name)
            if previous_name != name:
                raise ValueError("Case-insensitive adapter file collision: " + name)
            if name in files and files[name] != digest:
                raise ValueError("Conflicting hashes for adapter " + name)
            files[name] = digest
    if len(files) > 128:
        raise ValueError("Too many adapters in manifest")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".vnflight-mods-", dir=destination.parent) as tmp:
        stage = Path(tmp) / "snapshot"
        stage.mkdir()
        total = len(raw)
        for name, digest in files.items():
            data = _mods_download(urllib.parse.urljoin(url, name), deadline, 4 * 1024 * 1024)
            total += len(data)
            if total > 32 * 1024 * 1024:
                raise ValueError("Adapter snapshot exceeds size limit")
            if hashlib.sha256(data).hexdigest() != digest:
                raise ValueError("Adapter SHA-256 mismatch: " + name)
            (stage / name).parent.mkdir(parents=True, exist_ok=True)
            (stage / name).write_bytes(data)
        (stage / "manifest.json").write_bytes(raw)
        (stage / SOURCE_NOTE).write_text(
            json.dumps(source_note(url, expected_sha256), indent=2) + '\n', encoding='utf-8')
        # Renaming a complete directory prevents exposing a partial snapshot.
        if destination.exists():
            raise ValueError("Destination appeared during download")
        stage.rename(destination)
    return destination / "manifest.json"
