"""
server_durability.py — primitivi di durabilità del Server Mode (W11-01/02/03/04/15).

Tre cose, tutte piccole e verificabili da sole:

  - **Scritture su disco durevoli**: file creati con `O_EXCL`, `fsync` del file e
    della directory, mai un `os.replace` senza che i byte siano su disco.
  - **Percorsi del journal relativi al brain**: un percorso salvato non può mai
    uscire dalla radice del brain di destinazione, nemmeno dopo un restore in
    un'altra directory o attraverso un symlink.
  - **Registro tombstone esterno** (`WADACHI_TOMBSTONE_LOG`, contratto §7.3):
    append-only, con un header che dà al registro un'identità, eventi con
    `event_id` stabile, `fsync` a ogni append e lettura **stretta** (una riga
    corrotta non viene mai saltata: chiude il gate). Vedi ADR 0002.
"""

from __future__ import annotations

import json
import os
import re
import stat
from pathlib import Path, PurePosixPath
from typing import Any

from wadachi.uid import uuid7

STAGING_DIRNAME = ".staging"
_TEMP_NAME_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.tmp$")

TOMBSTONE_FIELDS = ("uid", "namespace", "deleted_at", "reason_code", "actor_role")
"""Il tombstone minimo del §7.2: nessun contenuto, nessun hash del contenuto."""


class IntegrityError(RuntimeError):
    """Stato su disco non verificabile: il gate di integrità resta chiuso."""


class TombstoneLogError(IntegrityError):
    """Registro tombstone mancante, illeggibile, corrotto o non autorevole."""


# ── Scritture durevoli ────────────────────────────────────────

def fsync_dir(path: Path) -> None:
    fd = os.open(str(path), os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        n = os.write(fd, view)
        if n <= 0:
            raise OSError("scrittura incompleta")
        view = view[n:]


def write_new_file_durable(path: Path, data: bytes, *, mode: int = 0o600) -> None:
    """Crea `path` (mai sovrascrive: `O_EXCL`), scrive tutto e fa `fsync`."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(path), flags, mode)
    try:
        _write_all(fd, data)
        os.fsync(fd)
    finally:
        os.close(fd)


def sha256_file(path: Path) -> str | None:
    import hashlib

    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(path), flags)
    except FileNotFoundError:
        return None
    try:
        h = hashlib.sha256()
        while True:
            chunk = os.read(fd, 1 << 16)
            if not chunk:
                break
            h.update(chunk)
        return h.hexdigest()
    finally:
        os.close(fd)


# ── Percorsi confinati nel brain ──────────────────────────────

def resolve_inside(root: Path, rel: str) -> Path:
    """Risolve un percorso relativo salvato dentro `root`, oppure solleva IntegrityError.

    Rifiuta percorsi assoluti, `..`, backslash e qualunque antenato che,
    risolto, porti fuori dalla radice (symlink in uscita).
    """
    if not isinstance(rel, str) or not rel or "\\" in rel or "\x00" in rel:
        raise IntegrityError(f"percorso relativo non valido: {rel!r}")
    p = PurePosixPath(rel)
    if p.is_absolute() or any(part in ("..", "") for part in p.parts):
        raise IntegrityError(f"percorso fuori dal brain: {rel!r}")
    real_root = root.resolve()
    candidate = root.joinpath(*p.parts)
    real_parent = candidate.parent.resolve()
    if real_parent != real_root and real_root not in real_parent.parents:
        raise IntegrityError(f"percorso fuori dal brain dopo la risoluzione: {rel!r}")
    try:
        st = os.lstat(candidate)
    except FileNotFoundError:
        return candidate
    if stat.S_ISLNK(st.st_mode):
        raise IntegrityError(f"il percorso è un symlink: {rel!r}")
    return candidate


def staging_dir(brain_dir: Path) -> Path:
    d = brain_dir / STAGING_DIRNAME
    d.mkdir(mode=0o700, exist_ok=True)
    return d


def staging_temp(brain_dir: Path, temp_name: str) -> Path:
    if not _TEMP_NAME_RE.match(temp_name or ""):
        raise IntegrityError(f"nome temporaneo non valido: {temp_name!r}")
    return staging_dir(brain_dir) / temp_name


def is_staging_temp_name(name: str) -> bool:
    return bool(_TEMP_NAME_RE.match(name))


# ── Registro tombstone esterno (§7.3, ADR 0002) ───────────────

class TombstoneLog:
    """Registro append-only fuori dallo snapshot.

    Formato JSONL. Prima riga: `{"type": "header", "log_id": ..., "format": 1}`.
    Poi eventi `{"type": "tombstone", "event_id", uid, namespace, deleted_at,
    reason_code, actor_role}` oppure `{"type": "void", "event_id"}` (commit
    fallito senza crash dopo l'append).
    """

    FORMAT = 1

    def __init__(self, path: str | Path):
        self.path = Path(path)

    def exists(self) -> bool:
        return os.path.lexists(self.path)

    def create(self) -> str:
        """Crea il registro con l'header. Mai sopra un file esistente."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        log_id = f"tlog_{uuid7()}"
        header = {"type": "header", "log_id": log_id, "format": self.FORMAT}
        line = (json.dumps(header, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
        write_new_file_durable(self.path, line, mode=0o600)
        fsync_dir(self.path.parent)
        return log_id

    def read(self) -> tuple[str, list[dict[str, Any]]]:
        """Lettura stretta: (log_id, eventi). Ogni anomalia è TombstoneLogError.

        L'unica tolleranza: un'ultima riga **senza** newline finale e non
        parsabile è un append interrotto da un crash prima dell'`fsync`. Poiché
        il COMMIT segue sempre un append completato, quell'evento non è mai
        stato confermato e viene ignorato (il prossimo append riparte a capo).
        """
        try:
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(str(self.path), flags)
        except FileNotFoundError as exc:
            raise TombstoneLogError(f"registro tombstone mancante: {self.path}") from exc
        except OSError as exc:
            raise TombstoneLogError(f"registro tombstone illeggibile: {self.path}: {exc}") from exc
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise TombstoneLogError(f"registro tombstone non è un file regolare: {self.path}")
            chunks = []
            while True:
                chunk = os.read(fd, 1 << 16)
                if not chunk:
                    break
                chunks.append(chunk)
        except OSError as exc:
            raise TombstoneLogError(f"registro tombstone illeggibile: {self.path}: {exc}") from exc
        finally:
            os.close(fd)
        raw = b"".join(chunks)
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise TombstoneLogError("registro tombstone non è UTF-8 valido") from exc

        lines = text.split("\n")
        torn_tail = lines[-1] if lines and lines[-1] != "" else None
        complete = lines[:-1]
        if not complete:
            raise TombstoneLogError("registro tombstone senza header")

        log_id = ""
        events: list[dict[str, Any]] = []
        for i, line in enumerate(complete):
            if not line.strip():
                raise TombstoneLogError(f"riga vuota nel registro tombstone (riga {i + 1})")
            try:
                obj = json.loads(line)
            except json.JSONDecodeError as exc:
                raise TombstoneLogError(f"riga corrotta nel registro tombstone (riga {i + 1})") from exc
            if not isinstance(obj, dict):
                raise TombstoneLogError(f"riga non oggetto nel registro tombstone (riga {i + 1})")
            if i == 0:
                if obj.get("type") != "header" or not isinstance(obj.get("log_id"), str) or not obj["log_id"]:
                    raise TombstoneLogError("prima riga del registro tombstone non è un header valido")
                if obj.get("format") != self.FORMAT:
                    raise TombstoneLogError(f"formato registro tombstone non supportato: {obj.get('format')!r}")
                log_id = obj["log_id"]
                continue
            events.append(self._validate_event(obj, i + 1))

        if torn_tail is not None:
            try:
                json.loads(torn_tail)
            except json.JSONDecodeError:
                pass  # append interrotto prima dell'fsync: mai confermato
            else:
                # Riga completa ma senza newline: append scritto, fsync forse no.
                # Il commit non avviene senza un append riuscito, ma una riga
                # integra è comunque un evento: la applichiamo (fail verso la cancellazione).
                events.append(self._validate_event(json.loads(torn_tail), len(lines)))
        return log_id, events

    @staticmethod
    def _validate_event(obj: dict[str, Any], lineno: int) -> dict[str, Any]:
        kind = obj.get("type")
        eid = obj.get("event_id")
        if not isinstance(eid, str) or not eid:
            raise TombstoneLogError(f"event_id mancante nel registro tombstone (riga {lineno})")
        if kind == "void":
            return {"type": "void", "event_id": eid}
        if kind != "tombstone":
            raise TombstoneLogError(f"tipo di evento sconosciuto nel registro tombstone (riga {lineno})")
        for f in TOMBSTONE_FIELDS:
            if not isinstance(obj.get(f), str) or not obj[f]:
                raise TombstoneLogError(f"campo {f} mancante nel registro tombstone (riga {lineno})")
        extra = set(obj) - set(TOMBSTONE_FIELDS) - {"type", "event_id"}
        if extra:
            raise TombstoneLogError(f"campi non ammessi nel tombstone (riga {lineno}): {sorted(extra)}")
        return {"type": "tombstone", "event_id": eid, **{f: obj[f] for f in TOMBSTONE_FIELDS}}

    def append(self, event: dict[str, Any]) -> None:
        """Append durevole: `O_APPEND`, scrittura completa, `fsync`.

        Il registro DEVE già esistere (lo crea solo l'inizializzazione esplicita).
        """
        line = (json.dumps(event, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")
        flags = os.O_RDWR | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(self.path), flags)
        try:
            size = os.fstat(fd).st_size
            if size > 0 and os.pread(fd, 1, size - 1) != b"\n":
                line = b"\n" + line  # dopo un append interrotto si riparte a capo
            _write_all(fd, line)
            os.fsync(fd)
        finally:
            os.close(fd)

    def rewrite(self, log_id: str, events: list[dict[str, Any]]) -> None:
        """Riscrittura atomica (compattazione §7.4): temp + fsync + rename + fsync dir."""
        header = {"type": "header", "log_id": log_id, "format": self.FORMAT}
        body = [json.dumps(header, sort_keys=True, separators=(",", ":"))]
        body += [json.dumps(e, sort_keys=True, separators=(",", ":"), ensure_ascii=False) for e in events]
        data = ("\n".join(body) + "\n").encode("utf-8")
        tmp = self.path.with_name(f".{self.path.name}.{uuid7()}.tmp")
        write_new_file_durable(tmp, data, mode=0o600)
        try:
            os.replace(tmp, self.path)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        fsync_dir(self.path.parent)
