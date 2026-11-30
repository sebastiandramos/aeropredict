"""Capa de persistencia de la app — usuarios, suscripciones de vuelos y alertas.

Colecciones MongoDB:
    ``users``
        Usuarios registrados (login email/password + JWT). 1 doc por usuario,
        con ``user_id`` (uuid4 hex) como identificador estable y ``email`` único.

    ``user_flight_subscriptions``
        Vuelos seguidos por usuario. 1 doc por (user_id, flight_key), con
        índice único compuesto para que re-seguir un vuelo actualice en vez de
        duplicar.

Tabla PostgreSQL:
    ``gold.alerts``
        Alertas de retraso generadas para un usuario y vuelo. La severidad la
        decide el llamador (este módulo es persistencia pura, no calcula
        severidad).

Este módulo NO implementa auth, tokens, API ni scheduler — solo persistencia.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import psycopg2
import pymongo
from psycopg2.extras import Json
from pymongo.collection import Collection

from ..opensky.config import get_mongo_uri, get_postgres_uri

logger = logging.getLogger(__name__)


def _is_free_mode() -> bool:
    """Devuelve ``True`` cuando el estado de la app usa la factory federada."""
    from ..storage_config import get_storage_mode

    return get_storage_mode() == "free"


def _backend(group: str) -> Any:
    """Resuelve el propietario de ``group`` en cada llamada (import perezoso)."""
    from ..storage_factory import get_storage_backend

    return get_storage_backend(group)


def _new_user_doc(email: str, password_hash: str, auth_method: str) -> dict[str, Any]:
    """Construye el documento de usuario compartido por ambas modalidades."""
    return {
        "user_id": uuid4().hex,
        "email": email,
        "password_hash": password_hash,
        "auth_method": auth_method,
        "created_at": datetime.now(UTC),
    }


# Conexión perezosa a MongoDB (se conecta en el primer uso)
_client: pymongo.MongoClient[Any] | None = None
_users_indexes_ensure = False
_subscriptions_indexes_ensure = False

# Conexión perezosa a PostgreSQL
_conn: Any = None

ALERTS_SCHEMA_SQL = """
CREATE SCHEMA IF NOT EXISTS gold;

CREATE TABLE IF NOT EXISTS gold.alerts (
    id                      SERIAL PRIMARY KEY,
    user_id                 TEXT NOT NULL,
    flight_key              TEXT NOT NULL,
    severity                TEXT NOT NULL,
    delay_minutes_predicted FLOAT,
    factor_jsonb            JSONB,
    email_sent              BOOLEAN NOT NULL DEFAULT FALSE,
    read                    BOOLEAN NOT NULL DEFAULT FALSE,
    created_at              TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_alerts_user_id ON gold.alerts (user_id);
"""


# ===================================================================
# MongoDB — conexión
# ===================================================================


def _connect() -> None:
    """Conecta a MongoDB si no hay conexión activa."""
    global _client
    if _client is None:
        uri = get_mongo_uri()
        logger.debug("Conectando a MongoDB: %s", uri)
        _client = pymongo.MongoClient(uri, serverSelectionTimeoutMS=5000)
        _client.admin.command("ping")


def _get_db() -> pymongo.database.Database[Any]:
    """Devuelve la base de datos, asegurando conexión e índices."""
    _connect()
    assert _client is not None
    return _client.get_database()


def _get_users_collection() -> Collection[Any]:
    """Devuelve colección ``users`` con índice único por email."""
    global _users_indexes_ensure
    db = _get_db()
    if not _users_indexes_ensure:
        col = db["users"]
        col.create_index("email", unique=True)
        _users_indexes_ensure = True
    return db["users"]


def _get_subscriptions_collection() -> Collection[Any]:
    """Devuelve colección ``user_flight_subscriptions`` con índice único."""
    global _subscriptions_indexes_ensure
    db = _get_db()
    if not _subscriptions_indexes_ensure:
        col = db["user_flight_subscriptions"]
        col.create_index(
            [("user_id", pymongo.ASCENDING), ("flight_key", pymongo.ASCENDING)],
            unique=True,
        )
        _subscriptions_indexes_ensure = True
    return db["user_flight_subscriptions"]


def close() -> None:
    """Cierra la conexión a MongoDB."""
    global _client
    if _client is not None:
        _client.close()
        _client = None


# ===================================================================
# MongoDB — usuarios
# ===================================================================


def create_user(
    email: str,
    password_hash: str,
    auth_method: str = "email",
) -> dict[str, Any] | None:
    """Crea un usuario en la colección ``users``.

    Args:
        email: Email del usuario (único).
        password_hash: Hash de la contraseña (el llamador lo genera).
        auth_method: Método de autenticación (por defecto ``email``).

    Returns:
        El documento del usuario creado, o ``None`` si el email ya existe.
    """
    if _is_free_mode():
        backend = _backend("users")
        if backend.get_user_by_email(email) is not None:
            logger.warning("Email ya registrado: %s", email)
            return None
        doc = _new_user_doc(email, password_hash, auth_method)
        backend.upsert_entity("users", [doc], ("email",))
        return doc

    col = _get_users_collection()
    doc = _new_user_doc(email, password_hash, auth_method)
    try:
        col.insert_one(doc)
    except pymongo.errors.DuplicateKeyError:
        logger.warning("Email ya registrado: %s", email)
        return None
    return doc


def get_user_by_email(email: str) -> dict[str, Any] | None:
    """Devuelve el usuario con el email dado, o ``None`` si no existe."""
    if _is_free_mode():
        return _backend("users").get_user_by_email(email)
    col = _get_users_collection()
    return col.find_one({"email": email})


def get_user_by_id(user_id: str) -> dict[str, Any] | None:
    """Devuelve el usuario con el ``user_id`` dado, o ``None`` si no existe."""
    if _is_free_mode():
        rows = _backend("users").query("users", {"user_id": user_id}, (), 1)
        return rows[0] if rows else None
    col = _get_users_collection()
    return col.find_one({"user_id": user_id})


def update_user(user_id: str, **fields: Any) -> dict[str, Any] | None:
    """Actualiza campos de un usuario y devuelve el documento actualizado.

    Args:
        user_id: Identificador del usuario.
        **fields: Campos a actualizar (p. ej. ``password_hash``).

    Returns:
        El documento actualizado, o ``None`` si el usuario no existe.
    """
    if _is_free_mode():
        current = get_user_by_id(user_id)
        if current is None or not fields:
            return current
        updated = {key: value for key, value in {**current, **fields}.items() if key != "_id"}
        _backend("users").upsert_entity("users", [updated], ("user_id",))
        return updated

    col = _get_users_collection()
    if not fields:
        return get_user_by_id(user_id)
    col.update_one({"user_id": user_id}, {"$set": fields})
    return get_user_by_id(user_id)


# ===================================================================
# MongoDB — suscripciones de vuelos
# ===================================================================


def create_subscription(
    user_id: str,
    flight_key: str,
    flight_number: str,
    from_airport: str,
    to_airport: str,
    schedule_local: str,
    threshold_minutes: int = 60,
    email: str | None = None,
) -> dict[str, Any]:
    """Crea o actualiza (upsert) una suscripción de vuelo para un usuario.

    ``flight_key`` es un identificador estable aportado por el usuario; si ya
    existe una suscripción con el mismo (user_id, flight_key), se actualiza en
    lugar de duplicar.

    Args:
        user_id: Identificador del usuario.
        flight_key: Identificador estable del vuelo (aportado por el usuario).
        flight_number: Número de vuelo (p. ej. ``IB1234``).
        from_airport: Aeropuerto de origen.
        to_airport: Aeropuerto de destino.
        schedule_local: Horario programado en hora local.
        threshold_minutes: Umbral de retraso en minutos para alertar.
        email: Email de notificación (opcional).

    Returns:
        El documento de la suscripción (creado o actualizado).
    """
    now = datetime.now(UTC)
    keys = {"user_id": user_id, "flight_key": flight_key}
    doc = {
        "user_id": user_id,
        "flight_key": flight_key,
        "flight_number": flight_number,
        "from_airport": from_airport,
        "to_airport": to_airport,
        "schedule_local": schedule_local,
        "threshold_minutes": threshold_minutes,
        "email": email,
        "updated_at": now,
    }

    if _is_free_mode():
        backend = _backend("subscriptions")
        existing = backend.query("subscriptions", keys, (), 1)
        doc["created_at"] = existing[0].get("created_at", now) if existing else now
        row = {key: value for key, value in doc.items() if key != "_id"}
        backend.upsert_entity("subscriptions", [row], ("user_id", "flight_key"))
        return row

    col = _get_subscriptions_collection()
    col.update_one(
        keys,
        {"$set": doc, "$setOnInsert": {"created_at": now}},
        upsert=True,
    )
    return col.find_one(keys) or doc


def list_subscriptions(user_id: str) -> list[dict[str, Any]]:
    """Devuelve las suscripciones de vuelo de un usuario."""
    if _is_free_mode():
        return _backend("subscriptions").query(
            "subscriptions", {"user_id": user_id}, (), 100000
        )
    col = _get_subscriptions_collection()
    return list(col.find({"user_id": user_id}))


def get_subscription(user_id: str, flight_key: str) -> dict[str, Any] | None:
    """Devuelve una suscripción concreta, o ``None`` si no existe."""
    keys = {"user_id": user_id, "flight_key": flight_key}
    if _is_free_mode():
        rows = _backend("subscriptions").query("subscriptions", keys, (), 1)
        return rows[0] if rows else None
    col = _get_subscriptions_collection()
    return col.find_one(keys)


def delete_subscription(user_id: str, flight_key: str) -> bool:
    """Elimina una suscripción de vuelo.

    Returns:
        ``True`` si se eliminó, ``False`` si no existía.
    """
    keys = {"user_id": user_id, "flight_key": flight_key}
    if _is_free_mode():
        deleted = _backend("subscriptions").delete_entity("subscriptions", keys)
        return int(deleted) > 0
    col = _get_subscriptions_collection()
    result = col.delete_one(keys)
    return result.deleted_count > 0


# ===================================================================
# PostgreSQL — alertas
# ===================================================================


def _get_conn() -> Any:
    """Conecta a PostgreSQL y crea la tabla ``gold.alerts`` si no existe."""
    global _conn
    if _conn is None or _conn.closed:
        uri = get_postgres_uri()
        logger.debug("Conectando a PostgreSQL: %s", uri)
        _conn = psycopg2.connect(uri)
        _conn.autocommit = True
        with _conn.cursor() as cur:
            cur.execute(ALERTS_SCHEMA_SQL)
    return _conn


def close_pg() -> None:
    """Cierra la conexión a PostgreSQL."""
    global _conn
    if _conn is not None and not _conn.closed:
        _conn.close()
    _conn = None


def insert_alert(
    user_id: str,
    flight_key: str,
    severity: str,
    delay_minutes_predicted: float,
    factor_jsonb: dict[str, Any],
    email_sent: bool = False,
) -> int:
    """Inserta una alerta de retraso en ``gold.alerts``.

    Args:
        user_id: Identificador del usuario.
        flight_key: Identificador estable del vuelo.
        severity: Severidad de la alerta (la decide el llamador).
        delay_minutes_predicted: Minutos de retraso predichos.
        factor_jsonb: Factores explicativos como JSONB.
        email_sent: Si ya se envió el email de notificación.

    Returns:
        El id (SERIAL) de la alerta insertada.
    """
    if _is_free_mode():
        backend = _backend("alerts")
        alert_id = int(backend.max("alerts", "id", {}) or 0) + 1
        doc = {
            "id": alert_id,
            "user_id": user_id,
            "flight_key": flight_key,
            "severity": severity,
            "delay_minutes_predicted": delay_minutes_predicted,
            "factor_jsonb": factor_jsonb,
            "email_sent": email_sent,
            "read": False,
            "created_at": datetime.now(UTC),
        }
        backend.upsert_entity("alerts", [doc], ("id",))
        return alert_id

    conn = _get_conn()
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO gold.alerts
                (user_id, flight_key, severity, delay_minutes_predicted,
                 factor_jsonb, email_sent)
            VALUES (%s, %s, %s, %s, %s, %s)
            RETURNING id
            """,
            (
                user_id,
                flight_key,
                severity,
                delay_minutes_predicted,
                Json(factor_jsonb),
                email_sent,
            ),
        )
        row = cur.fetchone()
    conn.commit()
    assert row is not None
    return int(row[0])


def list_alerts(user_id: str, read: bool | None = None) -> list[dict[str, Any]]:
    """Devuelve las alertas de un usuario, opcionalmente filtradas por leídas.

    Args:
        user_id: Identificador del usuario.
        read: Si ``True`` solo alertas leídas; si ``False`` solo no leídas;
            si ``None`` todas.

    Returns:
        Lista de dicts con las columnas de ``gold.alerts``.
    """
    if _is_free_mode():
        filters = {"user_id": user_id}
        if read is not None:
            filters["read"] = read
        rows = _backend("alerts").query("alerts", filters, (), 100000)
        return sorted(rows, key=lambda row: str(row.get("created_at", "")), reverse=True)

    conn = _get_conn()
    query = "SELECT * FROM gold.alerts WHERE user_id = %s"
    params: list[Any] = [user_id]
    if read is not None:
        query += " AND read = %s"
        params.append(read)
    query += " ORDER BY created_at DESC"
    with conn.cursor() as cur:
        cur.execute(query, params)
        cols = [desc[0] for desc in cur.description]
        return [dict(zip(cols, row, strict=True)) for row in cur.fetchall()]


def mark_alert_read(alert_id: int, user_id: str) -> dict[str, Any] | None:
    """Marca una alerta de un usuario como leída (atómicamente, scope por user).

    Args:
        alert_id: Id de la alerta.
        user_id: Id del usuario propietario (evita marcar alertas ajenas).

    Returns:
        El dict de la alerta actualizada, o ``None`` si no existe
        o pertenece a otro usuario.
    """
    if _is_free_mode():
        rows = _backend("alerts").query(
            "alerts", {"id": alert_id, "user_id": user_id}, (), 1
        )
        if not rows:
            return None
        updated = {key: value for key, value in {**rows[0], "read": True}.items() if key != "_id"}
        _backend("alerts").upsert_entity("alerts", [updated], ("id",))
        return updated

    conn = _get_conn()
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE gold.alerts SET read = TRUE "
            "WHERE id = %s AND user_id = %s RETURNING *",
            (alert_id, user_id),
        )
        row = cur.fetchone()
        updated = None
        if row is not None and cur.description is not None:
            cols = [desc[0] for desc in cur.description]
            updated = dict(zip(cols, row, strict=True))
    conn.commit()
    return updated
