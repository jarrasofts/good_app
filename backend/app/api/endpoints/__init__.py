"""HTTP endpoint modules.

Each module owns exactly one resource and exports a module-level `router`. They
are assembled -- with the correct prefixes and, critically, the correct order --
in `app.api.router`.
"""
