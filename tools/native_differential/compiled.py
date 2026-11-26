"""Reuse compiled owned sources within one gate, never saves or test results.

Each .rpyc is tied to its source bytes, relative name and SDK. Python bytecode
also requires the complete source set. Ren'Py still performs its native cache
validation. A cache miss or refusal merely falls back to normal compilation.
"""
import hashlib
import json
import os
from functools import lru_cache
from pathlib import Path
import shutil
import stat
import tempfile


ENVIRONMENT_KEY = "VNFLIGHT_COMPILED_FIXTURE_CACHE"


def digest(data):
    return hashlib.sha256(data).hexdigest()


def key(value):
    return digest(json.dumps(value, sort_keys=True, separators=(",", ":")).encode())


def plain(path):
    """Reject links/reparse points before reads or writes, including ancestors."""
    path = Path(os.path.abspath(path))
    for part in (path, *path.parents):
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise ValueError("Compiled fixture cache refuses linked paths")
    return path


def files(root):
    root = plain(root)
    for base, dirs, names in os.walk(root, followlinks=False):
        for name in dirs:
            plain(Path(base) / name)
        for name in names:
            path = plain(Path(base) / name)
            if path.is_file():
                yield path


@lru_cache(maxsize=6)
def engine_hash(config, stamps):
    # One SDK is reused for hundreds of cases. File metadata invalidates this
    # in-process hashing memo; compiled source inputs are always hashed afresh.
    hashes = []
    for path, *_ in stamps:
        value = hashlib.sha256()
        with plain(path).open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                value.update(chunk)
        hashes.append((path, value.hexdigest()))
    return key(dict(config=config, files=hashes))


def discard(directory, owner):
    """Drop only this gate's derived cache; refuse every linked descendant."""
    root, owner = plain(directory), plain(owner)
    if root != owner / "compiled-fixtures":
        raise ValueError("Compiled cache cleanup must stay in its gate directory")
    if not root.exists():
        return dict(removed=False, bytes=0)
    contents = list(files(root))
    size = sum(p.stat().st_size for p in contents)
    shutil.rmtree(root)
    return dict(removed=True, bytes=size)


class CompiledFixtures:
    def __init__(self, directory, engine):
        self.root = plain(directory)
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        executable = plain(engine["executable"])
        sdk = executable.parent
        # The cache is newly created for each gate. Also invalidate it if an
        # SDK/compiler is replaced during that gate.
        inputs = {executable}
        for directory in ("renpy", "lib"):
            inputs.update(files(sdk / directory))
        inputs.update(plain(p) for p in sdk.iterdir()
                      if p.is_file() and p.suffix.lower() in {".py", ".exe", ".dll", ".pyd", ".zip"})
        stamps = []
        for path in sorted(inputs):
            info = path.stat()
            stamps.append((str(path), info.st_size, info.st_mtime_ns, info.st_ctime_ns))
        self.engine = engine_hash(json.dumps(engine, sort_keys=True), tuple(stamps))

    def inputs(self, game):
        game = plain(game)
        return {p.relative_to(game).as_posix(): digest(p.read_bytes())
                for p in files(game) if p.suffix in {".rpy", ".rpym"}
                and p.relative_to(game).parts[0].lower() not in {"cache", "saves"}}

    def entries(self, sources):
        for name, sha in sources.items():
            yield name + "c", key(dict(engine=self.engine, source=name, sha256=sha))

    def _read(self, entry):
        if not isinstance(entry, str) or len(entry) != 64 or any(c not in "0123456789abcdef" for c in entry):
            return None
        path = plain(self.root / (entry + ".json"))
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
            sha = record["sha256"]
            if not isinstance(sha, str) or len(sha) != 64 or any(c not in "0123456789abcdef" for c in sha):
                return None
            data = plain(self.root / (sha + ".bin")).read_bytes()
            return data if digest(data) == sha else None
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def _write(self, destination, data):
        destination = plain(destination)
        destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(data)
        try:
            plain(destination)
            os.replace(temporary, destination)
        finally:
            if temporary.exists():
                temporary.unlink()

    def _store(self, entry, data):
        sha = digest(data)
        self._write(self.root / (sha + ".bin"), data)
        self._write(self.root / (entry + ".json"), json.dumps({"sha256": sha}).encode())

    def restore(self, game):
        game = plain(game)
        sources = self.inputs(game)
        hits = 0
        for name, entry in self.entries(sources):
            destination = plain(game / name)
            data = self._read(entry)
            if data is not None and not destination.exists():
                self._write(destination, data)
                hits += 1
        bytecode_key = key(dict(engine=self.engine, bytecode=sources))
        listing = self._read(bytecode_key)
        if listing is not None:
            for name, entry in json.loads(listing).items():
                # The only reusable runtime file is the engine's bytecode
                # cache, not screen analysis, persistent data or saves.
                if (Path(name).name != name or not name.startswith("bytecode")
                        or not name.endswith(".rpyb")):
                    continue
                data = self._read(entry)
                destination = plain(game / "cache" / name)
                if data is not None and not destination.exists():
                    self._write(destination, data)
                    hits += 1
        return dict(sources=sources, restored_files=hits)

    def capture(self, game, expected):
        game = plain(game)
        if self.inputs(game) != expected:
            return dict(stored_files=0, reason="sources_changed")
        stored = 0
        for name, entry in self.entries(expected):
            path = plain(game / name)
            if path.is_file():
                self._store(entry, path.read_bytes())
                stored += 1
        listing = {}
        cache = plain(game / "cache")
        if cache.is_dir():
            for path in files(cache):
                if path.parent == cache and path.name.startswith("bytecode") and path.suffix == ".rpyb":
                    data = path.read_bytes()
                    entry = key(dict(engine=self.engine, bytecode_file=path.name, sha=digest(data)))
                    self._store(entry, data)
                    listing[path.name] = entry
                    stored += 1
        self._store(key(dict(engine=self.engine, bytecode=expected)), json.dumps(listing).encode())
        return dict(stored_files=stored)
