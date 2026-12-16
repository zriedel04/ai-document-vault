"""Ask the Vault's ranking of a question: the part of retrieval that decides which chunks it
considers, and in what order, before neighbours are loaded and the sources packed (plan section 8,
steps 1 to 4 and 6).

One definition, used by Ask the Vault (:mod:`vault.answers.ask`) and by the retrieval evaluation's
``ask`` mode (:mod:`vault.retrieval.evaluation`), so what is measured is what Ask uses:

- :func:`question_match` turns a question into a keyword match that finds a chunk holding *any*
  of its terms (``build_match(any_term=True)``: a question is a sentence, and requiring every word
  would find almost nothing), within :data:`MAX_QUESTION_CHARS` and :data:`MAX_QUESTION_TERMS`;
- :func:`rank_for_answer` lists the matching chunks of the documents in use, best BM25 first, up to
  ``[retrieval] keyword_candidates`` (:func:`vault.retrieval.keyword.rank_chunks`), puts them
  through Reciprocal Rank Fusion with an empty vector list (:func:`vault.retrieval.fusion.fuse`,
  which keeps their order, so the vector list joins here when an embedding model is chosen) and
  then the per-document cap (``max_chunks_per_document``).
"""

from __future__ import annotations

from typing import Final

from sqlalchemy import Connection

from vault.core.config import RetrievalSettings
from vault.retrieval.fusion import FusedHit, Hit, cap_per_document, fuse
from vault.retrieval.keyword import RankedChunk, build_match, rank_chunks

# Far above a typed question, and the bound on the work one question asks of the index.
MAX_QUESTION_CHARS: Final = 2000
MAX_QUESTION_TERMS: Final = 64


def question_match(question: str) -> str | None:
    """The keyword match of ``question``, or ``None`` when it has no letter or digit (nothing can
    match it). A question over the limits raises :class:`vault.retrieval.keyword.QueryError`."""
    return build_match(
        question, any_term=True, max_chars=MAX_QUESTION_CHARS, max_terms=MAX_QUESTION_TERMS
    )


def rank_for_answer(
    connection: Connection, match: str, settings: RetrievalSettings
) -> tuple[tuple[RankedChunk, ...], tuple[FusedHit, ...]]:
    """The keyword list for ``match`` and the fused, capped ranking made from it, best first.

    ``connection`` is the caller's snapshot, so the chunks it loads next agree with the list."""
    ranked = rank_chunks(connection, match, settings.keyword_candidates)
    keyword = [Hit(chunk.chunk_id, chunk.document_id) for chunk in ranked]
    return ranked, cap_per_document(fuse(keyword, (), settings), settings)
