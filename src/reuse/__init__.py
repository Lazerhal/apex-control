"""Oracle's shared component and reuse registry (reusable_assets): what one project has that another
could use.

- patterns.py: the known cross-project patterns the registry starts with, and how to recognize each
- check.py: puts them in the registry, finds where each project has one, and checks that what the
  registry points to is still there. The reuse-check job runs it every hour
- suggest.py: the cross-project suggestions, made every day by the reuse-suggestions job. match.py has
  the rules, and wording.py lets the local model say why one fits

The Reuse page (src/api/routers/reuse.py) shows it all and edits the entries.
"""
