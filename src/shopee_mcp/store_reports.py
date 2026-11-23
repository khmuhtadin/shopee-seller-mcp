"""SQLite file behind the dashboard reports: orders, returns and listings of the live shops.

``shopee-mcp-http sync`` (``store_sync``) polls Shopee and writes this file; the HTTP server
only reads it, so a report never waits for Shopee. Rows are replaced by primary key, which
makes fetching the same order or return again harmless.

Definitions:

* day: the day the order (or return request) was created, in WIB.
* created: every order, including unpaid ones.
* paid: orders that were paid, including ones cancelled or returned afterwards.
* gmv: product subtotal after seller discount, before shipping and platform vouchers, in whole rupiah.
* returns: return requests without the ones the buyer cancelled (kept in the file, left out by the queries).
* ads: all CPC ads of the shop per day as Shopee reports them (GMV Max is not included). orders and gmv use
  Shopee's broad attribution, direct_orders and direct_gmv the direct one. A metric Shopee left out is NULL.
"""
from __future__ import annotations

import contextlib
import os
import sqlite3
import stat
from datetime import date
from pathlib import Path

_SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
    shop_id TEXT NOT NULL, order_sn TEXT NOT NULL, day TEXT NOT NULL, status TEXT NOT NULL,
    paid INTEGER NOT NULL, gmv INTEGER NOT NULL, items INTEGER NOT NULL, cancel_reason TEXT NOT NULL,
    update_time INTEGER NOT NULL,
    PRIMARY KEY (shop_id, order_sn)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS orders_day ON orders (shop_id, day);
CREATE TABLE IF NOT EXISTS order_items (
    shop_id TEXT NOT NULL, order_sn TEXT NOT NULL, sku TEXT NOT NULL, product TEXT NOT NULL,
    qty INTEGER NOT NULL, gmv INTEGER NOT NULL,
    PRIMARY KEY (shop_id, order_sn, sku)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS returns (
    shop_id TEXT NOT NULL, return_sn TEXT NOT NULL, day TEXT NOT NULL, status TEXT NOT NULL,
    refund_amount INTEGER NOT NULL, reason TEXT NOT NULL, update_time INTEGER NOT NULL,
    PRIMARY KEY (shop_id, return_sn)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS return_items (
    shop_id TEXT NOT NULL, return_sn TEXT NOT NULL, sku TEXT NOT NULL, product TEXT NOT NULL, qty INTEGER NOT NULL,
    PRIMARY KEY (shop_id, return_sn, sku)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS products (
    shop_id TEXT NOT NULL, item_id TEXT NOT NULL, model_id TEXT NOT NULL, sku TEXT NOT NULL, name TEXT NOT NULL,
    variant TEXT NOT NULL, price REAL NOT NULL, stock INTEGER NOT NULL, status TEXT NOT NULL,
    PRIMARY KEY (shop_id, item_id, model_id)) WITHOUT ROWID;
-- *_backfill: creation time the first 90-day load continues from (NULL once it is done).
-- *_cursor: update time up to which changes have been fetched.
CREATE TABLE IF NOT EXISTS sync_state (
    shop_id TEXT PRIMARY KEY, orders_backfill INTEGER, orders_cursor INTEGER, returns_backfill INTEGER,
    returns_cursor INTEGER, products_synced_at INTEGER, synced_at INTEGER, error TEXT) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS ads_daily (
    shop_id TEXT NOT NULL, day TEXT NOT NULL, expense INTEGER, impressions INTEGER, clicks INTEGER,
    orders INTEGER, gmv INTEGER, direct_orders INTEGER, direct_gmv INTEGER,
    PRIMARY KEY (shop_id, day)) WITHOUT ROWID;
-- The ads poll runs on its own schedule and fails on its own, apart from orders and returns.
CREATE TABLE IF NOT EXISTS ads_state (shop_id TEXT PRIMARY KEY, synced_at INTEGER, error TEXT) WITHOUT ROWID;
"""


def parse_range(start: str | None, end: str | None) -> tuple[str, str]:
    try:
        d_from = date.fromisoformat(start or "")
        d_to = date.fromisoformat(end or "")
    except ValueError:
        raise ValueError("from and to must be dates in YYYY-MM-DD format.") from None
    if d_to < d_from:
        raise ValueError("to must be on or after from.")
    return d_from.isoformat(), d_to.isoformat()


class StoreDB:
    """Every call opens its own connection, so the poller and the server can share the file (WAL)."""

    def __init__(self, path: Path | str):
        raw = os.fspath(path)
        if not os.path.isabs(raw) or os.path.normpath(raw) != raw:
            raise ValueError("--store-file must be an absolute, normalized path")
        self.path = Path(raw)
        try:
            os.close(os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600))
            info = os.lstat(self.path)
        except OSError:
            raise ValueError("store_file_invalid: unable to open or create the file") from None
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
            raise ValueError("store_file_invalid: must be an owner-owned regular file with permissions 0600")
        with self._connect() as db:
            # WAL lets the server read while the poller writes; the -wal/-shm files inherit the 0600 mode.
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(_SCHEMA)

    @contextlib.contextmanager
    def _connect(self):
        db = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        try:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA synchronous=NORMAL")
            yield db
        finally:
            db.close()

    @contextlib.contextmanager
    def _tx(self):
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
            except BaseException:
                db.execute("ROLLBACK")
                raise
            db.execute("COMMIT")

    def _rows(self, sql: str, *params) -> list[dict]:
        with self._connect() as db:
            return [dict(row) for row in db.execute(sql, params)]

    # --------------------------------------------------------------- writes (poller)

    def save_orders(self, shop_id: str, orders: list[dict]) -> None:
        with self._tx() as db:
            for order in orders:
                db.execute("INSERT OR REPLACE INTO orders VALUES (:shop_id, :order_sn, :day, :status, :paid, :gmv, "
                           ":items, :cancel_reason, :update_time)", {**order, "shop_id": shop_id})
                db.execute("DELETE FROM order_items WHERE shop_id = ? AND order_sn = ?", (shop_id, order["order_sn"]))
                db.executemany("INSERT INTO order_items VALUES (:shop_id, :order_sn, :sku, :product, :qty, :gmv)",
                               [{**line, "shop_id": shop_id, "order_sn": order["order_sn"]} for line in order["lines"]])

    def save_returns(self, shop_id: str, returns: list[dict]) -> None:
        with self._tx() as db:
            for entry in returns:
                db.execute("INSERT OR REPLACE INTO returns VALUES (:shop_id, :return_sn, :day, :status, "
                           ":refund_amount, :reason, :update_time)", {**entry, "shop_id": shop_id})
                db.execute("DELETE FROM return_items WHERE shop_id = ? AND return_sn = ?", (shop_id, entry["return_sn"]))
                db.executemany("INSERT INTO return_items VALUES (:shop_id, :return_sn, :sku, :product, :qty)",
                               [{**line, "shop_id": shop_id, "return_sn": entry["return_sn"]}
                                for line in entry["lines"]])

    def replace_products(self, shop_id: str, rows: list[dict], synced_at: int) -> None:
        with self._tx() as db:
            db.execute("DELETE FROM products WHERE shop_id = ?", (shop_id,))
            # OR REPLACE: Shopee's item list pages by offset, so an item that changes while a big shop is being
            # read can come back on two pages. The last copy wins.
            db.executemany("INSERT OR REPLACE INTO products VALUES (:shop_id, :item_id, :model_id, :sku, :name, :variant, :price, "
                           ":stock, :status)", [{**row, "shop_id": shop_id} for row in rows])
            db.execute("UPDATE sync_state SET products_synced_at = ? WHERE shop_id = ?", (synced_at, shop_id))

    def set_stock(self, shop_id: str, item_id: str, model_id: str, stock: int) -> None:
        with self._tx() as db:
            db.execute("UPDATE products SET stock = ? WHERE shop_id = ? AND item_id = ? AND model_id = ?",
                       (stock, shop_id, item_id, model_id))

    def save_ads(self, shop_id: str, rows: list[dict]) -> None:
        with self._tx() as db:
            db.executemany("INSERT OR REPLACE INTO ads_daily VALUES (:shop_id, :day, :expense, :impressions, :clicks, "
                           ":orders, :gmv, :direct_orders, :direct_gmv)", [{**row, "shop_id": shop_id} for row in rows])

    def ads_state(self, shop_id: str) -> dict:
        rows = self._rows("SELECT synced_at, error FROM ads_state WHERE shop_id = ?", shop_id)
        return rows[0] if rows else {"synced_at": None, "error": None}

    def set_ads_state(self, shop_id: str, *, synced_at: int | None, error: str | None) -> None:
        with self._tx() as db:
            db.execute("INSERT OR REPLACE INTO ads_state VALUES (?, ?, ?)", (shop_id, synced_at, error))

    def state(self, shop_id: str) -> dict:
        with self._tx() as db:
            db.execute("INSERT OR IGNORE INTO sync_state (shop_id) VALUES (?)", (shop_id,))
            return dict(db.execute("SELECT * FROM sync_state WHERE shop_id = ?", (shop_id,)).fetchone())

    def set_state(self, shop_id: str, **values) -> None:
        """``values``: sync_state columns, named by the poller's own code (never by input)."""
        with self._tx() as db:
            db.execute(f"UPDATE sync_state SET {', '.join(f'{column} = ?' for column in values)} WHERE shop_id = ?",
                       (*values.values(), shop_id))

    # -------------------------------------------------------------- reports (server)

    def orders_daily(self, d_from: str, d_to: str) -> list[dict]:
        return self._rows("""
            SELECT shop_id, day AS date, '' AS channel,
                   COUNT(*) AS orders_created, SUM(gmv) AS gmv_created,
                   SUM(paid) AS orders_paid, SUM(gmv * paid) AS gmv_paid,
                   SUM(status = 'CANCELLED') AS orders_cancelled, SUM(gmv * (status = 'CANCELLED')) AS gmv_cancelled,
                   SUM(status = 'COMPLETED') AS orders_completed, SUM(gmv * (status = 'COMPLETED')) AS gmv_completed,
                   SUM(items * paid) AS items_sold
            FROM orders WHERE day BETWEEN ? AND ? GROUP BY shop_id, day ORDER BY shop_id, day""", d_from, d_to)

    def returns_daily(self, d_from: str, d_to: str) -> list[dict]:
        return self._rows("""
            SELECT shop_id, day AS date, COUNT(*) AS returns, SUM(refund_amount) AS refund_amount
            FROM returns WHERE status != 'CANCELLED' AND day BETWEEN ? AND ?
            GROUP BY shop_id, day ORDER BY shop_id, day""", d_from, d_to)

    def reasons(self, d_from: str, d_to: str) -> list[dict]:
        return self._rows("""
            SELECT shop_id, 'cancel' AS kind, cancel_reason AS reason, COUNT(*) AS count
            FROM orders WHERE status = 'CANCELLED' AND day BETWEEN ? AND ? GROUP BY shop_id, cancel_reason
            UNION ALL
            SELECT shop_id, 'return', reason, COUNT(*)
            FROM returns WHERE status != 'CANCELLED' AND day BETWEEN ? AND ? GROUP BY shop_id, reason
            ORDER BY shop_id, kind, reason""", d_from, d_to, d_from, d_to)

    def sku_sales(self, d_from: str, d_to: str) -> list[dict]:
        return self._rows("""
            SELECT shop_id, sku, MAX(product) AS product, SUM(qty) AS qty, SUM(gmv) AS gmv, SUM(returned) AS returned
            FROM (SELECT i.shop_id, i.sku, i.product, i.qty, i.gmv, 0 AS returned
                  FROM order_items i JOIN orders o USING (shop_id, order_sn)
                  WHERE o.paid = 1 AND o.day BETWEEN ? AND ?
                  UNION ALL
                  SELECT i.shop_id, i.sku, i.product, 0, 0, i.qty
                  FROM return_items i JOIN returns r USING (shop_id, return_sn)
                  WHERE r.status != 'CANCELLED' AND r.day BETWEEN ? AND ?)
            GROUP BY shop_id, sku ORDER BY shop_id, sku""", d_from, d_to, d_from, d_to)

    def ads_daily(self, d_from: str, d_to: str) -> list[dict]:
        return self._rows("""
            SELECT shop_id, day AS date, expense, impressions, clicks, orders, gmv, direct_orders, direct_gmv
            FROM ads_daily WHERE day BETWEEN ? AND ? ORDER BY shop_id, day""", d_from, d_to)

    def products(self, shop_id: str) -> dict:
        rows = self._rows("SELECT item_id, model_id, sku, name, variant, price, stock, status FROM products "
                          "WHERE shop_id = ? ORDER BY name, item_id, model_id", shop_id)
        state = self._rows("SELECT products_synced_at FROM sync_state WHERE shop_id = ?", shop_id)
        return {"rows": rows, "synced_at": state[0]["products_synced_at"] if state else None}

    def sync_status(self) -> dict[str, dict]:
        """``shop_id -> {synced_at, error, oldest_date}`` of every shop the poller has seen."""
        rows = self._rows("SELECT shop_id, synced_at, error, (SELECT MIN(day) FROM orders o "
                          "WHERE o.shop_id = s.shop_id) AS oldest_date FROM sync_state s")
        return {row.pop("shop_id"): row for row in rows}
