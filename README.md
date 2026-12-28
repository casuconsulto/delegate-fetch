# delegate-fetch

a fetch service that runs on every machine that should fetch, and
delegates jobs between those machines. give any instance a job —
a youtube transcript, an article's text, a media download — and
it fetches locally or hands the job to a peer instance that can,
for example a laptop on a residential connection when a server's
datacenter ip is blocked by youtube. results come back as files
with sha256 hashes, pushed to subscribers when done.

terms, briefly: an **instance** is one running copy of this
service on one machine. a **kind** is a type of fetch
(`youtube-transcript`, `article-text`, `media`), each implemented
by an **adapter** with its own payload schema and size/time caps.
a **peer** is another instance this one may delegate to. the
**visited chain** is the list of instances a job has already been
through; a job is never delegated back to a visited instance.

## why delegation needs no approval

sending a job to a peer asks for a very specific, constrained
type of work. the adapter's payload schema and caps are the
scope, and scope is the control: a job can only name fields the
schema declares (unknown fields are refused, so cookies and
credentials cannot be smuggled in), only fetch public content,
and only within worker-side size, file, rate, and time caps.
installing the service, adding a peer, or adding a kind adapter
widens scope — those are decisions for whoever owns the machine.
jobs inside an installed adapter are not, so they never ask.
every job is written to an append-only audit log instead.

there is no arbitrary-url kind. the adapter registry is the
scope: an unknown kind fails loud, and adding a kind means
installing a new adapter.

## kinds

| kind | payload | result |
|---|---|---|
| `youtube-transcript` | `{url, format?: md\|txt\|srt\|vtt\|json, lang?}` | transcript file |
| `article-text` | `{url, max_bytes?}` | readable article text (markdown) |
| `media` | `{url, format?: auto\|video\|audio\|image\|text, max_bytes?}` | downloaded file(s), or post as markdown for `text` |

`media` generalizes mu's `/dl` discord command (the casu-dl
service): yt-dlp for video/audio, gallery-dl for
images/carousels, metadata + og-tag scrape for post text, guarded
direct fetch for direct-media urls. it does not recompress to
discord's attachment cap — fitting output to a consumer is the
consumer's job. `youtube-transcript` carries over transcript-dl's
rendering. public content only, no cookies, no credentials, ever.

every url passes an ssrf guard: http/https only, no credentials
in the url, host must resolve only to public addresses, redirects
re-validated per hop. a host resolving to a non-public address
classifies as wall, not permanent: that instance's dns may be a
fake-ip egress proxy answering public names from a private range
(the vm's dns answers from `198.18.0.0/15`), and another instance
may resolve honestly. operators on such a network can allow the
fake-ip range explicitly with `"ssrf_allow_cidrs":
["198.18.0.0/15"]` in config. known residual: dns is checked,
then the http client resolves again, so a rebinding host could
answer differently the second time; pinning the checked address
needs a custom tls stack and is not done here.

## routing and failure

routing filters candidate instances by capability (kind
registered and its tools installed) and wall state, then orders
survivors by preference: `kind_preferences` per kind, else
`preference`, else self first then peers in config order. that is
how youtube transcripts can prefer the residential laptop while
everything else stays local.

failures classify into three shared classes (pond's taxonomy,
via the delegate job pattern):

- **wall** (pond `environment`): this instance cannot fetch this
  source now — ip blocked, bot wall, rate wall, missing tool.
  the job re-delegates to the next candidate without consuming
  an attempt, the instance is excluded for this job, and its
  per-instance-per-source circuit breaker streak grows (opens
  after 3 walls for 30m, doubling to 4h, one half-open probe,
  success resets).
- **permanent** (pond `terminal`): private/removed content, no
  captions, bad url, unknown kind. fails immediately, reason
  named.
- **transient** (pond `ordinary`): network blip, 5xx, timeout.
  consumes an attempt, up to the cap (default 3).

adapters classify source errors into these classes; core routes
on the class only. delegates can delegate further, never back to
a visited instance, hop cap default 4.

## api

plain http + json, server-sent events for subscribe. no polling
anywhere: submit returns a job id, completion pushes.

| route | what |
|---|---|
| `GET /health` | `{ok, version, instance, kinds}` |
| `GET /capabilities` | kinds with schema/caps/availability, service version, peers, breaker states, delegate-shaped capability advertisement |
| `POST /jobs` | `{kind, payload, visited?, origin?, idempotency_key?}` → 202 job |
| `GET /jobs/{id}` | job state |
| `GET /jobs/{id}/events` | sse stream of job states until terminal |
| `GET /jobs/{id}/artifact` | primary artifact bytes (`x-artifact-sha256` header) |
| `GET /jobs/{id}/artifacts/{name}` | named artifact bytes |
| `POST /jobs/{id}/cancel` | cancel (running adapters finish but are discarded) |
| `GET /audit?limit=` | recent audit lines |
| `POST /admin/update` | self-update from releases, then restart |

auth: tailscale presence is the auth. by default the service
only answers loopback and tailnet source addresses
(`100.64.0.0/10`, `fd7a:115c:a1e0::/48`); enrollment is
installing on a tailnet machine and adding it to peers. bind the
tailnet address so peers can reach it. never expose it publicly.
an optional shared token (`FETCH_TOKEN`) exists for defense in
depth; it is not the model.

python consumer:

```python
from fetch_service.client import FetchClient

client = FetchClient("http://lenovo:47835")  # tailnet name/address
view, data = client.fetch_artifact(
    "youtube-transcript",
    {"url": "https://www.youtube.com/watch?v=YlpmyvbT9Aw"})
# view["result"]["artifacts"][0]["sha256"] verified against data
# view["result"]["fetched_by"] names the instance that fetched
```

or the cli, against a local instance by default:

```sh
python3 -m fetch_service submit youtube-transcript \
  '{"url": "https://www.youtube.com/watch?v=YlpmyvbT9Aw"}' \
  --out transcript.md
python3 -m fetch_service capabilities
```

## install

linux (systemd user unit; `--system` for `/opt` + system unit):

```sh
curl -fsSLO https://raw.githubusercontent.com/casuconsulto/delegate-fetch/main/install/install-linux.sh
sh install-linux.sh --bind <tailnet-address> --instance <name>
```

windows (logon scheduled task, restarts on failure):

```powershell
Invoke-WebRequest https://raw.githubusercontent.com/casuconsulto/delegate-fetch/main/install/install-windows.ps1 -OutFile install-windows.ps1
powershell -ExecutionPolicy Bypass -File install-windows.ps1 -Bind <tailnet-address> -Instance <name>
```

both download the latest release, verify its sha256, install
into `~/.local/share/delegate-fetch` (linux) or
`%LOCALAPPDATA%\delegate-fetch` (windows), create a venv with the
adapter dependencies from `requirements.txt`, write
`data/config.json`, and start the service on port 47835. then
edit `data/config.json` to add peers and preferences, and restart:

```json
{
  "instance_name": "vm",
  "bind": "100.x.y.z",
  "port": 47835,
  "install_dir": "/home/you/.local/share/delegate-fetch",
  "peers": [{"name": "lenovo", "url": "http://100.a.b.c:47835"}],
  "preference": [],
  "kind_preferences": {"youtube-transcript": ["lenovo", "vm"]}
}
```

ffmpeg on PATH helps `media` (yt-dlp stream merging, mp3
extraction); without it those specific downloads fail classified,
everything else works. an instance missing yt-dlp/gallery-dl/
youtube-transcript-api advertises that kind unavailable and jobs
route elsewhere.

run from a checkout instead:

```sh
pip install -r requirements.txt
FETCH_BIND=127.0.0.1 python3 -m fetch_service serve
```

## self-update

instances check github releases every 6 hours by default
(`update_check_secs`, 0 disables) and converge themselves:
download the release zip, verify sha256 against the release's
`.sha256` asset, stage it under `versions/<ver>`, boot-health
check the staged code, swap `current.txt`, restart through
`launcher.py`. a staged version that fails health never swaps
in; a swapped-in version that later fails boot health falls
back to `previous.txt` in the launcher. downgrades are refused;
rollback to the previous version is the only way back
(`python3 -m fetch_service rollback`). version is advertised in
`/capabilities`, so a peer that has not converged is visible.
updating what is deployed is edit, commit, push, release.

## delegate library wiring

this composes with the delegate library
(github.com/casuconsulto/delegate) two ways. `/capabilities`
carries the delegate capability shape `{name: "fetch", version,
attributes: {kinds, instance}}` verbatim, so a delegate master
can enumerate fetch instances by capability.
`fetch_service.delegate_wiring.register_with_master(master,
service)` mounts fetch as a local handler on an embedded
`delegate_master.Master`, so a relay control message with
capability `fetch` and payload `{kind, payload}` runs a job and
replies with artifact files; `peers_from_master(master)` turns
the delegate list into fetch peers. the go delegate-agent's
handlers are compiled in and fetch is python, so on a machine
running the agent this service runs beside it, discovered by its
capability surface rather than inside the binary.

## structure

```
fetch_service/
  core.py            jobs, routing, taxonomy handling, subscribe
  adapters/          kind registry (dispatch table) + 3 adapters
    youtube.py       youtube-transcript (from transcript-dl)
    article.py       article-text (stdlib extraction)
    media.py         media (from casu-dl / mu /dl)
  breaker.py         per-instance-per-source circuit breaker
  store.py           sqlite jobs/breakers, artifact files, audit jsonl
  server.py          http + sse surface, tailnet allowlist
  peer.py            peer submit/subscribe/artifact pull (sha-verified)
  client.py          consumer client, no polling
  updater.py         release self-update, staged swap, rollback
  delegate_wiring.py delegate library seams
  config.py          config.json + env
  ssrf.py            ssrf guard (from casu-dl, tightened)
launcher.py          installed-layout boot + health fallback
install/             linux systemd + windows powershell installers
scripts/build_release.py
tests/               unittest, no network
```

language choice: python, because the things this generalizes
(transcript-dl, casu-dl) and the delegate master library are
python, the core is stdlib-only so it installs anywhere python
does, and adapter tools (yt-dlp, gallery-dl,
youtube-transcript-api) are python packages invoked as
subprocesses or imports. the wire protocol is plain http+json+sse,
so a consumer in any language implements the same contract.

## tests

```sh
python3 -m unittest discover -s tests -v
```

no network: fake adapters, fake dns, fake tool runners, two real
service instances over loopback for routing/delegation, fake
github releases for the updater. covers unknown-kind refusal,
schema-as-scope, ssrf refusals, adapter classification and
rendering, wall re-delegation without attempt consumption,
breaker trip/exclusion/reset, preference routing, visited-chain
no-bounce-back, transient attempt cap, sse subscribe, artifact
hashing, tailnet allowlist, updater hash/health/downgrade/
rollback/zip-slip, and delegate wiring (including against the
real delegate_master when its checkout is beside this one).
