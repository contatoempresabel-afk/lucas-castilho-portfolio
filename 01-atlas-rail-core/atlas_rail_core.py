#!/usr/bin/env python3
"""
ATLAS RAIL CORE
===============

Sistema ferroviário local, determinístico e auditável, implementado somente
com a biblioteca padrão do Python e SQLite.

Este arquivo também é a versão de arquivo único do sistema: ele pode ser
copiado sozinho para outro lugar e executado com ``python3 core.py --help``
(ou com o nome que receber ao ser copiado). O pacote ``atlas_rail`` apenas
reexporta o que está definido aqui, portanto não existem duas implementações
divergentes.

Modelo essencial
----------------
* Ocupação é um intervalo semiaberto ``[origem, destino)`` sobre os índices
  das estações. A-C e C-F não conflitam; B-E conflita com ambos.
* Um grupo ocupa assentos contíguos, na mesma fileira e no mesmo vagão,
  durante todo o percurso. A alocação operacional é first-fit ordenado por
  vagão, fileira e primeiro assento.
* O tempo é um relógio lógico de minutos inteiros, monotônico. Uma reserva
  HELD criada/promovida no minuto ``t`` expira no minuto ``t + 5``; uma
  confirmação no minuto ``t + 5`` já encontra a reserva expirada.
* Dinheiro é sempre inteiro em centavos. Reembolso de cancelamento de
  reserva confirmada: ``floor(total * 80 / 100)``.
* Cada comando tem ``command_id`` único. Repetição idêntica devolve o
  resultado original persistido sem novo efeito (verificada antes da
  validação temporal). Reuso do id com conteúdo diferente é conflito e não
  altera estado nem relógio.
* Toda mutação de um comando acontece numa única transação SQLite
  ``BEGIN IMMEDIATE``; restrições UNIQUE protegem comandos, reservas e
  pagamentos (um CHARGE e um REFUND por reserva, no máximo).
* Todo fato operacional relevante é gravado numa tabela de eventos
  ordenada, suficiente para reconstruir o estado num banco novo.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable, Optional

__all__ = [
    "AtlasRailCore",
    "AtlasError",
    "HOLD_MINUTES",
    "REFUND_PERCENT",
    "exact_optimize",
    "greedy_optimize",
    "run_scenario_t001",
    "T001_CONFIG",
    "T001_COMMANDS",
    "T001_EXTRA_STEPS",
    "main",
]

HOLD_MINUTES = 5
REFUND_PERCENT = 80

STATUSES = ("WAITING", "HELD", "CONFIRMED", "CANCELLED", "EXPIRED")
ACTIVE_STATUSES = ("HELD", "CONFIRMED")
TERMINAL_STATUSES = ("CANCELLED", "EXPIRED")
COMMAND_TYPES = ("RESERVE", "CONFIRM", "CANCEL", "ADVANCE")


class AtlasError(ValueError):
    """Erro de uso/configuração do ATLAS (subclasse de ValueError)."""


# --------------------------------------------------------------------------
# Utilidades de validação / serialização
# --------------------------------------------------------------------------

def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))


def _fingerprint(command: dict) -> str:
    return hashlib.sha256(_canonical_json(command).encode("utf-8")).hexdigest()


def _require_str(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise AtlasError(f"{field} deve ser uma string não vazia")
    return value


def normalize_wagons(wagons: Any) -> list[dict]:
    """Normaliza a configuração de vagões.

    Formas aceitas::

        [[4, 4], [2, 2]]                       # vagões 1, 2; fileiras
        [{"wagon": 1, "rows": [4, 4]}]
        [{"wagon_id": 7, "rows": [4, 4]}]

    Forma canônica: ``[{"wagon": int, "rows": [int, ...]}, ...]`` ordenada
    por número do vagão. Os assentos são numerados sequencialmente dentro
    de cada vagão, fileira após fileira (fileira 1: 1-4, fileira 2: 5-8
    numa configuração [4, 4]).
    """
    if not isinstance(wagons, (list, tuple)) or not wagons:
        raise AtlasError("wagons deve ser uma lista não vazia")
    normalized: list[dict] = []
    seen: set[int] = set()
    for position, wagon in enumerate(wagons, start=1):
        if isinstance(wagon, dict):
            number = wagon.get("wagon", wagon.get("wagon_id", position))
            rows = wagon.get("rows")
        else:
            number, rows = position, wagon
        if not _is_int(number) or number <= 0:
            raise AtlasError("número do vagão deve ser inteiro positivo")
        if number in seen:
            raise AtlasError(f"vagão duplicado: {number}")
        seen.add(number)
        if not isinstance(rows, (list, tuple)) or not rows:
            raise AtlasError("cada vagão deve ter ao menos uma fileira")
        clean_rows = []
        for seats in rows:
            if not _is_int(seats) or seats <= 0:
                raise AtlasError("assentos por fileira devem ser inteiros positivos")
            clean_rows.append(seats)
        normalized.append({"wagon": number, "rows": clean_rows})
    normalized.sort(key=lambda w: w["wagon"])
    return normalized


def seat_layout(wagons: list[dict]) -> list[dict]:
    """Expande vagões normalizados em fileiras com números de assento."""
    layout = []
    for wagon in wagons:
        next_seat = 1
        rows = []
        for row_number, count in enumerate(wagon["rows"], start=1):
            seats = list(range(next_seat, next_seat + count))
            next_seat += count
            rows.append({"row": row_number, "seats": seats})
        layout.append({"wagon": wagon["wagon"], "rows": rows})
    return layout


def candidate_blocks(wagons: list[dict], passengers: int) -> Iterable[dict]:
    """Blocos contíguos candidatos, na ordem operacional determinística:
    vagão, depois fileira, depois número inicial do assento."""
    for wagon in seat_layout(wagons):
        for row in wagon["rows"]:
            seats = row["seats"]
            for start in range(0, len(seats) - passengers + 1):
                yield {
                    "wagon": wagon["wagon"],
                    "row": row["row"],
                    "seats": seats[start:start + passengers],
                }


def intervals_overlap(a_start: int, a_end: int, b_start: int, b_end: int) -> bool:
    """Sobreposição de intervalos semiabertos [start, end)."""
    return a_start < b_end and b_start < a_end


# --------------------------------------------------------------------------
# Núcleo
# --------------------------------------------------------------------------

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS trains (
    train_id TEXT PRIMARY KEY,
    name     TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS trips (
    trip_id       TEXT PRIMARY KEY,
    train_id      TEXT REFERENCES trains(train_id),
    stations_json TEXT NOT NULL,
    fares_json    TEXT NOT NULL,
    wagons_json   TEXT NOT NULL,
    departure     TEXT
);
CREATE TABLE IF NOT EXISTS reservations (
    reservation_id             TEXT PRIMARY KEY,
    trip_id                    TEXT NOT NULL REFERENCES trips(trip_id),
    origin                     TEXT NOT NULL,
    destination                TEXT NOT NULL,
    origin_index               INTEGER NOT NULL,
    destination_index          INTEGER NOT NULL,
    passengers                 INTEGER NOT NULL CHECK (passengers > 0),
    price_per_passenger_cents  INTEGER NOT NULL CHECK (price_per_passenger_cents >= 0),
    total_price_cents          INTEGER NOT NULL CHECK (total_price_cents >= 0),
    status                     TEXT NOT NULL CHECK (status IN
        ('WAITING','HELD','CONFIRMED','CANCELLED','EXPIRED')),
    created_minute             INTEGER NOT NULL,
    expires_at_minute          INTEGER,
    arrival_seq                INTEGER NOT NULL UNIQUE,
    wagon                      INTEGER,
    row_number                 INTEGER,
    seats_json                 TEXT NOT NULL DEFAULT '[]',
    last_wagon                 INTEGER,
    last_row_number            INTEGER,
    last_seats_json            TEXT NOT NULL DEFAULT '[]',
    confirmed_minute           INTEGER,
    cancelled_minute           INTEGER,
    expired_minute              INTEGER,
    CHECK (origin_index < destination_index)
);
CREATE TABLE IF NOT EXISTS payments (
    payment_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    reservation_id TEXT NOT NULL REFERENCES reservations(reservation_id),
    kind          TEXT NOT NULL CHECK (kind IN ('CHARGE','REFUND')),
    amount_cents  INTEGER NOT NULL CHECK (amount_cents >= 0),
    minute        INTEGER NOT NULL,
    command_id    TEXT,
    UNIQUE (reservation_id, kind)
);
CREATE TABLE IF NOT EXISTS commands (
    command_id   TEXT PRIMARY KEY,
    fingerprint  TEXT NOT NULL,
    command_json TEXT NOT NULL,
    result_json  TEXT NOT NULL,
    minute       INTEGER NOT NULL,
    type         TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    seq            INTEGER PRIMARY KEY AUTOINCREMENT,
    minute         INTEGER NOT NULL,
    type           TEXT NOT NULL,
    reservation_id TEXT,
    command_id     TEXT,
    payload_json   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_res_trip_status
    ON reservations(trip_id, status, arrival_seq);
CREATE INDEX IF NOT EXISTS idx_res_expiry
    ON reservations(status, expires_at_minute);
CREATE INDEX IF NOT EXISTS idx_events_reservation
    ON events(reservation_id, seq);
INSERT OR IGNORE INTO meta(key, value) VALUES ('clock_minute', '0');
"""


class AtlasRailCore:
    """Núcleo operacional do ATLAS RAIL CORE sobre um banco SQLite.

    ``db_path`` pode ser um caminho de arquivo ou ``":memory:"``. Várias
    instâncias (inclusive em processos diferentes) podem apontar para o
    mesmo arquivo: cada comando roda em ``BEGIN IMMEDIATE``, de modo que a
    verificação de disponibilidade e a alocação são atômicas em relação a
    outros escritores.
    """

    def __init__(self, db_path: str | os.PathLike = ":memory:"):
        self.db_path = str(db_path)
        if self.db_path != ":memory:":
            parent = Path(self.db_path).expanduser().parent
            if str(parent):
                parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            self.db_path, timeout=30.0, isolation_level=None,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.execute("PRAGMA busy_timeout = 30000")
        if self.db_path != ":memory:":
            self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.executescript(_SCHEMA)

    # -- infraestrutura ----------------------------------------------------

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> "AtlasRailCore":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    @contextmanager
    def _write_tx(self):
        """Transação de escrita exclusiva (BEGIN IMMEDIATE).

        É esta transação — e não uma variável global — que garante, mesmo
        com escritores concorrentes em outros processos, que nenhum
        assento seja vendido duas vezes para trechos sobrepostos, nenhum
        grupo seja parcialmente reservado e nenhuma operação fique
        parcialmente persistida após uma falha: ou tudo commita, ou nada.
        """
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute("COMMIT")

    @contextmanager
    def _read_tx(self):
        with self._lock:
            self._conn.execute("BEGIN")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute("COMMIT")

    @staticmethod
    def _clock(conn: sqlite3.Connection) -> int:
        row = conn.execute(
            "SELECT value FROM meta WHERE key='clock_minute'").fetchone()
        return int(row["value"])

    @staticmethod
    def _set_clock(conn: sqlite3.Connection, minute: int) -> None:
        conn.execute("UPDATE meta SET value=? WHERE key='clock_minute'",
                     (str(minute),))

    @property
    def clock_minute(self) -> int:
        with self._read_tx() as conn:
            return self._clock(conn)

    @staticmethod
    def _emit(conn, minute, type_, reservation_id, command_id, payload) -> int:
        cur = conn.execute(
            "INSERT INTO events(minute, type, reservation_id, command_id,"
            " payload_json) VALUES (?,?,?,?,?)",
            (minute, type_, reservation_id, command_id,
             _canonical_json(payload)),
        )
        return int(cur.lastrowid)

    # -- configuração: trens e viagens -------------------------------------

    @staticmethod
    def _train_dict(row) -> dict:
        return {"train_id": row["train_id"], "name": row["name"]}

    @staticmethod
    def _trip_dict(row) -> dict:
        wagons = json.loads(row["wagons_json"])
        return {
            "trip_id": row["trip_id"],
            "train_id": row["train_id"],
            "stations": json.loads(row["stations_json"]),
            "segment_fares_cents": json.loads(row["fares_json"]),
            "wagons": wagons,
            "layout": seat_layout(wagons),
            "departure": row["departure"],
        }

    def create_train(self, train_id: str, name: Optional[str] = None) -> dict:
        train_id = _require_str(train_id, "train_id")
        name = name if name is not None else train_id
        if not isinstance(name, str):
            raise AtlasError("name deve ser string")
        with self._write_tx() as conn:
            row = conn.execute("SELECT * FROM trains WHERE train_id=?",
                               (train_id,)).fetchone()
            if row is not None:
                if row["name"] != name:
                    raise AtlasError(
                        f"trem {train_id} já existe com outro nome")
                return self._train_dict(row)
            conn.execute("INSERT INTO trains(train_id, name) VALUES (?,?)",
                         (train_id, name))
            self._emit(conn, self._clock(conn), "TRAIN_CREATED", None, None,
                       {"train_id": train_id, "name": name})
            return {"train_id": train_id, "name": name}

    def create_trip(self, trip_id: str, stations: list[str],
                    segment_fares_cents: list[int], wagons: Any,
                    train_id: Optional[str] = None,
                    departure: Optional[str] = None) -> dict:
        trip_id = _require_str(trip_id, "trip_id")
        if (not isinstance(stations, (list, tuple)) or len(stations) < 2
                or any(not isinstance(s, str) or not s for s in stations)):
            raise AtlasError("stations deve ser lista de >=2 strings não vazias")
        stations = list(stations)
        if len(set(stations)) != len(stations):
            raise AtlasError("stations não pode repetir estações")
        if (not isinstance(segment_fares_cents, (list, tuple))
                or len(segment_fares_cents) != len(stations) - 1
                or any(not _is_int(f) or f < 0 for f in segment_fares_cents)):
            raise AtlasError(
                "segment_fares_cents deve ter len(stations)-1 inteiros >= 0"
                " (centavos)")
        fares = list(segment_fares_cents)
        wagons_norm = normalize_wagons(wagons)
        if train_id is not None:
            _require_str(train_id, "train_id")
        if departure is not None and not isinstance(departure, str):
            raise AtlasError("departure deve ser string ou None")
        with self._write_tx() as conn:
            if train_id is not None:
                exists = conn.execute(
                    "SELECT 1 FROM trains WHERE train_id=?",
                    (train_id,)).fetchone()
                if exists is None:
                    raise AtlasError(f"trem desconhecido: {train_id}")
            row = conn.execute("SELECT * FROM trips WHERE trip_id=?",
                               (trip_id,)).fetchone()
            if row is not None:
                current = self._trip_dict(row)
                same = (
                    current["train_id"] == train_id
                    and current["stations"] == stations
                    and current["segment_fares_cents"] == fares
                    and current["wagons"] == wagons_norm
                    and current["departure"] == departure
                )
                if not same:
                    raise AtlasError(
                        f"viagem {trip_id} já existe com outra configuração")
                return current
            conn.execute(
                "INSERT INTO trips(trip_id, train_id, stations_json,"
                " fares_json, wagons_json, departure) VALUES (?,?,?,?,?,?)",
                (trip_id, train_id, _canonical_json(stations),
                 _canonical_json(fares), _canonical_json(wagons_norm),
                 departure),
            )
            self._emit(conn, self._clock(conn), "TRIP_CREATED", None, None, {
                "trip_id": trip_id, "train_id": train_id,
                "stations": stations, "segment_fares_cents": fares,
                "wagons": wagons_norm, "departure": departure,
            })
            row = conn.execute("SELECT * FROM trips WHERE trip_id=?",
                               (trip_id,)).fetchone()
            return self._trip_dict(row)

    def get_trip(self, trip_id: str) -> Optional[dict]:
        with self._read_tx() as conn:
            row = conn.execute("SELECT * FROM trips WHERE trip_id=?",
                               (trip_id,)).fetchone()
            return self._trip_dict(row) if row else None

    # -- reservas: leitura e alocação --------------------------------------

    @staticmethod
    def _reservation_dict(row) -> dict:
        return {
            "reservation_id": row["reservation_id"],
            "trip_id": row["trip_id"],
            "origin": row["origin"],
            "destination": row["destination"],
            "origin_index": row["origin_index"],
            "destination_index": row["destination_index"],
            "passengers": row["passengers"],
            "price_per_passenger_cents": row["price_per_passenger_cents"],
            "total_price_cents": row["total_price_cents"],
            "status": row["status"],
            "created_minute": row["created_minute"],
            "expires_at_minute": row["expires_at_minute"],
            "arrival_seq": row["arrival_seq"],
            "wagon": row["wagon"],
            "row": row["row_number"],
            "seats": json.loads(row["seats_json"]),
            "last_wagon": row["last_wagon"],
            "last_row": row["last_row_number"],
            "last_seats": json.loads(row["last_seats_json"]),
            "confirmed_minute": row["confirmed_minute"],
            "cancelled_minute": row["cancelled_minute"],
            "expired_minute": row["expired_minute"],
        }

    def _fetch_reservation(self, conn, reservation_id) -> Optional[dict]:
        row = conn.execute(
            "SELECT * FROM reservations WHERE reservation_id=?",
            (reservation_id,)).fetchone()
        return self._reservation_dict(row) if row else None

    def get_reservation(self, reservation_id: str) -> Optional[dict]:
        with self._read_tx() as conn:
            return self._fetch_reservation(conn, reservation_id)

    def _find_block(self, conn, trip: dict, origin_index: int,
                    destination_index: int, passengers: int) -> Optional[dict]:
        """Primeiro bloco válido (vagão, fileira, assento inicial) ou None.

        Um bloco é válido se nenhum ocupante ativo (HELD/CONFIRMED) da
        mesma viagem, no mesmo vagão, com intervalo sobreposto, usa algum
        dos assentos do bloco.
        """
        rows = conn.execute(
            "SELECT wagon, seats_json, origin_index, destination_index"
            " FROM reservations WHERE trip_id=? AND status IN ('HELD','CONFIRMED')",
            (trip["trip_id"],)).fetchall()
        occupied = []
        for row in rows:
            if intervals_overlap(origin_index, destination_index,
                                 row["origin_index"], row["destination_index"]):
                occupied.append((row["wagon"], set(json.loads(row["seats_json"]))))
        for block in candidate_blocks(trip["wagons"], passengers):
            block_seats = set(block["seats"])
            if any(wagon == block["wagon"] and block_seats & seats
                   for wagon, seats in occupied):
                continue
            return block
        return None

    def _expire_due(self, conn, minute: int, command_id) -> list[str]:
        """Expira TODAS as reservas HELD com prazo <= minute.

        Quem chama só promove a lista de espera depois que todas as
        expirações simultâneas foram liberadas.
        """
        rows = conn.execute(
            "SELECT reservation_id FROM reservations"
            " WHERE status='HELD' AND expires_at_minute <= ?"
            " ORDER BY expires_at_minute, arrival_seq", (minute,)).fetchall()
        expired = []
        for row in rows:
            rid = row["reservation_id"]
            conn.execute(
                "UPDATE reservations SET status='EXPIRED',"
                " expires_at_minute=NULL, wagon=NULL, row_number=NULL,"
                " seats_json='[]', expired_minute=?"
                " WHERE reservation_id=?", (minute, rid))
            self._emit(conn, minute, "RESERVATION_EXPIRED", rid, command_id,
                       {"reservation_id": rid, "expired_minute": minute})
            expired.append(rid)
        return expired

    def _promote_waitlist(self, conn, minute: int, command_id,
                          trip_id: Optional[str] = None) -> list[dict]:
        """Uma rodada de promoção.

        Examina as solicitações WAITING na ordem de chegada; cada uma que
        couber nos assentos livres é promovida imediatamente (nova reserva
        temporária de 5 minutos a partir da promoção). Uma solicitação que
        não couber permanece esperando e NÃO bloqueia as seguintes.
        Promover só consome assentos, logo uma passagem basta.
        """
        if trip_id is not None:
            trip_ids = [trip_id]
        else:
            trip_ids = [r["trip_id"] for r in conn.execute(
                "SELECT trip_id FROM trips ORDER BY trip_id").fetchall()]
        promotions = []
        for tid in trip_ids:
            trip_row = conn.execute("SELECT * FROM trips WHERE trip_id=?",
                                    (tid,)).fetchone()
            if trip_row is None:
                continue
            trip = self._trip_dict(trip_row)
            waiting = conn.execute(
                "SELECT * FROM reservations WHERE trip_id=? AND status='WAITING'"
                " ORDER BY arrival_seq", (tid,)).fetchall()
            for row in waiting:
                block = self._find_block(
                    conn, trip, row["origin_index"], row["destination_index"],
                    row["passengers"])
                if block is None:
                    continue
                expires = minute + HOLD_MINUTES
                conn.execute(
                    "UPDATE reservations SET status='HELD',"
                    " expires_at_minute=?, wagon=?, row_number=?,"
                    " seats_json=?, last_wagon=?, last_row_number=?,"
                    " last_seats_json=? WHERE reservation_id=?",
                    (expires, block["wagon"], block["row"],
                     _canonical_json(block["seats"]), block["wagon"],
                     block["row"], _canonical_json(block["seats"]),
                     row["reservation_id"]))
                self._emit(conn, minute, "RESERVATION_PROMOTED",
                           row["reservation_id"], command_id, {
                               "reservation_id": row["reservation_id"],
                               "trip_id": tid, "wagon": block["wagon"],
                               "row": block["row"], "seats": block["seats"],
                               "expires_at_minute": expires,
                           })
                promotions.append({
                    "reservation_id": row["reservation_id"], "trip_id": tid,
                    "wagon": block["wagon"], "row": block["row"],
                    "seats": block["seats"], "expires_at_minute": expires,
                })
        return promotions

    # -- processamento de comandos ------------------------------------------

    @staticmethod
    def _normalize_command(command: Any) -> dict:
        if not isinstance(command, dict):
            raise AtlasError("comando deve ser um objeto/dict")
        command_id = command.get("command_id")
        minute = command.get("minute")
        type_ = command.get("type")
        if not isinstance(command_id, str) or not command_id:
            raise AtlasError("command_id deve ser string não vazia")
        if not _is_int(minute) or minute < 0:
            raise AtlasError("minute deve ser inteiro >= 0")
        if not isinstance(type_, str) or not type_:
            raise AtlasError("type deve ser string não vazia")
        normalized = dict(command)
        normalized["type"] = type_.upper()
        return normalized

    def process_command(self, command: dict) -> dict:
        """Processa um comando de negócio de forma idempotente e atômica.

        Ordem garantida para um comando novo:
        1. duplicidade/conflito de ``command_id`` (antes de tudo);
        2. rejeição se ``minute`` < relógio atual;
        3. avanço do relógio, expiração de todas as vencidas, promoção da
           lista de espera;
        4. o comando em si;
        5. nova promoção se o comando liberou recursos.

        Rejeições de negócio são resultados persistidos (status REJECTED),
        não exceções. Envelope malformado (sem command_id/minute/type
        válidos) levanta :class:`AtlasError`, pois não há como persistir
        idempotência sem identificador.
        """
        cmd = self._normalize_command(command)
        fingerprint = _fingerprint(cmd)
        with self._write_tx() as conn:
            existing = conn.execute(
                "SELECT fingerprint, result_json FROM commands"
                " WHERE command_id=?", (cmd["command_id"],)).fetchone()
            if existing is not None:
                if existing["fingerprint"] == fingerprint:
                    # Repetição idêntica: resultado original, zero efeito,
                    # mesmo que o relógio já tenha avançado.
                    return json.loads(existing["result_json"])
                # Mesmo id, conteúdo diferente: conflito, zero efeito.
                return {
                    "command_id": cmd["command_id"], "type": cmd["type"],
                    "minute": cmd["minute"], "status": "REJECTED",
                    "outcome": "CONFLICT", "reason": "COMMAND_ID_CONFLICT",
                    "reservation_id": cmd.get("reservation_id"),
                    "trip_id": cmd.get("trip_id"),
                    "clock_minute": self._clock(conn),
                    "expirations": [], "promotions": [],
                    "charge_cents": 0, "refund_cents": 0,
                }

            clock = self._clock(conn)
            minute = cmd["minute"]
            if minute < clock:
                result = {
                    "command_id": cmd["command_id"], "type": cmd["type"],
                    "minute": minute, "status": "REJECTED",
                    "outcome": "REJECTED", "reason": "CLOCK_REGRESSION",
                    "reservation_id": cmd.get("reservation_id"),
                    "trip_id": cmd.get("trip_id"),
                    "clock_minute": clock,
                    "expirations": [], "promotions": [],
                    "charge_cents": 0, "refund_cents": 0,
                    "net_revenue_cents": self._financial(conn)["net_revenue_cents"],
                }
                self._record_command(conn, cmd, fingerprint, result,
                                     event_minute=clock)
                return result

            expirations: list[str] = []
            promotions: list[dict] = []
            if minute > clock:
                self._set_clock(conn, minute)
                self._emit(conn, minute, "CLOCK_ADVANCED", None,
                           cmd["command_id"],
                           {"from_minute": clock, "to_minute": minute})
            expirations = self._expire_due(conn, minute, cmd["command_id"])
            if expirations:
                promotions.extend(self._promote_waitlist(
                    conn, minute, cmd["command_id"]))

            result = {
                "command_id": cmd["command_id"], "type": cmd["type"],
                "minute": minute, "status": "ACCEPTED", "outcome": None,
                "reason": None,
                "reservation_id": cmd.get("reservation_id"),
                "trip_id": cmd.get("trip_id"),
                "clock_minute": minute,
                "expirations": expirations, "promotions": promotions,
                "charge_cents": 0, "refund_cents": 0,
            }
            handler = {
                "RESERVE": self._do_reserve,
                "CONFIRM": self._do_confirm,
                "CANCEL": self._do_cancel,
                "ADVANCE": self._do_advance,
            }.get(cmd["type"])
            if handler is None:
                result.update(status="REJECTED", outcome="REJECTED",
                              reason="UNKNOWN_COMMAND_TYPE")
            else:
                handler(conn, cmd, result)

            result["net_revenue_cents"] = \
                self._financial(conn)["net_revenue_cents"]
            self._record_command(conn, cmd, fingerprint, result,
                                 event_minute=minute)
            return result

    def _record_command(self, conn, cmd, fingerprint, result, event_minute):
        conn.execute(
            "INSERT INTO commands(command_id, fingerprint, command_json,"
            " result_json, minute, type) VALUES (?,?,?,?,?,?)",
            (cmd["command_id"], fingerprint, _canonical_json(cmd),
             _canonical_json(result), cmd["minute"], cmd["type"]))
        self._emit(conn, event_minute, "COMMAND_RECORDED",
                   cmd.get("reservation_id")
                   if isinstance(cmd.get("reservation_id"), str) else None,
                   cmd["command_id"],
                   {"command": cmd, "fingerprint": fingerprint,
                    "result": result})

    @staticmethod
    def _reject(result: dict, reason: str, **extra) -> None:
        result.update(status="REJECTED", outcome="REJECTED", reason=reason)
        result.update(extra)

    def _do_advance(self, conn, cmd, result) -> None:
        result["outcome"] = "ADVANCED"

    def _do_reserve(self, conn, cmd, result) -> None:
        minute = cmd["minute"]
        rid = cmd.get("reservation_id")
        trip_id = cmd.get("trip_id")
        origin, destination = cmd.get("origin"), cmd.get("destination")
        passengers = cmd.get("passengers")

        def reject(reason, **extra):
            self._reject(result, reason, **extra)
            self._emit(conn, minute, "RESERVATION_REQUEST_REJECTED",
                       rid if isinstance(rid, str) else None,
                       cmd["command_id"],
                       {"command": cmd, "reason": reason})

        if not isinstance(rid, str) or not rid:
            return reject("INVALID_RESERVATION_ID")
        if not isinstance(trip_id, str) or not trip_id:
            return reject("INVALID_TRIP_ID")
        if not _is_int(passengers) or passengers <= 0:
            return reject("INVALID_PASSENGER_COUNT")
        if self._fetch_reservation(conn, rid) is not None:
            # Id de reserva nunca é reutilizável, nem após expirar/cancelar.
            return reject("RESERVATION_ID_REUSED")
        trip_row = conn.execute("SELECT * FROM trips WHERE trip_id=?",
                                (trip_id,)).fetchone()
        if trip_row is None:
            return reject("UNKNOWN_TRIP")
        trip = self._trip_dict(trip_row)
        stations = trip["stations"]
        if origin not in stations or destination not in stations:
            return reject("UNKNOWN_STATION")
        origin_index = stations.index(origin)
        destination_index = stations.index(destination)
        if origin_index >= destination_index:
            return reject("INVALID_ROUTE")
        max_row = max(row for wagon in trip["wagons"] for row in wagon["rows"])
        if passengers > max_row:
            # Grupo maior que a maior fileira: rejeitado, nunca espera.
            return reject("GROUP_LARGER_THAN_LARGEST_ROW",
                          largest_row_seats=max_row)

        price_per_passenger = sum(
            trip["segment_fares_cents"][origin_index:destination_index])
        total = price_per_passenger * passengers
        arrival_seq = conn.execute(
            "SELECT COALESCE(MAX(arrival_seq), 0) + 1 AS n"
            " FROM reservations").fetchone()["n"]
        conn.execute(
            "INSERT INTO reservations(reservation_id, trip_id, origin,"
            " destination, origin_index, destination_index, passengers,"
            " price_per_passenger_cents, total_price_cents, status,"
            " created_minute, expires_at_minute, arrival_seq, wagon,"
            " row_number, seats_json, last_wagon, last_row_number,"
            " last_seats_json, confirmed_minute, cancelled_minute,"
            " expired_minute)"
            " VALUES (?,?,?,?,?,?,?,?,?,'WAITING',?,NULL,?,NULL,NULL,'[]',"
            " NULL,NULL,'[]',NULL,NULL,NULL)",
            (rid, trip_id, origin, destination, origin_index,
             destination_index, passengers, price_per_passenger, total,
             minute, arrival_seq))
        self._emit(conn, minute, "RESERVATION_REQUESTED", rid,
                   cmd["command_id"], {
                       "reservation_id": rid, "trip_id": trip_id,
                       "origin": origin, "destination": destination,
                       "origin_index": origin_index,
                       "destination_index": destination_index,
                       "passengers": passengers,
                       "price_per_passenger_cents": price_per_passenger,
                       "total_price_cents": total,
                       "created_minute": minute,
                       "arrival_seq": arrival_seq,
                   })
        result.update(
            price_per_passenger_cents=price_per_passenger,
            total_price_cents=total)
        block = self._find_block(conn, trip, origin_index, destination_index,
                                 passengers)
        if block is None:
            self._emit(conn, minute, "RESERVATION_WAITING", rid,
                       cmd["command_id"],
                       {"reservation_id": rid, "trip_id": trip_id})
            result.update(outcome="WAITING", wagon=None, row=None, seats=[],
                          expires_at_minute=None)
            return
        expires = minute + HOLD_MINUTES
        conn.execute(
            "UPDATE reservations SET status='HELD', expires_at_minute=?,"
            " wagon=?, row_number=?, seats_json=?, last_wagon=?,"
            " last_row_number=?, last_seats_json=?"
            " WHERE reservation_id=?",
            (expires, block["wagon"], block["row"],
             _canonical_json(block["seats"]), block["wagon"], block["row"],
             _canonical_json(block["seats"]), rid))
        self._emit(conn, minute, "RESERVATION_HELD", rid, cmd["command_id"], {
            "reservation_id": rid, "trip_id": trip_id,
            "wagon": block["wagon"], "row": block["row"],
            "seats": block["seats"], "expires_at_minute": expires,
        })
        result.update(outcome="HELD", wagon=block["wagon"], row=block["row"],
                      seats=block["seats"], expires_at_minute=expires)

    def _do_confirm(self, conn, cmd, result) -> None:
        minute = cmd["minute"]
        rid = cmd.get("reservation_id")
        reservation = (self._fetch_reservation(conn, rid)
                       if isinstance(rid, str) else None)
        if reservation is None:
            return self._reject(result, "UNKNOWN_RESERVATION")
        result["trip_id"] = reservation["trip_id"]
        if reservation["status"] != "HELD":
            return self._reject(
                result, f"RESERVATION_NOT_HELD:{reservation['status']}",
                reservation_status=reservation["status"])
        conn.execute(
            "UPDATE reservations SET status='CONFIRMED',"
            " expires_at_minute=NULL, confirmed_minute=?"
            " WHERE reservation_id=?", (minute, rid))
        self._emit(conn, minute, "RESERVATION_CONFIRMED", rid,
                   cmd["command_id"],
                   {"reservation_id": rid, "confirmed_minute": minute})
        amount = reservation["total_price_cents"]
        cur = conn.execute(
            "INSERT INTO payments(reservation_id, kind, amount_cents,"
            " minute, command_id) VALUES (?,'CHARGE',?,?,?)",
            (rid, amount, minute, cmd["command_id"]))
        self._emit(conn, minute, "CHARGE", rid, cmd["command_id"], {
            "payment_id": int(cur.lastrowid), "reservation_id": rid,
            "kind": "CHARGE", "amount_cents": amount, "minute": minute,
            "command_id": cmd["command_id"],
        })
        result.update(outcome="CONFIRMED", charge_cents=amount,
                      wagon=reservation["wagon"], row=reservation["row"],
                      seats=reservation["seats"],
                      total_price_cents=amount)

    def _do_cancel(self, conn, cmd, result) -> None:
        minute = cmd["minute"]
        rid = cmd.get("reservation_id")
        reservation = (self._fetch_reservation(conn, rid)
                       if isinstance(rid, str) else None)
        if reservation is None:
            return self._reject(result, "UNKNOWN_RESERVATION")
        result["trip_id"] = reservation["trip_id"]
        if reservation["status"] in TERMINAL_STATUSES:
            return self._reject(
                result, f"ALREADY_TERMINAL:{reservation['status']}",
                reservation_status=reservation["status"])
        from_status = reservation["status"]
        conn.execute(
            "UPDATE reservations SET status='CANCELLED',"
            " expires_at_minute=NULL, wagon=NULL, row_number=NULL,"
            " seats_json='[]', cancelled_minute=?"
            " WHERE reservation_id=?", (minute, rid))
        self._emit(conn, minute, "RESERVATION_CANCELLED", rid,
                   cmd["command_id"], {
                       "reservation_id": rid, "from_status": from_status,
                       "cancelled_minute": minute,
                   })
        refund = 0
        if from_status == "CONFIRMED":
            # floor(total * 80 / 100), só aritmética inteira.
            refund = (reservation["total_price_cents"] * REFUND_PERCENT) // 100
            cur = conn.execute(
                "INSERT INTO payments(reservation_id, kind, amount_cents,"
                " minute, command_id) VALUES (?,'REFUND',?,?,?)",
                (rid, refund, minute, cmd["command_id"]))
            self._emit(conn, minute, "REFUND", rid, cmd["command_id"], {
                "payment_id": int(cur.lastrowid), "reservation_id": rid,
                "kind": "REFUND", "amount_cents": refund, "minute": minute,
                "command_id": cmd["command_id"],
            })
        result.update(outcome="CANCELLED", refund_cents=refund,
                      from_status=from_status,
                      total_price_cents=reservation["total_price_cents"])
        # O cancelamento pode ter liberado assentos: nova rodada de promoção.
        result["promotions"] = result["promotions"] + self._promote_waitlist(
            conn, minute, cmd["command_id"], trip_id=reservation["trip_id"])

    # -- atalhos programáticos ----------------------------------------------

    def reserve(self, command_id, minute, reservation_id, trip_id, origin,
                destination, passengers) -> dict:
        return self.process_command({
            "command_id": command_id, "minute": minute, "type": "RESERVE",
            "reservation_id": reservation_id, "trip_id": trip_id,
            "origin": origin, "destination": destination,
            "passengers": passengers,
        })

    def confirm(self, command_id, minute, reservation_id) -> dict:
        return self.process_command({
            "command_id": command_id, "minute": minute, "type": "CONFIRM",
            "reservation_id": reservation_id,
        })

    def cancel(self, command_id, minute, reservation_id) -> dict:
        return self.process_command({
            "command_id": command_id, "minute": minute, "type": "CANCEL",
            "reservation_id": reservation_id,
        })

    def advance(self, command_id, minute) -> dict:
        return self.process_command({
            "command_id": command_id, "minute": minute, "type": "ADVANCE",
        })

    # -- finanças, snapshot, ocupação ----------------------------------------

    def _financial(self, conn) -> dict:
        def total(sql, params=()):
            row = conn.execute(sql, params).fetchone()
            return int(row[0] or 0)

        charges = total("SELECT SUM(amount_cents) FROM payments"
                        " WHERE kind='CHARGE'")
        refunds = total("SELECT SUM(amount_cents) FROM payments"
                        " WHERE kind='REFUND'")
        # Taxa de cancelamento = cobrança - reembolso das confirmadas que
        # foram canceladas (inclui a diferença de arredondamento p/ baixo).
        fees = total(
            "SELECT SUM(c.amount_cents - r.amount_cents)"
            " FROM payments c JOIN payments r"
            "   ON r.reservation_id = c.reservation_id AND r.kind='REFUND'"
            " WHERE c.kind='CHARGE'")
        active_confirmed = total(
            "SELECT SUM(total_price_cents) FROM reservations"
            " WHERE status='CONFIRMED'")
        held_value = total(
            "SELECT SUM(total_price_cents) FROM reservations"
            " WHERE status='HELD'")
        waiting_value = total(
            "SELECT SUM(total_price_cents) FROM reservations"
            " WHERE status='WAITING'")
        waiting_passengers = total(
            "SELECT SUM(passengers) FROM reservations WHERE status='WAITING'")
        expired_value = total(
            "SELECT SUM(total_price_cents) FROM reservations"
            " WHERE status='EXPIRED'")
        counts = {status: 0 for status in STATUSES}
        for row in conn.execute(
                "SELECT status, COUNT(*) AS n FROM reservations"
                " GROUP BY status"):
            counts[row["status"]] = int(row["n"])
        net = charges - refunds
        return {
            "charges_cents": charges,
            "refunds_cents": refunds,
            "net_revenue_cents": net,
            "cancellation_fees_cents": fees,
            "active_confirmed_value_cents": active_confirmed,
            "held_value_cents": held_value,
            "waiting_demand_value_cents": waiting_value,
            "waiting_passengers": waiting_passengers,
            "expired_demand_value_cents": expired_value,
            "reservation_counts": counts,
            # Identidade de reconciliação: toda cobrança ou pertence a uma
            # confirmada ativa, ou foi parcialmente reembolsada deixando a
            # taxa. Logo net == ativas + taxas, sempre.
            "reconciles": net == active_confirmed + fees,
        }

    def financial_summary(self) -> dict:
        with self._read_tx() as conn:
            return self._financial(conn)

    def _occupancy(self, conn, trip: dict) -> list[dict]:
        capacity = sum(len(row["seats"]) for wagon in trip["layout"]
                       for row in wagon["rows"])
        active = [self._reservation_dict(r) for r in conn.execute(
            "SELECT * FROM reservations WHERE trip_id=?"
            " AND status IN ('HELD','CONFIRMED') ORDER BY arrival_seq",
            (trip["trip_id"],)).fetchall()]
        segments = []
        stations = trip["stations"]
        for index in range(len(stations) - 1):
            occupied = []
            for reservation in active:
                if reservation["origin_index"] <= index < \
                        reservation["destination_index"]:
                    for seat in reservation["seats"]:
                        occupied.append({
                            "wagon": reservation["wagon"],
                            "row": reservation["row"],
                            "seat": seat,
                            "reservation_id": reservation["reservation_id"],
                            "status": reservation["status"],
                        })
            occupied.sort(key=lambda o: (o["wagon"], o["row"], o["seat"]))
            segments.append({
                "segment": f"{stations[index]}-{stations[index + 1]}",
                "origin": stations[index],
                "destination": stations[index + 1],
                "segment_index": index,
                "fare_cents": trip["segment_fares_cents"][index],
                "capacity_seats": capacity,
                "occupied_count": len(occupied),
                "occupied_seats": occupied,
            })
        return segments

    def snapshot(self) -> dict:
        """Estado operacional completo e serializável em JSON."""
        with self._read_tx() as conn:
            trains = [self._train_dict(r) for r in conn.execute(
                "SELECT * FROM trains ORDER BY train_id")]
            trips = [self._trip_dict(r) for r in conn.execute(
                "SELECT * FROM trips ORDER BY trip_id")]
            reservations = [self._reservation_dict(r) for r in conn.execute(
                "SELECT * FROM reservations ORDER BY arrival_seq")]
            payments = [dict(r) for r in conn.execute(
                "SELECT payment_id, reservation_id, kind, amount_cents,"
                " minute, command_id FROM payments ORDER BY payment_id")]
            return {
                "clock_minute": self._clock(conn),
                "trains": trains,
                "trips": trips,
                "reservations": reservations,
                "waitlist": [r["reservation_id"] for r in reservations
                             if r["status"] == "WAITING"],
                "occupancy_by_trip": {
                    trip["trip_id"]: self._occupancy(conn, trip)
                    for trip in trips
                },
                "payments": payments,
                "financial": self._financial(conn),
            }

    # -- eventos, estado canônico, reconstrução ------------------------------

    def export_events(self) -> list[dict]:
        with self._read_tx() as conn:
            return [{
                "seq": int(r["seq"]), "minute": int(r["minute"]),
                "type": r["type"], "reservation_id": r["reservation_id"],
                "command_id": r["command_id"],
                "payload": json.loads(r["payload_json"]),
            } for r in conn.execute("SELECT * FROM events ORDER BY seq")]

    def canonical_state(self) -> dict:
        """Estado semântico completo, para comparação original x reconstruído."""
        with self._read_tx() as conn:
            trains = [self._train_dict(r) for r in conn.execute(
                "SELECT * FROM trains ORDER BY train_id")]
            trips = [self._trip_dict(r) for r in conn.execute(
                "SELECT * FROM trips ORDER BY trip_id")]
            reservations = [self._reservation_dict(r) for r in conn.execute(
                "SELECT * FROM reservations ORDER BY arrival_seq")]
            payments = [dict(r) for r in conn.execute(
                "SELECT payment_id, reservation_id, kind, amount_cents,"
                " minute, command_id FROM payments ORDER BY payment_id")]
            commands = [{
                "command_id": r["command_id"],
                "fingerprint": r["fingerprint"],
                "command": json.loads(r["command_json"]),
                "result": json.loads(r["result_json"]),
                "minute": int(r["minute"]), "type": r["type"],
            } for r in conn.execute(
                "SELECT * FROM commands ORDER BY command_id")]
            events = [{
                "seq": int(r["seq"]), "minute": int(r["minute"]),
                "type": r["type"], "reservation_id": r["reservation_id"],
                "command_id": r["command_id"],
                "payload": json.loads(r["payload_json"]),
            } for r in conn.execute("SELECT * FROM events ORDER BY seq")]
            state = {
                "clock_minute": self._clock(conn),
                "trains": trains, "trips": trips,
                "reservations": reservations,
                "waitlist": [r["reservation_id"] for r in reservations
                             if r["status"] == "WAITING"],
                "occupancy_by_trip": {
                    trip["trip_id"]: self._occupancy(conn, trip)
                    for trip in trips
                },
                "payments": payments,
                "financial": self._financial(conn),
                "commands": commands,
                "events": events,
            }
            return state

    @classmethod
    def rebuild_from_events(cls, events: list[dict], db_path,
                            initial_config: Optional[dict] = None,
                            overwrite: bool = False) -> "AtlasRailCore":
        """Reconstrói o estado num banco novo aplicando somente os eventos
        exportados (mais, opcionalmente, a configuração inicial, que os
        próprios eventos TRAIN_CREATED/TRIP_CREATED também carregam).

        Não copia o banco original: cada evento é reaplicado como transição
        de estado sobre tabelas vazias, e o histórico é regravado com os
        mesmos ``seq`` para que a auditoria continue idêntica.
        """
        if str(db_path) != ":memory:" and Path(db_path).exists():
            if not overwrite:
                raise FileExistsError(
                    f"banco de destino já existe: {db_path} "
                    "(use overwrite=True para substituir)")
            for suffix in ("", "-wal", "-shm"):
                candidate = Path(str(db_path) + suffix)
                if candidate.exists():
                    candidate.unlink()
        core = cls(db_path)
        try:
            with core._write_tx() as conn:
                if initial_config:
                    for train in initial_config.get("trains", []):
                        conn.execute(
                            "INSERT OR IGNORE INTO trains(train_id, name)"
                            " VALUES (?,?)",
                            (train["train_id"],
                             train.get("name", train["train_id"])))
                    for trip in initial_config.get("trips", []):
                        conn.execute(
                            "INSERT OR IGNORE INTO trips(trip_id, train_id,"
                            " stations_json, fares_json, wagons_json,"
                            " departure) VALUES (?,?,?,?,?,?)",
                            (trip["trip_id"], trip.get("train_id"),
                             _canonical_json(trip["stations"]),
                             _canonical_json(trip["segment_fares_cents"]),
                             _canonical_json(normalize_wagons(trip["wagons"])),
                             trip.get("departure")))
                for event in sorted(events, key=lambda e: e["seq"]):
                    conn.execute(
                        "INSERT INTO events(seq, minute, type,"
                        " reservation_id, command_id, payload_json)"
                        " VALUES (?,?,?,?,?,?)",
                        (event["seq"], event["minute"], event["type"],
                         event.get("reservation_id"),
                         event.get("command_id"),
                         _canonical_json(event["payload"])))
                    cls._apply_event(conn, event)
        except BaseException:
            core.close()
            raise
        return core

    @staticmethod
    def _apply_event(conn, event: dict) -> None:
        type_ = event["type"]
        p = event["payload"]
        if type_ == "TRAIN_CREATED":
            conn.execute(
                "INSERT OR IGNORE INTO trains(train_id, name) VALUES (?,?)",
                (p["train_id"], p["name"]))
        elif type_ == "TRIP_CREATED":
            conn.execute(
                "INSERT OR IGNORE INTO trips(trip_id, train_id,"
                " stations_json, fares_json, wagons_json, departure)"
                " VALUES (?,?,?,?,?,?)",
                (p["trip_id"], p.get("train_id"),
                 _canonical_json(p["stations"]),
                 _canonical_json(p["segment_fares_cents"]),
                 _canonical_json(normalize_wagons(p["wagons"])),
                 p.get("departure")))
        elif type_ == "CLOCK_ADVANCED":
            AtlasRailCore._set_clock(conn, int(p["to_minute"]))
        elif type_ == "RESERVATION_REQUESTED":
            conn.execute(
                "INSERT INTO reservations(reservation_id, trip_id, origin,"
                " destination, origin_index, destination_index, passengers,"
                " price_per_passenger_cents, total_price_cents, status,"
                " created_minute, expires_at_minute, arrival_seq, wagon,"
                " row_number, seats_json, last_wagon, last_row_number,"
                " last_seats_json, confirmed_minute, cancelled_minute,"
                " expired_minute)"
                " VALUES (?,?,?,?,?,?,?,?,?,'WAITING',?,NULL,?,NULL,NULL,"
                " '[]',NULL,NULL,'[]',NULL,NULL,NULL)",
                (p["reservation_id"], p["trip_id"], p["origin"],
                 p["destination"], p["origin_index"], p["destination_index"],
                 p["passengers"], p["price_per_passenger_cents"],
                 p["total_price_cents"], p["created_minute"],
                 p["arrival_seq"]))
        elif type_ in ("RESERVATION_HELD", "RESERVATION_PROMOTED"):
            conn.execute(
                "UPDATE reservations SET status='HELD',"
                " expires_at_minute=?, wagon=?, row_number=?, seats_json=?,"
                " last_wagon=?, last_row_number=?, last_seats_json=?"
                " WHERE reservation_id=?",
                (p["expires_at_minute"], p["wagon"], p["row"],
                 _canonical_json(p["seats"]), p["wagon"], p["row"],
                 _canonical_json(p["seats"]), p["reservation_id"]))
        elif type_ == "RESERVATION_WAITING":
            conn.execute(
                "UPDATE reservations SET status='WAITING'"
                " WHERE reservation_id=?", (p["reservation_id"],))
        elif type_ == "RESERVATION_CONFIRMED":
            conn.execute(
                "UPDATE reservations SET status='CONFIRMED',"
                " expires_at_minute=NULL, confirmed_minute=?"
                " WHERE reservation_id=?",
                (p["confirmed_minute"], p["reservation_id"]))
        elif type_ == "RESERVATION_CANCELLED":
            conn.execute(
                "UPDATE reservations SET status='CANCELLED',"
                " expires_at_minute=NULL, wagon=NULL, row_number=NULL,"
                " seats_json='[]', cancelled_minute=?"
                " WHERE reservation_id=?",
                (p["cancelled_minute"], p["reservation_id"]))
        elif type_ == "RESERVATION_EXPIRED":
            conn.execute(
                "UPDATE reservations SET status='EXPIRED',"
                " expires_at_minute=NULL, wagon=NULL, row_number=NULL,"
                " seats_json='[]', expired_minute=?"
                " WHERE reservation_id=?",
                (p["expired_minute"], p["reservation_id"]))
        elif type_ in ("CHARGE", "REFUND"):
            conn.execute(
                "INSERT INTO payments(payment_id, reservation_id, kind,"
                " amount_cents, minute, command_id) VALUES (?,?,?,?,?,?)",
                (p["payment_id"], p["reservation_id"], p["kind"],
                 p["amount_cents"], p["minute"], p.get("command_id")))
        elif type_ == "COMMAND_RECORDED":
            cmd = p["command"]
            conn.execute(
                "INSERT INTO commands(command_id, fingerprint, command_json,"
                " result_json, minute, type) VALUES (?,?,?,?,?,?)",
                (cmd["command_id"], p["fingerprint"], _canonical_json(cmd),
                 _canonical_json(p["result"]), cmd["minute"], cmd["type"]))
        elif type_ == "RESERVATION_REQUEST_REJECTED":
            pass  # fato auditável sem efeito de estado; o comando consta
            # em COMMAND_RECORDED.
        else:
            raise AtlasError(f"tipo de evento desconhecido: {type_}")


def diff_states(original: Any, rebuilt: Any, path: str = "$",
                differences: Optional[list] = None) -> list[dict]:
    """Diferenças semânticas entre dois estados (lista vazia = iguais)."""
    if differences is None:
        differences = []
    if len(differences) >= 200:
        return differences
    if type(original) is not type(rebuilt):
        # int/float JSON round-trips não devem gerar falso positivo.
        if not (isinstance(original, (int, float))
                and isinstance(rebuilt, (int, float))
                and original == rebuilt):
            differences.append({"path": path, "original": original,
                                "rebuilt": rebuilt})
        return differences
    if isinstance(original, dict):
        for key in sorted(set(original) | set(rebuilt)):
            if key not in original or key not in rebuilt:
                differences.append({
                    "path": f"{path}.{key}",
                    "original": original.get(key, "<ausente>"),
                    "rebuilt": rebuilt.get(key, "<ausente>")})
            else:
                diff_states(original[key], rebuilt[key], f"{path}.{key}",
                            differences)
    elif isinstance(original, list):
        if len(original) != len(rebuilt):
            differences.append({
                "path": f"{path}.length", "original": len(original),
                "rebuilt": len(rebuilt)})
        for index, (a, b) in enumerate(zip(original, rebuilt)):
            diff_states(a, b, f"{path}[{index}]", differences)
    elif original != rebuilt:
        differences.append({"path": path, "original": original,
                            "rebuilt": rebuilt})
    return differences


# --------------------------------------------------------------------------
# Otimização matemática (exata, branch-and-bound)
# --------------------------------------------------------------------------
#
# Problema: dada a configuração de uma viagem e um conjunto de solicitações
# (origem, destino, passageiros, receita em centavos), escolher o subconjunto
# de receita máxima que pode ser simultaneamente alocado respeitando
# intervalos semiabertos e contiguidade de grupo na mesma fileira/vagão.
#
# Isto é NP-difícil em geral (contém empacotamento de intervalos com
# recursos), portanto o algoritmo exato é exponencial no pior caso; ele é
# adequado para conjuntos moderados (dezenas de solicitações típicas) e
# declara proven_optimal=True somente porque explora/poda com limitante
# superior válido (soma das receitas restantes). Uma heurística gulosa é
# fornecida para comparação e para conjuntos grandes, sem garantia de
# otimalidade. A política operacional first-fit do núcleo NÃO usa este
# otimizador: são mecanismos distintos, como exigido.

def _prepare_requests(stations, wagons, requests):
    wagons_norm = normalize_wagons(wagons)
    prepared = []
    seen = set()
    for request in requests:
        rid = request.get("reservation_id", request.get("id"))
        if not isinstance(rid, str) or not rid or rid in seen:
            raise AtlasError("cada solicitação precisa de id único")
        seen.add(rid)
        origin, destination = request.get("origin"), request.get("destination")
        if origin not in stations or destination not in stations:
            raise AtlasError(f"estação desconhecida em {rid}")
        oi, di = stations.index(origin), stations.index(destination)
        passengers = request.get("passengers")
        revenue = request.get("revenue_cents",
                              request.get("total_price_cents"))
        if oi >= di or not _is_int(passengers) or passengers <= 0:
            raise AtlasError(f"solicitação inválida: {rid}")
        if not _is_int(revenue) or revenue < 0:
            raise AtlasError(f"receita inválida em {rid} (centavos inteiros)")
        blocks = list(candidate_blocks(wagons_norm, passengers))
        prepared.append({
            "reservation_id": rid, "origin": origin,
            "destination": destination, "origin_index": oi,
            "destination_index": di, "passengers": passengers,
            "revenue_cents": revenue, "blocks": blocks,
        })
    return prepared


def _feasible_assignment(selected: list[dict]) -> Optional[dict]:
    """Atribuição de blocos para o conjunto, ou None se inviável.

    Backtracking escolhendo primeiro a solicitação com menos blocos ainda
    compatíveis (MRV), o que poda cedo os conjuntos inviáveis.
    """
    assignment: dict[str, dict] = {}
    placed: list[tuple[dict, dict]] = []  # (request, block)

    def compatible(request, block):
        for other, other_block in placed:
            if other_block["wagon"] != block["wagon"]:
                continue
            if not intervals_overlap(
                    request["origin_index"], request["destination_index"],
                    other["origin_index"], other["destination_index"]):
                continue
            if set(block["seats"]) & set(other_block["seats"]):
                return False
        return True

    def search(remaining):
        if not remaining:
            return True
        # MRV: menos opções compatíveis primeiro.
        best_index, best_options = None, None
        for index, request in enumerate(remaining):
            options = [b for b in request["blocks"]
                       if compatible(request, b)]
            if best_options is None or len(options) < len(best_options):
                best_index, best_options = index, options
                if not options:
                    break
        if not best_options:
            return False
        request = remaining[best_index]
        rest = remaining[:best_index] + remaining[best_index + 1:]
        for block in best_options:
            assignment[request["reservation_id"]] = block
            placed.append((request, block))
            if search(rest):
                return True
            placed.pop()
            del assignment[request["reservation_id"]]
        return False

    return dict(assignment) if search(list(selected)) else None


def exact_optimize(stations, wagons, requests) -> dict:
    """Subconjunto de receita máxima, com prova de otimalidade.

    Desempate determinístico: maior receita; depois mais passageiros
    atendidos; depois menor tupla lexicográfica de ids selecionados.
    """
    prepared = _prepare_requests(stations, wagons, requests)
    # Ordem de busca: receita decrescente melhora a poda; o resultado final
    # é reordenado pela ordem original das solicitações.
    order = sorted(range(len(prepared)),
                   key=lambda i: (-prepared[i]["revenue_cents"],
                                  prepared[i]["reservation_id"]))
    items = [prepared[i] for i in order]
    suffix_revenue = [0] * (len(items) + 1)
    for index in range(len(items) - 1, -1, -1):
        suffix_revenue[index] = suffix_revenue[index + 1] + \
            items[index]["revenue_cents"]

    best = {"key": None, "selected": [], "assignment": {}}
    nodes = 0

    def consider(selected):
        revenue = sum(r["revenue_cents"] for r in selected)
        passengers = sum(r["passengers"] for r in selected)
        ids = tuple(sorted(r["reservation_id"] for r in selected))
        key = (revenue, passengers)
        if best["key"] is None or key > best["key"] or (
                key == best["key"]
                and ids < tuple(sorted(
                    r["reservation_id"] for r in best["selected"]))):
            assignment = _feasible_assignment(selected)
            if assignment is not None:
                best.update(key=key, selected=list(selected),
                            assignment=assignment)

    def search(index, selected, revenue):
        nonlocal nodes
        nodes += 1
        if best["key"] is not None and \
                revenue + suffix_revenue[index] < best["key"][0]:
            return  # limitante superior não alcança o incumbente
        if index == len(items):
            consider(selected)
            return
        # Incluir, se o conjunto continuar viável (inviabilidade é monótona:
        # adicionar solicitações nunca torna um conjunto viável).
        candidate = selected + [items[index]]
        if _feasible_assignment(candidate) is not None:
            search(index + 1, candidate,
                   revenue + items[index]["revenue_cents"])
        search(index + 1, selected, revenue)

    search(0, [], 0)
    selected_ids_original_order = [
        r["reservation_id"] for r in prepared
        if r in best["selected"]]
    return {
        "method": "exact branch-and-bound",
        "proven_optimal": True,
        "selected_ids": selected_ids_original_order,
        "assignments": {
            rid: {"wagon": block["wagon"], "row": block["row"],
                  "seats": block["seats"]}
            for rid, block in best["assignment"].items()
        },
        "total_revenue_cents": sum(
            r["revenue_cents"] for r in best["selected"]),
        "total_passengers": sum(r["passengers"] for r in best["selected"]),
        "nodes_explored": nodes,
        "requests_considered": len(prepared),
    }


def greedy_optimize(stations, wagons, requests) -> dict:
    """Heurística gulosa por receita por assento-trecho (sem garantia)."""
    prepared = _prepare_requests(stations, wagons, requests)

    def density(request):
        span = request["destination_index"] - request["origin_index"]
        return request["revenue_cents"] / (request["passengers"] * span)

    selected = []
    for request in sorted(prepared, key=lambda r: (-density(r),
                                                   r["reservation_id"])):
        if _feasible_assignment(selected + [request]) is not None:
            selected.append(request)
    assignment = _feasible_assignment(selected) or {}
    return {
        "method": "greedy by revenue per seat-segment",
        "proven_optimal": False,
        "selected_ids": [r["reservation_id"] for r in prepared
                         if r in selected],
        "assignments": {
            rid: {"wagon": block["wagon"], "row": block["row"],
                  "seats": block["seats"]}
            for rid, block in assignment.items()
        },
        "total_revenue_cents": sum(r["revenue_cents"] for r in selected),
        "total_passengers": sum(r["passengers"] for r in selected),
        "requests_considered": len(prepared),
    }


# --------------------------------------------------------------------------
# Cenário obrigatório T001
# --------------------------------------------------------------------------

T001_CONFIG = {
    "train_id": "TRAIN-1",
    "train_name": "Atlas demonstrator train",
    "trip_id": "T001",
    "stations": ["A", "B", "C", "D", "E", "F"],
    "segment_fares_cents": [1000, 1500, 2000, 1200, 1800],
    "wagons": [[4, 4]],
}

T001_COMMANDS = [
    {"command_id": "C01", "minute": 0, "type": "RESERVE",
     "reservation_id": "H1", "trip_id": "T001", "origin": "A",
     "destination": "D", "passengers": 4},
    {"command_id": "C02", "minute": 0, "type": "RESERVE",
     "reservation_id": "H2", "trip_id": "T001", "origin": "D",
     "destination": "F", "passengers": 4},
    {"command_id": "C03", "minute": 0, "type": "RESERVE",
     "reservation_id": "H3", "trip_id": "T001", "origin": "B",
     "destination": "E", "passengers": 3},
    {"command_id": "C04", "minute": 1, "type": "RESERVE",
     "reservation_id": "H4", "trip_id": "T001", "origin": "C",
     "destination": "F", "passengers": 2},
    {"command_id": "C05", "minute": 2, "type": "RESERVE",
     "reservation_id": "H5", "trip_id": "T001", "origin": "A",
     "destination": "F", "passengers": 1},
    {"command_id": "C06", "minute": 3, "type": "CONFIRM",
     "reservation_id": "H3"},
    {"command_id": "C07", "minute": 3, "type": "CONFIRM",
     "reservation_id": "H5"},
    {"command_id": "C08", "minute": 4, "type": "CONFIRM",
     "reservation_id": "H2"},
    {"command_id": "C09", "minute": 5, "type": "CONFIRM",
     "reservation_id": "H1"},
    {"command_id": "C10", "minute": 6, "type": "CANCEL",
     "reservation_id": "H2"},
    {"command_id": "C11", "minute": 7, "type": "RESERVE",
     "reservation_id": "H6", "trip_id": "T001", "origin": "A",
     "destination": "C", "passengers": 2},
    {"command_id": "C12", "minute": 8, "type": "CONFIRM",
     "reservation_id": "H4"},
    {"command_id": "C13", "minute": 9, "type": "RESERVE",
     "reservation_id": "H7", "trip_id": "T001", "origin": "A",
     "destination": "F", "passengers": 3},
    {"command_id": "C14", "minute": 10, "type": "CANCEL",
     "reservation_id": "H3"},
    {"command_id": "C15", "minute": 11, "type": "RESERVE",
     "reservation_id": "H8", "trip_id": "T001", "origin": "B",
     "destination": "E", "passengers": 2},
    {"command_id": "C16", "minute": 12, "type": "ADVANCE"},
    {"command_id": "C17", "minute": 15, "type": "ADVANCE"},
    {"command_id": "C18", "minute": 16, "type": "ADVANCE"},
]

# Passos posteriores exigidos. Onde o enunciado não fixa o conteúdo exato
# (reuso de C12 com conteúdo diferente; recriação de H1), usa-se o conteúdo
# documentado aqui: C12 passa a confirmar H5 no minuto 16, e H1 é recriada
# com os mesmos dados originais sob um novo command_id no minuto 16.
T001_EXTRA_STEPS = [
    ("RESEND_C12_EXACT", dict(T001_COMMANDS[11])),
    ("RESEND_C10_EXACT", dict(T001_COMMANDS[9])),
    ("REUSE_C12_DIFFERENT_CONTENT",
     {"command_id": "C12", "minute": 16, "type": "CONFIRM",
      "reservation_id": "H5"}),
    ("RECREATE_H1_NEW_COMMAND_ID",
     {"command_id": "C19", "minute": 16, "type": "RESERVE",
      "reservation_id": "H1", "trip_id": "T001", "origin": "A",
      "destination": "D", "passengers": 4}),
    ("CONFIRM_H7_AT_MINUTE_17",
     {"command_id": "C20", "minute": 17, "type": "CONFIRM",
      "reservation_id": "H7"}),
]


def _remove_db_files(path) -> None:
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(str(path) + suffix)
        if candidate.exists():
            candidate.unlink()


def run_scenario_t001(db_path, output_jsonl, events_json=None,
                      rebuild_db_path=None, rebuild_report_json=None) -> dict:
    """Executa o cenário obrigatório pelo código geral e grava as saídas.

    Cada linha do JSONL contém: comando, resultado, relógio, estado de
    todas as reservas, assentos, ocupação por trecho, lista de espera,
    expirações, promoções, cobrança/reembolso do comando, finanças
    acumuladas e as alterações persistidas (eventos emitidos pelo comando;
    lista vazia para duplicatas/conflitos, que não têm efeito).
    """
    _remove_db_files(db_path)
    core = AtlasRailCore(db_path)
    steps = []
    try:
        core.create_train(T001_CONFIG["train_id"], T001_CONFIG["train_name"])
        core.create_trip(
            T001_CONFIG["trip_id"], T001_CONFIG["stations"],
            T001_CONFIG["segment_fares_cents"], T001_CONFIG["wagons"],
            train_id=T001_CONFIG["train_id"])
        labelled = [(cmd["command_id"], cmd, False)
                    for cmd in T001_COMMANDS]
        labelled += [(label, cmd, label.startswith("RESEND_"))
                     for label, cmd in T001_EXTRA_STEPS]
        for step_number, (label, command, is_resend) in enumerate(
                labelled, start=1):
            events_before = core.export_events()
            last_seq = events_before[-1]["seq"] if events_before else 0
            result = core.process_command(dict(command))
            persisted = [e for e in core.export_events()
                         if e["seq"] > last_seq]
            snap = core.snapshot()
            steps.append({
                "step": step_number,
                "label": label,
                "is_exact_resend": is_resend,
                "command": command,
                "result": result,
                "clock_minute": snap["clock_minute"],
                "reservations": snap["reservations"],
                "occupancy_by_segment":
                    snap["occupancy_by_trip"][T001_CONFIG["trip_id"]],
                "waitlist": snap["waitlist"],
                # Efeitos que realmente ocorreram NESTE passo, derivados
                # dos eventos persistidos. Numa reemissão idempotente o
                # "result" é o original (com seus valores históricos),
                # mas estes campos são zero/vazios, pois nada aconteceu
                # de novo.
                "expirations": [e["reservation_id"] for e in persisted
                                if e["type"] == "RESERVATION_EXPIRED"],
                "promotions": [e["payload"] for e in persisted
                               if e["type"] == "RESERVATION_PROMOTED"],
                "charge_cents_this_command": sum(
                    e["payload"]["amount_cents"] for e in persisted
                    if e["type"] == "CHARGE"),
                "refund_cents_this_command": sum(
                    e["payload"]["amount_cents"] for e in persisted
                    if e["type"] == "REFUND"),
                "financial_cumulative": snap["financial"],
                "payments": snap["payments"],
                "persisted_changes": persisted,
            })
        events = core.export_events()
        final_snapshot = core.snapshot()
        original_state = core.canonical_state()
    finally:
        core.close()

    output_path = Path(output_jsonl)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding="utf-8") as handle:
        for step in steps:
            handle.write(json.dumps(step, ensure_ascii=False,
                                    sort_keys=True) + "\n")
    if events_json:
        Path(events_json).parent.mkdir(parents=True, exist_ok=True)
        Path(events_json).write_text(
            json.dumps(events, ensure_ascii=False, indent=2,
                       sort_keys=True) + "\n", encoding="utf-8")

    rebuild_report = None
    if rebuild_db_path:
        rebuilt = AtlasRailCore.rebuild_from_events(
            events, rebuild_db_path,
            initial_config={
                "trains": [{"train_id": T001_CONFIG["train_id"],
                            "name": T001_CONFIG["train_name"]}],
                "trips": [{
                    "trip_id": T001_CONFIG["trip_id"],
                    "train_id": T001_CONFIG["train_id"],
                    "stations": T001_CONFIG["stations"],
                    "segment_fares_cents":
                        T001_CONFIG["segment_fares_cents"],
                    "wagons": T001_CONFIG["wagons"],
                }],
            }, overwrite=True)
        try:
            rebuilt_state = rebuilt.canonical_state()
        finally:
            rebuilt.close()
        differences = diff_states(original_state, rebuilt_state)
        rebuild_report = {
            "events_exported": len(events),
            "semantic_differences": differences,
            "difference_count": len(differences),
            "identical": not differences,
            "compared": [
                "clock", "trains", "trips", "reservations", "seats",
                "occupancy", "waitlist", "payments", "financial",
                "commands_idempotency", "events",
            ],
            "final_financial": final_snapshot["financial"],
            "final_clock_minute": final_snapshot["clock_minute"],
            "final_reservation_statuses": {
                r["reservation_id"]: r["status"]
                for r in final_snapshot["reservations"]
            },
        }
        if rebuild_report_json:
            Path(rebuild_report_json).parent.mkdir(parents=True,
                                                   exist_ok=True)
            Path(rebuild_report_json).write_text(
                json.dumps(rebuild_report, ensure_ascii=False, indent=2,
                           sort_keys=True) + "\n", encoding="utf-8")

    return {
        "steps": steps,
        "events": events,
        "final_snapshot": final_snapshot,
        "rebuild_report": rebuild_report,
    }


# --------------------------------------------------------------------------
# Interface de linha de comando
# --------------------------------------------------------------------------

def _print_json(value) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True))


def _parse_wagons_arg(text: str):
    # "4,4" = um vagão com fileiras de 4 e 4; "4,4;2,2" = dois vagões.
    return [[int(part) for part in wagon.split(",") if part.strip()]
            for wagon in text.split(";") if wagon.strip()]


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="atlas-rail",
        description="ATLAS RAIL CORE — reservas ferroviárias locais "
                    "(Python stdlib + SQLite).")
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p = sub.add_parser("init", help="cria/inicializa um banco")
    p.add_argument("--db", required=True)

    p = sub.add_parser("create-train")
    p.add_argument("--db", required=True)
    p.add_argument("--train-id", required=True)
    p.add_argument("--name")

    p = sub.add_parser("create-trip")
    p.add_argument("--db", required=True)
    p.add_argument("--trip-id", required=True)
    p.add_argument("--train-id")
    p.add_argument("--stations", required=True,
                   help="ex.: A,B,C,D,E,F")
    p.add_argument("--fares-cents", required=True,
                   help="ex.: 1000,1500,2000,1200,1800")
    p.add_argument("--wagons", required=True,
                   help="fileiras por vagão, ex.: 4,4 ou 4,4;2,2")
    p.add_argument("--departure")

    p = sub.add_parser("command", help="processa um comando JSON")
    p.add_argument("--db", required=True)
    p.add_argument("--json", help="comando em JSON")
    p.add_argument("--file", help="arquivo com o comando em JSON")

    p = sub.add_parser("snapshot")
    p.add_argument("--db", required=True)

    p = sub.add_parser("financial")
    p.add_argument("--db", required=True)

    p = sub.add_parser("export-events")
    p.add_argument("--db", required=True)
    p.add_argument("--output", required=True)

    p = sub.add_parser("rebuild",
                       help="reconstrói um banco novo a partir dos eventos")
    p.add_argument("--events", required=True)
    p.add_argument("--db", required=True)
    p.add_argument("--force", action="store_true")

    p = sub.add_parser("compare", help="compara dois bancos semanticamente")
    p.add_argument("--db-a", required=True)
    p.add_argument("--db-b", required=True)

    p = sub.add_parser("scenario-t001",
                       help="executa o cenário obrigatório T001")
    p.add_argument("--db", default="output/atlas_t001.db")
    p.add_argument("--output", default="output/scenario_t001.jsonl")
    p.add_argument("--events-output", default="output/events_t001.json")
    p.add_argument("--rebuild-db", default="output/atlas_t001_rebuilt.db")
    p.add_argument("--rebuild-report", default="output/rebuild_report.json")

    p = sub.add_parser("optimize",
                       help="otimização exata a partir de um JSON de entrada")
    p.add_argument("--file", required=True,
                   help='JSON {"stations":[...],"wagons":[[4,4]],'
                        '"requests":[...]}')
    p.add_argument("--greedy", action="store_true",
                   help="usa a heurística gulosa em vez do exato")

    args = parser.parse_args(argv)
    try:
        if args.subcommand == "scenario-t001":
            outcome = run_scenario_t001(
                args.db, args.output, events_json=args.events_output,
                rebuild_db_path=args.rebuild_db,
                rebuild_report_json=args.rebuild_report)
            _print_json({
                "steps_executed": len(outcome["steps"]),
                "output_jsonl": args.output,
                "events_exported": len(outcome["events"]),
                "rebuild_report": outcome["rebuild_report"],
            })
            return 0
        if args.subcommand == "optimize":
            data = json.loads(Path(args.file).read_text(encoding="utf-8"))
            optimizer = greedy_optimize if args.greedy else exact_optimize
            _print_json(optimizer(data["stations"], data["wagons"],
                                  data["requests"]))
            return 0
        if args.subcommand == "rebuild":
            events = json.loads(Path(args.events).read_text(encoding="utf-8"))
            rebuilt = AtlasRailCore.rebuild_from_events(
                events, args.db, overwrite=args.force)
            try:
                _print_json({"rebuilt_db": args.db,
                             "clock_minute": rebuilt.clock_minute,
                             "financial": rebuilt.financial_summary()})
            finally:
                rebuilt.close()
            return 0
        if args.subcommand == "compare":
            with AtlasRailCore(args.db_a) as a, AtlasRailCore(args.db_b) as b:
                differences = diff_states(a.canonical_state(),
                                          b.canonical_state())
            _print_json({"identical": not differences,
                         "difference_count": len(differences),
                         "semantic_differences": differences})
            return 0 if not differences else 1

        with AtlasRailCore(args.db) as core:
            if args.subcommand == "init":
                _print_json({"db": args.db,
                             "clock_minute": core.clock_minute})
            elif args.subcommand == "create-train":
                _print_json(core.create_train(args.train_id, args.name))
            elif args.subcommand == "create-trip":
                _print_json(core.create_trip(
                    args.trip_id,
                    [s.strip() for s in args.stations.split(",")],
                    [int(f) for f in args.fares_cents.split(",")],
                    _parse_wagons_arg(args.wagons),
                    train_id=args.train_id, departure=args.departure))
            elif args.subcommand == "command":
                if args.file:
                    command = json.loads(
                        Path(args.file).read_text(encoding="utf-8"))
                elif args.json:
                    command = json.loads(args.json)
                else:
                    parser.error("command requer --json ou --file")
                _print_json(core.process_command(command))
            elif args.subcommand == "snapshot":
                _print_json(core.snapshot())
            elif args.subcommand == "financial":
                _print_json(core.financial_summary())
            elif args.subcommand == "export-events":
                events = core.export_events()
                Path(args.output).parent.mkdir(parents=True, exist_ok=True)
                Path(args.output).write_text(
                    json.dumps(events, ensure_ascii=False, indent=2,
                               sort_keys=True) + "\n", encoding="utf-8")
                _print_json({"events_exported": len(events),
                             "output": args.output})
        return 0
    except (AtlasError, FileExistsError, json.JSONDecodeError) as error:
        print(json.dumps({"error": str(error)}, ensure_ascii=False),
              file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
