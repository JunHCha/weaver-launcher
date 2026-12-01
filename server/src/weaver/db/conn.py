"""Connection type shared by stores: rows are returned as dicts."""

import psycopg
from psycopg.rows import DictRow

Conn = psycopg.Connection[DictRow]
AsyncConn = psycopg.AsyncConnection[DictRow]
