import re
from contextlib import closing, contextmanager

from django.db import connection

from frostapp.models import Store
from frostapp.services.ukm4_verification import (
    ROTATION_LOCK,
    deleted,
    env,
    sql,
)
from frostapp.services.ukm_rotation_bitrix_auth import (
    audit_rotation,
    rotation_actor_label,
)


class CashierError(Exception):
    pass


def q(name):
    return "`" + str(name).replace("`", "``") + "`"


def columns(cur, table):
    cur.execute("SHOW COLUMNS FROM " + q(table))
    return {
        row["Field"]
        for row in cur.fetchall()
    }


def pick(cols, *names):
    for name in names:
        if name in cols:
            return name

    raise CashierError(
        "В таблице нет поля: " + "/".join(names)
    )


def store_info(store_id):
    rows = list(
        Store.objects
        .filter(ukm4store=store_id)
        .order_by("id")
    )

    hosts = {
        str(row.ukm4ip).strip()
        for row in rows
        if row.ukm4ip
    }

    if not rows or len(hosts) != 1:
        raise CashierError(
            "У магазина должен быть один заполненный "
            "IP в stores.ukm4ip."
        )

    return rows[0], hosts.pop()


def source_rows(store_id, ids=None):
    from frostapp.views import connect_ukm

    store, host = store_info(store_id)

    with closing(connect_ukm(host=host)) as conn:
        conn.autocommit(True)

        with conn.cursor() as cur:
            cols = columns(cur, "trm_in_users")

            sid = pick(
                cols,
                "store_id",
                "store",
                "storeid",
            )
            cid = pick(
                cols,
                "id",
                "cashier_id",
            )

            pick(cols, "deleted")

            query = (
                "SELECT * FROM trm_in_users "
                f"WHERE {q(sid)}=%s"
            )
            params = [store_id]

            if ids is not None:
                query += (
                    f" AND {q(cid)} IN ("
                    + ",".join(["%s"] * len(ids))
                    + ")"
                )
                params.extend(ids)

            query += " ORDER BY " + q(cid)

            cur.execute(query, params)
            rows = list(cur.fetchall())

    return store, host, cols, cid, rows


def inn_key(value):
    return re.sub(
        r"\D",
        "",
        str(value or ""),
    )


def is_manually_blocked(store_id, employee_inn):
    return bool(
        sql(
            """
            SELECT 1
            FROM ukm4_cashier_blocks
            WHERE store_id=%s
              AND employee_inn=%s
            LIMIT 1
            """,
            [
                store_id,
                inn_key(employee_inn),
            ],
        )
    )


def display(value):
    if isinstance(
        value,
        (bytes, bytearray, memoryview),
    ):
        return bytes(value).decode(
            "utf-8",
            errors="replace",
        )

    return value


def list_cashiers(store_id):
    store, host, cols, cid, rows = (
        source_rows(store_id)
    )

    blocks = {
        int(row["cashier_id"]): row
        for row in sql(
            """
            SELECT
                cashier_id,
                submitted_at,
                last_error
            FROM ukm4_cashier_blocks
            WHERE store_id=%s
            """,
            [store_id],
        )
    }

    data = []

    for row in rows:
        cashier_id = int(row[cid])
        block = blocks.get(cashier_id, {})

        data.append({
            "id": cashier_id,
            "blocked": deleted(row["deleted"]),
            "requested": bool(block),
            "submitted_at": block.get(
                "submitted_at"
            ),
            "error": block.get(
                "last_error",
                "",
            ),
            "fields": {
                key: display(value)
                for key, value in row.items()
            },
        })

    return {
        "store_id": store_id,
        "store_name": (
            store.name
            or f"Магазин {store_id}"
        ),
        "rows": data,
    }


@contextmanager
def rotation_guard():
    connection.ensure_connection()
    original = connection.connection

    with original.cursor() as cur:
        cur.execute(
            "SELECT pg_try_advisory_lock(%s)",
            [ROTATION_LOCK],
        )
        acquired = bool(cur.fetchone()[0])

    if not acquired:
        raise CashierError(
            "Сейчас выполняется ротация. "
            "Повторите после её окончания."
        )

    try:
        yield

    finally:
        try:
            with original.cursor() as cur:
                cur.execute(
                    "SELECT pg_advisory_unlock(%s)",
                    [ROTATION_LOCK],
                )
        except Exception:
            original.close()


def block_cashiers(
    store_id,
    ids,
    identity,
):
    from frostapp.views import (
        connect_store_mysql,
        _calc_next_signal_version,
    )

    ids = sorted({
        int(value)
        for value in ids
    })

    if (
        not ids
        or len(ids) > 100
        or any(value <= 0 for value in ids)
    ):
        raise CashierError(
            "Выберите от 1 до 100 сотрудников."
        )

    with rotation_guard():
        store, host, cols, cid, rows = (
            source_rows(store_id, ids)
        )

        if (
            len(rows) != len(ids)
            or {
                int(row[cid])
                for row in rows
            } != set(ids)
        ):
            raise CashierError(
                "Список сотрудников изменился. "
                "Обновите страницу."
            )

        name = pick(cols, "name")
        inn = pick(cols, "user_inn", "inn")
        pwd = pick(
            cols,
            env(
                "UKM4_VERIFY_PASSWORD_COLUMN",
                "password",
            ),
        )
        role = pick(
            cols,
            "role_id",
            "role",
            "roleid",
        )

        with closing(
            connect_store_mysql(host)
        ) as conv:
            with conv.cursor() as cur:
                target_cols = columns(
                    cur,
                    "users",
                )

                required = {
                    "store",
                    "id",
                    "name",
                    "inn",
                    "password",
                    "role_id",
                    "version",
                    "deleted",
                }

                if not required.issubset(
                    target_cols
                ):
                    raise CashierError(
                        "Не поддерживается структура "
                        "import4.users."
                    )

                dates = {
                    "start_date": env(
                        "UKM4_VERIFY_START_COLUMN",
                        "start_date",
                    ),
                    "end_date": env(
                        "UKM4_VERIFY_END_COLUMN",
                        "end_date",
                    ),
                }

                dates = {
                    target: source
                    for target, source in dates.items()
                    if target in target_cols
                }

                if any(
                    field not in cols
                    for field in dates.values()
                ):
                    raise CashierError(
                        "В trm_in_users нет исходных "
                        "дат срока действия."
                    )

                # Сохраняем намерение блокировки
                # до отправки в MySQL.
                for row in rows:
                    sql(
                        """
                        INSERT INTO ukm4_cashier_blocks (
                            store_id,
                            cashier_id,
                            employee_inn,
                            requested_by
                        )
                        VALUES (%s, %s, %s, %s)

                        ON CONFLICT (
                            store_id,
                            cashier_id
                        )
                        DO UPDATE SET
                            employee_inn =
                                EXCLUDED.employee_inn,
                            requested_by =
                                EXCLUDED.requested_by,
                            requested_at = now(),
                            submitted_at = NULL,
                            version = NULL,
                            last_error = ''
                        """,
                        [
                            store_id,
                            int(row[cid]),
                            inn_key(
                                display(row[inn])
                            ),
                            rotation_actor_label(
                                identity
                            ),
                        ],
                    )

                try:
                    conv.begin()

                    version = (
                        _calc_next_signal_version(cur)
                    )

                    for row in rows:
                        cur.execute(
                            """
                            SELECT `store`
                            FROM users
                            WHERE `id`=%s
                            FOR UPDATE
                            """,
                            [int(row[cid])],
                        )

                        if any(
                            int(item["store"]) != store_id
                            for item in cur.fetchall()
                        ):
                            raise CashierError(
                                "Этот cashier_id уже есть "
                                "в конвертере другого магазина. "
                                "Отправка отменена."
                            )

                        payload = {
                            "store": store_id,
                            "id": int(row[cid]),
                            "name": row[name],
                            "inn": row[inn],

                            # Уже сохранённый хеш.
                            # Повторно не хешируем.
                            "password": row[pwd],

                            # Исходная роль из УКМ-4.
                            "role_id": row[role],

                            "version": version,
                            "deleted": 1,
                        }

                        payload.update({
                            target: row[source]
                            for target, source
                            in dates.items()
                        })

                        fields = list(payload)

                        updates = [
                            field
                            for field in fields
                            if field not in {
                                "store",
                                "id",
                            }
                        ]

                        query = (
                            "INSERT INTO users ("
                            + ",".join(
                                map(q, fields)
                            )
                            + ") VALUES ("
                            + ",".join(
                                ["%s"] * len(fields)
                            )
                            + ") "
                            "ON DUPLICATE KEY UPDATE "
                            + ",".join(
                                (
                                    f"{q(field)}="
                                    f"VALUES({q(field)})"
                                )
                                for field in updates
                            )
                        )

                        cur.execute(
                            query,
                            [
                                payload[field]
                                for field in fields
                            ],
                        )

                    cur.execute(
                        """
                        INSERT INTO `signal` (
                            `signal`,
                            `version`
                        )
                        VALUES ('incr', %s)
                        """,
                        [version],
                    )

                    conv.commit()

                except Exception as exc:
                    try:
                        conv.rollback()
                    except Exception:
                        pass

                    for cashier_id in ids:
                        sql(
                            """
                            UPDATE ukm4_cashier_blocks
                            SET last_error=%s
                            WHERE store_id=%s
                              AND cashier_id=%s
                            """,
                            [
                                (
                                    "Отправка не подтверждена: "
                                    + type(exc).__name__
                                ),
                                store_id,
                                cashier_id,
                            ],
                        )

                    if isinstance(
                        exc,
                        CashierError,
                    ):
                        raise

                    raise CashierError(
                        "Не удалось подтвердить отправку. "
                        "Обновите список перед повтором."
                    ) from None

                for cashier_id in ids:
                    sql(
                        """
                        UPDATE ukm4_cashier_blocks
                        SET submitted_at=now(),
                            version=%s,
                            last_error=''
                        WHERE store_id=%s
                          AND cashier_id=%s
                        """,
                        [
                            version,
                            store_id,
                            cashier_id,
                        ],
                    )

        audit_rotation(
            "cashier.block.submitted",
            identity=identity,
            details={
                "store_id": store_id,
                "cashier_ids": ids,
                "version": version,
            },
        )

        return {
            "submitted": len(ids),
            "version": version,
        }
