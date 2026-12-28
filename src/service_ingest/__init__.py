"""Sentinel's service ingestors: what each project's hosting, database, search and traffic look
like now, for the Integrations page.

Railway (deployments), Render (service and deploys), Supabase (project status and service
health), Search Console (clicks and impressions) and GA4 (users, sessions and page views) are
read here into service_reads. Stripe and Gumroad are not read again: the Integrations page shows
what Ledger (src/ledger) already reads. GitHub has its own ingestor (src/github_ingest.py).

Everything here only reads: GET requests, plus the read-only queries that need a POST (Railway's
GraphQL query, Search Console's searchanalytics.query and GA4's runReport). See README: Service
ingestors.
"""
