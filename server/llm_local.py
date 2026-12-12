"""Optional local LLM (llama.cpp) — a private AI brain for sensitive data.

Talks to a local llama-server (OpenAI-compatible API) at http://localhost:8080/v1.
Start the server (after installing llama.cpp, e.g. `brew install llama.cpp`):
  llama-server -hf bartowski/Qwen3-8B-GGUF:Q4_K_M --port 8080 --api-key <secret> \
      --spec-type ngram-simple

The app never *requires* an LLM. When one is running it stays 100% local, so
sensitive numbers never leave the machine — used for things like the AI answers
and the market brief. Everything degrades
gracefully to "offline" when no server is up.
"""
import json
import os
import re
import threading
import time
import urllib.request

BASE = os.environ.get("LOCAL_LLM_URL", "http://127.0.0.1:8080/v1")
KEY = os.environ.get("LOCAL_LLM_KEY", "")
LAST_ERROR = ""  # why the last chat() returned None: every failure used to look like "AI offline"


# Trace of model calls in the current thread (Flask serves requests concurrently, so not a
# global list like LAST_ERROR). The AI pipeline calls trace_start(), then trace_take().
_trace = threading.local()


def trace_start():
    _trace.calls = []


def trace_take():
    """Calls since the last trace_start(): [{ms, tokens_in, tokens_out}].
    Tokens are None when the server returned no `usage`."""
    calls, _trace.calls = getattr(_trace, "calls", []), []
    return calls


def _note(started, out=None):
    calls = getattr(_trace, "calls", None)
    if calls is None:  # nobody is tracing (a call from outside the AI pipeline)
        return
    usage = (out or {}).get("usage") or {}
    calls.append({"ms": round((time.monotonic() - started) * 1000),
                  "tokens_in": usage.get("prompt_tokens"),
                  "tokens_out": usage.get("completion_tokens")})


def _headers(extra=None):
    h = dict(extra or {})
    if KEY:
        h["Authorization"] = "Bearer " + KEY
    return h


def status():
    """Is the local model alive, and which model is it?"""
    try:
        req = urllib.request.Request(BASE + "/models", headers=_headers())
        with urllib.request.urlopen(req, timeout=3) as r:
            data = json.loads(r.read())
        model = (data.get("data") or [{}])[0].get("id", "?")
        return {"online": True, "model": model.split("/")[-1], "url": BASE}
    except Exception as e:
        return {"online": False, "url": BASE, "hint":
                "llama-server -hf bartowski/Qwen3-8B-GGUF:Q4_K_M --port 8080 --api-key <secret> --spec-type ngram-simple",
                "error": str(e)[:80]}


_MODEL_NAME = None


def _model_name():
    global _MODEL_NAME
    # An empty result means "server offline", not "model without a name": probe again, because a
    # latched "" (first question before llama-server started) disabled /no_think for Qwen3 until
    # the app restarted
    if not _MODEL_NAME:
        _MODEL_NAME = status().get("model") or ""
    return _MODEL_NAME


def _think_suffix(prompt, think):
    """Qwen3 soft switch: /think or /no_think at the end of the user turn; None leaves the default.
    Kept next to chat_template_kwargs because older llama-server builds ignore that key."""
    if think is not None and "qwen3" in _model_name().lower():
        return prompt + (" /think" if think else " /no_think")
    return prompt


_THINK_BLOCK = re.compile(r"<think>.*?</think>", re.S)


def _strip_think(text):
    """Content without Qwen3 thinking blocks (without --reasoning-format the server leaves them in
    content). An unclosed <think> means the reasoning ate all of max_tokens and there is no answer:
    None with the reason in LAST_ERROR instead of thinking notes posing as the answer."""
    global LAST_ERROR
    if not isinstance(text, str):
        return None
    text = _THINK_BLOCK.sub("", text).strip()
    # Qwen3 opens the block at the very start of the content, so only a leading <think> means
    # "cut-off reasoning"; a literal tag in the middle of an answer (e.g. a question about tags) stays
    if text.startswith("<think>"):
        LAST_ERROR = "answer cut off inside a <think> block: reasoning ate max_tokens"
        return None
    return text or None


def _visible(text):
    """The part of the stream that may be shown already: no thinking blocks, and nothing while
    the start could still be an opening <think> (otherwise thinking notes would flash on screen)."""
    t = _THINK_BLOCK.sub("", text).lstrip()
    return "" if "<think>".startswith(t[:7]) else t


def _read(r, on_delta=None):
    """A /chat/completions response as a dict. With on_delta it is assembled from the SSE stream
    into the same shape as a non-streamed response, and every new piece of content goes to on_delta."""
    if on_delta is None:
        return json.loads(r.read())
    content, calls, fin, usage, sent = "", {}, None, None, 0
    for line in r:
        line = line.decode("utf-8", "replace").strip()
        if not line.startswith("data:") or line[5:].strip() == "[DONE]":
            continue
        ev = json.loads(line[5:])
        usage = ev.get("usage") or usage
        for ch in ev.get("choices") or []:
            fin = ch.get("finish_reason") or fin
            delta = ch.get("delta") or {}
            for tc in delta.get("tool_calls") or []:
                # a tool call arrives in pieces: the name once, the arguments fragment by fragment
                slot = calls.setdefault(tc.get("index", 0), {"id": None, "type": "function",
                                                             "function": {"name": "", "arguments": ""}})
                slot["id"] = tc.get("id") or slot["id"]
                fn = tc.get("function") or {}
                slot["function"]["name"] += fn.get("name") or ""
                slot["function"]["arguments"] += fn.get("arguments") or ""
            if delta.get("content"):
                content += delta["content"]
                seen = _visible(content)
                if len(seen) > sent:
                    on_delta(seen[sent:])
                    sent = len(seen)
    msg = {"role": "assistant", "content": content or None}
    if calls:
        msg["tool_calls"] = [calls[i] for i in sorted(calls)]
    return {"choices": [{"message": msg, "finish_reason": fin}], "usage": usage}


def _stream(payload, on_delta):
    if on_delta is not None:
        payload["stream"] = True
        payload["stream_options"] = {"include_usage": True}  # without it the stream carries no tokens


_HINTS = (("refused", "the model server is not running (Control → AI mode)"),
          ("timed out", "the model did not answer within 120 s"),
          ("503", "the model is still loading, try again in a moment"),
          ("401", "the model server rejected the key (LOCAL_LLM_KEY)"),
          ("length", "answer cut off by the token limit"),
          ("<think>", "answer cut off by the token limit"))


def error_hint():
    """LAST_ERROR in plain words: in the UI every missing answer used to look like "offline"."""
    low = LAST_ERROR.lower()
    return next((hint for key, hint in _HINTS if key in low), LAST_ERROR)


def chat(prompt, system=None, max_tokens=400, temperature=0.2, json_schema=None,
         think=False, history=None, on_delta=None):
    """Single completion. Returns text, or None when offline.

    json_schema (optional): a JSON Schema — llama.cpp compiles it into a GBNF
    grammar and CONSTRAINS the output to be valid, schema-conforming JSON at the
    token level. No more parse failures or retries: the model cannot emit
    anything outside the schema.

    think: Qwen3 thinks by default and the reasoning ate the max_tokens budget of short
    calls (empty or cut-off answers), so it is off by default; True turns it on, None
    leaves the model default. Sent as chat_template_kwargs.enable_thinking
    (llama-server --jinja) plus the /no_think soft switch for older builds.

    history: earlier turns ({"role", "content"}) between the system prompt and the question.
    on_delta: called with every new piece of content (streaming); the result is unchanged.
    """
    prompt = _think_suffix(prompt, think)
    msgs = ([{"role": "system", "content": system}] if system else []) + list(history or []) + \
           [{"role": "user", "content": prompt}]
    payload = {"messages": msgs, "max_tokens": max_tokens, "temperature": temperature}
    if think is not None:
        payload["chat_template_kwargs"] = {"enable_thinking": bool(think)}
    _stream(payload, on_delta)
    if json_schema:
        payload["response_format"] = {"type": "json_schema",
            "json_schema": {"name": "out", "schema": json_schema, "strict": True}}
    req = urllib.request.Request(BASE + "/chat/completions", data=json.dumps(payload).encode(),
                                 headers=_headers({"Content-Type": "application/json"}))
    global LAST_ERROR
    started = time.monotonic()
    out = None
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            out = _read(r, on_delta)
        ch = out["choices"][0]
        LAST_ERROR = "" if ch.get("finish_reason") == "stop" else f"finish_reason={ch.get('finish_reason')}"
        text = _strip_think(ch["message"]["content"])
        if text is None and not LAST_ERROR:
            LAST_ERROR = "empty answer (finish_reason=stop)"
        return text
    except Exception as e:
        LAST_ERROR = f"{type(e).__name__}: {str(e)[:120]}"
        return None
    finally:
        _note(started, out)  # on errors too: the wait counts


def chat_json(prompt, schema, system=None, max_tokens=400, temperature=0.2, think=False):
    """Like chat(), but guarantees a dict conforming to `schema` (GBNF), or None."""
    raw = chat(prompt, system=system, max_tokens=max_tokens,
               temperature=temperature, json_schema=schema, think=think)
    if not raw:
        return None
    try:
        return json.loads(raw)
    except Exception:
        global LAST_ERROR
        LAST_ERROR = f"invalid JSON ({LAST_ERROR or 'finish_reason=stop'}): {raw[:80]!r}"
        return None


def chat_with_tools(prompt, tools, handlers, system=None, max_tokens=700,
                    temperature=0.2, max_rounds=4, think=False, history=None, on_delta=None):
    """Agentic loop over llama-server's OpenAI-compatible function calling:
    send tools → execute requested calls locally → feed results back → repeat
    until the model answers in text. Returns the final text, or None when the
    server is offline / doesn't support tools (callers fall back to chat()).

    handlers: {tool_name: callable(**args) -> JSON-serializable result}."""
    # Qwen3 thinks by default: the reasoning ate the whole 700-token budget and the
    # answer came back empty or cut off (finish_reason "length"), so it is off here
    prompt = _think_suffix(prompt, think)
    msgs = ([{"role": "system", "content": system}] if system else []) + list(history or []) + \
           [{"role": "user", "content": prompt}]
    global LAST_ERROR
    for rnd in range(max_rounds):
        payload = {"messages": msgs, "max_tokens": max_tokens,
                   "temperature": temperature, "tools": tools}
        _stream(payload, on_delta)
        if rnd == max_rounds - 1 and rnd > 0:
            # last round may not call tools: a model that kept calling query_db to the end returned
            # None and the app answered without the data it had already collected
            payload["tool_choice"] = "none"
        if think is not None:
            # in every round's payload, not only /no_think: the soft switch applies to the user
            # turn, and after tool messages the Qwen3 template went back to thinking
            payload["chat_template_kwargs"] = {"enable_thinking": bool(think)}
        req = urllib.request.Request(BASE + "/chat/completions",
                                     data=json.dumps(payload).encode(),
                                     headers=_headers({"Content-Type": "application/json"}))
        started = time.monotonic()
        out = None
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                out = _read(r, on_delta)
            msg = out["choices"][0]["message"]
            fin = out["choices"][0].get("finish_reason")
        except Exception:
            return None
        finally:
            _note(started, out)
        calls = msg.get("tool_calls") or []
        if rnd == max_rounds - 1:
            calls = []  # a server that ignored tool_choice still gets no further round
        LAST_ERROR = "" if fin in ("stop", "tool_calls", None) else f"finish_reason={fin}"
        content = _strip_think(msg.get("content"))
        if not calls:
            return content  # empty content is None: callers fall back to chat()
        msg["content"] = content  # history without thinking blocks (context left for SQL results)
        msgs.append(msg)
        for c in calls:
            fn = (c.get("function") or {})
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except Exception:
                args = {}
            handler = handlers.get(fn.get("name"))
            try:
                result = handler(**args) if handler else {"error": "unknown tool"}
            except Exception as e:
                result = {"error": str(e)[:200]}
            msgs.append({"role": "tool", "tool_call_id": c.get("id") or fn.get("name"),
                         "content": json.dumps(result, ensure_ascii=False, default=str)[:4000]})
    return None


# --- reranking (optional, third RAG stage) ---
RERANK_URL = os.environ.get("LOCAL_RERANK_URL", "")
RERANK_MODEL = os.environ.get("LOCAL_RERANK_MODEL", "")


def rerank(query, docs, top_n=5):
    """Order docs by true relevance with a local reranker model. Returns a list
    of indices into docs (best first), or None when no reranker is configured —
    RAG then keeps its BM25+cosine order. Run a dedicated server, e.g.:
      llama-server -hf gpustack/bge-reranker-v2-m3-GGUF --embedding --pooling rank --port 8082
    and set LOCAL_RERANK_URL=http://127.0.0.1:8082/v1"""
    if not RERANK_URL or not docs:
        return None
    payload = {"query": query, "documents": list(docs), "top_n": min(top_n, len(docs))}
    if RERANK_MODEL:
        payload["model"] = RERANK_MODEL
    headers = {"Content-Type": "application/json"}
    rk = os.environ.get("LOCAL_RERANK_KEY", "") or KEY
    if rk:
        headers["Authorization"] = "Bearer " + rk
    req = urllib.request.Request(RERANK_URL.rstrip("/") + "/rerank",
                                 data=json.dumps(payload).encode(), headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            out = json.loads(r.read())
        results = sorted(out.get("results") or [],
                         key=lambda x: -(x.get("relevance_score") or 0))
        idx = [x["index"] for x in results if isinstance(x.get("index"), int)]
        return idx[:top_n] or None
    except Exception:
        return None


# --- embeddings (optional, for semantic RAG) ---
EMBED_URL = os.environ.get("LOCAL_EMBED_URL") or BASE
EMBED_MODEL = os.environ.get("LOCAL_EMBED_MODEL", "")


def embed(text):
    """Embedding vector for text from a local server (OpenAI-compatible
    /embeddings). None if the server serves no embeddings — RAG then stays
    lexical. Run a dedicated embedding server, e.g.:
      llama-server -hf <embed-model-GGUF> --embeddings --port 8081
    and set LOCAL_EMBED_URL=http://127.0.0.1:8081/v1 (+ LOCAL_EMBED_KEY if keyed)."""
    if not text:
        return None
    payload = {"input": text[:8000]}
    if EMBED_MODEL:
        payload["model"] = EMBED_MODEL
    headers = {"Content-Type": "application/json"}
    ek = os.environ.get("LOCAL_EMBED_KEY", "") or KEY
    if ek:
        headers["Authorization"] = "Bearer " + ek
    req = urllib.request.Request(EMBED_URL + "/embeddings",
                                 data=json.dumps(payload).encode(), headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            out = json.loads(r.read())
        return out["data"][0]["embedding"]
    except Exception:
        return None


# Character cap per embed_many request. An embedding server run with --ctx-size 4096 and
# --ubatch-size 2048 rejects a batch over its token budget as a whole, and the batch falls back
# to embed() one by one, costing more requests than no batching at all. At roughly 3 characters
# per token, 6000 characters is about 2000 tokens, under ubatch. A single longer text goes alone, as in embed().
EMBED_BATCH_CHARS = 6000


def embed_many(texts, batch=16, max_chars=EMBED_BATCH_CHARS):
    """Vectors for a list of texts: one /embeddings request per batch of up to `batch` texts and
    `max_chars` characters, with `input` as a list (as in the OpenAI API; llama-server returns
    data[i] with an index field). Returns a list as long as texts. A failed batch (an older server
    without list `input`, context exceeded, timeout, incomplete response) gives None at each of
    its positions and the caller embeds those with embed() one by one. Empty text: None, no request."""
    out = [None] * len(texts)
    chunks, cur, size = [], [], 0
    for i, text in enumerate(texts):
        if not text:
            continue
        text = text[:8000]   # same cut as embed(): same text, same vector
        if cur and (len(cur) >= max(1, batch) or size + len(text) > max_chars):
            chunks.append(cur)
            cur, size = [], 0
        cur.append((i, text))
        size += len(text)
    if cur:
        chunks.append(cur)
    headers = {"Content-Type": "application/json"}
    ek = os.environ.get("LOCAL_EMBED_KEY", "") or KEY
    if ek:
        headers["Authorization"] = "Bearer " + ek
    for chunk in chunks:
        payload = {"input": [text for _, text in chunk]}
        if EMBED_MODEL:
            payload["model"] = EMBED_MODEL
        req = urllib.request.Request(EMBED_URL + "/embeddings",
                                     data=json.dumps(payload).encode(), headers=headers)
        try:
            # embed()'s 30 s is mostly waiting for a busy server (GPU shared with the chat model),
            # not compute, so a batch gets it once plus 2 s per text
            with urllib.request.urlopen(req, timeout=30 + 2 * len(chunk)) as r:
                data = sorted(json.loads(r.read())["data"], key=lambda d: d["index"])
            # order only by index: a missing or extra item means retrying the batch one by one,
            # not guessing which vector belongs to which text
            if [d["index"] for d in data] != list(range(len(chunk))):
                continue
            vecs = [d["embedding"] for d in data]
            if not all(isinstance(v, list) and v for v in vecs):
                continue
        except Exception:
            continue
        for (i, _), vec in zip(chunk, vecs):
            out[i] = vec
    return out
