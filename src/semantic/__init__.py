"""Semantic search: finds what APEX holds about every project by meaning, not by the same words.

- sources.py: what is searched (findings, reuse registry entries, ideas, notes...) and its text
- embedder.py: turns text into vectors, with a local model on this PC's GPU
- index.py: keeps semantic_chunks in step with the sources (the hourly semantic-index job)
- search.py: the search itself, over pgvector. closest and similar_items are what the reuse
  registry, cross-project suggestions and finding de-duplication build on

It needs the pgvector extension in APEX's Postgres. Without it the job is skipped and a search
says so; nothing else in APEX depends on it. Set up, use and check: README, Semantic search.
"""
