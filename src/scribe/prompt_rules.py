"""Fixed lists and limits of the prompt archive (src/scribe/prompt_archive.py). The database checks
the same lists."""

# Where an entry came from: a merged Forge request, a Scout report Hunter kept, or typed in
SOURCES = ("forge", "scout", "manual")
# What the prompt was for
KINDS = ("build", "research", "review", "writing", "planning", "other")

MAX_TITLE = 120
MAX_PROMPT = 50_000
MAX_RESULT = 50_000
MAX_NOTE = 2_000
MAX_MODEL = 100
MAX_PROVIDER = 50
MAX_LINK = 500
MAX_TAGS = 20
MAX_TAG = 40
