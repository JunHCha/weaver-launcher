"""PostgreSQL access for the API, worker and scheduler (ADR-054).

Modules are imported explicitly (``weaver.db.database``, ``weaver.db.migrate``)
so that queue and event modules can depend on the clock and lock helpers here
without import cycles.
"""
