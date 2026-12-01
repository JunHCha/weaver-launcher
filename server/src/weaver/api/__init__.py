"""``weaver api``: one process serving the phone API and the local web UI.

``weaver.api.app`` assembles the routes over one ``Database`` and wraps them
once per listener; ``weaver.api.serve`` runs the listeners in one event loop.
"""
