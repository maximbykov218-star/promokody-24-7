"""Aggregate-only audience estimates. Never persist identifiers or per-user events."""
from datetime import date, timedelta
import hashlib
import hmac
import math

P = 12
M = 1 << P
EMPTY = "00" * M

def periods(day):
    day = date.fromisoformat(day)
    return (("day",day.isoformat()), ("week",(day-timedelta(days=day.weekday())).isoformat()),
            ("month",day.replace(day=1).isoformat()))

def register(key, period, user_id):
    """Period-separated keyed HLL contribution, discarded after aggregate merge."""
    value = int.from_bytes(hmac.digest(key, f"audience-v1:{period[0]}:{period[1]}:{user_id}".encode(), "sha256")[:8], "big")
    idx = value >> (64-P)
    tail = value & ((1 << (64-P))-1)
    return idx, (64-P)-tail.bit_length()+1

def estimate(raw):
    values = bytes.fromhex(raw)
    if len(values)!=M or max(values, default=0)>64-P+1:
        raise ValueError("Invalid aggregate registers")
    zeros = values.count(0)
    if zeros == M:
        return 0
    approx = (0.7213/(1+1.079/M))*M*M/sum(2.0**(-x) for x in values)
    if zeros and approx < 2.5*M:
        approx = M*math.log(M/zeros)
    return round(approx)

class Audience:
    def __init__(self,db,key):
        self.db=db
        self.key=key

    def init(self):
        with self.db.connect() as conn:
            self.db.execute(conn, """CREATE TABLE IF NOT EXISTS audience_aggregates (
                 period_type TEXT NOT NULL, period_start TEXT NOT NULL,
                 registers TEXT NOT NULL, interactions BIGINT NOT NULL DEFAULT 0,
                 PRIMARY KEY(period_type, period_start))""")
            self.db.execute(conn, """CREATE TABLE IF NOT EXISTS audience_meta (
                 name TEXT PRIMARY KEY, value TEXT NOT NULL)""")
            from promo_db import today
            self.db.execute(conn, "INSERT INTO audience_meta(name,value) VALUES ('start',?) ON CONFLICT(name) DO NOTHING", (today(),))

    def observe(self,user_id,day):
        entries=[(period,register(self.key,period,user_id)) for period in periods(day)]
        with self.db.connect() as conn:
            if not self.db.url:
                self.db.execute(conn,"BEGIN IMMEDIATE")
            for (kind,start),(idx,rank) in entries:
                self.db.execute(conn,"INSERT INTO audience_aggregates(period_type,period_start,registers) VALUES (?,?,?) ON CONFLICT(period_type,period_start) DO NOTHING",
                                (kind,start,EMPTY))
                # Serialize updates of this aggregate; no ID or hash is written to storage.
                row=self.db.execute(conn,"SELECT registers FROM audience_aggregates WHERE period_type=? AND period_start=?"+(" FOR UPDATE" if self.db.url else ""), (kind,start)).fetchone()
                values=bytearray.fromhex(row["registers"])
                values[idx]=max(values[idx],rank)
                self.db.execute(conn,"UPDATE audience_aggregates SET registers=?, interactions=interactions+1 WHERE period_type=? AND period_start=?",
                                (values.hex(),kind,start))
            cutoff=(date.fromisoformat(day)-timedelta(days=40)).isoformat()
            self.db.execute(conn,"DELETE FROM audience_aggregates WHERE period_start < ?",(cutoff,))

    def report(self,day):
        with self.db.connect() as conn:
            start=self.db.execute(conn,"SELECT value FROM audience_meta WHERE name='start'").fetchone()["value"]
            results=[]
            for kind,period in periods(day):
                row=self.db.execute(conn,"SELECT registers, interactions FROM audience_aggregates WHERE period_type=? AND period_start=?",(kind,period)).fetchone()
                results.append((estimate(row["registers"]),int(row["interactions"])) if row else (0,0))
            return start,results
