"""Pipeline state tracking: stage runs, LLM calls, prompt versions, LLM gate.

Stores take a connection (normally ``uow.conn``) and write in the same
transaction as the stage's result, so a result never exists without its state
and vice versa (ADR-054).
"""
