"""DeckCast backend package.

A proper regular package (this __init__.py present) so that
`import backend.cast_session` in main.py resolves unambiguously and the
relative import `from .cast_transport import ...` inside cast_session.py
works reliably under Decky's plugin loader.
"""
