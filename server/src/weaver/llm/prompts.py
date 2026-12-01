"""Which code prompt an LLM call used, and its version (ADR-054 ``prompt_version``).

Every call purpose (the ``task`` passed to ``LlmClient``) is declared here with
the system prompt templates it may send, where they live in the code and which
inputs travel with them. A call is matched to its template when sent, and the
template's SHA-256 is the version recorded on its ``llm_call`` row.

A prompt that embeds a per-call fragment (``loom.approve`` embeds the
dictionary's tag rules) is declared with ``SLOT`` in place of that fragment, so
its version stays the version of the code template: two calls with different
dictionaries share it, and editing the template's fixed text makes a new one.
The fragment is listed in ``inputs`` instead. A system prompt matching no
declared template (a new purpose not yet listed, or a test double) is recorded
under its purpose with the hash of the body actually sent, and an empty path.

Only hashes and code locations are stored, never a prompt body: bodies may
carry dictionary names or other private text. An unmatched purpose is logged
once per process; a test checks that every purpose the code passes to an LLM
client is declared here.
"""

import logging
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache

from weaver.tracking.llm import prompt_version_of as version_of

logger = logging.getLogger(__name__)

#: Marks a per-call fragment inside a declared template.
SLOT = "\x00"


@dataclass(frozen=True)
class PromptSpec:
    prompt_id: str
    purpose: str
    path: str
    symbol: str
    inputs: tuple[str, ...]
    template: Callable[[], str]


@dataclass(frozen=True)
class PromptRef:
    """The prompt version a call used (what ``llm_call`` points at)."""

    prompt_id: str
    version: str
    path: str
    symbol: str
    inputs: tuple[str, ...]


def _spinner_revise() -> str:
    from weaver.spinner.reviser import SYSTEM_PROMPT

    return SYSTEM_PROMPT


def _loom_polish() -> str:
    from weaver.loom.summary import POLISH_PROMPT

    return POLISH_PROMPT


def _loom_summary() -> str:
    from weaver.loom.summary import SUMMARY_PROMPT

    return SUMMARY_PROMPT


def _loom_call_summary() -> str:
    from weaver.loom.summary import CALL_SUMMARY_PROMPT

    return CALL_SUMMARY_PROMPT


def _loom_summary_batch() -> str:
    from weaver.loom.summary import SUMMARY_PROMPT
    from weaver.loom.summary_batch import BATCH_RULES

    return SUMMARY_PROMPT + BATCH_RULES


def _loom_call_summary_batch() -> str:
    from weaver.loom.summary import CALL_SUMMARY_PROMPT
    from weaver.loom.summary_batch import BATCH_RULES

    return CALL_SUMMARY_PROMPT + BATCH_RULES


def _loom_approve(action: str) -> Callable[[], str]:
    def template() -> str:
        from weaver.loom.summary_review import approve_prompt

        return approve_prompt(action, SLOT)

    return template


def _loom_bootstrap() -> str:
    from weaver.loom.reextract import BOOTSTRAP_PROMPT

    return BOOTSTRAP_PROMPT


def _wiki_human_edit() -> str:
    from weaver.wiki.prompts import HUMAN_EDIT_PROMPT

    return HUMAN_EDIT_PROMPT


def _wiki_human_edit_tree() -> str:
    from weaver.wiki.prompts import HUMAN_EDIT_TREE_PROMPT

    return HUMAN_EDIT_TREE_PROMPT


def _wiki_compile() -> str:
    from weaver.wiki.compiler import COMPILE_PROMPT

    return COMPILE_PROMPT


def _wiki_batch() -> str:
    from weaver.wiki.prompts import BATCH_PROMPT

    return BATCH_PROMPT


def _wiki_documents() -> str:
    from weaver.wiki.prompts import DOCUMENT_PROMPT

    return DOCUMENT_PROMPT


def _wiki_feedback() -> str:
    from weaver.wiki.prompts import FEEDBACK_PROMPT

    return FEEDBACK_PROMPT


_SRC = "server/src/weaver/"
_SUMMARY_INPUTS = ("script", "source_text", "contact_name", "dictionary_context")
_APPROVE_INPUTS = (
    "dictionary_tag_rules (in the system prompt)",
    "dictionary_tag_context",
    "body",
    "questions",
    "answers",
    "feedback",
    "open_requests",
    "existing_schedules",
    "contact_name",
    "approval_and_source_times",
)

#: Every purpose's system prompt templates, in match order per purpose.
REGISTRY: tuple[PromptSpec, ...] = (
    PromptSpec(
        "spinner.revise",
        "spinner.revise",
        _SRC + "spinner/reviser.py",
        "SYSTEM_PROMPT",
        ("segments", "hints"),
        _spinner_revise,
    ),
    PromptSpec(
        "loom.polish",
        "loom.polish",
        _SRC + "loom/summary.py",
        "POLISH_PROMPT",
        ("script", "contact_name", "dictionary_context"),
        _loom_polish,
    ),
    PromptSpec(
        "loom.summary",
        "loom.summary",
        _SRC + "loom/summary.py",
        "SUMMARY_PROMPT",
        _SUMMARY_INPUTS,
        _loom_summary,
    ),
    PromptSpec(
        "loom.summary.call",
        "loom.summary",
        _SRC + "loom/summary.py",
        "CALL_SUMMARY_PROMPT",
        (*_SUMMARY_INPUTS, "segments"),
        _loom_call_summary,
    ),
    PromptSpec(
        "loom.summary_batch",
        "loom.summary_batch",
        _SRC + "loom/summary_batch.py",
        "SUMMARY_PROMPT + BATCH_RULES",
        ("sources[]: " + ", ".join(_SUMMARY_INPUTS),),
        _loom_summary_batch,
    ),
    PromptSpec(
        "loom.summary_batch.call",
        "loom.summary_batch",
        _SRC + "loom/summary_batch.py",
        "CALL_SUMMARY_PROMPT + BATCH_RULES",
        ("sources[]: " + ", ".join((*_SUMMARY_INPUTS, "segments")),),
        _loom_call_summary_batch,
    ),
    PromptSpec(
        "loom.approve",
        "loom.approve",
        _SRC + "loom/summary_review.py",
        "approve_prompt('approve', ...)",
        _APPROVE_INPUTS,
        _loom_approve("approve"),
    ),
    PromptSpec(
        "loom.approve.edit",
        "loom.approve",
        _SRC + "loom/summary_review.py",
        "approve_prompt('edit', ...)",
        _APPROVE_INPUTS,
        _loom_approve("edit"),
    ),
    PromptSpec(
        "loom.reextract_bootstrap",
        "loom.reextract_bootstrap",
        _SRC + "loom/reextract.py",
        "BOOTSTRAP_PROMPT",
        ("tags", "wiki_pages", "dictionary"),
        _loom_bootstrap,
    ),
    PromptSpec(
        "wiki.human_edit",
        "wiki.human_edit",
        _SRC + "wiki/prompts.py",
        "HUMAN_EDIT_PROMPT",
        ("dictionary_tag_context", "hunks", "threads"),
        _wiki_human_edit,
    ),
    PromptSpec(
        "wiki.human_edit.tree",
        "wiki.human_edit",
        _SRC + "wiki/prompts.py",
        "HUMAN_EDIT_TREE_PROMPT",
        ("dictionary_tag_context", "hunks", "threads"),
        _wiki_human_edit_tree,
    ),
    PromptSpec(
        "wiki.compile",
        "wiki.compile",
        _SRC + "wiki/compiler.py",
        "COMPILE_PROMPT",
        ("page", "evidence"),
        _wiki_compile,
    ),
    PromptSpec(
        "wiki.compile_batch",
        "wiki.compile_batch",
        _SRC + "wiki/prompts.py",
        "BATCH_PROMPT",
        ("threads", "digest_targets", "existing_pages", "section_scope"),
        _wiki_batch,
    ),
    PromptSpec(
        "wiki.compile_documents",
        "wiki.compile_documents",
        _SRC + "wiki/prompts.py",
        "DOCUMENT_PROMPT",
        ("rules_version", "documents", "digest_targets"),
        _wiki_documents,
    ),
    PromptSpec(
        "wiki.feedback",
        "wiki.feedback",
        _SRC + "wiki/prompts.py",
        "FEEDBACK_PROMPT",
        ("feedback", "document", "bullets", "threads"),
        _wiki_feedback,
    ),
)


@lru_cache(maxsize=64)
def _pattern(template: str) -> re.Pattern[str]:
    return re.compile(".*".join(map(re.escape, template.split(SLOT))), re.DOTALL)


def identify(purpose: str, system: str) -> PromptRef:
    """The declared template ``system`` was built from (or the body itself)."""
    for spec in REGISTRY:
        if spec.purpose != purpose:
            continue
        template = spec.template()
        if _pattern(template).fullmatch(system):
            return PromptRef(
                spec.prompt_id,
                version_of(template),
                spec.path,
                spec.symbol,
                spec.inputs,
            )
    _warn_unlisted(purpose)
    return PromptRef(purpose, version_of(system), "", "", ())


_warned: set[str] = set()
_warned_lock = threading.Lock()


def _warn_unlisted(purpose: str) -> None:
    """Once per purpose: a body-hash version per call can grow without bound."""
    with _warned_lock:
        if purpose in _warned:
            return
        _warned.add(purpose)
    logger.warning(
        "LLM purpose %s sent a system prompt no REGISTRY template matches",
        purpose,
    )
