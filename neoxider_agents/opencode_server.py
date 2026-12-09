"""OpenCode turns through the shared OpenCode server instead of one `opencode run` client per task.

OpenCode 2.x runs every session inside one background service (`opencode serve --service`, discovered
through `<state>/opencode/service.json`); `opencode run` is only a client of it that costs ~200 MB per
task. With AGENT_OPENCODE_TRANSPORT=server the task owner talks to that server over its HTTP API
itself and spawns no provider process: the same OpenCode agent loop, tools, permissions, skills and MCP
servers run on the server exactly as for `opencode run --auto`.

The turn mirrors the non-interactive `opencode run` client (2.4.0): create or reuse the session with
its location, model and variant, hand over the task environment, subscribe to `/api/event`, send the
prompt with delivery "steer", approve permission requests once (`--auto`), cancel forms the run cannot
answer, follow the session (and its background jobs) to an execution outcome, and interrupt it on
stop. Server events are re-emitted as the JSON lines `opencode run --format json` prints (step_start,
text, tool_use, step_finish, retry, error), so the output filter, dialog journal and usage accounting
read them unchanged. The facade objects below look like the `ProcessTree`/`Popen` pair the turn runner
drives (poll, wait, stdout.read1, kill), so the runner's watchdogs and control polling stay the same.
"""
import base64
import http.client
import json
import os
import queue
import re
import socket
import threading
import time
import urllib.parse
from pathlib import Path

from .inprocess import InProcessProcess, InProcessTree, LineStream

PASSWORD_KEYS = ("OPENCODE_PASSWORD", "OPENCODE_SERVER_PASSWORD", "AGENT_OPENCODE_SERVER_PASSWORD")
EVENT_TYPES = (
    "permission.asked", "form.created", "session.inbox.delivered",
    "session.execution.started", "session.execution.succeeded", "session.execution.failed",
    "session.execution.interrupted", "session.step.started", "session.step.ended",
    "session.text.started", "session.text.ended", "session.reasoning.started", "session.reasoning.ended",
    "session.tool.input.started", "session.tool.called", "session.tool.success", "session.tool.failed",
    "session.retry.scheduled",
)
QUESTION_CANCELLED = ("This non-interactive run cannot ask the user questions, so the question was cancelled. "
                      "Continue without an answer; make reasonable assumptions and state them.")
ABORTED = 130
# The server API versions (major, minor) this transport was written against and verified on: OpenCode 2.4.0, and
# 2.5.0 (the endpoints and event payloads it uses are unchanged; 2.5 only adds event types; live smoke passed).
# A service outside this range runs the turn on the per-task `opencode run` client instead.
SUPPORTED_SERVER_VERSIONS = ((2, 4), (2, 5))


class ServerUnavailable(RuntimeError):
    """The server cannot be reached; the caller may fall back to the per-task client."""


class ServerError(RuntimeError):
    def __init__(self, status, message):
        super().__init__("HTTP %s: %s" % (status, message))
        self.status = status
        self.message = message


def state_file(env=None):
    env = os.environ if env is None else env
    base = env.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "opencode" / "service.json"


def endpoint(env=None):
    """(url, password) of the server to use, or None when none is configured or discoverable."""
    env = os.environ if env is None else env
    url = (env.get("AGENT_OPENCODE_SERVER_URL") or "").strip()
    password = env.get("AGENT_OPENCODE_SERVER_PASSWORD") or env.get("OPENCODE_SERVER_PASSWORD") \
        or env.get("OPENCODE_PASSWORD") or ""
    if url:
        return url.rstrip("/"), password
    try:
        data = json.loads(state_file(env).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("url"), str):
        return None
    return data["url"].rstrip("/"), str(data.get("password") or password)


def split_model(model, effort=""):
    """`provider/model[#variant]` plus effort -> {"providerID", "id"[, "variant"]}, or None."""
    if not model:
        return None
    name, _, variant = model.partition("#")
    provider, slash, identity = name.partition("/")
    if not slash or not provider or not identity:
        raise ValueError("OpenCode model must be provider/model[#variant]: %s" % model)
    ref = {"providerID": provider, "id": identity}
    variant = variant or effort
    if variant:
        ref["variant"] = variant
    return ref


SECRET_NAME = re.compile(r"(?:^|_)(?:TOKEN|SECRET|PASSWORD|PASSWD|KEY|APIKEY|CREDENTIALS?|COOKIE|PRIVATE|AUTH|PAT)"
                         r"(?:_|$)", re.IGNORECASE)


def session_environment(env):
    """The task variables handed to the service session, without secret-looking names.

    `opencode run` uploads its whole environment; here API keys, tokens, passwords, cookies, credentials and
    auth values stay out of the session (the service keeps its own environment for them), so they are never
    stored as session variables or sent to a remote server. AGENT_OPENCODE_SERVER_ENV_PASS=NAME,NAME hands
    named variables over anyway (for example GH_TOKEN when worker shells need it). Names without such a word
    (DATABASE_URL with a password inside, for one) still go up.

    OPENCODE_CONFIG_CONTENT (the small_model pin) is uploaded like any variable but changes nothing in the
    service: checked live on 2.5.0, its config has no small_model and a bogus pin did not affect the turn;
    sessions always carry their own explicit model."""
    env = env or {}
    passed = {name.strip().upper() for name in str(env.get("AGENT_OPENCODE_SERVER_ENV_PASS") or "").split(",")
              if name.strip()}
    return {str(key): str(value) for key, value in env.items()
            if value is not None and key not in PASSWORD_KEYS
            and (str(key).upper() in passed or not SECRET_NAME.search(str(key)))}


class Client:
    """Minimal JSON-over-HTTP client of the OpenCode server (stdlib only, one connection per call)."""

    def __init__(self, url, password="", timeout=120.0):
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError("unsupported OpenCode server URL: %s" % url)
        self.url = url
        self.scheme = parsed.scheme
        self.host = parsed.hostname
        self.port = parsed.port or (443 if parsed.scheme == "https" else 80)
        self.prefix = parsed.path.rstrip("/")
        self.timeout = timeout
        self.headers = {"Accept": "application/json"}
        if password:
            token = base64.b64encode(("opencode:%s" % password).encode("utf-8")).decode("ascii")
            self.headers["Authorization"] = "Basic " + token
        self._lock = threading.Lock()
        self._active = set()

    def clone(self, timeout=None):
        """A second client of the same server with its own (interruptible) connections."""
        twin = Client.__new__(Client)
        twin.__dict__.update(self.__dict__)
        twin.timeout = self.timeout if timeout is None else timeout
        twin._lock = threading.Lock()
        twin._active = set()
        return twin

    def interrupt(self):
        """Shut down every call in flight; their callers get ServerUnavailable at once."""
        with self._lock:
            connections = list(self._active)
        for connection in connections:
            sock = getattr(connection, "sock", None)
            if sock is not None:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def connection(self, timeout=None):
        factory = http.client.HTTPSConnection if self.scheme == "https" else http.client.HTTPConnection
        return factory(self.host, self.port, timeout=self.timeout if timeout is None else timeout)

    def path(self, path, query=None):
        target = self.prefix + path
        if query:
            target += "?" + urllib.parse.urlencode(query, doseq=True)
        return target

    def call(self, method, path, body=None, query=None, timeout=None):
        headers = dict(self.headers)
        payload = None
        if body is not None:
            payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        connection = self.connection(timeout)
        with self._lock:
            self._active.add(connection)
        try:
            connection.request(method, self.path(path, query), body=payload, headers=headers)
            response = connection.getresponse()
            raw = response.read()
        except (OSError, http.client.HTTPException) as error:
            raise ServerUnavailable("%s %s: %s" % (method, path, error)) from error
        finally:
            with self._lock:
                self._active.discard(connection)
            connection.close()
        text = raw.decode("utf-8", "replace")
        if response.status >= 400:
            message = text.strip()[:500]
            try:
                data = json.loads(text)
                message = data.get("message") or data.get("_tag") or message
            except (ValueError, AttributeError):
                pass
            raise ServerError(response.status, message)
        if not text.strip():
            return {}
        try:
            return json.loads(text)
        except ValueError as error:
            raise ServerError(response.status, "non-JSON response from %s" % path) from error

    def info(self, timeout=3.0):
        return self.call("GET", "/api/info", timeout=timeout)

    def events(self, types=EVENT_TYPES, read_timeout=90.0):
        return EventStream(self, types, read_timeout)


class EventStream:
    """Server-sent events of `/api/event`, one decoded event dict per iteration."""

    def __init__(self, client, types, read_timeout):
        self.connection = client.connection(read_timeout)
        headers = dict(client.headers, Accept="text/event-stream")
        try:
            self.connection.request("GET", client.path("/api/event", [("types", t) for t in types]), headers=headers)
            self.response = self.connection.getresponse()
        except (OSError, http.client.HTTPException) as error:
            self.connection.close()
            raise ServerUnavailable("GET /api/event: %s" % error) from error
        if self.response.status >= 400:
            body = self.response.read().decode("utf-8", "replace")[:300]
            self.connection.close()
            raise ServerError(self.response.status, body)
        self.closed = False

    def __iter__(self):
        data = []
        while not self.closed:
            try:
                raw = self.response.readline()
            except (OSError, ValueError, http.client.HTTPException):
                return
            if not raw:
                return
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            if line.startswith("data:"):
                data.append(line[5:].lstrip(" "))
            elif not line and data:
                text = "\n".join(data)
                data = []
                try:
                    event = json.loads(text)
                except ValueError:
                    continue
                if isinstance(event, dict):
                    yield event

    def close(self):
        if self.closed:
            return
        self.closed = True
        sock = getattr(self.connection, "sock", None)
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        for item in (getattr(self, "response", None), self.connection):
            try:
                if item is not None:
                    item.close()
            except (OSError, ValueError, http.client.HTTPException):
                pass


def _prt(event_id):
    return "prt_" + str(event_id or "").replace("evt_", "", 1)


def _content_text(content):
    parts = []
    for item in content or ():
        if isinstance(item, dict):
            if isinstance(item.get("text"), str):
                parts.append(item["text"])
            elif item.get("type"):
                parts.append("[%s]" % item["type"])
        elif isinstance(item, str):
            parts.append(item)
    return "\n".join(parts)


class ServerTurn:
    """One prompt on the shared server, run on a thread; emits `opencode run --format json` lines."""

    # In-loop lookups get a short budget: the thread must notice a stop quickly and never hang on one call.
    CALL_TIMEOUT = 15.0
    CANCEL_TIMEOUT = 2.0
    CANCEL_BUDGET = 4.0
    PROBE_EVERY = 15.0
    # A delivered prompt counts as finished without a recorded outcome only after this quiet window.
    QUIET_PROBES = 3
    QUIET_WINDOW = 30.0
    # Completion checks that keep failing (server errors) end the turn after this long, interrupting it.
    CHECK_FAIL_BUDGET = 600.0
    # Our session still listed running this long after its outcome, with no new execution.started, is stale.
    STALE_GRACE = 3.0
    MAX_RECONNECTS = 5

    def __init__(self, client, model, effort, directory, session, prompt, env, agent="", thinking=False,
                 auto=True, poll=2.0):
        self.client = client
        self.cancel_client = client.clone(timeout=self.CANCEL_TIMEOUT)
        self.prompt_client = client.clone()  # WHY: abort() interrupts self.client; the admission must still land
        self.model = model
        self.effort = effort
        self.directory = str(Path(directory).resolve()) if directory else os.getcwd()
        self.session = session or ""
        self.prompt = prompt
        self.env = env
        self.agent = agent
        self.thinking = thinking
        self.auto = auto
        self.poll = poll
        self.stdout = LineStream()
        self.returncode = None
        self.session_id = ""
        self.inbox_id = ""
        self.admitted = 0.0
        self.prompt_sent = False
        self.settled = False
        self.quiet_probes = 0
        self.quiet_since = None
        self.unknown_outcome = False
        self.check_error = False
        self.check_failed_since = None
        self.pending_retry = False
        self.answered = set()
        self.retry_items = {}  # requests and forms whose lookup or answer failed, retried from the loop
        self.orphan_interrupted = False
        self.rerun = False
        self.outcome_at = 0.0
        self.stats = {"events": 0, "own": 0, "lookups": 0}
        self.promoted = False
        self.failure = None
        self.outcomes = []
        self.background = False
        self.job_sessions = set()
        self.ancestry = {}
        self.events = queue.Queue()
        self.stream = None
        self.aborting = threading.Event()
        self.cancel_lock = threading.Lock()
        self.cancelled = False
        self.cancel_thread = None
        self.prompt_thread = None
        self.label = "opencode-server"
        self.thread = threading.Thread(target=self._main, daemon=True, name="opencode-server-turn")
        self._steps = {}
        self._texts = {}
        self._text_seen = {}
        self._tools = {}
        self._tool_emitted = set()

    # -- facade --------------------------------------------------------------
    def start(self):
        self.thread.start()
        return self

    def abort(self):
        """Stop now: unblock the turn thread and interrupt the session from a separate thread.

        WHY not on the turn thread: it may sit in a blocking HTTP call; the runner waits only 5 s."""
        if self.aborting.is_set():
            return
        self.aborting.set()
        self.events.put(None)
        self.client.interrupt()
        if self.stream is not None:
            self.stream.close()
        self.cancel_thread = threading.Thread(target=self._cancel, daemon=True, name="opencode-server-cancel")
        self.cancel_thread.start()

    def alive(self):
        return (self.thread.is_alive() or bool(self.cancel_thread and self.cancel_thread.is_alive())
                or bool(self.prompt_thread and self.prompt_thread.is_alive()))

    def join(self, timeout=None):
        deadline = None if timeout is None else time.monotonic() + timeout
        self.thread.join(timeout)
        if self.cancel_thread is not None:
            self.cancel_thread.join(None if deadline is None else max(0.0, deadline - time.monotonic()))
        if self.prompt_thread is not None:
            # WHY: a stop during the prompt POST leaves admission to this thread; its cleanup (delete the
            # queued item, interrupt the session) must finish before the turn counts as done, or a fast
            # owner exit kills the daemon thread mid-cleanup and the admitted prompt runs unattended.
            self.prompt_thread.join(None if deadline is None else max(0.0, deadline - time.monotonic()))

    # -- output --------------------------------------------------------------
    def emit(self, kind, timestamp, **fields):
        record = {"type": kind, "timestamp": int(timestamp or time.time() * 1000), "sessionID": self.session_id}
        record.update(fields)
        self.stdout.write((json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8"))

    def note(self, text):
        self.stdout.write(("[opencode-server] %s\n" % text).encode("utf-8"))

    # -- turn ----------------------------------------------------------------
    def _main(self):
        code = 1
        try:
            code = self._turn()
        except ServerError as error:
            if not self.aborting.is_set():
                self.emit("error", None, error={"type": "server", "message": str(error), "status": error.status})
        except ServerUnavailable as error:
            if not self.aborting.is_set():
                self.emit("error", None, error={"type": "transport",
                                                "message": "OpenCode server unreachable: %s" % error})
        except Exception as error:  # the facade must always settle; the runner reads the exit code
            self.emit("error", None, error={"type": "unknown", "message": "%s: %s" % (type(error).__name__, error)})
        finally:
            if self.stream is not None:
                self.stream.close()
            if self.stats["events"]:
                # Fan-out telemetry: every owner reads the type-filtered events of every session on the service.
                self.note("events received %(events)d, for this session %(own)d, session lookups %(lookups)d"
                          % self.stats)
            if self.prompt_sent and not self.settled and not self.aborting.is_set():
                # WHY: any exit after the prompt reached the server that did not see the session finish
                # interrupts it; otherwise the session keeps running unattended (and a retry would run twice).
                self._cancel()
            self.returncode = ABORTED if self.aborting.is_set() and code != 0 else code
            self.stdout.close()

    def _call(self, method, path, body=None, query=None, timeout=None):
        """One server call that a stop interrupts at once.

        WHY a helper thread: a socket read blocked in another thread does not wake on Windows when the socket
        is shut down, and the runner gives a stopped turn only 5 s; the abandoned call ends by its timeout."""
        if self.aborting.is_set():
            raise ServerUnavailable("stopped")
        result, done = {}, threading.Event()

        def work():
            try:
                result["value"] = self.client.call(method, path, body, query=query,
                                                   timeout=self.CALL_TIMEOUT if timeout is None else timeout)
            except BaseException as error:  # handed to the waiting turn thread
                result["error"] = error
            finally:
                done.set()

        threading.Thread(target=work, daemon=True, name="opencode-server-call").start()
        while not done.wait(0.1):
            if self.aborting.is_set():
                raise ServerUnavailable("stopped")
        if "error" in result:
            raise result["error"]
        return result["value"]

    def _session(self):
        model = split_model(self.model, self.effort)
        info = None
        if self.session:
            try:
                info = self._call("GET", "/api/session/" + urllib.parse.quote(self.session)).get("data")
            except ServerError as error:
                if error.status != 404:
                    raise
        created = info is None
        if created:
            body = {"location": {"directory": self.directory}}
            if self.session:
                body["id"] = self.session
            if model:
                body["model"] = model
            if self.agent:
                body["agent"] = self.agent
            info = self._call("POST", "/api/session", body, timeout=60).get("data") or {}
        self.session_id = str(info.get("id") or "")
        if not self.session_id:
            raise ServerError(500, "session create returned no id")
        self.ancestry[self.session_id] = True
        self.job_sessions.add(self.session_id)
        sid = urllib.parse.quote(self.session_id)
        if not created:
            self._settle_orphan()
        self._call("PUT", "/api/session/%s/environment" % sid, {"variables": session_environment(self.env)}, timeout=60)
        if not created:
            if self.agent:
                self._call("POST", "/api/session/%s/agent" % sid, {"agent": self.agent}, timeout=60)
            if model:
                self._call("POST", "/api/session/%s/model" % sid, {"model": model}, timeout=60)

    @staticmethod
    def _running(entry):
        """One entry of /api/session/active means "an execution is running".

        Observed live on 2.5.0: the session is listed as {"type": "running"} from the moment its prompt is
        delivered (inbox.delivered and execution.started arrive together) until its execution ends, then it
        is dropped. The 2.4/2.5 schema (SessionActive) allows only "running"; provider retry back-off happens
        inside the execution (retry is a separate session status), so the entry stays during retries."""
        return entry == "running" or (isinstance(entry, dict) and entry.get("type") == "running")

    def _settle_orphan(self):
        """A resumed session still running an earlier execution (its owner died) is interrupted first,
        so the new prompt never runs next to an unattended copy."""
        try:
            active = self._call("GET", "/api/session/active").get("data") or {}
        except (ServerError, ServerUnavailable):
            return
        if not self._running(active.get(self.session_id)):
            return
        self.orphan_interrupted = True
        self.note("interrupting a still-running earlier execution of %s before the new prompt" % self.session_id)
        try:
            self._call("POST", "/api/session/%s/interrupt" % urllib.parse.quote(self.session_id), timeout=5)
        except (ServerError, ServerUnavailable):
            return
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not self.aborting.is_set():
            try:
                if not self._running((self._call("GET", "/api/session/active").get("data") or {})
                                     .get(self.session_id)):
                    return
            except (ServerError, ServerUnavailable):
                return
            time.sleep(0.25)

    def _subscribe(self, wait=30.0):
        """Open a new event stream on a reader thread and wait (abortably) for its first event.

        Only the `server.connected` greeting is skipped; a real first event is kept."""
        ready, state = threading.Event(), {}

        def reader():
            try:
                stream = self.client.events()
            except Exception as error:  # handed to the waiting turn thread
                state["error"] = error
                ready.set()
                return
            if state.get("abandoned") or self.aborting.is_set():
                stream.close()  # the turn stopped waiting for this stream; never attach late
                ready.set()
                return
            self.stream = stream
            try:
                for event in stream:
                    if not state.get("first"):
                        state["first"] = True
                        ready.set()
                        if event.get("type") == "server.connected":
                            continue
                    self.events.put(event)
            finally:
                ready.set()
                self.events.put({"type": "_disconnected", "stream": id(stream)})

        threading.Thread(target=reader, daemon=True, name="opencode-server-events").start()
        deadline = time.monotonic() + wait
        while not ready.wait(0.1):
            if self.aborting.is_set():
                state["abandoned"] = True
                raise ServerUnavailable("stopped")
            if time.monotonic() > deadline:
                state["abandoned"] = True
                raise ServerUnavailable("no event stream greeting within %ds" % wait)
        if "error" in state:
            raise state["error"]
        if not state.get("first"):
            raise ServerUnavailable("event stream ended before its first event")

    def _turn(self):
        self._session()
        if self.aborting.is_set():
            return ABORTED
        self._subscribe()
        if self.aborting.is_set():
            return ABORTED
        self.prompt_sent = True
        self._post_prompt()
        if not self._pending():
            self.pending_retry = True
        reconnects, last_drop = 0, 0.0
        next_pending = time.monotonic() + self.poll
        full_probe = False
        next_check = None
        next_probe = time.monotonic() + self.PROBE_EVERY
        while True:
            try:
                event = self.events.get(timeout=self.poll)
            except queue.Empty:
                event = {}
            if self.aborting.is_set() or event is None:
                return ABORTED
            now = time.monotonic()
            kind = event.get("type")
            if kind and kind != "_disconnected":
                self.stats["events"] += 1
            if kind == "_disconnected":
                if event.get("stream") not in (None, id(self.stream)):
                    continue  # a stream replaced earlier
                if now - last_drop > 120:
                    reconnects = 0  # WHY: a healthy stretch resets the budget; only a burst of drops fails
                reconnects += 1
                last_drop = now
                if reconnects > self.MAX_RECONNECTS:
                    raise ServerUnavailable("event stream dropped %d times within two minutes" % reconnects)
                self.stream.close()
                time.sleep(min(2.0, 0.25 * reconnects))
                self._subscribe()
                next_probe = time.monotonic()  # whatever happened in the gap is read back from the server
                full_probe = True
                continue
            if kind:
                if self._event(event):
                    next_check = now
            if self.pending_retry and now >= next_pending:
                next_pending = now + self.poll
                self.pending_retry = not self._pending()
            if now >= next_probe:
                next_probe = now + self.PROBE_EVERY
                if not self._pending():
                    self.pending_retry = True
                if self._probe(full=full_probe):
                    next_check = now
                full_probe = False
            if next_check is not None and now >= next_check:
                self.check_error = False
                state = self._settled()
                if state is not None:
                    if self.unknown_outcome:
                        self._cancel()  # WHY: "no recorded outcome" may be a misread; never leave it running
                    self.settled = True
                    return state
                if self.check_error:
                    self.check_failed_since = self.check_failed_since or now
                    if now - self.check_failed_since > self.CHECK_FAIL_BUDGET:
                        raise ServerUnavailable("completion checks kept failing for %d s" % self.CHECK_FAIL_BUDGET)
                else:
                    self.check_failed_since = None
                next_check = time.monotonic() + self.poll * 5

    def _post_prompt(self):
        """Send the prompt; a stop during the POST is honoured once the server has admitted it.

        WHY: the turn abandons a blocking call on stop, but the server may still admit the prompt afterwards;
        the POST's own thread then deletes the queued item and interrupts the session."""
        sid = urllib.parse.quote(self.session_id)
        done, result = threading.Event(), {}

        def work():
            try:
                admission = self.prompt_client.call("POST", "/api/session/%s/prompt" % sid,
                                             {"text": self.prompt, "delivery": "steer"}, timeout=60).get("data") or {}
                self.inbox_id = str(admission.get("id") or "")
                self.admitted = float(((admission.get("time") or {}).get("created")) or 0)
                result["ok"] = True
            except BaseException as error:  # handed to the waiting turn thread
                result["error"] = error
            finally:
                if self.aborting.is_set() and result.get("ok"):
                    for method, path in (("DELETE", "/api/session/%s/inbox/%s" % (sid, urllib.parse.quote(self.inbox_id))),
                                         ("POST", "/api/session/%s/interrupt" % sid)):
                        try:
                            self.cancel_client.call(method, path, timeout=self.CANCEL_TIMEOUT)
                        except (ServerError, ServerUnavailable):
                            pass
                done.set()

        self.prompt_thread = threading.Thread(target=work, daemon=True, name="opencode-server-prompt")
        self.prompt_thread.start()
        while not done.wait(0.1):
            if self.aborting.is_set():
                raise ServerUnavailable("stopped")
        if "error" in result:
            raise result["error"]

    def _pending(self):
        """Answer permission requests and cancel forms still pending for this session and its known
        descendants; False when a list or a reply failed (retried on the next loop)."""
        ok = True
        for (kind, _), item in list(self.retry_items.items()):
            ok = (self._permission(item) if kind == "permission" else self._form(item)) and ok
        sessions = [self.session_id] + sorted(key for key, mine in self.ancestry.items()
                                              if mine and key != self.session_id)
        for session in sessions:
            sid = urllib.parse.quote(session)
            requests = self._list("/api/session/%s/permission" % sid)
            forms = self._list("/api/session/%s/form" % sid)
            ok = ok and requests is not None and forms is not None
            for request in requests or []:
                ok = self._permission(request) and ok
            for form in forms or []:
                ok = self._form(form) and ok
        return ok

    def _list(self, path, query=None):
        """The `data` list, or None when the call failed (an error is not an empty answer)."""
        try:
            data = self._call("GET", path, query=query).get("data")
        except (ServerError, ServerUnavailable):
            return None
        return data if isinstance(data, list) else []

    def _ours(self, session_id):
        """True for this turn's session and its descendants (subagent sessions), False for others, None when a
        lookup failed (nothing cached; the pending re-list retries it)."""
        if not session_id:
            return False
        seen = []
        current = session_id
        while current and current not in self.ancestry and len(seen) < 16:
            seen.append(current)
            self.stats["lookups"] += 1
            try:
                info = self._call("GET", "/api/session/" + urllib.parse.quote(current)).get("data") or {}
            except ServerError as error:
                if error.status != 404:
                    return None
                info = {}
            except ServerUnavailable:
                return None
            current = info.get("parentID") or ""
        verdict = bool(current) and self.ancestry.get(current, False)
        for item in seen:
            self.ancestry[item] = verdict
        return self.ancestry.get(session_id, False)

    def _retry_later(self, kind, item):
        self.retry_items[(kind, item.get("id"))] = item
        self.pending_retry = True
        return False

    def _permission(self, request):
        """Answer one permission request of ours; False when it must be retried (lookup or reply failed)."""
        if not isinstance(request, dict) or ("permission", request.get("id")) in self.answered:
            return True
        mine = self._ours(request.get("sessionID"))
        if mine is None:
            return self._retry_later("permission", request)
        if not mine:
            return True
        body = {"decision": "once" if self.auto else "reject"}
        if not self.auto:
            body["message"] = "This non-interactive run cannot ask the user for permission, so the request was rejected."
        try:
            self._call("POST", "/api/session/%s/permission/%s/reply" % (
                urllib.parse.quote(request["sessionID"]), urllib.parse.quote(str(request.get("id")))), body)
        except ServerError as error:
            if error.status not in (404, 409):  # already answered or gone
                return self._retry_later("permission", request)
        except (ServerUnavailable, KeyError):
            return self._retry_later("permission", request)
        self.answered.add(("permission", request.get("id")))
        self.retry_items.pop(("permission", request.get("id")), None)
        return True

    def _form(self, form):
        """Cancel one form of ours; False when it must be retried."""
        if not isinstance(form, dict) or ("form", form.get("id")) in self.answered:
            return True
        mine = self._ours(form.get("sessionID"))
        if mine is None:
            return self._retry_later("form", form)
        if not mine:
            return True
        question = (form.get("metadata") or {}).get("kind") == "question"
        query = {"message": QUESTION_CANCELLED} if question else None
        try:
            self._call("DELETE", "/api/session/%s/form/%s" % (
                urllib.parse.quote(form["sessionID"]), urllib.parse.quote(str(form.get("id")))), query=query)
        except ServerError as error:
            if error.status not in (404, 409):
                return self._retry_later("form", form)
        except (ServerUnavailable, KeyError):
            return self._retry_later("form", form)
        self.answered.add(("form", form.get("id")))
        self.retry_items.pop(("form", form.get("id")), None)
        if not question and self.failure is None:
            self.failure = {"type": "unknown",
                            "message": "Cancelled a request for input this run cannot answer: %s" % form.get("title")}
        return True

    @staticmethod
    def _outcome(event):
        kind = event.get("type")
        data = event.get("data") or {}
        if kind == "session.execution.succeeded":
            return {"outcome": "succeeded"}
        if kind == "session.execution.failed":
            return {"outcome": "failed", "error": data.get("error")}
        if kind == "session.execution.interrupted":
            return {"outcome": "interrupted",
                    "error": {"type": "aborted", "message": "Session interrupted: %s" % data.get("reason")}}
        return None

    def _event(self, event):
        """Handle one server event; True when an execution outcome asks for a completion check."""
        kind = event.get("type")
        data = event.get("data") or {}
        if kind == "permission.asked":
            self._permission(data)
            return False
        if kind == "form.created":
            self._form(data.get("form") or {})
            return False
        if not isinstance(data, dict) or "sessionID" not in data:
            return False
        session = data.get("sessionID")
        outcome = self._outcome(event)
        wake = bool(outcome) and session in self.job_sessions
        if session != self.session_id:
            return wake
        self.stats["own"] += 1
        if kind == "session.inbox.delivered" and data.get("inboxID") == self.inbox_id:
            self.promoted = True
        if (outcome and not self.promoted and outcome.get("error") and self.failure is None
                and outcome.get("outcome") != "interrupted"):
            # WHY: before our prompt is delivered, "interrupted" can only end an earlier execution (for one, the
            # orphan _settle_orphan stopped); a prompt-level failure ("failed") still fails this turn.
            created = event.get("created")
            if not isinstance(created, (int, float)) or not self.admitted or created >= self.admitted:
                self.failure = outcome["error"]
        if self.promoted and kind == "session.execution.started":
            self.rerun = True  # a (new) execution of our session runs: completion must wait for its outcome
            self._drop_unknown()
        if outcome and self.promoted:
            self.rerun = False
            self.outcome_at = time.monotonic()
            self._drop_unknown()
            self.outcomes.append(outcome)
        if self.promoted:
            self._translate(event)
        return bool(outcome) and (self.promoted or self.failure is not None)

    def _probe(self, full=False):
        """Read promotion and outcome back from the server (events lost in a stream gap).

        Cheap by default: only the newest page of stored messages, newest first, up to the first idle record
        (an execution ended) or this turn's prompt (delivered, still running). `full` reads the whole range
        after the prompt (after a reconnect). A delivered prompt whose session is not running on QUIET_PROBES
        probes over at least QUIET_WINDOW seconds, with no idle record, ended without a recorded outcome."""
        found, idle = None, []
        if full:
            stored = self._stored_after_prompt()
            if stored is not None:
                found = stored[0]
                idle = [item for item in stored[1] if isinstance(item, dict) and item.get("type") == "idle"]
        elif self.inbox_id:
            try:
                page = self._call("GET", "/api/session/%s/message" % urllib.parse.quote(self.session_id),
                                  query={"limit": 20, "order": "desc"})
            except (ServerError, ServerUnavailable):
                page = None
            if page is not None:
                found = False
                for message in page.get("data") or []:
                    if not isinstance(message, dict):
                        continue
                    if message.get("id") == self.inbox_id:
                        found = True
                        break
                    if message.get("type") == "idle" and not idle:
                        idle.append(message)
                if idle and not found:
                    # An idle record newer than the newest page's start: our prompt is older than the page
                    # only if it was delivered earlier, which the event or an earlier probe already told us.
                    found = self.promoted
        if found:
            self.promoted = True
            if idle:
                if not self.outcomes:
                    self.outcomes.extend({"outcome": item.get("outcome"), "error": item.get("error")} for item in idle)
                return True
        if not self.promoted or self.outcomes or self.failure is not None:
            return False
        try:
            active = self._call("GET", "/api/session/active").get("data") or {}
        except (ServerError, ServerUnavailable):
            return False
        if self._running(active.get(self.session_id)):
            self.quiet_probes, self.quiet_since = 0, None
            return False
        now = time.monotonic()
        self.quiet_since = self.quiet_since or now
        self.quiet_probes += 1
        if self.quiet_probes < self.QUIET_PROBES or now - self.quiet_since < self.QUIET_WINDOW:
            return False
        self.unknown_outcome = True
        self.outcomes.append({"outcome": "unknown",
                              "error": {"type": "unknown", "message": "Session ended without a recorded outcome"}})
        return True

    def _drop_unknown(self):
        if self.unknown_outcome:
            self.outcomes = [item for item in self.outcomes if item.get("outcome") != "unknown"]
            self.unknown_outcome = False
            self.quiet_probes, self.quiet_since = 0, None

    def _settled(self):
        """Exit code once the prompt and every background job it started have finished, else None.

        Any failed check answers "not yet": completion never fails open on a server error."""
        if self.failure is None and not self.outcomes:
            return None
        if self.failure is None:
            # Like `opencode run`: let the server report the session idle before judging jobs and inbox
            # (a finished subagent hands its result back through the parent's inbox).
            try:
                self._call("POST", "/api/experimental/session/%s/wait" % urllib.parse.quote(self.session_id),
                           timeout=self.poll * 5)
            except ServerUnavailable:
                self.check_error = True
                return None
            except ServerError as error:
                if error.status not in (404, 405, 501):
                    self.check_error = True
                    return None
            try:
                listed = self._call("GET", "/api/experimental/job",
                                    query={"sessionID": self.session_id, "descendants": "true",
                                           "status": "running"}).get("data")
                listed = listed if isinstance(listed, list) else []
            except ServerError as error:
                if error.status not in (404, 405, 501):
                    self.check_error = True
                    return None
                listed = []  # WHY: no job API on this server; the inbox and active checks below still apply
            except ServerUnavailable:
                self.check_error = True
                return None
            jobs = [job for job in listed
                    if isinstance(job, dict) and float((job.get("time") or {}).get("started") or 0) >= self.admitted]
            for job in jobs:
                self.job_sessions.add(job.get("sessionID"))
                if job.get("kind") == "subagent" and job.get("childSessionID"):
                    self.job_sessions.add(job["childSessionID"])
            if [job for job in jobs if job.get("status", "running") == "running"]:
                self.background = True
                return None
            for session in list(self.job_sessions):
                pending = self._list("/api/session/%s/inbox" % urllib.parse.quote(str(session)))
                if pending is None:
                    self.check_error = True
                    return None
                if pending:
                    return None
            try:
                active = self._call("GET", "/api/session/active").get("data") or {}
            except (ServerError, ServerUnavailable):
                self.check_error = True
                return None
            # WHY: only sessions this turn already knows (its own, subagent children from the job list);
            # resolving every active session of a shared server costs one request per foreign session.
            known = self.job_sessions | {key for key, mine in self.ancestry.items() if mine}
            # WHY: our own session listed running after its outcome counts only when a new execution started
            # (subagent result, queued input); otherwise it is a stale listing. Descendants always count.
            if self._running(active.get(self.session_id)):
                if self.rerun or self.unknown_outcome:
                    self._drop_unknown()  # the quiet window was a misread: the session runs after all
                    return None
                if time.monotonic() - self.outcome_at < self.STALE_GRACE:
                    return None  # a re-run's execution.started may still be on its way
            if any(self._running(state) and key in known and key != self.session_id for key, state in active.items()):
                return None
        stored = self._stored_after_prompt()
        if stored is None:
            self.check_error = True
            return None
        found, messages = stored
        if found:
            self._reconcile(messages)
        error = self.failure
        if error is None:
            # The stored idle records are authoritative (as in `opencode run`); event outcomes otherwise.
            idle = [{"outcome": item.get("outcome"), "error": item.get("error")}
                    for item in messages if isinstance(item, dict) and item.get("type") == "idle"]
            outcomes = idle or self.outcomes
            if not self.background:
                outcomes = outcomes[:1]
            chosen = next((item for item in outcomes if item.get("outcome") != "succeeded"), None)
            if chosen:
                error = chosen.get("error") or {"type": "aborted" if chosen.get("outcome") == "interrupted"
                                                else "unknown", "message": "Session %s" % chosen.get("outcome")}
        if error is None:
            return 0
        self.emit("error", None, error=error if isinstance(error, dict) else {"type": "unknown", "message": str(error)})
        return 1

    def _stored_after_prompt(self):
        """(found, messages after this turn's prompt, oldest first); None when the server did not answer.

        The stored user message keeps the prompt's admission id (checked live on 2.4.0)."""
        if not self.inbox_id:
            return False, []
        collected, cursor = [], None
        path = "/api/session/%s/message" % urllib.parse.quote(self.session_id)
        for _ in range(50):
            query = {"limit": 200, "cursor": cursor} if cursor else {"limit": 200, "order": "desc"}
            try:
                page = self._call("GET", path, query=query)
            except (ServerError, ServerUnavailable):
                return None
            for message in page.get("data") or []:
                if isinstance(message, dict) and message.get("id") == self.inbox_id:
                    return True, list(reversed(collected))
                collected.append(message)
            cursor = (page.get("cursor") or {}).get("next")
            if not cursor:
                return False, []
        return False, []

    def _reconcile(self, messages):
        """Emit stored parts the event stream did not deliver before the outcome (as `opencode run`)."""
        for message in messages:
            if not isinstance(message, dict) or message.get("type") != "assistant":
                continue
            identity = message.get("id")
            times = message.get("time") or {}
            ended = times.get("completed") or times.get("created")
            local = "prt_" + str(identity or "").replace("msg_", "", 1) + "_"
            if identity not in self._steps:
                self._steps[identity] = "started"
                self.emit("step_start", times.get("created"), part={
                    "id": local + "step-start", "sessionID": self.session_id, "messageID": identity,
                    "type": "step-start", "snapshot": (message.get("snapshot") or {}).get("start")})
            counters = {"text": 0, "reasoning": 0}
            for part in message.get("content") or ():
                if not isinstance(part, dict):
                    continue
                kind = part.get("type")
                if kind == "tool":
                    state = part.get("state") or {}
                    if state.get("status") not in ("completed", "error"):
                        continue
                    self._emit_tool(local + "tool-" + str(part.get("id")), identity, part.get("id"),
                                    part.get("name") or "tool", state.get("input") or {}, state.get("status"),
                                    state.get("content"), state.get("error"), state.get("metadata"),
                                    (part.get("time") or {}).get("created") or times.get("created"), ended)
                elif kind in counters:
                    ordinal = counters[kind]
                    counters[kind] += 1
                    key = (kind, identity, ordinal)
                    if not part.get("text") and key not in self._text_seen:
                        continue
                    self._emit_text(kind, key, local + "%s-%d" % (kind, ordinal), str(part.get("text") or ""),
                                    times.get("created"), ended, part.get("native"))
            if self._steps.get(identity) != "ended" and message.get("finish") and message.get("tokens"):
                self._steps[identity] = "ended"
                self.emit("step_finish", ended, part={
                    "id": local + "step-finish", "sessionID": self.session_id, "messageID": identity,
                    "type": "step-finish", "reason": message.get("finish"),
                    "snapshot": (message.get("snapshot") or {}).get("end"), "cost": message.get("cost") or 0,
                    "tokens": message.get("tokens")})

    def _cancel(self):
        """Interrupt this turn's session and every descendant it knows; bounded, at most once."""
        with self.cancel_lock:
            if self.cancelled or not self.session_id:
                return ABORTED
            self.cancelled = True
        deadline = time.monotonic() + self.CANCEL_BUDGET
        sid = urllib.parse.quote(self.session_id)
        calls = []
        if self.inbox_id and not self.promoted:
            calls.append(("DELETE", "/api/session/%s/inbox/%s" % (sid, urllib.parse.quote(self.inbox_id))))
        targets = [self.session_id] + sorted({item for item in self.job_sessions if item and item != self.session_id}
                                             | {key for key, mine in self.ancestry.items()
                                                if mine and key != self.session_id})
        calls += [("POST", "/api/session/%s/interrupt" % urllib.parse.quote(str(target))) for target in targets]
        for method, path in calls:
            remaining = deadline - time.monotonic()
            if remaining <= 0.05:
                break
            try:
                self.cancel_client.call(method, path, timeout=min(self.CANCEL_TIMEOUT, remaining))
            except (ServerError, ServerUnavailable):
                pass
        return ABORTED

    # -- event -> `opencode run --format json` line ---------------------------------
    def _translate(self, event):
        kind = event.get("type")
        data = event.get("data") or {}
        stamp = event.get("created") or time.time() * 1000
        message = data.get("assistantMessageID")
        if kind == "session.retry.scheduled":
            self.emit("retry", stamp, messageID=message, attempt=data.get("attempt"), nextRetryAt=data.get("at"),
                      error=data.get("error"))
        elif kind == "session.step.started" and message not in self._steps:
            self._steps[message] = "started"
            self.emit("step_start", stamp, part={"id": _prt(event.get("id")), "sessionID": self.session_id,
                                                 "messageID": message, "type": "step-start",
                                                 "snapshot": data.get("snapshot")})
        elif kind == "session.step.ended":
            self._steps[message] = "ended"
            self.emit("step_finish", stamp, part={"id": _prt(event.get("id")), "sessionID": self.session_id,
                                                  "messageID": message, "type": "step-finish",
                                                  "reason": data.get("finish"), "snapshot": data.get("snapshot"),
                                                  "cost": data.get("cost"), "tokens": data.get("tokens")})
        elif kind in ("session.text.started", "session.reasoning.started"):
            part = "text" if kind == "session.text.started" else "reasoning"
            self._texts[(part, message, data.get("ordinal"))] = {"id": _prt(event.get("id")), "timestamp": stamp}
        elif kind in ("session.text.ended", "session.reasoning.ended"):
            part = "text" if kind == "session.text.ended" else "reasoning"
            key = (part, message, data.get("ordinal"))
            started = self._texts.get(key) or {"id": _prt(event.get("id")), "timestamp": stamp}
            self._emit_text(part, key, started["id"], str(data.get("text") or ""), started["timestamp"], stamp,
                            data.get("native"))
        elif kind in ("session.tool.input.started", "session.tool.called"):
            key = (message, data.get("id"))
            known = self._tools.get(key) or {}
            self._tools[key] = {"id": known.get("id") or _prt(event.get("id")),
                                "timestamp": known.get("timestamp") or stamp,
                                "name": data.get("name") if kind == "session.tool.input.started" else known.get("name", "tool"),
                                "input": data.get("input") if kind == "session.tool.called" else known.get("input", {}),
                                "call": {"executed": data.get("executed"), "state": data.get("native")}
                                if kind == "session.tool.called" else known.get("call")}
        elif kind in ("session.tool.success", "session.tool.failed"):
            key = (message, data.get("id"))
            tool = self._tools.get(key) or {"id": _prt(event.get("id")), "timestamp": stamp, "name": "tool",
                                            "input": {}, "call": None}
            metadata = {"providerCall": tool.get("call"),
                        "providerResult": {"executed": data.get("executed"), "state": data.get("native")}}
            self._emit_tool(tool["id"], message, data.get("id"), tool.get("name") or "tool", tool.get("input") or {},
                            "completed" if kind == "session.tool.success" else "error", data.get("content"),
                            data.get("error"), metadata, tool["timestamp"], stamp)

    def _emit_text(self, part, key, part_id, text, started, ended, native=None):
        """One text/reasoning part, only the suffix not printed before (the run client's dedupe)."""
        if part == "reasoning" and not self.thinking:
            return
        previous = self._text_seen.get(key, "")
        if key in self._text_seen and (previous == text or not text.startswith(previous)):
            return
        self._text_seen[key] = text
        body = {"id": part_id, "sessionID": self.session_id, "messageID": key[1], "type": part,
                "text": text[len(previous):], "time": {"start": started, "end": ended}}
        if part == "reasoning":
            body["metadata"] = native
        self.emit(part, ended, part=body)

    def _emit_tool(self, part_id, message, call_id, name, arguments, status, content, error, metadata, started, ended):
        key = (message, call_id)
        if key in self._tool_emitted:
            return
        self._tool_emitted.add(key)
        timing = {"start": started, "end": ended}
        if status == "completed":
            state = {"status": "completed", "input": arguments, "output": _content_text(content), "title": name,
                     "metadata": metadata, "time": timing}
        else:
            error = error or {}
            state = {"status": "error", "input": arguments,
                     "error": error.get("message") if isinstance(error, dict) else str(error),
                     "metadata": metadata, "time": timing}
        self.emit("tool_use", ended, part={"partID": part_id, "sessionID": self.session_id, "messageID": message,
                                          "type": "tool", "id": call_id, "tool": name, "state": state})


# Kept for callers of the first prototype; the facade is shared by every in-process transport.
ServerProcess, ServerTree = InProcessProcess, InProcessTree


class ServerLaunch:
    """One turn the provider routed to the server: env overrides now, the turn itself at spawn time."""

    def __init__(self, client, model, effort, directory, session, overrides=None):
        self.client = client
        self.model = model
        self.effort = effort
        self.directory = directory
        self.session = session
        self.overrides = dict(overrides or {})

    def start(self, prompt, env):
        return start(self.client, self.model, self.effort, self.directory, self.session, prompt, env)

    def close(self):
        """Nothing to release before start(); the turn runner calls it when it returns early."""


def connect(env=None, timeout=None):
    """A Client for the configured or discovered server that answered /api/info, else ServerUnavailable.

    WHY the generous default (AGENT_OPENCODE_SERVER_CONNECT_SEC, 15 s): the background service is shared
    by every OpenCode task on the machine and answered /api/info only after >3 s under load (measured)."""
    env = os.environ if env is None else env
    if timeout is None:
        try:
            timeout = max(0.5, float(env.get("AGENT_OPENCODE_SERVER_CONNECT_SEC") or 15))
        except ValueError:
            timeout = 15.0
    found = endpoint(env)
    if not found:
        raise ServerUnavailable("no OpenCode server configured (AGENT_OPENCODE_SERVER_URL) or discovered (%s)"
                                % state_file(env))
    parsed = urllib.parse.urlparse(found[0])
    if (parsed.scheme == "http" and parsed.hostname not in ("127.0.0.1", "localhost", "::1")
            and env.get("AGENT_OPENCODE_SERVER_INSECURE") != "1"):
        # WHY: Basic auth and the task's session variables would cross the network in plain text.
        raise ServerUnavailable("refusing plain-http OpenCode server %s that is not on this machine "
                                "(use https, or AGENT_OPENCODE_SERVER_INSECURE=1)" % found[0])
    client = Client(found[0], found[1])
    try:
        info = client.info(timeout=timeout)
    except ServerError as error:
        raise ServerUnavailable("OpenCode server at %s refused /api/info: %s" % (found[0], error)) from error
    check_version(info if isinstance(info, dict) else {}, found[0])
    return client


def server_version(info):
    """(major, minor) from /api/info's `version`, or None when it is missing or unreadable."""
    value = info.get("version") if isinstance(info, dict) else None
    if not isinstance(value, str):
        return None
    parts = value.strip().lstrip("v").split(".")
    try:
        return int(parts[0]), int(parts[1])
    except (IndexError, ValueError):
        return None


def check_version(info, url=""):
    """Raise ServerUnavailable unless the server's version is one the transport supports."""
    version = server_version(info)
    supported = ", ".join("%d.%d.x" % pair for pair in SUPPORTED_SERVER_VERSIONS)
    if version is None:
        raise ServerUnavailable("OpenCode server at %s reports no readable version in /api/info (supported: %s)"
                                % (url, supported))
    if version not in SUPPORTED_SERVER_VERSIONS:
        raise ServerUnavailable("OpenCode server at %s is version %s, outside the supported %s"
                                % (url, info.get("version"), supported))
    return version


def start(client, model, effort, directory, session, prompt, env, **options):
    """Start one turn on CLIENT's server; returns the ServerTree facade the turn runner drives."""
    turn = ServerTurn(client, model, effort, directory, session, prompt, env, **options).start()
    return InProcessTree(turn)
