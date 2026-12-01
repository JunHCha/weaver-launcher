"""The worker's domain work (ADR-054): the Source chain, the LLM gate and repair.

``weaver.work.assemble`` wires it from configuration; ``weaver.jobs.service``
registers it with the worker and the scheduler. ``weaver.work.legacy`` is the
temporary ``LegacyTick`` that PR-6 removes.
"""
