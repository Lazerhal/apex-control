"""Sentinel's service ingestors: what each project's hosting, database and search look like now,
for the Integrations page.

Railway (deployments), Render (service and deploys), Supabase (project status and service
health) and Search Console (clicks and impressions) are read here into service_reads. Stripe and
Gumroad are not read again: the Integrations page shows what Ledger (src/ledger) already reads.
GitHub has its own ingestor (src/github_ingest.py).

Everything here only reads: GET requests, plus the two read-only queries that need a POST
(Railway's GraphQL query and Search Console's searchanalytics.query). See README: Service
ingestors.
"""
