"""Shared DB connection helper (reads /home/vamsi/Dev/Projects/.env)."""
import os
import psycopg2

ENV_PATH = "/home/vamsi/Dev/Projects/.env"

def load_env():
    env = {}
    with open(ENV_PATH) as f:
        for line in f:
            line = line.strip()
            if line.startswith("TIMESCALE_") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip("'\"")
    return env

def connect(dbname="market_data"):
    env = load_env()
    kw = dict(host=env.get("TIMESCALE_HOST", "192.168.0.201"),
              port=int(env.get("TIMESCALE_PORT", 5432)),
              dbname=dbname,
              user=env.get("TIMESCALE_USER", "postgres"),
              connect_timeout=10)
    pw = env.get("TIMESCALE_PASSWORD")
    if pw is not None:
        kw["password"] = pw
    conn = psycopg2.connect(**kw)
    return conn
