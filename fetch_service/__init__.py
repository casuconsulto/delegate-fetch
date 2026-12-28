"""delegate-fetch: a delegable fetch service with kind adapters.

one service, installed on every machine that should fetch. each
source kind is a registered adapter with its own payload schema and
caps; the registry is the scope. core knows jobs, caps, audit, and
results — it knows nothing about youtube, articles, or media.
"""

__version__ = "0.1.0"
PROTOCOL_VERSION = 1
