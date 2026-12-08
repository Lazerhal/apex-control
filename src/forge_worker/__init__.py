"""Forge worker: builds queued change requests with headless Claude Code, one at a time.

Run it with `python -m src.forge_worker`. It reads only its own FORGE_* settings from the
environment (see settings.py) and never reads a .env file.
"""
