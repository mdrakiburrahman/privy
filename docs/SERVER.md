# Server

The server maintains the Azure Relay listener and handles execution jobs, file-transfer operations,
and optional HTTP proxy requests.

## Start from the CLI

Load Relay settings and run:

```bash
privy server
```

Useful options:

```text
--max-workers 32
--recv-timeout-s 1
--proxy-target http://127.0.0.1:8080
--token "$PRIVY_RELAY_TOKEN"
--ttl-seconds 172800
```

Run `privy --help` for the complete option and environment reference.

## Start from Python

```python
from privy import RelayServer

server = RelayServer(
    namespace="my-relay",
    path="privy",
    token="SharedAccessSignature ...",
)
server.serve_forever()
```

Key-based credentials remain supported:

```python
server = RelayServer(
    namespace="my-relay",
    path="privy",
    keyrule="privy-listen",
    key="...",
    ttl_seconds=3600,
)
```

## Expose notebook globals

`mode="inprocess"` executes in the listener interpreter. Seed live notebook objects when
constructing the server:

```python
server = RelayServer(
    namespace="my-relay",
    path="privy",
    token=token_provider,
    inprocess_globals={"spark": spark, "sc": sc},
)
server.serve_forever()
```

In-process calls share globals across requests and capture stdout/stderr per execution thread. They
run concurrently by default. Set `PRIVY_SERIALIZE_INPROCESS=1` to restore one-at-a-time behavior.

In-process execution is for trusted callers and is not an isolation boundary: submitted Python runs
inside the listener interpreter. The POSIX CLI re-executes with sanitized process metadata, protects
the Linux listener from same-user process inspection, and gives subprocess children a scrubbed
environment, but in-process code can still inspect Python process state. Use separate OS
identities/listeners/credentials when callers require different trust boundaries.

## Output logging

By default the listener copies each job's stdout/stderr to its own output as it is produced, each
line prefixed with the first 8 characters of the job id, for example `[3fa9c1d2] building...`. This
makes a long remote command visible in CI step logs.

Command output may contain secrets, and listener logs are often shared. Opt out with
`--no-echo-output`, `PRIVY_ECHO_OUTPUT=0`, or `RelayServer(..., echo_output=False)`. Echoing never
blocks a job: if the log sink is too slow, chunks are dropped and a notice is printed.

## Long-running jobs

Azure Relay requires a listener response in roughly one minute. Privy decouples longer execution
from that response:

1. `submit` starts work and immediately returns a `job_id`.
2. `poll` waits server-side for completion or a short poll deadline.
3. `cancel` makes a best-effort interruption and removes the job handle.

The CLI and `RelayClient.send()` choose this path automatically when `timeout_s` exceeds 55 seconds.
The caller still receives a normal final `ExecResult`.

Finished jobs remain in listener memory for one hour by default. Set `PRIVY_JOB_RETENTION_S` to
change retention. Restarting the listener loses in-memory job handles.

Each long poll occupies a server worker. Keep `max_workers` above expected concurrent client
polling; the default is 32.

## Token refresh and expiry

Pass a callable for long-lived listeners:

```python
server = RelayServer(
    namespace="my-relay",
    path="privy",
    token=lambda: broker.get_current_token(),
)
```

The provider is called before every connection or reconnection. Privy validates expiry and audience
before dialing and logs only the remaining lifetime. If a provider returns the same expired token
after disconnect, the listener exits instead of reconnecting forever. The CLI exit code is `3`.

## Proxy a server-local service

```bash
privy server --proxy-target http://127.0.0.1:8080
```

See [HTTP proxy](PROXY.md) for the client side.

## Screen Control

On Windows, the listener shares the machine's displays, mouse, keyboard, and clipboard with hubs
that hold a Send key for its Hybrid Connection. See [Screen Control](HUB.md#screen-control) for the
viewer. It is on by default when the listener runs in an interactive desktop session, and never
offered in session 0 (services) or on Linux. Turn it off with `--no-screen`, `PRIVY_SCREEN=0`, or
`RelayServer(..., screen=False)`. The startup log says whether it is on and why not.

While anyone is connected, a banner at the top of the primary display names each viewer and whether
they view or control the screen; its **Stop** button ends every session. Each session runs on its
own Relay WebSocket and threads, so it never slows down jobs or file transfers. A listener serves
three sessions at a time, releases any keys or buttons a viewer left pressed when a session ends,
and ends sessions after 60 minutes without activity.

At `-v`, Screen Control logs the Relay accept, hello and setup timings, when it queues `ready`, and
when it queues the first frame. Queued does not mean the viewer received it. Display discovery has
an eight-second deadline. A slow Windows Downloads lookup is optional; the viewer can connect
without an upload destination. If capture produces no first frame within 20 seconds on an available,
unpaused desktop, the listener releases the session. The Windows CLI queues console logging
separately so a paused console cannot stall startup. If that queue fills it reports skipped lines
when it resumes.

## Listener info

A request body of `{"kind": "listener_info"}` returns the listener's host name, OS, user, working
directory, privy version, available runtimes, and job counts without running any code. The
[hub](HUB.md) uses it to probe listeners, so it is logged only at DEBUG. Listeners older than privy
0.2.0 answer it with a `bad_request` execution response, which still proves they are online.
`RelayClient.listener_info()` returns the description, or `None` for such older listeners.
