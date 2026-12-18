# Knowledge base

Articles, runbooks, policies and reply macros, one Markdown file each. `copilot ingest`
re-indexes files whose content changed and removes files that were deleted.

Front matter fields: `title`, `doc_type` (article | runbook | policy | macro),
`product_area` (billing | access | dashboard | integrations | exports | account | incidents |
general), `plans` (empty means every plan), `effective_date`.

The document id is the path without `.md` (e.g. `billing/duplicate-charges`), and a chunk is
cited as `[billing/duplicate-charges:2]`. Chunks follow headings, so keep one procedure under
one heading.

Policy numbers (the auto-refund limit and others) are also enforced in code by OPA. A test
fails the build if the two disagree, so change both together.
