"""Short write transactions (Connsier's DB rule: <= 500 rows per BEGIN IMMEDIATE ... COMMIT)."""
from ..db import tx

BATCH = 500


def write_batches(con, sql: str, params: list, n: int = BATCH) -> int:
    for k in range(0, len(params), n):
        with tx(con):
            con.executemany(sql, params[k:k + n])
    return len(params)
