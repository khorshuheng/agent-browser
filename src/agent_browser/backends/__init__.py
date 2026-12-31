"""Browser backends.

Each module here exposes ``async launch(options) -> BrowserHandle`` and owns
everything specific to its browser: process lifecycle, identity, locking.
"""
