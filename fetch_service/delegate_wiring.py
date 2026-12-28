"""wiring into the delegate library (casuconsulto/delegate).

two seams, both real:

1. capability advertisement. /capabilities carries the delegate
   shape {name, version, attributes} verbatim, so a delegate
   master can ingest this instance as advertising `fetch` with
   its kinds and version. peers in fetch's own routing are
   checked the same way: capability first, then wall state,
   then preference.

2. embedded handler. a consumer that embeds delegate_master's
   Master can register fetch as a local handler, so a relay
   control message with capability `fetch` runs a fetch job here
   and replies with the artifact files — the same handler seam
   echo/render-stub use. payload: {kind, payload, visited?}.

the go delegate-agent's handlers are compiled in; fetch is a
python service, so on a machine running the agent the fetch
service runs beside it and is discovered by its hello/capability
surface, not inside the binary. named honestly rather than faked.
"""

from __future__ import annotations

import threading

CAPABILITY = "fetch"


def capability_advertisement(service) -> dict:
    return service.capabilities()["capabilities"][0]


def peers_from_master(master):
    """delegate list -> fetch peers, for instances advertising fetch.

    master.query_delegates is the delegate library's enumeration;
    endpoint attributes carry the fetch base url when the
    advertisement included one.
    """
    from .config import Peer
    peers = []
    for view in master.query_delegates({"capability": CAPABILITY}):
        attrs = {}
        for detail in view.get("effective_capability_details", []):
            if detail.get("name") == CAPABILITY:
                attrs = detail.get("attributes") or {}
        url = attrs.get("fetch_url") or view.get("endpoint")
        if url:
            peers.append(Peer(view["name"], url.rstrip("/")))
    return peers


def register_with_master(master, service):
    """mount fetch on a delegate_master Master as a local handler."""

    def handler(ctx):
        payload = ctx.payload or {}
        view = service.submit(
            payload.get("kind", ""), payload.get("payload") or {},
            visited=payload.get("visited"),
            origin=payload.get("origin"))
        final = None
        for update in service.subscribe(view["job_id"]):
            if update is None:
                continue
            ctx.progress(update["status"])
            final = update
            if ctx.cancelled():
                service.cancel(view["job_id"])
        if final["status"] != "done":
            return {"status": "failed",
                    "failure_class": {
                        "wall": "environment",
                        "permanent": "terminal",
                        "transient": "ordinary",
                    }.get(final.get("failure_class"), "ordinary"),
                    "error": final.get("error")}, []
        paths = []
        for meta in final["result"]["artifacts"]:
            path = service.store.artifact_dir(view["job_id"]) / \
                meta["name"]
            paths.append(str(path))
        return {"status": "complete", "result": final["result"]}, paths

    master.register_local_handler(CAPABILITY, handler)
    return handler


def try_import_delegate_master():
    try:
        import delegate_master
        return delegate_master
    except ImportError:
        return None
