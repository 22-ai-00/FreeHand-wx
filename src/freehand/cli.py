"""Command line entry point: the interactive session, headless runs and the subcommands."""
from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path
from typing import Any

from freehand import RAY_VERSION, __version__, safepath
from freehand.runtime import agent as runtime
from freehand.runtime import auth, osutil, providers

PROMPT = Path(__file__).resolve().parent / "prompt.md"
DIST = "freehand-ai"                 # the distribution name; the command and the package are called freehand
SOURCE = "git+https://github.com/22-ai-00/ray"     # where install.sh builds it from; not on PyPI yet
CHECK_MODEL = "gpt-6.1-sol"          # live checks use this model by default, not the benchmark model (gpt-6-astra)
# `freehand login <service>` saves an API key under the variable the provider reads it from.
KEY_SERVICES = {
    "openai": ("OpenAI", providers.RESPONSES, "OPENAI_API_KEY"),
    "anthropic": ("Anthropic", providers.ANTHROPIC, "ANTHROPIC_API_KEY"),
    "openrouter": ("OpenRouter", providers.CHAT, "OPENROUTER_API_KEY"),
    "aimlapi": ("AI/ML API", providers.CHAT, "AIMLAPI_API_KEY"),
    "gemini": ("Google Gemini", providers.CHAT, "GEMINI_API_KEY"),
    "deepseek": ("DeepSeek", providers.CHAT, "DEEPSEEK_API_KEY"),
    "kimi": ("Moonshot Kimi", providers.CHAT, "MOONSHOT_API_KEY"),
    "kimi-cn": ("Moonshot Kimi (CN)", providers.CHAT, "MOONSHOT_API_KEY"),
    "qwen": ("Alibaba Qwen", providers.CHAT, "DASHSCOPE_API_KEY"),
    "qwen-cn": ("Alibaba Qwen (CN)", providers.CHAT, "DASHSCOPE_API_KEY"),
    "zai": ("Z.ai GLM", providers.CHAT, "ZAI_API_KEY"),
    "zhipu": ("Zhipu GLM (CN)", providers.CHAT, "ZHIPU_API_KEY"),
    "minimax": ("MiniMax", providers.CHAT, "MINIMAX_API_KEY"),
    "minimax-cn": ("MiniMax (CN)", providers.CHAT, "MINIMAX_API_KEY"),
    "xai": ("xAI", providers.CHAT, "XAI_API_KEY"),
    "groq": ("Groq", providers.CHAT, "GROQ_API_KEY"),
    "mistral": ("Mistral", providers.CHAT, "MISTRAL_API_KEY"),
    "bedrock": ("Amazon Bedrock", providers.ANTHROPIC, "AWS_BEARER_TOKEN_BEDROCK"),
    "bedrock-openai": ("Bedrock (OpenAI API)", providers.CHAT, "AWS_BEARER_TOKEN_BEDROCK"),
    "azure": ("Azure OpenAI", providers.RESPONSES, "AZURE_OPENAI_API_KEY"),
    "azure-claude": ("Azure Foundry Claude", providers.ANTHROPIC, "ANTHROPIC_FOUNDRY_API_KEY"),
}
# services that take the person's Google Cloud sign-in instead of a key: `login` only names the project
GOOGLE_SERVICES = {"vertex": ("Google Vertex AI", providers.CHAT),
                   "vertex-claude": ("Vertex AI Claude", providers.ANTHROPIC)}
UNTRUSTED_HEADLESS = ("This folder is not trusted, so its AGENTS.md and project skills are left out. To load them, "
                      "run `freehand` here once and trust the folder.")
CHECK_TASK = ("This is a connectivity check of the Freehand harness. Call the bash tool with command "
              "'echo freehand-check && cat check_token.txt' right now, then reply with its output.")


def reasoning_round_trip(token: str, model: str, api_base: str) -> tuple[bool, str]:
    """Two direct calls: one that needs some reasoning, then one that sends its encrypted reasoning back."""
    import urllib.request

    from freehand import net

    def call(items: list[dict[str, Any]]) -> dict[str, Any]:
        body = {"model": model, "instructions": "You are a careful assistant.", "store": False, "stream": True,
                "reasoning": {"effort": "high"}, "include": ["reasoning.encrypted_content"], "input": items}
        req = urllib.request.Request(f"{api_base.rstrip('/')}/responses", data=json.dumps(body).encode(), method="POST",
                                     headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}",
                                              "User-Agent": runtime.Agent.user_agent})
        with net.urlopen(req, timeout=300) as resp:
            return runtime.read_stream(resp)

    def user(text: str) -> dict[str, Any]:
        return {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]}

    items = [user("A train leaves at 09:47 and arrives at 14:12; a second leg takes 2h55m after a 38-minute wait. "
                  "At what time does the trip end? Answer with the time only.")]
    first = call(items)
    kept = [{k: it[k] for k in ("type", "id", "summary", "encrypted_content") if k in it}
            for it in first.get("output", []) if it.get("type") == "reasoning" and it.get("encrypted_content")]
    if not kept:
        return False, "no encrypted reasoning item was returned"
    answer = [{"type": "message", "role": "assistant", "content": it.get("content", [])}
              for it in first["output"] if it.get("type") == "message"]
    second = call(items + kept + answer + [user("Add 1 hour 5 minutes to that. Time only.")])
    return second.get("status") == "completed", f"{len(kept)} item(s) returned and accepted on the next request"


def plan_line() -> str:
    return f"Using ChatGPT plan · Manage usage: {auth.USAGE_URL}"


def read_secret(prompt: str) -> str:
    """A key typed without echo, or the first line of a pipe; never an argument, which the shell would record."""
    if sys.stdin.isatty():
        import getpass
        return getpass.getpass(prompt).strip()
    return sys.stdin.readline().strip()


def key_target(args: argparse.Namespace) -> tuple[str, str | None, str] | None:
    """What `login`/`logout` act on when it is an API key: (label, provider or None, variable name)."""
    if args.key_env:
        return args.key_env, None, args.key_env
    return KEY_SERVICES.get(args.service)


def save_key(label: str, provider: str | None, name: str, key: str, default: bool = False,
             service: str | None = None, places: dict[str, str] | None = None,
             model: str | None = None) -> tuple[list[str], bool]:
    """Save an API key under *name* in auth.json (nowhere else) and, when it is the only credential there is or
    *default* is set, make its provider (and service preset) the one new sessions use. Returns what to tell the
    person, and whether another provider/service is still the default."""
    from freehand import session
    store = auth.Store()
    from freehand.runtime import copilot
    others = store.has_login() or copilot.ready() or any(providers.api_key(v[2]) for v in KEY_SERVICES.values())
    store.set_api_key(name, key)
    said = [f"Saved in {store.path} (only your account can read it). It is used when "
            f"{name} is not set in the environment."]
    if provider is None:
        return said + [f'Name it in the settings that use it: "api_key_env": "{name}".'], False
    extra = session.service_settings(service or "", places, model)
    settings = session.load_settings()
    current = settings.get("provider") or providers.RESPONSES
    same_service = current == provider and all(settings.get(k) == v for k, v in extra.items() if k != "model")
    if default or (not same_service and not others):                # the only credential there is: use it
        dropped = session.set_default_provider(provider, extra)
        said.append(f"New sessions use {label}" + (f" (removed the previous provider's {', '.join(dropped)} from "
                                                   f"{session.settings_path()})." if dropped else "."))
        return said, False
    return said, not same_service


def read_line(prompt: str, offered: str = "") -> str:
    """A line typed at a terminal, or *offered* when nothing is typed or nobody is there to type it."""
    if not sys.stdin.isatty():
        return offered
    print(f"{prompt} [{offered}]: " if offered else f"{prompt}: ", end="", flush=True)
    return sys.stdin.readline().strip() or offered


def ask_places(args: argparse.Namespace, label: str) -> dict[str, str] | None:
    """The places the service's address leaves open, from the flags or typed at a terminal; None (said why) when one
    is missing or malformed."""
    from freehand import session
    places: dict[str, str] = {}
    for place, offered in ({} if args.key_env else session.service_places(args.service)).items():
        places[place] = (getattr(args, place, None) or read_line(f"{label} {place}", offered)).strip()
        problem = session.place_problem(place, places[place])
        if problem:
            print(problem + (f" Pass --{place}." if not places[place] else ""), file=sys.stderr)
            return None
    return places


def login_google(args: argparse.Namespace) -> int:
    """Point new sessions at a Vertex AI service in the person's project. Nothing is saved but that: requests are
    signed with their Google Cloud sign-in, which Google's own tools keep."""
    from freehand import session
    label, provider = GOOGLE_SERVICES[args.service]
    problem = auth.google_problem()
    if problem == auth.GOOGLE_INSTALL:
        print(problem, file=sys.stderr)
        return 1
    try:
        places = ask_places(args, label)
    except KeyboardInterrupt:
        print()
        return 1
    if places is None:
        return 1
    dropped = session.set_default_provider(provider, session.service_settings(args.service, places))
    print(f"New sessions use {label} in the project {places['project']}" + (
        f" (removed the previous provider's {', '.join(dropped)} from {session.settings_path()})." if dropped else "."))
    if problem:
        print(problem, file=sys.stderr)
    return 0


def login_key(args: argparse.Namespace, label: str, provider: str | None, name: str) -> int:
    from freehand import session
    preset = {} if args.key_env else session.SERVICES.get(args.service) or {}
    model = None
    try:
        places = ask_places(args, label)
        if places is None:
            return 1
        if preset.get("deployment"):
            model = (args.deployment or read_line(f"{label} deployment name", str(preset.get("model") or ""))).strip()
    except KeyboardInterrupt:
        print()
        return 1
    try:
        key = read_secret(f"{label} API key (not shown): ")
    except (EOFError, KeyboardInterrupt):
        print()
        return 1
    if not key:
        print("No key given; nothing was saved.", file=sys.stderr)
        return 1
    said, other_default = save_key(label, provider, name, key, default=args.default, service=args.service,
                                   places=places, model=model)
    print("\n".join(said))
    if other_default:
        extra = session.service_settings(args.service or "", places, model)
        flags = f"--provider {provider}" + (
            f" --api-base {extra['api_base']} --api-key-env {name}" if extra.get("api_base") else "") + (
            f" --model {extra['model']}" if preset.get("deployment") else "")
        print(f"Use it with `freehand {flags}`, or make it the default: `freehand login {args.service} --default`.")
    return 0


def remote_sign_in(port: int = auth.DEFAULT_PORT) -> str | None:
    """On a machine reached over SSH, or in a container, the browser that signs in is on another computer, and the
    sign-in ends at 127.0.0.1 on this one, which that browser cannot reach. What to do about it, or None here."""
    if os.environ.get("SSH_CONNECTION") or os.environ.get("SSH_TTY"):
        return (f"This is a remote machine: the sign-in ends at 127.0.0.1:{port} here. Forward that port from "
                f"your own computer first (ssh -L {port}:127.0.0.1:{port} <this host>), then open the link there.")
    if Path("/.dockerenv").exists() or Path("/run/.containerenv").exists():
        return (f"This is a container: the sign-in ends at 127.0.0.1:{port} inside it, which your browser cannot "
                "reach. Sign in on your own machine instead (see docs/container.md), or publish the port.")
    return None


def login_copilot(args: argparse.Namespace) -> int:
    from freehand.runtime import copilot
    if not getattr(args, "allow_plaintext", False):
        # Asked before the device code, so that an authorization on GitHub is never thrown away by a later "no".
        print(copilot.storage_notice())
        if not sys.stdin.isatty():
            print("Copilot sign-in needs your agreement to that: pass --allow-plaintext, or use a supported "
                  "environment token; see docs/copilot.md.", file=sys.stderr)
            return 1
        try:
            agreed = input("Keep the sign-in in that file? [y/N] ").strip().lower() in ("y", "yes")
        except EOFError:
            agreed = False
        if not agreed:
            print("Nothing was saved.")
            return 1

    def notify(message: dict) -> None:
        data = message.get("login")
        if data:
            print(f"Open {data['url']} and enter code {data['code']}.", flush=True)
            if not args.no_browser:
                import webbrowser
                webbrowser.open(data["url"])
    try:
        print("Starting the official Copilot runtime (first use may download it).", flush=True)
        result = copilot.invoke("login", notify=notify, timeout=600, data={"allow_plaintext": True})
        if not result.get("authenticated"):
            print("GitHub Copilot sign-in was not completed.", file=sys.stderr)
            return 1
    except copilot.CopilotError as exc:
        print(f"Copilot sign-in failed: {exc}", file=sys.stderr)
        return 1
    print(f"Signed in with GitHub Copilot as {result.get('login') or 'your GitHub account'}.")
    print("Requests use your Copilot subscription and are subject to its usage limits and billing.")
    if args.default:
        from freehand import session
        session.set_default_provider(providers.COPILOT)
    else:
        print("Use `freehand --provider copilot`, or sign in with --default for new sessions.")
    return 0


def cmd_login(args: argparse.Namespace) -> int:
    if args.service == "copilot" and not args.key_env:
        return login_copilot(args)
    if args.service in GOOGLE_SERVICES and not args.key_env:
        return login_google(args)
    target = key_target(args)
    if target:
        return login_key(args, *target)
    store = auth.Store()
    hint = remote_sign_in(args.port)
    if hint:
        print(hint, file=sys.stderr)
    try:
        acct, first = auth.login(store, new_account=args.new_account, port=args.port,
                                 open_browser=(lambda url: None) if args.no_browser or hint else None)
    except auth.AuthError as exc:
        print(f"Sign-in failed: {exc}", file=sys.stderr)
        return 1
    print(f"Signed in with ChatGPT as {acct.get('email') or acct['subject']}.")
    if not acct.get("plan_usage"):
        print("Plan usage was not granted, so Freehand cannot use your ChatGPT plan with this sign-in. Run "
              "`freehand login` again and allow it, or use your own API key (`freehand login openai`).")
        return 1
    if first:
        print("\nYou're using your ChatGPT plan\n"
              "Freehand's requests count toward your ChatGPT plan usage. You can cap Freehand's weekly share or check "
              f"your usage at {auth.USAGE_URL}\n")
    print(plan_line())
    if args.default:
        from freehand import session
        session.set_default_provider(providers.RESPONSES)
    return 0


def cmd_logout(args: argparse.Namespace) -> int:
    if args.service == "copilot" and not args.key_env:
        from freehand.runtime import copilot
        try:
            result = copilot.invoke("logout")
        except copilot.CopilotError as exc:
            print(f"Copilot sign-out failed: {exc}", file=sys.stderr)
            return 1
        print("Removed the active Copilot-managed sign-in. Credentials are managed by the official SDK runtime.")
        if result.get("authenticated"):
            print("Another credential source remains active; check COPILOT_GITHUB_TOKEN, GH_TOKEN and gh auth.")
        print("To revoke authorization, use GitHub Settings > Applications > Authorized OAuth Apps.")
        return 0
    store = auth.Store()
    target = key_target(args)
    if target:
        print(f"Removed the saved {target[0]} API key." if store.set_api_key(target[2], None)
              else f"No {target[0]} API key is saved.")
        return 0
    if not store.active() or not store.active().get("refresh_token"):
        print("Not signed in.")
        return 0
    if auth.logout(store):
        print("Signed out; the refresh token was revoked.")
    else:
        print("Signed out locally, but revocation could not be confirmed. To be sure, disconnect Freehand in ChatGPT "
              "Settings > Security and login > Sign in with ChatGPT.")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    """Every credential Freehand could use, without showing any of them."""
    import os

    from freehand import session
    store = auth.Store()
    acct = store.active()
    signed_in = bool(acct and acct.get("refresh_token"))
    if signed_in:
        print(f"Signed in with ChatGPT as {acct.get('email') or acct['subject']}")
        if acct.get("plan_usage"):
            print(plan_line())
        else:
            print("Plan usage is not enabled for this sign-in; run `freehand login` again and allow it.")
        left = float(acct.get("expires_at") or 0) - time.time()
        print(f"Access token: {'valid for %d min' % (left // 60) if left > 0 else 'expired'} (refreshed automatically)")
    else:
        print("Not signed in with ChatGPT (`freehand login`).")
    saved = store.api_keys()
    names = sorted({v[2] for v in KEY_SERVICES.values()} | set(saved))
    found = [(n, "environment" if os.environ.get(n) else "saved") for n in names if os.environ.get(n) or n in saved]
    for name, where in found:
        print(f"API key {name}: {where}")
    if not found:
        print("No API keys (`freehand login openai`, `freehand login anthropic`, or the environment).")
    from freehand.runtime import copilot
    copilot_ready = copilot.ready()
    if copilot_ready:
        print("GitHub Copilot: configured (official runtime verifies credentials when used).")
    settings = session.load_settings()
    print(f"Provider of new sessions: {settings.get('provider') or providers.RESPONSES}"
          + (" (through the gateway in config.json)" if session.gateway() else ""))
    print(f"Credentials: {store.path}")
    return 0 if signed_in or found or copilot_ready else 1


def cmd_models(args: argparse.Namespace) -> int:
    """The models of the provider new sessions use (or --provider), with whatever credential a session would."""
    from freehand import connections, session
    if getattr(args, "sync", False):
        try:
            count = session.sync_catalog(url=args.catalog_url or None)
        except Exception as exc:  # noqa: BLE001
            print(f"Could not sync model catalog: {exc}", file=sys.stderr)
            return 1
        if count:
            print(f"Synced {count} model entries into {auth.home() / 'models.json'}.")
        else:
            print("Catalog sync is disabled (`model_catalog_url` is empty/null) or returned no entries.")
        return 0
    settings, gw = session.load_settings(), None if args.provider else session.gateway()
    name = args.provider or settings.get("provider") or providers.RESPONSES
    if name == providers.COPILOT:
        from freehand.runtime import copilot
        try:
            result = copilot.invoke("models")
            copilot.remember(result["status"])
        except copilot.CopilotError as exc:
            print(f"Could not list Copilot models: {exc}", file=sys.stderr)
            return 1
        for model in result["models"]:
            print(model["slug"])
        return 0
    prov = providers.get(name)
    mine = (settings.get("provider") or providers.RESPONSES) == name     # api_base and the key variable are its own
    base = str((gw or {}).get("api_base") or (mine and settings.get("api_base")) or prov.api_base)
    env = str(providers.key_env({"api_base": base, "api_key_env": (gw or {}).get("api_key_env")
                                 or (mine and settings.get("api_key_env"))}, prov) or "")
    if not base:
        print('This provider has no address of its own: set "api_base" in config.json.', file=sys.stderr)
        return 1
    try:
        if name == providers.RESPONSES and not gw and auth.Store().has_login():
            # Not shortened: the server rotates the refresh token before it answers, so a refresh cut off at 5 s
            # leaves a retired token behind and the next refresh signs the person out.
            token = auth.Store().access_token()
            models = auth.list_models(token, base)
            session.refresh_models(token, base, timeout=5)
        else:
            key = providers.request_key(env)
            if not key and base.rstrip("/") == prov.api_base.rstrip("/"):
                print(session.credentials_problem({"provider": name}) or f"Set {env}.", file=sys.stderr)
                return 1
            if name == providers.ANTHROPIC:
                if not key:  # the SDK would fall back to ANTHROPIC_API_KEY or ANTHROPIC_AUTH_TOKEN for this address
                    print(f"Set {env}." if env else 'Name the variable that holds the key for this address '
                          '("api_key_env" in config.json).', file=sys.stderr)
                    return 1
                models = [{"slug": m["slug"], "name": m.get("display_name") or m["slug"]}
                          for m in session.refresh_models(key, base, name, timeout=5)]
            else:
                models = auth.list_models(key, base)
    except Exception as exc:  # noqa: BLE001  (a sign-in problem, the network, a service without a model list)
        _, message = connections.discovery_error(exc)
        print(message, file=sys.stderr)
        return 1
    for m in models:
        print(m["slug"] if m["name"] == m["slug"] else f"{m['slug']}  ({m['name']})")
    return 0


def _tool_outputs(items: list[dict[str, Any]], prov_name: str) -> list[str]:
    if prov_name == providers.RESPONSES:
        return [str(i.get("output") or "") for i in items if i.get("type") == "function_call_output"]
    if prov_name == providers.ANTHROPIC:
        return [str(b.get("content") or "") for i in items
                if i.get("role") == "user" and isinstance(i.get("content"), list)
                for b in i["content"] if isinstance(b, dict) and b.get("type") == "tool_result"]
    return [str(i.get("content") or "") for i in items if i.get("role") == "tool"]


def cmd_check(args: argparse.Namespace) -> int:
    """Live check of a provider or the ChatGPT sign-in: model list, then a tiny agent run that streams, calls bash,
    carries reasoning and harness status messages across requests, and finishes."""
    from freehand import session as sess
    ok = True

    def report(passed: bool, text: str) -> None:
        nonlocal ok
        ok = ok and passed
        print(f"  {'✓' if passed else '✗'} {text}")

    service = getattr(args, "service", None) or ""
    try:
        preset = {**(sess.SERVICES.get(service) or {}), **sess.service_settings(service)}
    except ValueError as exc:                               # an Azure resource: only the person can name it
        if not getattr(args, "api_base", None):
            print(f"{exc} Pass --api-base with the service's address.", file=sys.stderr)
            return 2
        preset = {k: v for k, v in (sess.SERVICES.get(service) or {}).items() if k != "api_base"}
    model_arg = getattr(args, "model", None) or getattr(args, "session_model", None)
    overrides = {k: v for k, v in (
        ("provider", getattr(args, "provider", None) or preset.get("provider")),
        ("api_base", getattr(args, "api_base", None) or preset.get("api_base")),
        ("api_key_env", getattr(args, "api_key_env", None) or preset.get("api_key_env")),
        ("model", model_arg or preset.get("model")),
    ) if v}
    cfg = sess.new_config(Path.cwd(), interactive=False, overrides=overrides)
    prov_name = str(cfg.get("provider") or providers.RESPONSES)
    store = auth.Store()
    acct = store.active()
    use_chatgpt = (prov_name == providers.RESPONSES
                   and str(cfg.get("api_base") or "").rstrip("/") == runtime.DEFAULT_CONFIG["api_base"].rstrip("/")
                   and bool(acct and acct.get("refresh_token")) and not overrides.get("api_key_env"))
    if use_chatgpt:
        assert acct is not None
        print(f"Freehand {__version__} check: Sign in with ChatGPT as {acct.get('email') or acct['subject']}")
        print(f"  {plan_line()}")
        print("  This sends a few small requests on your ChatGPT plan.")
        try:
            token = store.access_token()
            models = auth.list_models(token, runtime.DEFAULT_CONFIG["api_base"])
        except Exception as exc:  # noqa: BLE001
            report(False, f"listing models failed: {exc}")
            return 1
        slugs = [m["slug"] for m in models]
        report(bool(slugs), f"{len(slugs)} models available: {', '.join(slugs[:12]) or 'none'}")
        model = model_arg or (CHECK_MODEL if CHECK_MODEL in slugs else (slugs[0] if slugs else None))
        if not model:
            return 1
        run_cfg: dict[str, Any] = {"model": model, "reasoning_effort": args.effort, "auth": "chatgpt", "max_turns": 6}
    else:
        problem = sess.credentials_problem(cfg)
        if problem:
            print(problem, file=sys.stderr)
            return 1
        base = str(cfg.get("api_base") or "")
        env = str(cfg.get("api_key_env") or "")
        try:
            key = providers.request_key(env)
        except auth.NeedLogin as exc:
            print(exc, file=sys.stderr)
            return 1
        print(f"Freehand {__version__} check: {prov_name} at {base}")
        slugs = []
        try:
            if prov_name == providers.COPILOT:
                from freehand.runtime import copilot
                result = copilot.invoke("models")
                copilot.remember(result["status"])
                listed = result["models"]
            else:
                listed = sess.refresh_models(key or "", base, prov_name)
            slugs = [str(m.get("slug")) for m in listed if m.get("slug")]
            report(bool(slugs), f"{len(slugs)} models listed (sample: {', '.join(slugs[:6]) or 'none'})")
        except Exception as exc:  # noqa: BLE001
            print(f"  · model list skipped ({exc})")
        model = str(cfg.get("model") or (slugs[0] if slugs else ""))
        if not model:
            print("Pass --model MODEL (none configured and model list returned none).", file=sys.stderr)
            return 1
        run_cfg = {**cfg, "model": model, "reasoning_effort": args.effort, "max_turns": 6}

    print(f"  model for the run: {model} (reasoning effort {args.effort})")
    events: Counter[str] = Counter()
    with tempfile.TemporaryDirectory(prefix="freehand-check-") as td:
        sdir, work = Path(td) / "session", Path(td) / "work"
        sdir.mkdir()
        work.mkdir()
        (work / "check_token.txt").write_text("ok\n", encoding="utf-8")
        shutil.copyfile(PROMPT, sdir / "prompt.md")
        (sdir / "task.md").write_text(sess.context_block(work, project=False) + CHECK_TASK + "\n", encoding="utf-8")
        (sdir / "config.json").write_text(json.dumps({**run_cfg, "workdir": str(work)}), encoding="utf-8")
        agent = runtime.Agent(sdir)
        agent.log_to_stderr = False
        agent.stream_listener = lambda kind, data: events.update([kind])
        rc = agent.run()
        meta = json.loads(osutil.read_text((sdir / ".state" / "meta.json")))
        items = json.loads(osutil.read_text((sdir / "transcript.json")))["items"]

    done = meta["status"] == "done"
    report(done, f"agent run: status {meta['status']} after {meta['model_calls']} model calls"
           + ("" if done else f" — {str(meta.get('finish_summary'))[:600]}"))
    report(events["response.completed"] >= 1 and events["response.output_item.done"] >= 1,
           f"streaming: {events['response.completed']} completed responses, {sum(events.values())} events")
    outputs = _tool_outputs(items, prov_name)
    report(any("freehand-check" in o for o in outputs), "function tool call (bash) accepted and executed")
    if use_chatgpt:
        try:
            passed, detail = reasoning_round_trip(store.access_token(), model, runtime.DEFAULT_CONFIG["api_base"])
        except Exception as exc:  # noqa: BLE001
            passed, detail = False, f"failed: {exc}"
        report(passed, f"encrypted reasoning round trip: {detail}")
        developer = [i for i in items if i.get("role") == "developer"]
        report(bool(developer) and done and meta["model_calls"] >= 2,
               f"developer-role status messages accepted ({len(developer)} in the transcript)")
    else:
        report(done and meta["model_calls"] >= 2,
               f"multi-turn tool + status round trip accepted ({meta['model_calls']} model calls)")
    print(f"  tokens: input {meta['input_tokens']:,} (cached {meta['cached_tokens']:,}), output {meta['output_tokens']:,}")
    print("All checks passed." if ok and rc == 0 else "Some checks failed.")
    return 0 if ok and rc == 0 else 1


def ask_trust(cwd: Path) -> bool | None:
    """The first time in a folder: whether the person trusts what is in it. None when they backed out."""
    from freehand import session, style, tui
    palette = style.PALETTES[style.detect(session.load_settings().get("theme"))]
    rows = [("Yes, I trust this folder", "its AGENTS.md and project skills are loaded"),
            ("No", "its AGENTS.md and project skills are left out")]
    pick = tui.select("Do you trust the files in this folder?", rows, style=style.pt_style(palette), filterable=False,
                      subtitle=f"{session.project_key(cwd)}\n Either way, commands run with your permissions: Freehand "
                               "has no sandbox. Use a container for code you do not trust.")
    if pick is None:
        return None
    session.set_trust(cwd, pick == 0)
    return pick == 0


def run_print(task: str, cwd: Path, overrides: dict[str, Any], as_json: bool = False, *, cont: bool = False,
              resume: str | None = None) -> int:
    """Headless: one task, activity on stderr, the model's final reply on stdout. With *cont* or *resume* the
    task is the next message of an earlier session; `-` reads the task from standard input."""
    from rich.console import Console

    from freehand import session, ui, usercommands
    if task.strip() == "-":
        task = sys.stdin.read()
    if not task.strip():
        print("No task: give it after -p, or use `-p -` and write it to standard input.", file=sys.stderr)
        return 2
    d: Path | None = None
    if resume:
        d = session.find(resume)
        if d is None:
            print(f"No single session matches {resume!r} (see `freehand sessions --all`).", file=sys.stderr)
            return 2
    elif cont or resume is not None:
        found = session.for_cwd(cwd, interactive_only=False)
        if found:
            d = found[0]["path"]
        else:
            print("No earlier session in this directory; starting a new one.", file=sys.stderr)
    console = Console(stderr=True, highlight=False)
    json_out = sys.stdout if as_json else None
    if d is not None:
        bound = [k for k in ("provider", "api_base", "api_key_env") if k in overrides]
        if bound:                                    # a session keeps the API it was started with
            flags = ", ".join("--" + k.replace("_", "-") for k in bound)
            print(f"Ignored for a resumed session: {flags}.", file=sys.stderr)
        rc, summary = ui.run_headless(d, console=console, json_out=json_out, message=task.strip(),
                                      overrides={k: v for k, v in overrides.items() if k not in bound})
    else:
        trusted = session.trust(cwd) is True
        if not trusted and (session.project_files(cwd) or session.skills(cwd) != session.skills(cwd, project=False)):
            # Nobody is asked here, so without this line the project's instructions would just quietly be missing.
            print(UNTRUSTED_HEADLESS, file=sys.stderr)
        d = session.create(cwd, interactive=False, overrides=overrides)
        agent = runtime.Agent(d)
        agent.load_config()
        problem = session.credentials_problem(agent.cfg)
        if problem:                                  # before any request: the service would only answer 401
            from freehand.runtime import calltrace
            shutil.rmtree(d, ignore_errors=True)
            shutil.rmtree(calltrace.trace_dir(d), ignore_errors=True)
            print(problem, file=sys.stderr)
            if as_json:                              # a script reading the events still gets its result line
                print(json.dumps({"type": "result", "status": "error", "summary": problem}), flush=True)
            return 2
        # a slash command that is a message (yours, a trusted project's, a skill, /init, /review) is sent as the
        # text it stands for, as the terminal sends it
        task = usercommands.expand(cwd, task.strip(), project=trusted, taken=ui.COMMANDS) or task.strip()
        (d / "task.md").write_text(session.context_block(cwd, project=trusted)
                                   + task + "\n", encoding="utf-8")
        rc, summary = ui.run_headless(d, console=console, json_out=json_out)
    if summary:
        # the answer is what stdout is for: `x=$(freehand -p ...)` must not take an error for one
        print(summary, file=sys.stdout if rc == 0 else sys.stderr)
    return rc


VALUE_OPTIONS = {"-p", "--print", "--model", "--effort", "--provider", "--api-base", "--api-key-env"}


def first_message(argv: list[str], commands: set[str]) -> tuple[list[str], str | None]:
    """`freehand "fix the failing test"`: a first word that is not a subcommand is treated as the session's first
    message. Returns the arguments without it, and the message."""
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--":
            return argv, None
        if arg.startswith("-"):
            i += 2 if arg in VALUE_OPTIONS else 1
            if arg in ("--resume", "--attach") and i < len(argv) and not argv[i].startswith("-") \
                    and argv[i] not in commands:
                i += 1                                  # its optional session ID
            continue
        if arg in commands:
            return argv, None
        return argv[:i] + argv[i + 1:], arg
    return argv, None


def parse(parser: argparse.ArgumentParser, argv: list[str]) -> argparse.Namespace:
    """`mcp add NAME -- COMMAND ...`: before Python 3.12 argparse rejects what follows `--` once options came before
    it, so the server's command is taken off first and handed over as it is."""
    cut = argv.index("--") if "--" in argv else -1
    if cut > 0 and "mcp" in argv[:cut]:
        args = parser.parse_args(argv[:cut])
        if getattr(args, "action", None) == "add":
            args.argv = argv[cut + 1:]
            return args
    return parser.parse_args(argv)


def pick_session(cwd: Path, wanted: str | None, latest: bool) -> Path | None:
    from freehand import session
    if wanted:
        root = session.sessions_dir()
        matches = sorted(d for d in root.iterdir() if d.is_dir() and d.name.startswith(wanted)) if root.is_dir() else []
        if len(matches) != 1:
            print(f"No single session matches {wanted!r}." if not matches else f"{wanted!r} is ambiguous.", file=sys.stderr)
            return None
        return matches[0]
    found = session.for_cwd(cwd)
    if not found:
        print("No earlier session in this directory; starting a new one.", file=sys.stderr)
        return None
    if latest:
        return found[0]["path"]
    from freehand import style, tui, ui
    palette = style.PALETTES[style.detect(session.load_settings().get("theme"))]
    pick = tui.select("Resume a session", ui.session_rows(found), style=style.pt_style(palette),
                      subtitle="Esc starts a new session")
    return found[pick]["path"] if pick is not None else None


def run_interactive(cwd: Path, args: argparse.Namespace, overrides: dict[str, Any]) -> int:
    if not sys.stdin.isatty():
        print("The interactive session needs a terminal; use `freehand -p \"<task>\"` for scripts.", file=sys.stderr)
        return 2
    from freehand import session, ui
    d = pick_session(cwd, args.resume or None, args.cont) if (args.cont or args.resume is not None) else None
    resumed = d is not None
    if d is not None and getattr(args, "fork", False):   # --fork: go on in a copy; the session picked stays as it was
        before = d.name
        d = session.fork(d)
        print(f"Forked {before} into {d.name}.", file=sys.stderr)
    if d is None:
        if session.trust(cwd) is None and ask_trust(cwd) is None:
            return 0
        d = session.create(cwd, interactive=True, overrides=overrides)
    app = ui.Interactive(d, cwd, first=getattr(args, "first", None), overrides=overrides)
    if resumed:
        bound = [k for k in ("provider", "api_base", "api_key_env") if k in overrides]
        if bound:                                    # the transcript is in the session's provider format
            print(f"Ignored for a resumed session: {', '.join('--' + k.replace('_', '-') for k in bound)}.", file=sys.stderr)
        # model and effort apply to it, without becoming defaults
        session.apply_run_overrides(app.agent.cfg, {k: v for k, v in overrides.items() if k not in bound})
    try:
        return app.run()
    except Exception as exc:                         # the class exists on Windows only, so it is known by its name
        if type(exc).__name__ != "NoConsoleScreenBufferError":
            raise
        print(NO_CONSOLE, file=sys.stderr)
        return 2


def cmd_sessions(args: argparse.Namespace) -> int:
    from freehand import session
    if args.action in ("rm", "export"):
        d = session.find(args.id) if args.id else None
        if d is None:
            print(f"No single session matches {args.id!r} (see `freehand sessions`).", file=sys.stderr)
            return 1
        if args.action == "export":
            from freehand import export
            html = args.html or bool(args.output and args.output.lower().endswith((".html", ".htm")))
            text = export.export_html(d) if html else session.export_markdown(d)
            if args.output:
                Path(args.output).write_text(text, encoding="utf-8")
                print(f"Exported to {args.output}")
            else:
                print(text)
            return 0
        if not args.yes:
            title = session.info(d).get("title") or "untitled"
            try:
                if input(f"Delete session {d.name} ({title})? [y/N] ").lower() != "y":
                    return 1
            except EOFError:
                print("No answer; nothing was deleted (use -y).", file=sys.stderr)
                return 1
        from freehand.runtime import calltrace
        try:
            with session.locked(d):
                safepath.remove(session.sessions_dir(), d)
                trace = calltrace.trace_dir(d)
                with contextlib.suppress(OSError):
                    safepath.remove(trace.parent, trace)
        except (OSError, RuntimeError) as exc:
            print(exc, file=sys.stderr)
            return 1
        print(f"Deleted {d.name}")
        return 0
    rows = session.all_sessions()
    if not args.all:
        rows = [r for r in rows if r.get("cwd") == str(Path.cwd())]
    for r in rows[: args.limit]:
        m = r.get("meta") or {}
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(r["updated"]))
        where = f"  {r.get('cwd')}" if args.all else ""
        print(f"{r['id']}  {when}  {m.get('model_calls', 0):>4} calls  {m.get('input_tokens', 0) / 1e6:>6.2f}M in  "
              f"{(r.get('title') or '(untitled)')[:60]}{where}")
    if not rows:
        print("No sessions here yet." if not args.all else "No sessions yet.")
    return 0


def cmd_trace(args: argparse.Namespace) -> int:
    """What every model call of a session was sent and got back, from its log/trace (see runtime/calltrace.py)."""
    import json
    from freehand import session
    from freehand.runtime import calltrace
    if args.id:
        d = session.find(args.id)
    else:
        here = session.for_cwd(Path.cwd(), interactive_only=False)
        d = Path(here[0]["path"]) if here else None
    if d is None:
        print(f"No single session matches {args.id!r} (see `freehand sessions`)." if args.id
              else "No session here yet (pass a session ID).", file=sys.stderr)
        return 1
    r = calltrace.Reader(calltrace.trace_dir(d))
    if not r.requests:
        print(f"{d.name} has no call trace: sessions record one from this version of Freehand on.", file=sys.stderr)
        return 1
    if args.request is not None:
        if args.request not in r.requests:
            print(f"No request {args.request}; this session has 1 to {max(r.requests)}.", file=sys.stderr)
            return 1
        text = json.dumps(r.body(args.request), indent=1, ensure_ascii=False) + "\n"
        if args.output:
            Path(args.output).write_text(text, encoding="utf-8")
            print(f"Request {args.request} written to {args.output}"
                  + ("" if r.check(args.request) else " (it does NOT match the recorded hash)"))
        else:
            sys.stdout.write(text)
        return 0
    if args.verify:
        bad = [n for n in r.requests if not r.check(n)]
        print(f"{len(r.requests) - len(bad)} of {len(r.requests)} requests rebuild exactly as sent"
              + (f"; these do not: {', '.join(map(str, bad))}" if bad else ""))
        return 1 if bad else 0
    edits: dict[int, list[dict]] = {}
    for ev in r.edits:
        edits.setdefault(ev["turn"], []).append(ev)
    size = sum(f.stat().st_size for f in calltrace.trace_dir(d).iterdir()) / 1e6
    failed = sum(1 for rs in r.responses.values() for x in rs if not x.get("ok"))
    print(f"{d.name} · {len(r.requests)} requests ({failed} failed) · {sum(map(len, edits.values()))} context edits · "
          f"trace {size:.1f} MB")
    print(f"{'#':>4}  {'turn':>4}  {'items':>5}  {'new':>4}  outcome")
    for n, rec in r.requests.items():
        for ev in edits.pop(rec["turn"] - 1, []):      # an edit recorded in turn t is first sent with turn t + 1
            print(f"      edit ({ev['when']}): {len(ev['removed'])} items removed, {len(ev['added'])} written, "
                  f"{len(ev['after'])} in the transcript after it")
        outs = r.responses.get(n) or [{}]
        o = outs[-1]
        u = o.get("usage") or {}
        what = (f"ok · {u.get('input_tokens', 0):,} in, {u.get('output_tokens', 0):,} out" if o.get("ok")
                else f"failed: {o.get('status') or o.get('error_type') or 'no answer'}" if o else "no outcome (cut short)")
        print(f"{n:>4}  {rec['turn']:>4}  {rec['items']:>5}  {len(rec['add']):>4}  {what}")
    print("freehand trace ID --request N prints a request exactly as sent; --verify checks them all.")
    return 0


def cmd_skills(args: argparse.Namespace) -> int:
    """The skills a session started here would be told about, and where they are looked for."""
    from freehand import session
    cwd = Path.cwd()
    trusted = session.trust(cwd) is True
    found = session.skills(cwd, project=trusted)
    for s in found:
        print(f"{s['name']}  {s['description'][:100]}\n    {s['path']}")
    if not found:
        print("No skills. A skill is a directory with a SKILL.md that opens with `name:` and `description:`, in:")
        for d in session.skill_dirs(cwd, project=trusted):
            print(f"  {d}")
    if not trusted:
        print("This folder is not trusted, so its own skills are left out.")
    return 0


def cmd_mcp(args: argparse.Namespace) -> int:
    """The person's MCP servers: list, add, remove; and what the model runs from bash: tools, call."""
    import re

    from freehand import mcp, session
    settings = session.read_settings()
    raw = settings.get("mcp_servers") if isinstance(settings.get("mcp_servers"), dict) else {}
    known = mcp.servers(settings)
    action = args.action or "list"
    if action in ("list", "tools", "call") and os.environ.get("FREEHAND_SESSION"):
        from freehand import acp_mcp
        try:
            known = acp_mcp.servers(settings, Path(os.environ["FREEHAND_SESSION"]))
        except mcp.McpError as exc:
            print(exc, file=sys.stderr)
            return 1
    if action == "list":
        for name, spec in known.items():
            tag = " (persistent)" if spec.get("persistent") else ""
            label = "ACP session server" if "_acp_socket" in spec else mcp.describe(spec)
            print(f"{name}  {label}{tag}")
        if not known:
            print("No MCP servers. Add one with `freehand mcp add NAME -- COMMAND [ARGS...]` or "
                  "`freehand mcp add NAME --url URL`.")
        return 0
    if action == "add":
        pairs = {}
        for kind, items in (("env", args.env), ("headers", args.header)):
            bad = [i for i in items if "=" not in i]
            if bad:
                print(f"{bad[0]!r} is not NAME=VALUE.", file=sys.stderr)
                return 2
            pairs[kind] = dict(i.split("=", 1) for i in items)
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", args.server):
            print("A server's name is letters, digits, `_`, `.` and `-`.", file=sys.stderr)
            return 2
        if bool(args.url) == bool(args.argv):
            print("Give either --url URL or, after `--`, the command that starts the server.", file=sys.stderr)
            return 2
        spec = ({"url": args.url, **({"headers": pairs["headers"]} if pairs["headers"] else {})} if args.url else
                {"command": args.argv[0], "args": args.argv[1:], **({"env": pairs["env"]} if pairs["env"] else {}),
                 **({"persistent": True} if getattr(args, "persistent", False) else {})})
        session.save_setting("mcp_servers", {**raw, args.server: spec})
        print(f"Added {args.server}: {mcp.describe(spec)}\nNew sessions are told about it; "
              f"`freehand mcp tools {args.server}` checks that it answers.")
        return 0
    if action == "remove":
        if args.server not in raw:
            print(f"No MCP server is called {args.server!r}.", file=sys.stderr)
            return 1
        session.save_setting("mcp_servers", {k: v for k, v in raw.items() if k != args.server})
        print(f"Removed {args.server}.")
        return 0
    spec = known.get(args.server)
    if spec is None:
        print(f"No MCP server is called {args.server!r}" + (f"; there are: {', '.join(known)}." if known else
              "; none is set up (`freehand mcp add`)."), file=sys.stderr)
        return 2
    if action == "_daemon":
        return mcp.serve_daemon(args.server, spec)
    try:
        if action == "call":
            text = sys.stdin.read() if args.arguments == "-" else args.arguments
            try:
                arguments = json.loads(text or "{}")
            except ValueError as exc:
                print(f"The arguments are not valid JSON ({exc}).", file=sys.stderr)
                return 2
            if not isinstance(arguments, dict):
                print("The arguments must be a JSON object, e.g. '{\"path\": \"README.md\"}'.", file=sys.stderr)
                return 2
        with mcp.open_client(args.server, spec, timeout=args.timeout) as client:
            if action == "call":
                result = client.call(args.tool, arguments)
                print(mcp.result_text(result))
                return 1 if result.get("isError") else 0
            tools = client.tools()
            if args.json:
                print(json.dumps(tools, ensure_ascii=False, indent=1))
            elif args.tool:
                tool = next((t for t in tools if t["name"] == args.tool), None)
                if tool is None:
                    print(f"{args.server} has no tool {args.tool!r}; it has: {', '.join(t['name'] for t in tools)}.",
                          file=sys.stderr)
                    return 1
                print(f"{tool['name']}\n{str(tool.get('description') or '').strip()}\n\nInput schema:\n"
                      + json.dumps(tool.get("inputSchema") or {}, ensure_ascii=False, indent=1))
            else:
                for t in tools:
                    first = (str(t.get("description") or "").strip().splitlines() or [""])[0]
                    print(f"{t['name']}  {first[:160]}")
                if not tools:
                    print(f"{args.server} offers no tools.")
    except mcp.McpError as exc:
        print(f"{args.server}: {exc}", file=sys.stderr)
        return 1
    return 0


def cmd_acp(args: argparse.Namespace) -> int:
    from freehand import acp
    overrides = {k: v for k, v in (("model", args.session_model), ("reasoning_effort", args.session_effort),
                                  ("provider", args.provider), ("api_base", args.api_base),
                                  ("api_key_env", args.api_key_env)) if v}
    return acp.run(overrides)


def cmd_web(args: argparse.Namespace) -> int:
    """The interface in a browser window (or, with --json, for the desktop app that starts this)."""
    from freehand import daemon, server
    persistent = bool(getattr(args, "persistent", False))
    start_gateway = bool(getattr(args, "gateway", False)) or persistent
    port = args.port if getattr(args, "port", None) is not None else None
    if args.daemon:
        return daemon.serve(Path.cwd(), persistent=persistent, port=port, start_gateway=start_gateway)
    if args.background:
        try:
            print(json.dumps(daemon.ensure(Path.cwd(), persistent=persistent, port=port,
                                           start_gateway=start_gateway)), flush=True)
        except RuntimeError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        return 0
    if persistent:
        return daemon.serve(Path.cwd(), persistent=True, port=port, start_gateway=start_gateway)
    bind_port = 0 if port is None else port
    try:
        httpd, hub = server.make_server(Path.cwd(), bind_port, start_gateway=start_gateway)
    except OSError as exc:
        print(f"Could not listen on 127.0.0.1:{bind_port} ({exc}).", file=sys.stderr)
        return 1
    url = server.address(httpd, hub)
    if args.json:                                    # one line for the program that started us
        print(json.dumps({"url": url, "version": __version__}), flush=True)
    else:
        print(f"Freehand {__version__} is at {url}\n"
              "It answers this machine only, and only someone with this address. Ctrl-C stops it.", flush=True)
        if not args.no_open:
            import webbrowser
            webbrowser.open(url)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        for c in list(hub.controllers.values()):     # stop what is running so every transcript is left closed
            c.interrupt()
        for c in list(hub.controllers.values()):
            if c.worker:
                c.worker.join(15)
        httpd.server_close()
    return 0


def cmd_daemon(args: argparse.Namespace) -> int:
    """Manage the persistent FreeHand Hub + messaging gateway daemon."""
    from freehand import daemon
    action = getattr(args, "action", None) or "status"
    port = getattr(args, "port", None)
    start_gateway = not bool(getattr(args, "no_gateway", False))
    if action == "run":
        return daemon.serve(Path.cwd(), persistent=True, port=port, start_gateway=start_gateway)
    if action == "start":
        try:
            info = daemon.ensure(Path.cwd(), persistent=True, port=port, start_gateway=start_gateway)
        except RuntimeError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(json.dumps(info) if getattr(args, "json", False)
              else f"Persistent daemon ready at {info['url']}" + (" (reused)" if info.get("reused") else ""))
        return 0
    if action == "stop":
        try:
            info = daemon.stop(force=True)
        except RuntimeError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(json.dumps(info) if getattr(args, "json", False)
              else ("Daemon stopped." if info.get("stopped") else "Daemon was not running."))
        return 0
    if action == "restart":
        wait_idle = float(getattr(args, "wait_idle", 0.0) or 0.0)
        delay_arg = getattr(args, "delay", None)
        delay = 1.0 if delay_arg is None else float(delay_arg)
        service_label = str(getattr(args, "label", "") or "")
        try:
            info = daemon.restart(
                Path.cwd(),
                port=port,
                start_gateway=start_gateway,
                service_label=service_label,
                wait_idle=wait_idle,
                delay=delay,
            )
        except RuntimeError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        if getattr(args, "json", False):
            print(json.dumps(info))
        elif info.get("managed_by") == "launchd":
            label = info.get("label") or "launchd service"
            if info.get("detached"):
                print(f"Scheduled detached launchd restart for {label}.")
            else:
                pid = info.get("pid")
                pid_part = f" (PID {pid})" if pid else ""
                print(f"Restarted launchd service {label}{pid_part} at {info.get('url', '')}")
        elif info.get("detached"):
            unit = info.get("unit") or "systemd service"
            transient = info.get("transient_unit") or ""
            suffix = f" via {transient}" if transient else ""
            print(f"Scheduled detached systemd restart for {unit}{suffix}.")
        elif info.get("managed_by") == "systemd":
            unit = info.get("unit") or "systemd service"
            print(f"Persistent daemon restarted via systemd ({unit}) at {info['url']}")
        else:
            print(f"Persistent daemon restarted at {info['url']}")
        sys.stdout.flush()
        return 0
    info = daemon.status()
    if getattr(args, "json", False):
        print(json.dumps(info, indent=2, ensure_ascii=False))
    elif not info.get("running"):
        print("Daemon is not running.")
    else:
        print(f"Daemon running (pid={info.get('pid')}, persistent={info.get('persistent')}, busy={info.get('busy')})")
        print(f"URL: {info.get('url')}")
        if info.get("assistant_home"):
            print(f"Assistant home: {info['assistant_home']}")
        gw = info.get("gateway") or {}
        if gw:
            summary = gw.get("summary") or {}
            print(f"Gateway: {'active' if gw.get('enabled') else 'inactive'} "
                  f"({summary.get('connected', 0)}/{summary.get('total', 0)} adapters connected)")
    return 0 if info.get("running") else 1


def cmd_gateway(args: argparse.Namespace) -> int:
    """Manage the Hermes-style multi-platform messaging gateway and pairing allowlist."""
    from freehand import daemon
    from freehand.gateway import service as gw_service
    from freehand.gateway.security import ChannelStore

    action = getattr(args, "action", None) or "status"
    if action in ("run", "start", "stop", "restart"):
        args.action = action
        args.no_gateway = False
        return cmd_daemon(args)

    store = ChannelStore()
    if action == "status":
        info = daemon.status()
        gw = info.get("gateway") or {"enabled": False, **store.redacted_status()}
        if getattr(args, "json", False):
            print(json.dumps({"daemon_running": info.get("running"), "gateway": gw}, indent=2, ensure_ascii=False))
            return 0
        print(f"Daemon: {'running' if info.get('running') else 'stopped'}")
        print(f"Gateway: {'active' if gw.get('enabled') else 'inactive'}")
        print(f"Config: {gw.get('config_path')}")
        for st in gw.get("adapters") or []:
            err = f" ({st['error']})" if st.get("error") else ""
            print(f"  - {st.get('platform')}: {st.get('state')}{err}")
        owners = gw.get("owners") or {}
        print(f"Owners: {json.dumps(owners, ensure_ascii=False) if owners else '(none)'}")
        pairings = gw.get("pairings") or []
        if pairings:
            print("Pending pairing codes:")
            for p in pairings:
                print(f"  - {p['code']} ({p['platform']}:{p['user_id']})")
        bindings = gw.get("bindings") or {}
        if bindings:
            print("Group bindings:")
            for key, rec in bindings.items():
                target = rec.get("path") if rec.get("mode") == "project" else "canonical"
                print(f"  - {key} -> {target}")
        return 0
    if action == "pair":
        rec = store.create_pairing_code(platform=args.platform, user_id=args.user_id)
        print(f"Pairing code: {rec['code']} (expires in 15 min)")
        if args.platform != "any" and args.user_id:
            print(f"Approve with: freehand gateway approve {rec['code']}")
        else:
            print(f"Approve with: freehand gateway approve {rec['code']} --platform <p> --user <id>")
        return 0
    if action == "approve":
        try:
            rec = store.approve_code(args.code, platform=args.platform or "", user_id=args.user_id or "")
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(f"Approved owner {rec['platform']}:{rec['user_id']} (code {rec['code']}).")
        return 0
    if action == "allow":
        try:
            added = store.allow_owner(args.platform, args.user_id)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(f"{'Allowed' if added else 'Already allowed'} {args.platform}:{args.user_id}.")
        return 0
    if action == "revoke":
        removed = store.revoke_owner(args.platform, args.user_id)
        print(f"{'Revoked' if removed else 'Not found:'} {args.platform}:{args.user_id}.")
        return 0
    if action == "bind":
        target = str(args.target).strip()
        try:
            if target.lower() == "canonical":
                rec = store.bind_chat(args.platform, args.chat_id, "canonical")
            else:
                rec = store.bind_chat(args.platform, args.chat_id, "project", path=target)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(json.dumps(rec, ensure_ascii=False))
        return 0
    if action == "unbind":
        ok = store.unbind_chat(args.platform, args.chat_id)
        print("Unbound." if ok else "No matching binding.")
        return 0
    if action == "channels":
        print(json.dumps(store.redacted_status(), indent=2, ensure_ascii=False))
        return 0
    if action == "add-channel":
        from freehand.gateway.manager import KNOWN_PLATFORMS
        from freehand.gateway.security import _redact
        plat = str(args.platform or "").strip().lower()
        as_json = bool(getattr(args, "json", False))
        if plat not in KNOWN_PLATFORMS:
            msg = f"Unsupported channel {plat!r}; expected one of: {', '.join(KNOWN_PLATFORMS)}."
            print(json.dumps({"error": msg}) if as_json else msg, file=sys.stderr)
            return 2
        cfg = store.adapter_config(plat)
        cfg["enabled"] = not bool(args.disable)
        for item in args.set_kv or []:
            if "=" not in item:
                msg = f"Invalid --set entry {item!r}; expected key=value."
                print(json.dumps({"error": msg}) if as_json else msg, file=sys.stderr)
                return 2
            k, _, v = item.partition("=")
            k = k.strip()
            raw_v = v.strip()
            if raw_v.lower() in ("true", "false"):
                cfg[k] = raw_v.lower() == "true"
            elif raw_v.isdigit():
                cfg[k] = int(raw_v)
            else:
                cfg[k] = raw_v
        for item in args.env_ref or []:
            if "=" not in item:
                msg = f"Invalid --env-ref entry {item!r}; expected key=ENV_VAR."
                print(json.dumps({"error": msg}) if as_json else msg, file=sys.stderr)
                return 2
            k, _, env_var = item.partition("=")
            k = k.strip()
            env_key = k if k.endswith("_env") else f"{k}_env"
            cfg[env_key] = env_var.strip()
        if args.secret_stdin:
            secret_val = sys.stdin.read().strip()
            if not secret_val:
                msg = f"No secret received on stdin for {args.secret_stdin!r}."
                print(json.dumps({"error": msg}) if as_json else msg, file=sys.stderr)
                return 2
            cfg[str(args.secret_stdin).strip()] = secret_val
        store.set_adapter_config(plat, cfg)
        reload_res: dict[str, Any] | None = None
        if args.reload:
            from freehand.attach import AttachError, discover_hub
            try:
                reload_res = discover_hub().request("/api/gateway/reload", {})
            except AttachError as exc:
                reload_res = {"ok": False, "error": str(exc)}
        out = {"ok": True, "platform": plat, "config": _redact(cfg)}
        if reload_res is not None:
            out["reload"] = reload_res
        if as_json:
            print(json.dumps(out, indent=2, ensure_ascii=False))
        else:
            print(f"Saved channel '{plat}' ({store.path}).")
            if reload_res is not None:
                status = "reloaded" if reload_res.get("ok") else f"reload failed: {reload_res.get('error')}"
                print(f"Gateway: {status}.")
        return 0
    if action == "remove-channel":
        plat = str(args.platform or "").strip().lower()
        as_json = bool(getattr(args, "json", False))
        removed = store.remove_adapter_config(plat)
        reload_res = None
        if args.reload:
            from freehand.attach import AttachError, discover_hub
            try:
                reload_res = discover_hub().request("/api/gateway/reload", {})
            except AttachError as exc:
                reload_res = {"ok": False, "error": str(exc)}
        out = {"ok": True, "platform": plat, "removed": removed}
        if reload_res is not None:
            out["reload"] = reload_res
        if as_json:
            print(json.dumps(out, indent=2, ensure_ascii=False))
        else:
            print(f"{'Removed' if removed else 'No config found for'} channel '{plat}'.")
        return 0
    if action == "reload":
        from freehand.attach import AttachError, discover_hub
        as_json = bool(getattr(args, "json", False))
        try:
            res = discover_hub().request("/api/gateway/reload", {})
        except AttachError as exc:
            print(json.dumps({"ok": False, "error": str(exc)}) if as_json else str(exc), file=sys.stderr)
            return 1
        if as_json:
            print(json.dumps(res, indent=2, ensure_ascii=False))
        else:
            print(
                f"Gateway reloaded: added={res.get('added')}, reloaded={res.get('reloaded')}, "
                f"removed={res.get('removed')}, unchanged={res.get('unchanged')}."
            )
        return 0
    if action == "secret-card":
        from freehand.attach import AttachError, discover_hub
        as_json = bool(getattr(args, "json", False))
        payload = {
            "kind": str(args.kind or "provider"),
            "target": str(args.target or ""),
            "chat_id": str(args.chat or ""),
            "note": str(args.note or ""),
            "notify_on_save": not bool(getattr(args, "no_wakeup", False)),
        }
        try:
            res = discover_hub().request("/api/gateway/secret-card", payload)
        except AttachError as exc:
            print(json.dumps({"ok": False, "error": str(exc)}) if as_json else str(exc), file=sys.stderr)
            return 1
        if as_json:
            print(json.dumps(res, indent=2, ensure_ascii=False))
        else:
            target_lbl = f" ({res['target']})" if res.get("target") else ""
            print(f"Sent Feishu secret card [{res.get('kind')}]{target_lbl} to {res.get('chat_id')}.")
        return 0
    if action == "feishu-init":
        from freehand.gateway import feishu_setup

        as_json = bool(getattr(args, "json", False))
        out_fn = (
            (lambda line: print(line, file=sys.stderr, flush=True))
            if as_json
            else (lambda line: print(line, flush=True))
        )
        res = feishu_setup.run_feishu_qr_registration(
            brand=args.brand,
            bot_name=args.name,
            bot_desc=args.desc,
            app_id=args.app_id,
            upgrade_scopes=bool(args.upgrade_scopes),
            show_qr=not bool(args.no_qr),
            reload_gateway=not bool(args.no_reload),
            output_fn=out_fn,
        )
        if as_json:
            print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res.get("ok") else 1
    if action == "send":
        state = daemon.read_state()
        if state is None or daemon.ping(state) is None:
            print("No running gateway daemon found. Start one with `freehand daemon start`.", file=sys.stderr)
            return 1
        from freehand.attach import AttachError, HubClient
        client = HubClient(str(state["url"]), str(state["token"]))
        try:
            res = client.request("/api/gateway/local/inbound", {
                "text": args.text,
                "chat_id": args.chat_id,
                "sender_id": args.sender_id,
                "is_dm": not args.group,
                "wait": True,
                "timeout": args.timeout,
            }, timeout=max(30.0, float(args.timeout) + 10.0))
        except AttachError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0
    if action == "service-config":
        as_json = bool(getattr(args, "json", False))
        no_start = bool(getattr(args, "no_start", False))
        scope = str(getattr(args, "scope", "auto") or "auto")
        if args.uninstall:
            res = gw_service.uninstall_service(
                args.platform, label=args.label or "", stop=not no_start, scope=scope
            )
            print(json.dumps(res, indent=2))
            return 0
        if args.install:
            res = gw_service.install_service(
                args.platform,
                label=args.label or "",
                port=args.port,
                start=not no_start,
                scope=scope,
            )
            if as_json:
                print(json.dumps(res, indent=2, ensure_ascii=False))
                return 0
            if res.get("fallback") == "daemon":
                st = res.get("status") or {}
                reason = res.get("systemd_reason") or "systemd unavailable"
                print(f"Systemd unavailable ({reason}); fell back to persistent daemon (`freehand daemon start`).")
                if res.get("running"):
                    print(f"Persistent daemon running (pid={st.get('pid')}, url={st.get('url', '')}).")
                return 0
            if not res.get("start_error") or Path(res["path"]).exists():
                print(f"Wrote {res['path']}")
            if res.get("running"):
                st = res.get("status") or {}
                print(f"Service running (pid={st.get('pid')}, url={st.get('url', '')}).")
            elif res.get("started"):
                print("Service loaded and starting (check `freehand doctor`).")
            elif res.get("start_error"):
                print(
                    f"Start failed: {res['start_error']}\nEnable manually with:\n  {res['hint']}",
                    file=sys.stderr,
                )
            elif res.get("skipped_start"):
                print(f"Skipped start ({res['skipped_start']}).\nEnable with:\n  {res['hint']}")
            else:
                print(f"Enable with:\n  {res['hint']}")
            if res.get("autostart") == "startup":
                print(
                    f"Task Scheduler unavailable ({res.get('schtasks_error', '')}); "
                    f"copied silent launcher to Startup folder: {res.get('startup_path', '')}"
                )
            elif res.get("autostart") == "schtasks":
                print(f"Registered Windows logon task '{res.get('task', '')}' (admin-free, silent).")
            if res.get("linger_enabled") is True:
                print("Linux boot persistence enabled (loginctl enable-linger succeeded).")
            elif res.get("linger_tip"):
                print(f"Linux SSH logout persistence tip: {res['linger_tip']}")
            return 1 if res.get("start_error") else 0
        target = gw_service.resolve_platform(args.platform)
        if target == "macos":
            print(gw_service.render_launchd_plist(
                label=args.label or gw_service.DEFAULT_LAUNCHD_LABEL, port=args.port
            ), end="")
        elif target == "windows":
            print(gw_service.render_windows_launcher(
                label=args.label or gw_service.DEFAULT_WINDOWS_TASK_NAME, port=args.port
            ), end="")
        else:
            print(gw_service.render_systemd_unit(
                service_name=args.label or gw_service.DEFAULT_SYSTEMD_NAME,
                port=args.port,
                scope=scope,
            ), end="")
        return 0
    print(f"Unknown gateway action {action!r}", file=sys.stderr)
    return 2


def cmd_memory(args: argparse.Namespace) -> int:
    """Manage assistant home Git history, episodic memory search, veto rollback, and rolling epoch."""
    from freehand import session as sess
    from freehand.assistant import episodes
    from freehand.assistant import home as assistant_home
    from freehand.assistant import rolling

    root = Path(args.home).expanduser() if getattr(args, "home", None) else None
    asst_home = assistant_home.AssistantHome(root)
    db_path = asst_home.episodes_db_path
    as_json = bool(getattr(args, "json", False))
    action = getattr(args, "action", None) or "stats"

    if action == "search":
        store = episodes.EpisodeStore(db_path)
        rows = store.search(
            args.query,
            limit=args.limit,
            since=args.since,
            session_id=args.session,
        )
        if as_json:
            print(json.dumps({"query": args.query, "count": len(rows), "results": rows}, indent=2, ensure_ascii=False))
            return 0
        if not rows:
            print(f"No episodes matched {args.query!r}.")
            return 0
        for r in rows:
            print(f"#{r['id']}  {r['iso_time']}  [{r['session_id']} ep{r['epoch_id']} t{r['turn_index']}]  "
                  f"score={r['score']}")
            print(f"  {r['snippet']}")
        return 0

    if action == "recent":
        store = episodes.EpisodeStore(db_path)
        rows = store.recent(limit=args.limit, session_id=args.session)
        if as_json:
            print(json.dumps({"count": len(rows), "results": rows}, indent=2, ensure_ascii=False))
            return 0
        if not rows:
            print("No episodes recorded yet.")
            return 0
        for r in rows:
            print(f"#{r['id']}  {r['iso_time']}  [{r['session_id']} ep{r['epoch_id']} t{r['turn_index']}]  "
                  f"~{r['token_estimate']} tok")
            if r["snippet"]:
                print(f"  {r['snippet']}")
        return 0

    if action == "show":
        store = episodes.EpisodeStore(db_path)
        ep = store.show(args.episode_id)
        if ep is None:
            msg = f"No episode with id {args.episode_id}."
            print(json.dumps({"error": msg}) if as_json else msg, file=sys.stderr)
            return 1
        if as_json:
            print(json.dumps(ep, indent=2, ensure_ascii=False))
            return 0
        print(f"Episode #{ep['id']} · {ep['iso_time']} · {ep['session_id']} "
              f"(epoch {ep['epoch_id']}, turn {ep['turn_index']}, source={ep['source']}, ~{ep['token_estimate']} tok)")
        if ep["user_text"]:
            print("\n## User\n" + ep["user_text"])
        if ep["tool_summary"]:
            print("\n## Tools\n" + ep["tool_summary"])
        if ep["assistant_text"]:
            print("\n## Assistant\n" + ep["assistant_text"])
        return 0

    if action == "stats":
        ep_stats = episodes.readonly_stats(db_path)
        git_info = asst_home.git_status_summary()
        startup_ctx = asst_home.context_budget_status()
        sid = assistant_home.get_canonical_session_id()
        epoch = rolling.readonly_epoch_state(sess.sessions_dir() / sid) if sid else rolling.readonly_epoch_state(
            asst_home.root / "_none"
        )
        payload = {
            "home": str(asst_home.root),
            "canonical_session_id": sid,
            "episodes": ep_stats,
            "git": git_info,
            "epoch": epoch,
            "startup_context": startup_ctx,
        }
        if as_json:
            print(json.dumps(payload, indent=2, ensure_ascii=False))
            return 0
        print(f"Assistant home: {asst_home.root}")
        print(f"Episodes: {ep_stats['episodes']} across {ep_stats['sessions']} session(s) "
              f"(~{ep_stats['token_estimate']} tok, db={_fmt_bytes(ep_stats['db_bytes'])})")
        print(f"Epoch: {epoch.get('epoch_id', 1)} (rollovers={epoch.get('total_rollovers', 0)}, "
              f"carried_turns={epoch.get('carried_turns', 0)})")
        if git_info["initialized"]:
            print(f"Git snapshots: {git_info['commits']} commit(s) @ {git_info['head_short'] or '(empty)'}")
        else:
            print("Git snapshots: not initialized")
        ctx_parts = []
        for fname, info in startup_ctx["files"].items():
            if not info["exists"]:
                continue
            tag = " [CLIPPED]" if info["clipped"] else (" [NEAR]" if info["near_limit"] else "")
            ctx_parts.append(f"{fname} {info['chars']}/{info['limit']}{tag}")
        if ctx_parts:
            print("Startup context: " + ", ".join(ctx_parts))
        if startup_ctx["any_clipped"]:
            print("Warning: startup context clipped — compact overflowing files and offload details to topics/.")
        return 0

    if action == "history":
        rows = asst_home.history(limit=args.limit)
        if as_json:
            print(json.dumps({"count": len(rows), "commits": rows}, indent=2, ensure_ascii=False))
            return 0
        if not rows:
            print("No assistant-home Git commits yet.")
            return 0
        for r in rows:
            tag = " [bootstrap]" if r["is_bootstrap"] else ""
            files = ", ".join(r["files"][:6])
            if len(r["files"]) > 6:
                files += f" (+{len(r['files']) - 6})"
            print(f"{r['short']}  {r['timestamp']}  {r['subject']}{tag}")
            if files:
                print(f"  files: {files}")
        return 0

    if action == "veto":
        res = asst_home.veto_last_turn(dry_run=bool(args.dry_run))
        if as_json:
            print(json.dumps(res, indent=2, ensure_ascii=False))
        elif not res.get("ok"):
            print(str(res.get("error") or "Veto failed."), file=sys.stderr)
        else:
            verb = "Would revert" if args.dry_run else "Reverted"
            print(f"{verb} {res['reverted_short']} ({res['reverted_subject']}) -> {res['target_short']}")
            if res.get("files"):
                print("Files: " + ", ".join(res["files"]))
        return 0 if res.get("ok") else 1

    if action == "rollover":
        if args.session:
            sdir = sess.find(args.session)
            if sdir is None:
                msg = f"No single session matches {args.session!r}."
                print(json.dumps({"rolled": False, "error": msg}) if as_json else msg, file=sys.stderr)
                return 1
        else:
            sid = assistant_home.get_canonical_session_id()
            if not sid:
                msg = "No canonical assistant session exists yet."
                print(json.dumps({"rolled": False, "error": msg}) if as_json else msg, file=sys.stderr)
                return 1
            sdir = sess.sessions_dir() / sid
        store = episodes.EpisodeStore(db_path)
        try:
            res = rolling.rollover_session(
                sdir,
                force=bool(args.force),
                reason="manual" if args.force else "",
                keep_turns=args.keep,
                store=store,
                home=asst_home,
            )
        except RuntimeError as exc:
            print(json.dumps({"rolled": False, "error": str(exc)}) if as_json else str(exc), file=sys.stderr)
            return 1
        res.pop("items", None)
        if as_json:
            print(json.dumps(res, indent=2, ensure_ascii=False))
        elif res.get("rolled"):
            print(f"Rolled Epoch {res['previous_epoch']} -> Epoch {res['epoch_id']} "
                  f"({res['rolled_turns']} archived, {res['kept_turns']} kept).")
            print(f"Snapshot: {res['snapshot']}")
        else:
            print(f"Rollover skipped: {res.get('error') or res.get('reason')}")
        if not res.get("rolled") and res.get("reason") not in ("not_due", "nothing_to_roll", "no_turns"):
            return 1
        return 0

    print(f"Unknown memory action {action!r}", file=sys.stderr)
    return 2


def _resolve_cli_handback(args: argparse.Namespace) -> tuple[str | None, str | None]:
    raw_hb = getattr(args, "handback", None)
    quiet = bool(getattr(args, "quiet", False))
    if quiet and raw_hb == "always":
        return None, "Cannot combine --quiet with --handback always."
    if raw_hb:
        return str(raw_hb), None
    if quiet:
        return "on_error", None
    return "always", None


def cmd_worker(args: argparse.Namespace) -> int:
    """Spawn, inspect, steer, or cancel persistent background workers hosted on the Hub."""
    import urllib.parse

    from freehand.assistant import workers as workers_mod
    from freehand.attach import AttachError, discover_hub

    action = getattr(args, "action", None) or "list"
    as_json = bool(getattr(args, "json", False))

    if action == "spawn":
        handback_mode, hb_err = _resolve_cli_handback(args)
        if hb_err:
            print(json.dumps({"error": hb_err}) if as_json else hb_err, file=sys.stderr)
            return 2
        try:
            client = discover_hub()
        except AttachError as exc:
            print(json.dumps({"error": str(exc)}) if as_json else str(exc), file=sys.stderr)
            return 1
        origin_session = ""
        raw_session = os.environ.get("FREEHAND_SESSION")
        if raw_session:
            origin_session = Path(raw_session).name
        cwd = str(Path(args.cwd).expanduser().resolve()) if args.cwd else str(Path.cwd().resolve())
        payload: dict[str, Any] = {
            "prompt": args.task,
            "title": args.title or "",
            "cwd": cwd,
            "origin_session_id": origin_session,
            "origin_platform": args.origin_platform or "",
            "origin_chat_id": args.origin_chat_id or "",
            "origin_reply_to": args.origin_reply_to or "",
            "handback": handback_mode,
        }
        if args.model:
            payload["model"] = args.model
        if args.provider:
            payload["provider"] = args.provider
        if args.max_turns is not None:
            payload["max_turns"] = args.max_turns
        if args.max_cost is not None:
            payload["max_cost_usd"] = args.max_cost
        try:
            res = client.request("/api/assistant/workers", payload)
        except AttachError as exc:
            print(json.dumps({"error": str(exc)}) if as_json else str(exc), file=sys.stderr)
            return 1
        rec = res.get("worker") or res
        if as_json:
            print(json.dumps(rec, indent=2, ensure_ascii=False))
        else:
            print(f"Spawned worker {rec['id']} [{rec['status']}] — {rec['title']}")
            if rec.get("session_id"):
                print(f"Session: {rec['session_id']}")
        return 0

    if action == "list":
        qs = urllib.parse.urlencode({"status": args.status, "limit": args.limit})
        try:
            client = discover_hub()
            data = client.request(f"/api/assistant/workers?{qs}")
        except AttachError:
            try:
                data = workers_mod.readonly_list(status=args.status, limit=args.limit)
            except workers_mod.WorkerError as exc:
                print(json.dumps({"error": str(exc)}) if as_json else str(exc), file=sys.stderr)
                return 1
        if as_json:
            print(json.dumps(data, indent=2, ensure_ascii=False))
            return 0
        summary = data.get("summary") or {}
        print(
            f"Workers: {summary.get('running', 0)} running, {summary.get('queued', 0)} queued, "
            f"max {summary.get('max_concurrent', 4)}, {summary.get('total', 0)} total"
        )
        items = data.get("workers") or []
        if not items:
            print("(none)")
            return 0
        for rec in items:
            detail = rec.get("result_summary") or rec.get("error") or ""
            suffix = (" — " + " ".join(detail.splitlines())[:100]) if detail else ""
            print(f"  {rec['id']}  [{rec['status']}]  {rec['title']}{suffix}")
        return 0

    if action in ("status", "result"):
        full = bool(getattr(args, "full", False))
        qs = "?full=1" if full else ""
        try:
            client = discover_hub()
            res = client.request(f"/api/assistant/workers/{urllib.parse.quote(args.id, safe='')}{qs}")
            rec = res.get("worker") or res
        except AttachError as exc:
            if "HTTP " in str(exc):
                print(json.dumps({"error": str(exc)}) if as_json else str(exc), file=sys.stderr)
                return 1
            rec = workers_mod.readonly_get(args.id, full=full)
            if rec is None:
                msg = f"No worker matches {args.id!r}."
                print(json.dumps({"error": msg}) if as_json else msg, file=sys.stderr)
                return 1
        if as_json:
            print(json.dumps(rec, indent=2, ensure_ascii=False))
            return 0
        if action == "result":
            print(f"Worker {rec['id']} [{rec['status']}] — {rec['title']}")
            if rec.get("error"):
                print(f"Error: {rec['error']}")
            body = rec.get("result_text") or rec.get("result_summary") or ""
            if body:
                print("\n" + body)
            elif not rec.get("error"):
                print("(no result yet)")
            if full and rec.get("transcript_tail"):
                print("\n--- transcript ---")
                for item in rec["transcript_tail"]:
                    kind = item.get("kind")
                    if kind == "bash":
                        print(f"$ {item.get('command')} [exit {item.get('exit_code')}]")
                        if item.get("output"):
                            print(item["output"])
                    elif kind in ("user", "assistant"):
                        print(f"[{kind}] {item.get('text')}")
                    elif kind == "turn_end":
                        print(f"[turn_end:{item.get('status')}] {item.get('summary') or ''}".strip())
            return 0
        print(f"Worker {rec['id']} — {rec['title']}")
        print(f"Status: {rec['status']}")
        print(f"CWD: {rec['cwd']}")
        if rec.get("session_id"):
            print(f"Session: {rec['session_id']}")
        if rec.get("origin_platform") or rec.get("origin_chat_id"):
            print(f"Origin: {rec['origin_platform']}:{rec['origin_chat_id']}")
        if rec.get("handback") and rec["handback"] != "always":
            print(f"Handback: {rec['handback']}")
        if rec.get("reported_iso"):
            print(f"Reported: {rec['reported_iso']}")
        if rec.get("result_summary"):
            print(f"Summary: {rec['result_summary']}")
        if rec.get("error"):
            print(f"Error: {rec['error']}")
        return 0

    if action == "send":
        try:
            client = discover_hub()
            res = client.request(
                f"/api/assistant/workers/{urllib.parse.quote(args.id, safe='')}/send",
                {"message": args.message},
            )
        except AttachError as exc:
            print(json.dumps({"error": str(exc)}) if as_json else str(exc), file=sys.stderr)
            return 1
        if as_json:
            print(json.dumps(res, indent=2, ensure_ascii=False))
        else:
            rec = res.get("worker") or {}
            print(f"Sent to worker {rec.get('id', args.id)} ({res.get('delivery')}, status={rec.get('status')}).")
        return 0

    if action == "cancel":
        try:
            client = discover_hub()
            res = client.request(f"/api/assistant/workers/{urllib.parse.quote(args.id, safe='')}/cancel", {})
        except AttachError as exc:
            print(json.dumps({"error": str(exc)}) if as_json else str(exc), file=sys.stderr)
            return 1
        if as_json:
            print(json.dumps(res, indent=2, ensure_ascii=False))
        else:
            rec = res.get("worker") or {}
            if res.get("already_terminal"):
                print(f"Worker {rec.get('id', args.id)} is already {rec.get('status')}.")
            else:
                print(f"Cancel requested for worker {rec.get('id', args.id)} (status={rec.get('status')}).")
        return 0

    print(f"Unknown worker action {action!r}", file=sys.stderr)
    return 2


def cmd_notify(args: argparse.Namespace) -> int:
    """Deliver a proactive message to the owner's paired DM(s), or queue a single-surface mention."""
    from freehand.assistant import home as assistant_home
    from freehand.attach import AttachError, discover_hub

    as_json = bool(getattr(args, "json", False))
    if getattr(args, "mention", False):
        try:
            entry = assistant_home.queue_pending_mention(
                args.message,
                source=str(getattr(args, "source", "") or "notify"),
            )
        except ValueError as exc:
            print(json.dumps({"queued": False, "error": str(exc)}) if as_json else str(exc), file=sys.stderr)
            return 1
        if as_json:
            print(json.dumps({"queued": True, "mention": entry}, indent=2, ensure_ascii=False))
        else:
            print(f"Queued pending mention {entry['id']}: {entry['text']}")
        return 0
    reply_to = str(getattr(args, "reply_to", "") or "").strip()
    in_thread = bool(getattr(args, "in_thread", False))
    if in_thread and not reply_to:
        err = "--in-thread requires --reply-to <message_id>."
        print(json.dumps({"delivered": False, "error": err}) if as_json else err, file=sys.stderr)
        return 2
    mentions: list[str] = []
    for raw_at in (getattr(args, "at", None) or []):
        for part in str(raw_at).split(","):
            part = part.strip()
            if part:
                mentions.append(part)
    as_text = bool(getattr(args, "as_text", False))
    allow_self_at = bool(getattr(args, "allow_self_at", False))
    channel = str(getattr(args, "channel", "") or getattr(args, "platform", "") or "auto")
    payload: dict[str, Any] = {
        "message": args.message,
        "channel": channel,
        "platform": args.platform or "",
        "chat_id": args.chat or "",
        "subject": getattr(args, "subject", "") or "",
    }
    if reply_to:
        payload["reply_to"] = reply_to
    if in_thread:
        payload["reply_in_thread"] = True
    if as_text:
        payload["as_text"] = True
    if mentions:
        payload["mentions"] = mentions
    if allow_self_at:
        payload["allow_self_mention"] = True
    try:
        client = discover_hub()
        res = client.request("/api/assistant/notify", payload)
    except AttachError as exc:
        print(json.dumps({"delivered": False, "error": str(exc)}) if as_json else str(exc), file=sys.stderr)
        return 1
    if as_json:
        print(json.dumps(res, indent=2, ensure_ascii=False))
    elif res.get("channel") == "all":
        ok_plats = [r["platform"] for r in (res.get("results") or []) if r.get("delivered")]
        print(f"Broadcast delivered to: {', '.join(ok_plats) or '(none)'}.")
    else:
        fb = " (fallback)" if res.get("fallback_used") else ""
        target_chat = res.get("chat_id") or ""
        target_reply = res.get("reply_to") or ""
        if target_chat:
            suffix = f" (reply_to={target_reply})" if target_reply else ""
            print(f"Delivered to {res.get('platform')}:{target_chat}{suffix}{fb}.")
        elif target_reply:
            print(f"Delivered to {res.get('platform')} (reply_to={target_reply}){fb}.")
        else:
            print(f"Delivered to {res.get('platform')}:{target_chat}{fb}.")
    return 0 if res.get("delivered") else 1


def cmd_provider(args: argparse.Namespace) -> int:
    """Discover, configure, test, and hot-switch model provider and coding-tool subscription profiles."""
    from freehand.assistant import providers as asst_providers
    from freehand.attach import AttachError, discover_hub

    action = getattr(args, "action", None) or "list"
    as_json = bool(getattr(args, "json", False))
    store = asst_providers.ProviderStore()

    if action == "detect":
        data = asst_providers.detect_host_providers(probe_local=not bool(getattr(args, "no_probe", False)))
        if as_json:
            print(json.dumps(data, indent=2, ensure_ascii=False))
            return 0
        nat = data["native_auth"]
        print(f"Native auth: chatgpt_oauth={nat['chatgpt_oauth']}, copilot_oauth={nat['copilot_oauth']}, "
              f"saved_keys={nat['saved_api_key_names']}")
        for tool, info in data["coding_tools"].items():
            print(f"  {tool}: {info}")
        sr = data.get("subscription_readiness") or {}
        if sr:
            print(f"Subscription readiness: codex_chatgpt={sr.get('codex_chatgpt_logged_in')}, "
                  f"agy_models={sr.get('agy_models_available')}, grok_auth={sr.get('grok_authenticated')}, "
                  f"claude_cli={sr.get('claude_cli')}, cursor_cli={sr.get('cursor_agent_cli')}, "
                  f"dsh_cli={sr.get('dsh_cli')}")
        print(f"Env vars present: {', '.join(data['env_vars_present']) or 'none'}")
        for label, ep in data["local_endpoints"].items():
            print(f"  local {label}: reachable={ep['reachable']} (status={ep['status']}) {ep['url']}")
        return 0

    if action == "list":
        summary = store.readonly_summary()
        if as_json:
            print(json.dumps(summary, indent=2, ensure_ascii=False))
            return 0
        items = summary.get("profiles") or []
        if not items:
            print("No provider profiles configured.")
            return 0
        print(f"Provider profiles (active: {summary.get('active') or 'none'}, file: {summary['path']}):")
        for p in items:
            mark = "*" if p.get("active") else " "
            key_info = p.get("api_key_masked") or (
                f"env:{p['api_key_env']}" if p.get("api_key_env") else p.get("auth")
            )
            extra_fields = ""
            if p.get("effort"):
                extra_fields += f"  effort={p['effort']}"
            if p.get("engine"):
                extra_fields += f"  engine={p['engine']}"
            if p.get("fallback_order"):
                extra_fields += f"  fb#{p['fallback_order']}"
            print(f"  {mark} {p['name']}  [{p['protocol']}]  model={p.get('model') or '(unset)'}{extra_fields}  "
                  f"base={p.get('api_base') or '(default)'}  ({key_info})")
        fbs = summary.get("fallbacks") or []
        if fbs:
            cd = float(summary.get("fallback_cooldown_seconds") or 0.0)
            print(f"Fallbacks: {' -> '.join(fbs)} (cooldown={cd:g}s)")
        return 0

    try:
        if action == "add":
            raw_key: str | None = None
            if args.api_key_stdin:
                raw_key = sys.stdin.read().strip()
                if not raw_key:
                    raise asst_providers.ProviderError("No API key received on stdin.")
            prof = store.add_profile(
                args.name,
                preset=args.preset or "",
                protocol=args.protocol or "",
                api_base=args.base_url or "",
                model=args.model or "",
                models=args.models or "",
                api_key=raw_key,
                api_key_env=args.api_key_env or "",
                auth=args.auth or "",
                effort=getattr(args, "effort", "") or "",
                engine=getattr(args, "engine", "") or "",
                activate=bool(args.use),
            )
            hot: dict[str, Any] | None = None
            if args.use:
                try:
                    use_payload: dict[str, Any] = {
                        "name": prof["name"],
                        "model": args.model or "",
                    }
                    if getattr(args, "effort", ""):
                        use_payload["effort"] = args.effort
                    if getattr(args, "engine", ""):
                        use_payload["engine"] = args.engine
                    hot = discover_hub().request("/api/assistant/providers/use", use_payload)
                except AttachError:
                    hot = None
            out = {"ok": True, "profile": prof}
            if hot is not None:
                out["hub"] = hot
            if as_json:
                print(json.dumps(out, indent=2, ensure_ascii=False))
            else:
                print(f"Saved provider profile '{prof['name']}' [{prof['protocol']}] "
                      f"model={prof.get('model') or '(unset)'}"
                      + (" (active)." if prof.get("active") else "."))
            return 0

        if action == "test":
            res = asst_providers.test_profile(args.name, model=args.model, timeout=float(args.timeout))
            if as_json:
                print(json.dumps(res, indent=2, ensure_ascii=False))
            elif res.get("ok"):
                extra = f" — {res['detail']}" if res.get("detail") else ""
                print(f"OK: {res['profile']} [{res['protocol']}] HTTP {res['http_status']} "
                      f"({res['latency_ms']}ms){extra}")
            else:
                print(f"FAIL: {res['profile']} HTTP {res['http_status']} — {res.get('error')}", file=sys.stderr)
            return 0 if res.get("ok") else 1

        if action == "use":
            eff_arg = getattr(args, "effort", None)
            eng_arg = getattr(args, "engine", None)
            prof, _ov = store.use_profile(args.name, model=args.model, effort=eff_arg, engine=eng_arg)
            hot = None
            try:
                use_payload = {
                    "name": prof["name"],
                    "model": args.model or "",
                }
                if eff_arg is not None:
                    use_payload["effort"] = eff_arg
                if eng_arg is not None:
                    use_payload["engine"] = eng_arg
                hot = discover_hub().request("/api/assistant/providers/use", use_payload)
            except AttachError:
                hot = None
            out = {"ok": True, "profile": prof}
            if hot is not None:
                out["hub"] = hot
            if as_json:
                print(json.dumps(out, indent=2, ensure_ascii=False))
            else:
                suffix = ""
                if hot and hot.get("hot_switched"):
                    suffix = " [hot-switched live session]"
                elif hot and hot.get("deferred"):
                    suffix = " [deferred until current turn finishes]"
                print(f"Active provider profile: {prof['name']} [{prof['protocol']}] "
                      f"model={prof.get('model') or '(unset)'}{suffix}")
            return 0

        if action == "remove":
            res = store.remove_profile(args.name)
            if as_json:
                print(json.dumps(res, indent=2, ensure_ascii=False))
            else:
                print(f"Removed provider profile '{res['name']}'.")
            return 0

        if action == "fallback":
            fb_action = getattr(args, "fb_action", None) or "list"
            if fb_action == "list":
                cfg = store.get_fallback_config()
                fb_state: dict[str, Any] | None = None
                try:
                    hub_data = discover_hub().request("/api/assistant/providers")
                    if isinstance(hub_data.get("fallback_state"), dict):
                        fb_state = hub_data["fallback_state"]
                except AttachError:
                    fb_state = None
                out = {"ok": True, **cfg}
                if fb_state is not None:
                    out["fallback_state"] = fb_state
                if as_json:
                    print(json.dumps(out, indent=2, ensure_ascii=False))
                else:
                    chain = " -> ".join(cfg["fallbacks"]) or "(none)"
                    print(f"Primary: {cfg['active'] or 'none'}")
                    print(f"Fallbacks: {chain} (cooldown={cfg['fallback_cooldown_seconds']:g}s)")
                    if fb_state and fb_state.get("degraded"):
                        print(
                            f"Degraded: active fallback={fb_state.get('active_fallback') or 'none'} "
                            f"(retry in {fb_state.get('cooldown_remaining_s')}s, "
                            f"reason={fb_state.get('last_reason')})"
                        )
                return 0
            if fb_action == "set":
                cooldown = getattr(args, "cooldown", None)
                res = store.set_fallbacks(list(args.profiles), cooldown_seconds=cooldown)
                try:
                    discover_hub().request(
                        "/api/assistant/providers/fallbacks",
                        {"fallbacks": res["fallbacks"], "cooldown_seconds": res["fallback_cooldown_seconds"]},
                    )
                except AttachError:
                    pass
                out = {"ok": True, **res}
                if as_json:
                    print(json.dumps(out, indent=2, ensure_ascii=False))
                else:
                    chain = " -> ".join(res["fallbacks"]) or "(none)"
                    print(f"Fallbacks set: {chain} (cooldown={res['fallback_cooldown_seconds']:g}s).")
                return 0
            if fb_action == "clear":
                res = store.clear_fallbacks()
                try:
                    discover_hub().request("/api/assistant/providers/fallbacks", {"clear": True})
                except AttachError:
                    pass
                out = {"ok": True, **res}
                if as_json:
                    print(json.dumps(out, indent=2, ensure_ascii=False))
                else:
                    print("Cleared fallback model chain.")
                return 0
            print(f"Unknown fallback action {fb_action!r}", file=sys.stderr)
            return 2
    except asst_providers.ProviderError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}) if as_json else str(exc), file=sys.stderr)
        return 1

    print(f"Unknown provider action {action!r}", file=sys.stderr)
    return 2


def cmd_auth(args: argparse.Namespace) -> int:
    """Interactive authentication status, login, and logout for local subscription CLIs and API providers."""
    from freehand.assistant import auth_wizard

    action = getattr(args, "action", None) or "status"
    as_json = bool(getattr(args, "json", False))
    if action == "status":
        data = auth_wizard.get_auth_status(getattr(args, "provider", None))
        if as_json:
            print(json.dumps(data, indent=2, ensure_ascii=False))
        else:
            print(auth_wizard.format_auth_status(data, use_color=sys.stdout.isatty()))
        return 0 if data.get("ok") else 1
    if action == "login":
        res = auth_wizard.run_interactive_login(
            args.provider,
            no_browser=True if getattr(args, "no_browser", False) else None,
            force=bool(getattr(args, "force", False)),
            model=str(getattr(args, "model", "") or ""),
            effort=str(getattr(args, "effort", "") or ""),
            engine=str(getattr(args, "engine", "") or ""),
            profile_name=str(getattr(args, "profile", "") or ""),
            activate=not bool(getattr(args, "no_activate", False)),
            interactive=sys.stdin.isatty() and not as_json,
        )
        if as_json:
            print(json.dumps(res, indent=2, ensure_ascii=False))
        elif not res.get("ok"):
            print(str(res.get("error") or "Login failed."), file=sys.stderr)
        return 0 if res.get("ok") else 1
    if action == "logout":
        res = auth_wizard.run_logout(
            args.provider,
            yes=bool(getattr(args, "yes", False)),
        )
        if as_json:
            print(json.dumps(res, indent=2, ensure_ascii=False))
        elif not res.get("ok"):
            print(str(res.get("error") or "Logout failed."), file=sys.stderr)
        return 0 if res.get("ok") else 1
    print(f"Unknown auth action {action!r}", file=sys.stderr)
    return 2


def cmd_model(args: argparse.Namespace) -> int:
    """Hermes-style interactive or non-interactive model and subscription engine selector."""
    from freehand.assistant import auth_wizard

    as_json = bool(getattr(args, "json", False))
    res = auth_wizard.run_model_picker(
        provider=str(getattr(args, "provider", "") or ""),
        protocol=str(getattr(args, "protocol", "") or ""),
        api_base=str(getattr(args, "api_base", "") or ""),
        api_key_env=str(getattr(args, "api_key_env", "") or ""),
        model=str(getattr(args, "model", "") or ""),
        effort=str(getattr(args, "effort", "") or ""),
        engine=str(getattr(args, "engine", "") or ""),
        profile_name=str(getattr(args, "profile", "") or ""),
        refresh=bool(getattr(args, "refresh", False)),
        list_only=bool(getattr(args, "list", False)),
    )
    if as_json:
        print(json.dumps(res, indent=2, ensure_ascii=False))
    elif getattr(args, "list", False):
        print(auth_wizard.format_auth_status(res, use_color=sys.stdout.isatty()))
    elif res.get("ok"):
        prof = res.get("profile") or {}
        extras: list[str] = []
        if prof.get("effort"):
            extras.append(f"effort={prof['effort']}")
        if prof.get("engine"):
            extras.append(f"engine={prof['engine']}")
        tail = f" ({', '.join(extras)})" if extras else ""
        hot = res.get("hub") or {}
        hot_tag = " [hot-switched live session]" if hot.get("hot_switched") else ""
        print(f"Active model profile: {prof.get('name')} -> {prof.get('model')}{tail}{hot_tag}")
    else:
        print(str(res.get("error") or "Model selection cancelled."), file=sys.stderr)
    return 0 if res.get("ok") else 1


def cmd_setup(args: argparse.Namespace) -> int:
    """Interactive setup wizard chaining home/backup, model, channels, living presets, and daemon."""
    from freehand.assistant import auth_wizard

    res = auth_wizard.run_setup_wizard(
        getattr(args, "section", None),
        from_backup=getattr(args, "from_backup", None),
        force_backup=bool(getattr(args, "force", False)),
    )
    if not res.get("ok"):
        print(str(res.get("error") or "Setup failed."), file=sys.stderr)
        return 1
    return 0


def cmd_home(args: argparse.Namespace) -> int:
    """Init, export, import, or health-check the portable assistant home (zero secrets exported)."""
    from freehand.assistant import home as assistant_home
    from freehand.assistant import portable

    action = getattr(args, "action", None) or "doctor"
    as_json = bool(getattr(args, "json", False))
    home_root = Path(args.home).expanduser() if getattr(args, "home", None) else None
    try:
        if action == "init":
            res = assistant_home.AssistantHome(home_root).ensure()
            payload = {"ok": True, **res}
            if as_json:
                print(json.dumps(payload, indent=2, ensure_ascii=False))
            else:
                print(f"Initialized assistant home at {res['root']} (created {len(res['created'])} item(s)).")
            return 0
        if action == "export":
            res = portable.export_home(args.dest, home_root=home_root)
            if as_json:
                print(json.dumps(res, indent=2, ensure_ascii=False))
            else:
                print(f"Exported {res['file_count']} file(s) to {res['dest']} "
                      f"(DBs: {', '.join(res['databases']) or 'none'}).")
            return 0
        if action == "import":
            res = portable.import_home(args.src, home_root=home_root, force=bool(args.force))
            if as_json:
                print(json.dumps(res, indent=2, ensure_ascii=False))
            else:
                print(f"Imported {res['restored_count']} file(s) into {res['home']}.")
                for item in res.get("missing_credentials") or []:
                    print(f"  Missing {item['item']}: {item['action']}")
            return 0
        res = portable.doctor_home(home_root=home_root)
        if as_json:
            print(json.dumps(res, indent=2, ensure_ascii=False))
        else:
            status = "OK" if res.get("ok") else "ISSUES"
            print(f"Home doctor [{status}]: {res['home']} (exists={res['exists']}, "
                  f"git={res['git'].get('commits', 0)} commits, dbs={len(res['databases'])})")
            for issue in res.get("issues") or []:
                print(f"  - {issue}")
        return 0 if res.get("ok") else 1
    except portable.PortableError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}) if as_json else str(exc), file=sys.stderr)
        return 1


def cmd_teach(args: argparse.Namespace) -> int:
    """Export or import provenance-tracked skills and topics bundles."""
    from freehand.assistant import portable

    action = getattr(args, "action", None) or ""
    as_json = bool(getattr(args, "json", False))
    home_root = Path(args.home).expanduser() if getattr(args, "home", None) else None
    try:
        if action == "export":
            skills = [s.strip() for s in str(args.skills or "").split(",") if s.strip()]
            topics = [t.strip() for t in str(args.topics or "").split(",") if t.strip()]
            res = portable.teach_export(
                args.dest,
                skills=skills,
                topics=topics,
                home_root=home_root,
                source=str(args.source or ""),
            )
            if as_json:
                print(json.dumps(res, indent=2, ensure_ascii=False))
            else:
                print(f"Exported teach bundle to {res['dest']} "
                      f"(skills={res['skills']}, topics={res['topics']}).")
            return 0
        if action == "import":
            res = portable.teach_import(args.src, apply=bool(args.apply), home_root=home_root)
            if as_json:
                print(json.dumps(res, indent=2, ensure_ascii=False))
            else:
                mode = "Applied" if res["applied"] else "Preview"
                print(f"{mode}: ready_skills={res['ready_skills']}, ready_topics={res['ready_topics']}, "
                      f"conflicts={res['conflicts']}")
            return 0
    except portable.PortableError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}) if as_json else str(exc), file=sys.stderr)
        return 1
    print(f"Unknown teach action {action!r}", file=sys.stderr)
    return 2


def cmd_learning(args: argparse.Namespace) -> int:
    """Display read-only growth scorecard aggregated over existing DBs and Git history."""
    from freehand.assistant import learning as learning_mod

    home_root = Path(args.home).expanduser() if getattr(args, "home", None) else None
    report = learning_mod.compute_learning_scorecard(days=int(args.days), home_root=home_root)
    if getattr(args, "json", False):
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        print(learning_mod.format_learning_scorecard(report))
    return 0


def cmd_proactive(args: argparse.Namespace) -> int:
    """Manage pending single-surface mentions ('顺口提') and quiet cooldown in assistant.json."""
    from freehand.assistant import home as assistant_home

    action = getattr(args, "action", None) or "list"
    as_json = bool(getattr(args, "json", False))
    home_root = Path(args.home).expanduser() if getattr(args, "home", None) else None
    if action == "mention":
        try:
            entry = assistant_home.queue_pending_mention(
                args.note,
                source=str(getattr(args, "source", "") or "manual"),
                home_root=home_root,
            )
        except ValueError as exc:
            print(json.dumps({"ok": False, "error": str(exc)}) if as_json else str(exc), file=sys.stderr)
            return 1
        if as_json:
            print(json.dumps({"ok": True, "mention": entry}, indent=2, ensure_ascii=False))
        else:
            print(f"Queued mention {entry['id']}: {entry['text']}")
        return 0
    if action == "quiet":
        res = assistant_home.set_quiet_mode(hours=float(args.hours), home_root=home_root)
        if as_json:
            print(json.dumps({"ok": True, **res}, indent=2, ensure_ascii=False))
        elif res["active"]:
            print(f"Quiet until {res['quiet_until_iso']} (cooldown={res['nudge_cooldown_factor']:g}x).")
        else:
            print(f"Quiet mode cleared (cooldown={res['nudge_cooldown_factor']:g}x).")
        return 0
    prefs = assistant_home.get_proactive_prefs(home_root)
    if as_json:
        print(json.dumps(prefs, indent=2, ensure_ascii=False))
    else:
        pending = [m for m in prefs["pending_mentions"] if not m.get("delivered")]
        print(f"Cooldown factor: {prefs['nudge_cooldown_factor']:g}x | "
              f"Quiet until: {prefs['quiet_until'] or 'off'} | Pending mentions: {len(pending)}")
        for m in pending:
            print(f"  - [{m.get('id')}] {m.get('text')}")
    return 0


def cmd_cron(args: argparse.Namespace) -> int:
    """Manage persistent schedules, event triggers, pre-filters, and the daily autonomous budget."""
    import urllib.parse

    from freehand.assistant import budget as budget_mod
    from freehand.assistant import scheduler as sched_mod
    from freehand.attach import AttachError, discover_hub

    action = getattr(args, "action", None) or "list"
    as_json = bool(getattr(args, "json", False))

    def _try_hub():
        try:
            return discover_hub()
        except AttachError:
            return None

    if action == "add":
        kind = ""
        expr = ""
        interval_s: float | None = None
        run_at: str | None = None
        watch_path = ""
        if args.cron:
            kind, expr = "cron", args.cron
        elif args.every is not None:
            kind, interval_s = "heartbeat", args.every
        elif args.at:
            kind, run_at = "once", args.at
        elif args.webhook:
            kind = "webhook"
        elif args.watch:
            kind, watch_path = "file_watch", args.watch
            if args.watch_interval is not None:
                interval_s = args.watch_interval
        else:
            msg = "Specify one trigger: --cron, --every, --at, --webhook, or --watch."
            print(json.dumps({"error": msg}) if as_json else msg, file=sys.stderr)
            return 2

        handback_mode, hb_err = _resolve_cli_handback(args)
        if hb_err:
            print(json.dumps({"error": hb_err}) if as_json else hb_err, file=sys.stderr)
            return 2
        payload: dict[str, Any] = {
            "name": args.name,
            "kind": kind,
            "expr": expr,
            "interval_s": interval_s,
            "run_at": run_at,
            "watch_path": watch_path,
            "prompt": args.prompt or "",
            "check_cmd": args.check_cmd or "",
            "require_output": bool(args.require_output),
            "check_timeout_s": args.check_timeout,
            "target": args.target,
            "handback": handback_mode,
            "cwd": str(Path(args.cwd).expanduser().resolve()) if args.cwd else "",
            "model": args.model,
            "provider": args.provider,
            "max_turns": args.max_turns,
            "max_cost_usd": args.max_cost,
            "notify_platform": args.notify_platform or "",
            "notify_chat_id": args.notify_chat or "",
            "enabled": not bool(args.paused),
        }
        client = _try_hub()
        if client is not None:
            try:
                res = client.request("/api/assistant/schedules", payload)
                rec = res.get("schedule") or res
            except AttachError as exc:
                print(json.dumps({"error": str(exc)}) if as_json else str(exc), file=sys.stderr)
                return 1
        else:
            try:
                rec = sched_mod.SchedulerManager(None).add_schedule(**payload)
            except sched_mod.ScheduleError as exc:
                print(json.dumps({"error": str(exc)}) if as_json else str(exc), file=sys.stderr)
                return 1
        if as_json:
            print(json.dumps(rec, indent=2, ensure_ascii=False))
        else:
            state = "enabled" if rec.get("enabled") else "paused"
            print(f"Created schedule {rec['id']} [{rec['kind']}:{state}] — {rec['name']} (target={rec['target']})")
            if rec.get("next_run_iso"):
                print(f"Next run (UTC): {rec['next_run_iso']}")
            if rec.get("webhook_token"):
                print(f"Webhook endpoint: POST /api/assistant/webhooks/{rec['id']}")
                print(f"Webhook token: {rec['webhook_token']}")
        return 0

    if action == "list":
        client = _try_hub()
        if client is not None:
            try:
                data = client.request("/api/assistant/schedules")
            except AttachError:
                data = None
        else:
            data = None
        if data is None:
            items = sched_mod.readonly_list()
            data = {"schedules": items, "count": len(items), "summary": sched_mod.readonly_summary()}
        if as_json:
            print(json.dumps(data, indent=2, ensure_ascii=False))
            return 0
        summary = data.get("summary") or {}
        print(f"Schedules: {summary.get('enabled', 0)} enabled, {summary.get('paused', 0)} paused "
              f"({summary.get('total', 0)} total)")
        items = data.get("schedules") or []
        if not items:
            print("(none)")
            return 0
        for s in items:
            state = "on" if s.get("enabled") else "paused"
            spec = s.get("expr") or (
                f"every {s['interval_s']:g}s" if s.get("interval_s") else s.get("watch_path") or s.get("run_at_iso")
                or s["kind"]
            )
            hb = f", handback={s['handback']}" if (s.get("handback") and s["handback"] != "always") else ""
            last = f" last={s['last_status']}" if s.get("last_status") else ""
            print(f"  {s['id']}  [{s['kind']}:{state}]  {s['name']}  ({spec}, target={s['target']}{hb}{last})")
        return 0

    if action == "show":
        client = _try_hub()
        if client is not None and not args.include_secret:
            try:
                res = client.request(
                    f"/api/assistant/schedules/{urllib.parse.quote(args.id, safe='')}?runs={args.runs}"
                )
                rec = res.get("schedule") or res
            except AttachError as exc:
                print(json.dumps({"error": str(exc)}) if as_json else str(exc), file=sys.stderr)
                return 1
        else:
            try:
                rec = sched_mod.SchedulerManager(None).get_schedule(
                    args.id,
                    runs_limit=args.runs,
                    include_secret=bool(args.include_secret),
                )
            except sched_mod.ScheduleError as exc:
                print(json.dumps({"error": str(exc)}) if as_json else str(exc), file=sys.stderr)
                return 1
        if as_json:
            print(json.dumps(rec, indent=2, ensure_ascii=False))
            return 0
        print(f"Schedule {rec['id']} — {rec['name']} [{rec['kind']}:{'on' if rec['enabled'] else 'paused'}]")
        print(f"Target: {rec['target']}  Runs: {rec['run_count']}  Skips: {rec['skip_count']}")
        if rec.get("handback") and rec["handback"] != "always":
            print(f"Handback: {rec['handback']}")
        if rec.get("expr"):
            print(f"Cron: {rec['expr']}")
        if rec.get("interval_s") is not None:
            print(f"Interval: {rec['interval_s']:g}s")
        if rec.get("watch_path"):
            print(f"Watch: {rec['watch_path']}")
        if rec.get("check_cmd"):
            print(f"Check cmd: {rec['check_cmd']} (require_output={rec['require_output']})")
        if rec.get("next_run_iso"):
            print(f"Next run (UTC): {rec['next_run_iso']}")
        if rec.get("webhook_token"):
            print(f"Webhook token: {rec['webhook_token']}")
        for r in rec.get("runs") or []:
            detail = r.get("summary") or r.get("error") or ""
            print(f"  - {r['id']} [{r['status']}] {r['started_iso']} "
                  f"turns={r['turns']} cost=${float(r['cost_usd'] or 0):.4f}"
                  + (f" — {detail[:100]}" if detail else ""))
        return 0

    if action in ("enable", "disable", "delete"):
        client = _try_hub()
        if client is not None:
            try:
                res = client.request(
                    f"/api/assistant/schedules/{urllib.parse.quote(args.id, safe='')}/{action}",
                    {},
                )
            except AttachError as exc:
                print(json.dumps({"error": str(exc)}) if as_json else str(exc), file=sys.stderr)
                return 1
        else:
            mgr = sched_mod.SchedulerManager(None)
            try:
                if action == "enable":
                    res = {"schedule": mgr.set_enabled(args.id, True)}
                elif action == "disable":
                    res = {"schedule": mgr.set_enabled(args.id, False)}
                else:
                    res = mgr.delete_schedule(args.id)
            except sched_mod.ScheduleError as exc:
                print(json.dumps({"error": str(exc)}) if as_json else str(exc), file=sys.stderr)
                return 1
        if as_json:
            print(json.dumps(res, indent=2, ensure_ascii=False))
        elif action == "delete":
            print(f"Deleted schedule {res.get('id', args.id)}.")
        else:
            rec = res.get("schedule") or res
            print(f"Schedule {rec['id']} is now {'enabled' if rec.get('enabled') else 'paused'}.")
        return 0

    if action == "handback":
        client = _try_hub()
        if client is not None:
            try:
                res = client.request(
                    f"/api/assistant/schedules/{urllib.parse.quote(args.id, safe='')}/handback",
                    {"handback": args.mode},
                )
            except AttachError as exc:
                print(json.dumps({"error": str(exc)}) if as_json else str(exc), file=sys.stderr)
                return 1
        else:
            try:
                res = {"schedule": sched_mod.SchedulerManager(None).set_handback(args.id, args.mode)}
            except sched_mod.ScheduleError as exc:
                print(json.dumps({"error": str(exc)}) if as_json else str(exc), file=sys.stderr)
                return 1
        if as_json:
            print(json.dumps(res, indent=2, ensure_ascii=False))
        else:
            rec = res.get("schedule") or res
            print(f"Schedule {rec['id']} handback is now {rec['handback']}.")
        return 0

    if action == "run":
        client = _try_hub()
        if client is None:
            msg = "No running FreeHand daemon found. Start one with `freehand daemon start`."
            print(json.dumps({"error": msg}) if as_json else msg, file=sys.stderr)
            return 1
        try:
            res = client.request(
                f"/api/assistant/schedules/{urllib.parse.quote(args.id, safe='')}/run",
                {"force": bool(args.force), "wait": bool(args.wait), "timeout": float(args.timeout)},
                timeout=max(30.0, float(args.timeout) + 15.0),
            )
        except AttachError as exc:
            print(json.dumps({"error": str(exc)}) if as_json else str(exc), file=sys.stderr)
            return 1
        if as_json:
            print(json.dumps(res, indent=2, ensure_ascii=False))
        elif res.get("skipped"):
            print(f"Skipped schedule {res['schedule']['id']} (check_cmd did not pass).")
        elif res.get("blocked"):
            print(f"Blocked schedule {res['schedule']['id']} (daily autonomous budget exceeded).")
        else:
            run = res.get("run") or {}
            print(f"Triggered schedule {res['schedule']['id']} (status={run.get('status') or res.get('status')}).")
        return 1 if res.get("blocked") else 0

    if action == "budget":
        unlim_flag = bool(getattr(args, "unlimited", False))
        reset_flag = bool(getattr(args, "reset_defaults", False))
        set_turns = getattr(args, "set_turns", None)
        set_runs = getattr(args, "set_runs", None)
        set_cost = getattr(args, "set_cost", None)
        if unlim_flag and reset_flag:
            msg = "Cannot pass both --unlimited and --reset-defaults."
            print(json.dumps({"ok": False, "error": msg}) if as_json else msg, file=sys.stderr)
            return 2
        has_mutation = (
            unlim_flag
            or reset_flag
            or set_turns is not None
            or set_runs is not None
            or set_cost is not None
        )
        if has_mutation:
            kwargs: dict[str, Any] = {}
            if reset_flag:
                kwargs["reset_defaults"] = True
            elif unlim_flag:
                kwargs["unlimited"] = True
            if set_turns is not None:
                kwargs["daily_max_turns"] = set_turns
            if set_runs is not None:
                kwargs["daily_max_runs"] = set_runs
            if set_cost is not None:
                kwargs["daily_max_cost_usd"] = set_cost
            try:
                budget_mod.update_budget_config(**kwargs)
            except ValueError as exc:
                msg = f"Invalid budget setting: {exc}"
                print(json.dumps({"ok": False, "error": msg}) if as_json else msg, file=sys.stderr)
                return 2
        client = _try_hub()
        if client is not None:
            try:
                data = client.request("/api/assistant/budget")
            except AttachError:
                data = budget_mod.readonly_status(recent_limit=20)
        else:
            data = budget_mod.readonly_status(recent_limit=20)
        if as_json:
            print(json.dumps(data, indent=2, ensure_ascii=False))
            return 0
        print(budget_mod.format_summary(data))
        if data.get("trip_reason"):
            print(f"  Reason: {data['trip_reason']}")
        elif data.get("wind_down") and data.get("wind_down_by"):
            print(f"  Wind-down active (>=85% of {data['wind_down_by']}); speculative exploration paused.")
        return 0

    if action == "_check-idle-explore":
        return sched_mod.check_idle_explore()

    if action == "install-living":
        enable = bool(getattr(args, "enable", False))
        client = _try_hub()
        if client is not None:
            try:
                res = client.request("/api/assistant/schedules/install-living", {"enable": enable})
            except AttachError as exc:
                print(json.dumps({"error": str(exc)}) if as_json else str(exc), file=sys.stderr)
                return 1
        else:
            res = sched_mod.SchedulerManager(None).install_living_presets(enable=enable)
        if as_json:
            print(json.dumps(res, indent=2, ensure_ascii=False))
        else:
            state_lbl = "enabled" if enable else "paused"
            print(
                f"Installed {len(res.get('created') or [])} living preset(s) ({state_lbl}); "
                f"{len(res.get('existing') or [])} already existed."
            )
            for s in (res.get("created") or []) + (res.get("existing") or []):
                spec = s.get("expr") or (f"every {s['interval_s']:g}s" if s.get("interval_s") else s["kind"])
                print(f"  {s['id']}  [{'on' if s['enabled'] else 'paused'}]  {s['name']} ({spec})")
        return 0

    if action == "install-reflection":
        client = _try_hub()
        if client is not None:
            try:
                res = client.request("/api/assistant/schedules/install-reflection", {})
            except AttachError as exc:
                print(json.dumps({"error": str(exc)}) if as_json else str(exc), file=sys.stderr)
                return 1
        else:
            res = sched_mod.SchedulerManager(None).install_reflection_presets()
        if as_json:
            print(json.dumps(res, indent=2, ensure_ascii=False))
        else:
            print(f"Installed {len(res.get('created') or [])} paused reflection preset(s) "
                  f"({len(res.get('existing') or [])} already existed).")
            for s in (res.get("created") or []) + (res.get("existing") or []):
                print(f"  {s['id']}  [{'on' if s['enabled'] else 'paused'}]  {s['name']} ({s['expr']})")
        return 0

    print(f"Unknown cron action {action!r}", file=sys.stderr)
    return 2


def cmd_ideas(args: argparse.Namespace) -> int:
    """Manage lightweight ideas stored in `$FREEHAND_ASSISTANT_HOME/ideas.sqlite`."""
    from freehand.assistant import ideas as ideas_mod

    root = Path(args.home).expanduser() if getattr(args, "home", None) else None
    db_path = (root / "ideas.sqlite") if root is not None else None
    store = ideas_mod.IdeaStore(db_path)
    action = getattr(args, "action", None) or "list"
    as_json = bool(getattr(args, "json", False))

    try:
        if action == "add":
            rec = store.add(
                args.title,
                body=args.body or "",
                tags=args.tags or "",
                priority=args.priority,
                status=args.status,
                source=args.source or "manual",
            )
            if as_json:
                print(json.dumps(rec, indent=2, ensure_ascii=False))
            else:
                print(f"Added idea {rec['id']} [p{rec['priority']} {rec['status']}] — {rec['title']}")
            return 0
        if action == "list":
            items = store.list(status=args.status, tag=args.tag or "", limit=args.limit)
            if as_json:
                print(json.dumps({"count": len(items), "ideas": items}, indent=2, ensure_ascii=False))
                return 0
            if not items:
                print("(no ideas)")
                return 0
            for item in items:
                tags = f"  [{item['tags_text']}]" if item.get("tags_text") else ""
                print(f"  {item['id']}  [p{item['priority']} {item['status']}]  {item['title']}{tags}")
            return 0
        if action == "show":
            rec = store.show(args.id)
            if as_json:
                print(json.dumps(rec, indent=2, ensure_ascii=False))
            else:
                print(f"Idea {rec['id']} — {rec['title']}")
                print(f"Status: {rec['status']}  Priority: {rec['priority']}  Source: {rec['source']}")
                if rec.get("tags_text"):
                    print(f"Tags: {rec['tags_text']}")
                if rec.get("body"):
                    print("\n" + rec["body"])
            return 0
        if action == "update":
            rec = store.update(
                args.id,
                title=args.title,
                body=args.body,
                tags=args.tags,
                priority=args.priority,
                status=args.status,
            )
            if as_json:
                print(json.dumps(rec, indent=2, ensure_ascii=False))
            else:
                print(f"Updated idea {rec['id']} [p{rec['priority']} {rec['status']}] — {rec['title']}")
            return 0
        if action == "done":
            rec = store.done(args.id)
            print(json.dumps(rec, indent=2, ensure_ascii=False) if as_json else f"Marked {rec['id']} done.")
            return 0
        if action == "dismiss":
            rec = store.dismiss(args.id)
            print(json.dumps(rec, indent=2, ensure_ascii=False) if as_json else f"Dismissed {rec['id']}.")
            return 0
    except ideas_mod.IdeaError as exc:
        print(json.dumps({"error": str(exc)}) if as_json else str(exc), file=sys.stderr)
        return 1

    print(f"Unknown ideas action {action!r}", file=sys.stderr)
    return 2


def cmd_reflect(args: argparse.Namespace) -> int:
    """Run or preview a light, daily, or weekly reflection cycle."""
    from freehand.assistant import reflection

    root = Path(args.home).expanduser() if getattr(args, "home", None) else None
    as_json = bool(getattr(args, "json", False))
    try:
        res = reflection.run_reflection(
            args.tier,
            home_root=root,
            model=args.model,
            provider=args.provider,
            max_turns=args.max_turns,
            max_cost_usd=args.max_cost,
            dry_run=bool(args.dry_run),
            force=bool(args.force),
        )
    except ValueError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}) if as_json else str(exc), file=sys.stderr)
        return 1
    if as_json:
        print(json.dumps(res, indent=2, ensure_ascii=False))
    elif args.dry_run:
        print(f"Reflection ({res['tier']}) dry-run: would_run={res['would_run']} reason={res['reason']}")
        print(f"Counts: {json.dumps(res['counts'])}")
    elif res.get("status") == "skipped":
        print(f"Reflection ({res['tier']}) skipped: {res['reason']}")
    elif res.get("status") == "budget_exceeded":
        print(f"Reflection ({res['tier']}) blocked: {res.get('reason')}", file=sys.stderr)
    else:
        git = res.get("git") or {}
        commit = f" commit={git['short']}" if git.get("committed") else ""
        print(f"Reflection ({res['tier']}) {res['status']} "
              f"(turns={res.get('turns', 0)}, cost=${float(res.get('cost_usd') or 0):.4f}{commit})")
        if res.get("summary"):
            print(res["summary"])
    return 0 if res.get("ok") else 1


def cmd_rsi(args: argparse.Namespace) -> int:
    """Manage Level 3 code-level RSI experiments, Watchdog promotion, and /veto-code rollback."""
    import urllib.parse

    from freehand.assistant import rsi as rsi_mod
    from freehand.attach import AttachError, discover_hub

    action = getattr(args, "action", None) or "list"
    as_json = bool(getattr(args, "json", False))

    def _try_hub():
        try:
            return discover_hub()
        except AttachError:
            return None

    rm = rsi_mod.RsiManager(None)
    try:
        if action == "run":
            client = _try_hub()
            payload = {
                "hypothesis": args.hypothesis,
                "repo_path": str(Path(args.repo).expanduser().resolve()) if args.repo else None,
                "mode": args.mode,
                "source": args.source,
                "eval_cmd": args.eval_cmd or "",
                "model": args.model,
                "provider": args.provider,
                "max_turns": args.max_turns,
                "max_cost_usd": args.max_cost,
                "allow_protected": bool(args.allow_protected),
                "no_restart": bool(args.no_restart),
                "wait": bool(args.wait),
                "timeout": float(args.timeout),
            }
            if client is not None and not args.no_restart:
                res = client.request(
                    "/api/assistant/rsi/run",
                    payload,
                    timeout=max(30.0, float(args.timeout) + 30.0),
                )
            else:
                res = rm.run_experiment(
                    args.hypothesis,
                    repo_path=payload["repo_path"],
                    mode=args.mode,
                    source=args.source,
                    eval_cmd=payload["eval_cmd"],
                    model=args.model,
                    provider=args.provider,
                    max_turns=args.max_turns,
                    max_cost_usd=args.max_cost,
                    allow_protected=bool(args.allow_protected),
                    no_restart=bool(args.no_restart),
                    wait=True,
                    timeout=float(args.timeout),
                )
            if as_json:
                print(json.dumps(res, indent=2, ensure_ascii=False))
            else:
                exp = res.get("experiment") or {}
                print(f"RSI {exp.get('id')} [{exp.get('status')}] — {exp.get('hypothesis')}")
                if exp.get("candidate_commit"):
                    print(f"Candidate: {exp['candidate_commit'][:8]} (base {exp['base_commit'][:8]})")
                if exp.get("error"):
                    print(f"Error: {exp['error']}")
            return 0 if (res.get("experiment") or {}).get("status") not in ("failed", "rejected", "rolled_back") else 1

        if action == "list":
            items = rm.list_experiments(status=args.status, limit=args.limit)
            summary = rm.readonly_summary(limit=5)
            data = {"experiments": items, "count": len(items), "summary": summary}
            if as_json:
                print(json.dumps(data, indent=2, ensure_ascii=False))
                return 0
            print(
                f"RSI ({summary['mode']}): {summary['promoted']} promoted, "
                f"{summary['awaiting_confirm']} awaiting, {summary['rolled_back']} rolled back"
            )
            if not items:
                print("(none)")
                return 0
            for e in items:
                cand = f" {e['candidate_commit'][:8]}" if e.get("candidate_commit") else ""
                print(f"  {e['id']}  [{e['status']}]{cand}  {e['hypothesis'][:80]}")
            return 0

        if action == "show":
            rec = rm.get_experiment(args.id)
            if as_json:
                print(json.dumps(rec, indent=2, ensure_ascii=False))
                return 0
            print(f"RSI {rec['id']} [{rec['status']}] mode={rec['mode']} source={rec['source']}")
            print(f"Hypothesis: {rec['hypothesis']}")
            print(f"Repo: {rec['repo_path']}")
            print(f"Base: {rec['base_commit'][:8]}  Candidate: {(rec['candidate_commit'] or '')[:8] or '-'}")
            if rec.get("rollback_commit"):
                print(f"Rollback: {rec['rollback_commit'][:8]}")
            if rec.get("summary"):
                print(f"Summary: {rec['summary']}")
            if rec.get("error"):
                print(f"Error: {rec['error']}")
            return 0

        if action == "verify":
            res = rm.verify_experiment(
                args.id,
                eval_cmd=args.eval_cmd or "",
                allow_protected=bool(args.allow_protected),
            )
            if as_json:
                print(json.dumps(res, indent=2, ensure_ascii=False))
            else:
                exp = res["experiment"]
                print(f"RSI {exp['id']} verify -> {exp['status']}" + (f": {exp['error']}" if exp.get("error") else ""))
            return 0 if res["verification"]["ok"] else 1

        if action == "promote":
            res = rm.promote_experiment(
                args.id,
                no_restart=bool(args.no_restart),
                health_timeout_s=float(args.timeout),
                health_cmd=args.health_cmd or "",
                detach=False,
            )
            if as_json:
                print(json.dumps(res, indent=2, ensure_ascii=False))
            else:
                print(f"RSI {res.get('exp_id', args.id)} -> {res.get('status')}"
                      + (f": {res['error']}" if res.get("error") else ""))
            return 0 if res.get("ok") else 1

        if action == "reject":
            client = _try_hub()
            if client is not None:
                res = client.request(
                    f"/api/assistant/rsi/{urllib.parse.quote(args.id, safe='')}/reject",
                    {"reason": args.reason or ""},
                )
            else:
                res = rm.reject_experiment(args.id, reason=args.reason or "")
            if as_json:
                print(json.dumps(res, indent=2, ensure_ascii=False))
            else:
                print(f"Rejected RSI {res['experiment']['id']}.")
            return 0

        if action == "veto":
            res = rm.veto_last_code_change(
                repo_path=args.repo,
                dry_run=bool(args.dry_run),
                no_restart=bool(args.no_restart),
                health_timeout_s=float(args.timeout),
                detach=False,
            )
            if as_json:
                print(json.dumps(res, indent=2, ensure_ascii=False))
            elif not res.get("ok"):
                print(str(res.get("error") or "veto-code failed."), file=sys.stderr)
            else:
                verb = "Would revert" if args.dry_run else "Reverted"
                print(
                    f"{verb} RSI {res.get('exp_id')} "
                    f"({str(res.get('reverted_commit') or '')[:8]} -> {str(res.get('rollback_commit') or '')[:8]})."
                )
            return 0 if res.get("ok") else 1

        if action == "status":
            st = rm.status()
            if as_json:
                print(json.dumps(st, indent=2, ensure_ascii=False))
                return 0
            print(f"RSI mode: {st['mode']}")
            print(
                f"Experiments: {st['promoted']} promoted, {st['awaiting_confirm']} awaiting, "
                f"{st['running']} active, {st['rolled_back']} rolled back, {st['rejected']} rejected"
            )
            if st.get("latest_promoted"):
                lp = st["latest_promoted"]
                print(f"Latest promoted: {lp['id']} ({lp['candidate_commit'][:8]}) — {lp['hypothesis'][:80]}")
            return 0
    except (rsi_mod.RsiError, AttachError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}) if as_json else str(exc), file=sys.stderr)
        return 1

    print(f"Unknown rsi action {action!r}", file=sys.stderr)
    return 2


def _dir_bytes(path: Path) -> int:
    total = 0
    if not path.exists():
        return 0
    if path.is_file():
        try:
            return path.stat().st_size
        except OSError:
            return 0
    for root, children, files in os.walk(path):
        if osutil.WINDOWS:
            children[:] = [d for d in children if not osutil.is_link(Path(root) / d)]
        for name in files:
            try:
                total += (Path(root) / name).stat().st_size
            except OSError:
                pass
    return total


def _fmt_bytes(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{n} B"
        n /= 1024  # type: ignore[assignment]
    return f"{n} B"


def _proxy_display(value: str) -> str:
    """Remove user information from a proxy URL before it is shown in a support diagnostic."""
    import re
    scheme = re.match(r"[A-Za-z][A-Za-z0-9+.-]*://", value)
    start = scheme.end() if scheme else 0
    # Up to the last "@", as urllib reads a proxy: a password may hold "#", "?", "/" or "@" without being encoded,
    # and such a setting works. Nothing is parsed, so a malformed value is shown rather than stopping the check.
    at = value.rfind("@")
    return f"{value[:start]}***{value[at:]}" if at >= start else value


def cmd_doctor(args: argparse.Namespace) -> int:
    """Combined offline health report: environment, assistant home, auth, daemon, and gateway."""
    import os as _os
    import stat

    from freehand import daemon, session
    from freehand.assistant import auth_wizard, portable
    from freehand.gateway.security import ChannelStore

    as_json = bool(getattr(args, "json", False))
    home_root = Path(args.home).expanduser() if getattr(args, "home", None) else None
    issues: list[str] = []
    hints: list[str] = []
    env_rows: list[dict[str, Any]] = []
    env_ok = True

    def row(passed: bool | None, label: str, detail: str, *, affects_env: bool = True) -> None:
        nonlocal env_ok
        if affects_env and passed is False:
            env_ok = False
        env_rows.append({"ok": passed, "label": label, "detail": detail})
        if not as_json:
            mark = "✓" if passed is True else "!" if passed is None else "✗"
            print(f"  {mark} {label:<16} {detail}")

    if not as_json:
        print(f"Freehand {__version__} doctor ({sys.platform}, Python {sys.version.split()[0]})")

    # 1. Git (needed for /undo snapshots and assistant-home versioning)
    git_bin = shutil.which("git")
    if git_bin:
        ver = subprocess.run([git_bin, "--version"], capture_output=True, text=True, timeout=5).stdout.strip()
        row(True, "git", ver)
    else:
        row(None, "git", "not found (/undo snapshots disabled)")
    # 2. Shell
    shell_bin = osutil.find_bash()
    row(bool(shell_bin), "shell", shell_bin or (
        osutil.NO_BASH if sys.platform == "win32" else "neither bash nor sh found on PATH"))
    # 3. Core credentials & private file permissions
    cfg = session.new_config(Path.cwd(), interactive=True)
    core_creds_ok = session.credentials_problem(cfg) is None
    home = auth.home()
    file_perms: dict[str, dict[str, Any]] = {}
    for fname in ("auth.json", "web.json"):
        fp = home / fname
        if not fp.exists():
            continue
        if sys.platform == "win32":   # Unix mode bits do not describe Windows access lists.
            file_perms[fname] = {"mode": "ntfs_user_profile", "ntfs_user_profile": True, "secure_0600": True}
            row(True, fname, "ntfs_user_profile")
        else:
            mode = stat.S_IMODE(fp.stat().st_mode)
            safe = (mode & 0o077) == 0
            file_perms[fname] = {"mode": oct(mode), "secure_0600": safe}
            row(safe, fname, f"mode {oct(mode)}" + ("" if safe else f" (too open; run `chmod 600 {fp}`)"))
            if not safe:
                issues.append(f"{fname} has loose permissions {oct(mode)}.")
                hints.append(f"chmod 600 {fp}")
    # 4. Proxy & tools
    proxies = [f"{k}={_proxy_display(_os.environ[k])}" for k in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "NO_PROXY")
               if _os.environ.get(k)]
    row(True, "proxy", ", ".join(proxies) if proxies else "none")
    editor = _os.environ.get("VISUAL") or _os.environ.get("EDITOR") or "unset"
    clip = ("osascript" if sys.platform == "darwin" else "powershell" if sys.platform == "win32"
            else shutil.which("wl-paste") or shutil.which("xclip") or "none")
    row(True, "tools", f"editor={editor}, clipboard={clip}, node={'yes' if shutil.which('node') else 'no'}")
    # 5. Disk usage under ~/.freehand
    sizes = {name: _dir_bytes(home / name) for name in ("sessions", "trace", "snapshots", "trash", "web.log")}
    total = sum(sizes.values())
    parts = ", ".join(f"{k} {_fmt_bytes(v)}" for k, v in sizes.items() if v)
    detail = f"{_fmt_bytes(total)} ({parts})" if parts else "0 B (empty)"
    row(None if total > 1_000_000_000 else True, "disk", detail + (" — run `freehand gc`" if total > 1e9 else ""))
    if total > 1_000_000_000:
        hints.append("freehand gc")

    # 6. Auth status (strictly redacted; zero emails or secrets)
    raw_auth = auth_wizard.get_auth_status(home_root=home_root, timeout=3.0)
    active_profile = str(raw_auth.get("active_profile") or "")
    creds_ok = core_creds_ok or bool(active_profile)
    row(creds_ok, "credentials",
        f"configured (profile={active_profile})" if active_profile
        else ("configured" if core_creds_ok else "not configured — run `freehand setup` or `freehand model`"),
        affects_env=False)
    if not creds_ok:
        issues.append("No active model provider or credentials configured.")
        hints.append("freehand model")

    ready_auth = [p["id"] for p in (raw_auth.get("providers") or []) if p.get("status") == "ready"]
    auth_summary = f"active={active_profile or 'none'}, ready={','.join(ready_auth) or 'none'}"
    row(True if (active_profile or ready_auth) else None, "auth", auth_summary, affects_env=False)

    # 7. Assistant home doctor
    home_doc = portable.doctor_home(home_root=home_root)
    if home_doc.get("ok"):
        home_detail = (
            f"ok ({home_doc['home']}, git={home_doc['git'].get('commits', 0)} commits, "
            f"dbs={len(home_doc['databases'])})"
        )
        row(True, "home", home_detail, affects_env=False)
    else:
        reason = "; ".join(home_doc.get("issues") or []) or "not initialized"
        row(False, "home", f"{home_doc['home']} ({reason})", affects_env=False)
        issues.append(f"Assistant home: {reason}")
        hints.append("freehand home init")

    # 8. Daemon status (strip any ?token= query string before printing or emitting JSON)
    raw_daemon = daemon.status()
    safe_daemon = dict(raw_daemon)
    if isinstance(safe_daemon.get("url"), str) and "/?" in safe_daemon["url"]:
        safe_daemon["url"] = safe_daemon["url"].split("/?", 1)[0]
    raw_gw = safe_daemon.pop("gateway", None)
    daemon_running = bool(safe_daemon.get("running"))
    if daemon_running:
        row(True, "daemon", f"running (pid={safe_daemon.get('pid')}, url={safe_daemon.get('url', '')})",
            affects_env=False)
    else:
        row(False, "daemon", "stopped — run `freehand daemon start` or `freehand gateway service-config --install`",
            affects_env=False)
        issues.append("Persistent daemon is not running.")
        hints.append("freehand gateway service-config --install")

    # 9. Gateway status (redact any owner IDs such as email addresses)
    ch_path = (home_root / "channels.json") if home_root is not None else None
    gw_source = raw_gw if isinstance(raw_gw, dict) else {"enabled": False, **ChannelStore(ch_path).redacted_status()}
    raw_owners = gw_source.get("owners") if isinstance(gw_source.get("owners"), dict) else {}
    safe_owners = {str(p): len(ids) for p, ids in raw_owners.items() if isinstance(ids, list)}
    adapters_list = [
        {
            "platform": str(a.get("platform") or ""),
            "state": str(a.get("state") or ""),
            "error": auth_wizard.redact_detail(str(a.get("error") or "")) if a.get("error") else "",
            **({"cardkit_mode": str(a["cardkit_mode"])} if a.get("cardkit_mode") else {}),
            **({"cardkit_auth_url": str(a["cardkit_auth_url"])} if a.get("cardkit_auth_url") else {}),
        }
        for a in (gw_source.get("adapters") or [])
        if isinstance(a, dict)
    ]
    adapters_cfg = gw_source.get("adapters_config") if isinstance(gw_source.get("adapters_config"), dict) else {}
    configured_channels = sorted(
        str(k) for k, v in adapters_cfg.items()
        if k != "local" and isinstance(v, dict) and v.get("enabled", True) is not False
    )
    gw_enabled = bool(gw_source.get("enabled"))
    connected_n = sum(1 for a in adapters_list if a["state"] == "connected")
    gw_summary = {
        "enabled": gw_enabled,
        "connected": connected_n,
        "total": len(adapters_list),
        "adapters": adapters_list,
        "configured_channels": configured_channels,
        "owner_counts": safe_owners,
        "pending_pairings": len(gw_source.get("pairings") or []),
    }
    if gw_enabled:
        row(True, "gateway", f"active ({connected_n}/{len(adapters_list)} adapters connected)", affects_env=False)
    elif configured_channels:
        row(None, "gateway", f"inactive (configured: {', '.join(configured_channels)})", affects_env=False)
    else:
        row(True, "gateway", "inactive (no external channels configured)", affects_env=False)
    unpaired = [p for p in configured_channels if not safe_owners.get(p)]
    if unpaired:
        hints.append(f"freehand gateway allow {unpaired[0]} <user-id>")
    for a in adapters_list:
        if a["platform"] == "feishu" and a.get("cardkit_mode") == "patch_fallback":
            grant_url = str(a.get("cardkit_auth_url") or "").strip()
            if not grant_url:
                fs_cfg = adapters_cfg.get("feishu") if isinstance(adapters_cfg.get("feishu"), dict) else {}
                fs_app_id = str(fs_cfg.get("app_id") or "").strip()
                if fs_app_id:
                    host = "open.larksuite.com" if str(fs_cfg.get("domain") or "").lower() == "lark" else (
                        "open.feishu.cn"
                    )
                    grant_url = (
                        f"https://{host}/app/{fs_app_id}/auth"
                        "?q=cardkit:card:write,cardkit:card&op_from=openapi&token_type=tenant"
                    )
            url_tail = f" or authorize directly at {grant_url}" if grant_url else ""
            hints.append(
                "Enable Feishu scopes cardkit:card:write and cardkit:card for CardKit v1 "
                "typewriter streaming (auto PATCH fallback is active): run "
                f"`ray gateway feishu-init --upgrade-scopes`{url_tail}."
            )
            break

    dedup_hints: list[str] = []
    for h in hints:
        if h not in dedup_hints:
            dedup_hints.append(h)

    overall_ok = bool(env_ok and creds_ok and home_doc.get("ok") and daemon_running)
    safe_providers = [
        {
            "id": str(p.get("id") or ""),
            "status": str(p.get("status") or ""),
            "installed": bool(p.get("installed")),
            "authenticated": bool(p.get("authenticated")),
            "active": bool(p.get("active")),
            "model": str(p.get("model") or ""),
            "effort": str(p.get("effort") or ""),
            "engine": str(p.get("engine") or ""),
            "detail": auth_wizard.redact_detail(str(p.get("detail") or "")),
        }
        for p in (raw_auth.get("providers") or [])
    ]
    report: dict[str, Any] = {
        "ok": overall_ok,
        "version": __version__,
        "platform": sys.platform,
        "python": sys.version.split()[0],
        "environment": {
            "ok": env_ok,
            "git": bool(git_bin),
            "shell": shell_bin or "",
            "proxy": proxies,
            "file_perms": file_perms,
            "disk_bytes": total,
            "rows": env_rows,
        },
        "home": home_doc,
        "auth": {
            "ok": bool(raw_auth.get("ok")),
            "active_profile": active_profile,
            "credentials_configured": creds_ok,
            "providers": safe_providers,
        },
        "daemon": safe_daemon,
        "gateway": gw_summary,
        "issues": issues,
        "hints": dedup_hints,
    }
    if as_json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    elif dedup_hints:
        print("Next steps:")
        for h in dedup_hints:
            print(f"  - {h}")
    return 0 if overall_ok else 1


def cmd_gc(args: argparse.Namespace) -> int:
    """Reclaim disk space under ~/.freehand (old trash, orphan traces, stale snapshots, rotated logs, old outputs)."""
    from freehand import session
    home = auth.home()
    cutoff = time.time() - max(0.0, float(args.days)) * 86400.0
    dry = bool(args.dry_run)
    freed = 0
    actions: list[str] = []

    def remove(path: Path, label: str) -> None:
        """Remove *path*, which must be inside Freehand's home through real folders only: a link on the way (a
        session's log/ pointing elsewhere, say) is never followed, and a link itself is removed, not its target."""
        nonlocal freed
        try:
            safepath.check_within(home, path)
        except (safepath.OutsideRoot, OSError):
            actions.append(f"  skipped {label}: it is reached through a link or is not under {home}")
            return
        size = 0 if osutil.is_link(path) else _dir_bytes(path)
        freed += size
        actions.append(f"  {'would remove' if dry else 'removed'} {label} ({_fmt_bytes(size)})")
        if not dry:
            try:
                safepath.remove(home, path)
            except (safepath.OutsideRoot, OSError) as exc:
                actions.append(f"  could not remove {label}: {exc}")

    # 1. Trash entries older than --days
    trash = home / "trash"
    trashed_ids: set[str] = set()
    if trash.is_dir():
        for entry in sorted(trash.iterdir()):
            try:
                try:
                    trashed_at = (entry / session.TRASHED_AT).stat().st_mtime
                except (FileNotFoundError, NotADirectoryError):
                    trashed_at = entry.stat().st_mtime
                if trashed_at < cutoff:
                    remove(entry, f"trash/{entry.name}")
                else:
                    # A session in the trash can still be moved back, so its trace stays with it. A name clash in
                    # the trash adds "-<unix time>" to the session's name.
                    name = entry.name
                    trashed_ids.add(name)
                    head, _, tail = name.rpartition("-")
                    if head and tail.isdigit() and len(tail) == 10:
                        trashed_ids.add(head)
            except OSError:
                pass
    # 2. Orphaned traces (session deleted)
    sess_dir = session.sessions_dir()
    known_ids = {d.name for d in sess_dir.iterdir() if d.is_dir()} if sess_dir.is_dir() else set()
    known_ids |= trashed_ids
    trace_root = home / "trace"
    if trace_root.is_dir():
        for entry in sorted(trace_root.iterdir()):
            if entry.is_dir() and entry.name not in known_ids:
                remove(entry, f"trace/{entry.name} (orphaned)")
    # 3. Large tool outputs in sessions older than --days
    if sess_dir.is_dir():
        for entry in sorted(sess_dir.iterdir()):
            out_dir = entry / "log" / "outputs"
            if not out_dir.is_dir():
                continue
            try:
                mtime = (entry / ".state" / "meta.json").stat().st_mtime if (
                    entry / ".state" / "meta.json").exists() else entry.stat().st_mtime
            except OSError:
                continue
            if mtime < cutoff and any(out_dir.iterdir()):
                remove(out_dir, f"sessions/{entry.name}/log/outputs")
    # 4. Stale snapshot repos (workdir gone) + git gc --auto on active ones
    snaps = home / "snapshots"
    if snaps.is_dir() and not osutil.is_link(snaps):
        for repo in sorted(snaps.iterdir()):
            if osutil.is_link(repo) or not repo.is_dir():
                continue                             # a snapshot repository is a real folder Freehand made
            wf = repo / "workdir"
            if wf.is_file() and not osutil.is_link(wf):
                target = Path(wf.read_text(encoding="utf-8", errors="replace").strip())
                # An unmounted drive looks like a deleted project, so the repo also has to be old.
                if not target.exists() and repo.stat().st_mtime < cutoff:
                    remove(repo, f"snapshots/{repo.name} (missing workdir)")
                    continue
            if not dry and shutil.which("git") and (repo / "HEAD").exists():
                subprocess.run(["git", f"--git-dir={repo}", "gc", "--auto", "--quiet"],
                               capture_output=True, timeout=60)
    # 5. Rotated web.log.*
    for old_log in sorted(home.glob("web.log.*")):
        remove(old_log, old_log.name)

    if actions:
        print("\n".join(actions))
        print(f"{'Would free' if dry else 'Freed'} {_fmt_bytes(freed)}.")
    else:
        print(f"Nothing to clean (threshold: {args.days:g} days).")
    return 0


def cmd_stats(args: argparse.Namespace) -> int:
    from freehand import stats
    by = stats.collect(args.days)
    print(f"Token use in the last {args.days:g} days (Freehand sessions; Codex and Claude Code from their local logs)")
    for line in stats.report(by, args.by_model):
        print(line)
    if not by:
        print("Nothing recorded in this period.")
    return 0


def _normalize_dist_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", str(name or "").strip()).lower()


def _strip_toml_comment(line: str) -> str:
    quote = ""
    escaped = False
    for idx, ch in enumerate(line):
        if quote:
            if quote == '"' and escaped:
                escaped = False
            elif quote == '"' and ch == "\\":
                escaped = True
            elif ch == quote:
                quote = ""
        elif ch in ("'", '"'):
            quote = ch
        elif ch == "#":
            return line[:idx]
    return line


def _parse_toml_string(raw: str) -> str | None:
    text = raw.strip()
    if len(text) < 2:
        return None
    if text[0] == "'" and text[-1] == "'":
        return text[1:-1]
    if text[0] != '"' or text[-1] != '"':
        return None
    out: list[str] = []
    idx = 1
    end = len(text) - 1
    escapes = {"b": "\b", "t": "\t", "n": "\n", "f": "\f", "r": "\r", '"': '"', "\\": "\\"}
    while idx < end:
        ch = text[idx]
        if ch == "\\":
            idx += 1
            if idx >= end:
                return None
            esc = text[idx]
            if esc in escapes:
                out.append(escapes[esc])
                idx += 1
            elif esc in ("u", "U"):
                width = 4 if esc == "u" else 8
                hex_part = text[idx + 1:idx + 1 + width]
                if len(hex_part) != width:
                    return None
                try:
                    out.append(chr(int(hex_part, 16)))
                except ValueError:
                    return None
                idx += 1 + width
            else:
                return None
        else:
            out.append(ch)
            idx += 1
    return "".join(out)


def _split_toml_top_level(text: str, sep: str = ",") -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    quote = ""
    escaped = False
    depth = 0
    for ch in text:
        if quote:
            buf.append(ch)
            if quote == '"' and escaped:
                escaped = False
            elif quote == '"' and ch == "\\":
                escaped = True
            elif ch == quote:
                quote = ""
            continue
        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
        elif ch in ("[", "{"):
            depth += 1
            buf.append(ch)
        elif ch in ("]", "}"):
            depth = max(0, depth - 1)
            buf.append(ch)
        elif ch == sep and depth == 0:
            item = "".join(buf).strip()
            if item:
                parts.append(item)
            buf = []
        else:
            buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _parse_toml_string_list(raw: str) -> list[str]:
    text = raw.strip()
    if len(text) < 2 or text[0] != "[" or text[-1] != "]":
        return []
    out: list[str] = []
    for item in _split_toml_top_level(text[1:-1]):
        parsed = _parse_toml_string(item)
        if parsed is not None:
            out.append(parsed)
    return out


def _parse_toml_value(raw: str) -> Any:
    text = raw.strip()
    if not text:
        return None
    if text[0] in ("'", '"'):
        return _parse_toml_string(text)
    if text[0] == "[" and text[-1] == "]":
        return _parse_toml_string_list(text)
    if text == "true":
        return True
    if text == "false":
        return False
    return None


def _parse_toml_inline_table(body: str) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for entry in _split_toml_top_level(body):
        if "=" not in entry:
            continue
        key, val = entry.split("=", 1)
        clean_key = key.strip().strip('"').strip("'")
        parsed = _parse_toml_value(val)
        if clean_key and parsed is not None:
            out[clean_key] = parsed
    return out


def _extract_inline_tables(array_body: str) -> list[dict[str, Any]]:
    tables: list[dict[str, Any]] = []
    for item in _split_toml_top_level(array_body):
        if item.startswith("{") and item.endswith("}"):
            tables.append(_parse_toml_inline_table(item[1:-1]))
    return tables


def _parse_uv_receipt_fallback(text: str) -> list[dict[str, Any]]:
    requirements: list[dict[str, Any]] = []
    section = ""
    current_req: dict[str, Any] | None = None
    in_reqs_array = False
    reqs_buf: list[str] = []
    bracket_depth = 0

    for raw_line in text.splitlines():
        line = _strip_toml_comment(raw_line).strip()
        if not line:
            continue
        if in_reqs_array:
            reqs_buf.append(line)
            quote = ""
            escaped = False
            for ch in line:
                if quote:
                    if quote == '"' and escaped:
                        escaped = False
                    elif quote == '"' and ch == "\\":
                        escaped = True
                    elif ch == quote:
                        quote = ""
                elif ch in ("'", '"'):
                    quote = ch
                elif ch == "[":
                    bracket_depth += 1
                elif ch == "]":
                    bracket_depth -= 1
            if bracket_depth <= 0:
                joined = " ".join(reqs_buf)
                start = joined.find("[")
                end = joined.rfind("]")
                if start != -1 and end > start:
                    requirements.extend(_extract_inline_tables(joined[start + 1:end]))
                in_reqs_array = False
                reqs_buf = []
                bracket_depth = 0
            continue
        if line.startswith("[[") and line.endswith("]]"):
            if current_req is not None:
                requirements.append(current_req)
                current_req = None
            section = line[2:-2].strip()
            if section == "tool.requirements":
                current_req = {}
            continue
        if line.startswith("[") and line.endswith("]"):
            if current_req is not None:
                requirements.append(current_req)
                current_req = None
            section = line[1:-1].strip()
            continue
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        clean_key = key.strip()
        clean_val = val.strip()
        if section == "tool" and clean_key == "requirements" and clean_val.startswith("["):
            quote = ""
            escaped = False
            depth = 0
            for ch in clean_val:
                if quote:
                    if quote == '"' and escaped:
                        escaped = False
                    elif quote == '"' and ch == "\\":
                        escaped = True
                    elif ch == quote:
                        quote = ""
                elif ch in ("'", '"'):
                    quote = ch
                elif ch == "[":
                    depth += 1
                elif ch == "]":
                    depth -= 1
            if depth == 0 and clean_val.endswith("]"):
                requirements.extend(_extract_inline_tables(clean_val[1:-1]))
            else:
                in_reqs_array = True
                reqs_buf = [clean_val]
                bracket_depth = depth
        elif section == "tool.requirements" and current_req is not None:
            parsed = _parse_toml_value(clean_val)
            if parsed is not None:
                current_req[clean_key.strip('"').strip("'")] = parsed

    if current_req is not None:
        requirements.append(current_req)
    return requirements


def _read_uv_receipt_requirements(receipt_path: Path) -> list[dict[str, Any]]:
    try:
        text = receipt_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    if not text.strip():
        return []
    try:
        import tomllib  # type: ignore[import-not-found]
    except ImportError:
        tomllib = None  # type: ignore[assignment]
    if tomllib is not None:
        try:
            data = tomllib.loads(text)
        except ValueError:
            return []
        tool_sec = data.get("tool") if isinstance(data, dict) else None
        raw_reqs = tool_sec.get("requirements") if isinstance(tool_sec, dict) else None
        if isinstance(raw_reqs, list):
            return [dict(item) for item in raw_reqs if isinstance(item, dict)]
        return []
    return _parse_uv_receipt_fallback(text)


def update_command(
    prefix: Path,
    package_file: Path,
    *,
    channels_path: Path | None = None,
) -> list[str] | None:
    """How to upgrade this installation, judged by what installed it; None for a source checkout."""
    if "site-packages" not in package_file.resolve().parts:
        return None
    receipt_path = prefix / "uv-receipt.toml"
    if receipt_path.exists():
        accepted = {_normalize_dist_name(DIST), "freehand"}
        for req in _read_uv_receipt_requirements(receipt_path):
            if _normalize_dist_name(str(req.get("name") or "")) not in accepted:
                continue
            raw_extras = req.get("extras")
            extras: list[str] = []
            if isinstance(raw_extras, list):
                for item in raw_extras:
                    ext = str(item or "").strip()
                    if ext and ext not in extras:
                        extras.append(ext)
            from freehand.gateway import service as gw_service
            active_channels = gw_service.enabled_external_channels(channels_path=channels_path)
            if active_channels:
                if not extras:
                    extras = ["all"]
                elif "all" not in extras and "channels" not in extras:
                    if any(p != "feishu" for p in active_channels) or "feishu" not in extras:
                        extras.append("all")
            extras_suffix = f"[{','.join(extras)}]" if extras else ""

            editable_val = req.get("editable")
            if isinstance(editable_val, str) and editable_val.strip():
                src_dir = editable_val.strip()
                clean_dir = src_dir.rstrip("/\\") or src_dir
                return ["uv", "tool", "install", "--force", "--reinstall", "--editable", f"{clean_dir}{extras_suffix}"]

            dir_val = req.get("directory")
            if isinstance(dir_val, str) and dir_val.strip():
                src_dir = dir_val.strip()
                clean_dir = src_dir.rstrip("/\\") or src_dir
                cmd = ["uv", "tool", "install", "--force", "--reinstall"]
                if editable_val is True:
                    cmd.append("--editable")
                cmd.append(f"{clean_dir}{extras_suffix}")
                return cmd

            raw_git = str(req.get("git") or "").strip()
            if not raw_git:
                raw_url = str(req.get("url") or "").strip()
                if raw_url.startswith("git+"):
                    raw_git = raw_url
            if raw_git:
                clean_git = raw_git
                while clean_git.startswith("git+"):
                    clean_git = clean_git[4:]
                if clean_git:
                    git_spec = f"git+{clean_git}"
                    target = f"{DIST}{extras_suffix} @ {git_spec}" if extras else git_spec
                    return ["uv", "tool", "install", "--force", "--reinstall", target]

            return ["uv", "tool", "upgrade", DIST]
        return ["uv", "tool", "upgrade", DIST]
    if (prefix / "pipx_metadata.json").exists():
        return ["pipx", "upgrade", DIST]
    # pip keeps an installation from a Git URL whose version has not changed, which is most new commits
    return [sys.executable, "-m", "pip", "install", "--upgrade", "--force-reinstall", SOURCE]


def cmd_update(args: argparse.Namespace | None) -> int:
    if sys.platform == "win32" and getattr(sys, "frozen", False):
        print("This CLI ships with Freehand Desktop. Check for updates in Desktop or rebuild your local Beta.")
        return 0
    delay_opt = getattr(args, "delay", None)
    no_wait = bool(getattr(args, "no_wait", False))
    if delay_opt is not None:
        delay_val = float(delay_opt)
        if not math.isfinite(delay_val) or delay_val < 0.0:
            print(f"Invalid --delay value {delay_opt!r}: expected a non-negative finite number.", file=sys.stderr)
            return 2
    else:
        delay_val = None
    import freehand
    cmd = update_command(Path(sys.prefix), Path(freehand.__file__))
    if cmd is None:
        print(f"Freehand {__version__} runs from a source checkout at {Path(freehand.__file__).resolve().parents[2]}; "
              "update it with git pull.")
        return 0
    if sys.platform == "win32":
        from importlib import metadata
        # install.ps1 installs the checkout into site-packages, with a uv receipt just like an index install.
        with contextlib.suppress(metadata.PackageNotFoundError, OSError, ValueError):
            origin = json.loads(metadata.distribution(DIST).read_text("direct_url.json") or "{}")
            if isinstance(origin, dict) and "dir_info" in origin:
                print(r"Close running Freehand sessions, update your checkout and rerun .\install.ps1 in PowerShell.")
                return 0
        # Windows locks the running launcher. Let PowerShell replace it after this process exits.
        if cmd[0] == sys.executable:
            python = sys.executable.replace("'", "''")
            command = f"& '{python}' -m pip install --upgrade {DIST}"
        else:
            command = " ".join(
                f"'{part.replace(chr(39), chr(39) * 2)}'" if any(ch.isspace() for ch in part) else part
                for part in cmd
            )
        print(f"Close running Freehand sessions, then run in PowerShell:\n  {command}")
        return 0
    if sys.platform.startswith("linux"):
        from freehand.gateway import service as gw_service
        daemon_pid: int | None = None
        try:
            from freehand import daemon
            st = daemon.status()
            if isinstance(st, dict) and st.get("running") and st.get("pid"):
                daemon_pid = int(st["pid"])
        except Exception:  # noqa: BLE001
            daemon_pid = None
        try:
            active_services = gw_service.detect_active_systemd_services(
                daemon_pid=daemon_pid,
                raise_on_indeterminate=True,
            )
        except RuntimeError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        if active_services:
            in_same_cgroup = any(bool(s.get("in_same_cgroup")) for s in active_services)
            will_wait = (not in_same_cgroup) and (not no_wait)
            unit_names = ", ".join(s["unit"] for s in active_services)
            if will_wait:
                print(
                    f"Ray {RAY_VERSION} (Freehand {__version__}): running systemd-safe update for "
                    f"{unit_names} via isolated transient unit...",
                    flush=True,
                )
            try:
                res = gw_service.run_systemd_safe_update(
                    active_services,
                    cmd,
                    delay_s=delay_val,
                    wait=(not no_wait),
                )
            except (RuntimeError, ValueError) as exc:
                print(str(exc), file=sys.stderr)
                return 1
            if res["detached"]:
                upgrade_display = " ".join(shlex.quote(p) for p in res["upgrade_cmd"])
                print(
                    f"Scheduled systemd-safe update ({res['scope']} scope) via {res['transient_unit']}:\n"
                    f"  delay:   {res['delay_s']:.1f}s\n"
                    f"  units:   {', '.join(res['units'])}\n"
                    f"  command: {upgrade_display}\n"
                    f"  logs:    {res['journal_cmd']}"
                )
                return 0
            if res["returncode"] == 0:
                verified = res.get("verified_channels") or []
                verified_note = (
                    f"; verified channels connected: {', '.join(verified)}" if verified else ""
                )
                print(
                    f"Updated successfully via {res['transient_unit']}; verified active: "
                    f"{', '.join(res['units'])}{verified_note}\n"
                    f"  logs: {res['journal_cmd']}"
                )
                return 0
            detail = (res.get("stderr") or res.get("stdout") or "").strip()
            msg = (
                f"Systemd-safe update failed (exit {res['returncode']}) via {res['transient_unit']}; "
                f"attempted restart of {', '.join(res['units'])}.\n"
                f"  logs: {res['journal_cmd']}"
            )
            try:
                from freehand import daemon
                from freehand.assistant import providers as asst_providers
                st = daemon.status()
                gw_st = st.get("gateway") if isinstance(st, dict) else None
                adapters = gw_st.get("adapters") if isinstance(gw_st, dict) else None
                if isinstance(adapters, list):
                    ch_errs = []
                    for item in adapters:
                        if isinstance(item, dict) and item.get("state") == "error":
                            plat = str(item.get("platform") or "unknown")
                            raw_err = str(item.get("error") or "startup error")
                            ch_errs.append(f"{plat}=error ({asst_providers.redact_error_text(raw_err, limit=200)})")
                    if ch_errs:
                        msg = f"{msg}\n  channels: {'; '.join(ch_errs)}"
            except Exception:  # noqa: BLE001
                pass
            if detail:
                excerpt = "\n".join(detail.splitlines()[-10:])
                msg = f"{msg}\n{excerpt}"
            print(msg, file=sys.stderr)
            return int(res["returncode"]) or 1
    if not shutil.which(cmd[0]) and not Path(cmd[0]).is_absolute():
        print(f"Freehand was installed with {cmd[0]}, which is not on PATH. Run: {' '.join(cmd)}", file=sys.stderr)
        return 1
    print(f"Freehand {__version__}: {' '.join(cmd)}")
    return subprocess.call(cmd)


# Git Bash's own window (mintty) hands a program pipes rather than a console, and the interface needs a console.
NO_CONSOLE = ("This terminal is not a Windows console, so the interactive interface cannot draw in it. Start freehand "
              "from Windows Terminal or PowerShell, or in Git Bash's window with `winpty freehand`.")


def utf8_when_redirected() -> None:
    """A console takes any character. A pipe or a file gets the system code page on Windows, in which a check mark or
    a reply in another script cannot be written at all, so what is redirected is written as UTF-8; and with the line
    endings every other system has, because what reads it is most often the model's command in Git Bash, where the
    "\\r" of a Windows line ending stays at the end of a value."""
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        try:
            if not stream.isatty() and stream is sys.stdin:
                # Windows PowerShell writes a BOM when saving UTF-8 files. Keep universal newlines for input.
                stream.reconfigure(encoding="utf-8-sig", errors="replace", newline=None)
            elif not stream.isatty():
                stream.reconfigure(encoding="utf-8", errors="replace", newline="\n")
        except (AttributeError, ValueError, OSError):
            pass


def windows_problem(command: str | None) -> str | None:
    """Why this command cannot run on Windows as it is, or None. A session's commands run in Git Bash, so starting one
    without it would leave the model with a tool that only fails; the commands that start none still work."""
    if command == "acp":
        return ("`freehand acp` is not available on native Windows yet: it needs Unix sockets. "
                "Run it inside WSL2, or use `freehand` and `freehand web` here.")
    if command in (None, "check") and osutil.find_bash() is None:
        return f"Freehand runs the model's commands in Git Bash, and {osutil.NO_BASH}."
    return None


def main(argv: list[str] | None = None) -> int:
    from freehand.assistant import i18n
    lang = i18n.resolve_language()
    t = lambda zh_s, en_s: i18n.tr(zh_s, en_s, lang=lang)
    raw_prog = Path(sys.argv[0]).name if sys.argv else ""
    prog = raw_prog if raw_prog in ("ray", "freehand", "freehand-wx") else "ray"
    parser = argparse.ArgumentParser(
        prog=prog,
        description=t(
            "Ray（文鳐）：由第一性原理构建的常驻、自进化本地个人 AI 助手。不带子命令运行将在当前目录启动交互会话。",
            "Ray: an always-on, self-evolving local personal AI assistant built from first principles. "
            "Run without a command for an interactive session in the current directory.",
        ),
    )
    parser.add_argument("--version", action="version", version=f"ray {RAY_VERSION} (freehand {__version__})")
    parser.add_argument(
        "-p", "--print", dest="task", metavar="TASK",
        help=t(
            "非交互运行 TASK：过程输出到 stderr，最终结果输出到 stdout。`-p -` 从标准输入读取 TASK",
            "run TASK without the interactive UI; activity goes to stderr, the final summary to stdout. "
            "`-p -` reads TASK from standard input",
        ),
    )
    parser.add_argument(
        "--json", action="store_true",
        help=t(
            "配合 -p 使用：每行向 stdout 输出一个 JSON 事件（text、tool_start、tool_end 等，最后为 result）",
            "with -p: print one JSON event per line on stdout "
            "(text, tool_start, tool_end, context_edit, ..., then result)",
        ),
    )
    parser.add_argument(
        "-c", "--continue", dest="cont", action="store_true",
        help=t(
            "继续当前目录最近一次会话（配合 -p 时 TASK 作为下一条消息）",
            "continue the most recent session in this directory (with -p: TASK is its next message)",
        ),
    )
    parser.add_argument(
        "--resume", nargs="?", const="", metavar="SESSION",
        help=t(
            "按 ID 前缀恢复指定会话，或从当前目录选择会话",
            "resume a session by ID (prefix), or pick one from this directory",
        ),
    )
    parser.add_argument(
        "--attach", nargs="?", const="", metavar="SESSION",
        help=t(
            "通过 HTTP/SSE 接管运行中的 Hub 主生命流会话（或指定 SESSION）",
            "attach to the running Hub's canonical assistant session (or SESSION) via HTTP/SSE",
        ),
    )
    parser.add_argument(
        "--fork", "--fork-session", dest="fork", action="store_true",
        help=t(
            "配合 --resume 或 -c：复制会话分支继续，保留原会话不变",
            "with --resume or -c: go on in a copy of the session, leaving it as it was",
        ),
    )
    parser.add_argument(
        "--model", dest="session_model",
        help=t("指定本会话使用的模型", "model for this session"),
    )
    parser.add_argument(
        "--effort", dest="session_effort", choices=["none", "low", "medium", "high", "xhigh", "max"],
        help=t(
            "指定本会话推理强度（none 表示关闭思考）",
            "reasoning effort for this session, among those the model takes (none: thinking off)",
        ),
    )
    parser.add_argument(
        "--provider", choices=list(providers.PROVIDERS),
        help=t(
            "模型 API 协议：OpenAI Responses、Anthropic、Copilot 或兼容 Chat Completions（--api-base）",
            "the model API: OpenAI Responses (default; ChatGPT sign-in or OPENAI_API_KEY), Anthropic "
            "(ANTHROPIC_API_KEY), Copilot (official SDK), or OpenAI-compatible Chat Completions (--api-base)",
        ),
    )
    parser.add_argument(
        "--api-base",
        help=t("API 基础 URL（例如 https://openrouter.ai/api/v1）",
               "API base URL, e.g. https://openrouter.ai/api/v1 for --provider openai-chat"),
    )
    parser.add_argument(
        "--api-key-env",
        help=t("保存 API Key 的环境变量名", "environment variable that holds the API key"),
    )
    sub = parser.add_subparsers(dest="command")

    def _add_sub(name: str, zh_h: str, en_h: str) -> argparse.ArgumentParser:
        text = t(zh_h, en_h)
        return sub.add_parser(name, help=text, description=text)

    p = _add_sub(
        "login",
        "登录 ChatGPT 订阅或保存 API Key：`login openai`、`login anthropic` 或 `login copilot`",
        "Continue with ChatGPT (your ChatGPT plan), or save an API key: "
        "`login openai`, `login anthropic`, or sign in with `login copilot`",
    )
    p.add_argument("service", nargs="?", default="chatgpt", choices=["chatgpt", "copilot", *KEY_SERVICES,
                                                                     *GOOGLE_SERVICES],
                   help="chatgpt (the default) signs in through the browser; openai and anthropic ask for an API key; "
                        "vertex and vertex-claude use the Google Cloud sign-in")
    p.add_argument("--key-env", metavar="NAME", help="save a key under this variable's name instead, for a gateway "
                   'or another service that config.json names with "api_key_env"')
    p.add_argument("--default", action="store_true", help="make this the provider of new sessions")
    p.add_argument("--region", help="the region of a regional service (bedrock: default AWS_REGION or us-east-1)")
    p.add_argument("--resource", help="the resource name in an Azure service's address (azure, azure-claude)")
    p.add_argument("--deployment", help="the deployment name an Azure service calls the model by")
    p.add_argument("--project", help="the Google Cloud project of a Vertex AI service (default GOOGLE_CLOUD_PROJECT)")
    p.add_argument("--new-account", action="store_true", help="register another ChatGPT account")
    p.add_argument("--port", type=int, default=auth.DEFAULT_PORT, help="local callback port (default 1455)")
    p.add_argument("--no-browser", action="store_true", help="print the sign-in link instead of opening a browser")
    p.add_argument("--allow-plaintext", action="store_true", help="copilot: agree, without being asked, that the "
                   "GitHub sign-in is kept in a file under Freehand's home instead of the system keychain")
    p.set_defaults(func=cmd_login)
    p = sub.add_parser("logout", help=t("撤销并移除 ChatGPT 登录态或已保存的 API Key",
                                        "revoke and remove the ChatGPT sign-in, or remove a saved API key"))
    p.add_argument("service", nargs="?", default="chatgpt", choices=["chatgpt", "copilot", *KEY_SERVICES])
    p.add_argument("--key-env", metavar="NAME", help="remove the key saved under this variable's name")
    p.set_defaults(func=cmd_logout)
    sub.add_parser("status", help=t("显示当前登录态与已保存的 API Key",
                                    "show the sign-in and which API keys are there")).set_defaults(func=cmd_status)
    p = sub.add_parser("models", help=t("列出可用模型，或同步价格与上下文窗口信息",
                                        "list the models you can use, or sync pricing/context windows"))
    p.add_argument("--provider", choices=list(providers.PROVIDERS),
                   help="default: the provider of new sessions")
    p.add_argument("--sync", action="store_true",
                   help="refresh models.json context windows and pricing from the model catalog (models.dev)")
    p.add_argument("--catalog-url", help="override the catalog JSON URL for --sync")
    p.set_defaults(func=cmd_models)
    p = sub.add_parser("sessions", help=t("列出、导出或删除会话", "list, export or delete sessions"))
    p.add_argument("action", nargs="?", choices=["list", "export", "rm"], default="list")
    p.add_argument("id", nargs="?", help="session ID (a unique prefix is enough)")
    p.add_argument("--all", action="store_true", help="list sessions from every directory")
    p.add_argument("--limit", type=int, default=30)
    p.add_argument("-o", "--output", help="export: write to this file instead of stdout (.html for a web page)")
    p.add_argument("--html", action="store_true", help="export: a self-contained web page instead of Markdown")
    p.add_argument("-y", "--yes", action="store_true", help="rm: do not ask")
    p.set_defaults(func=cmd_sessions)
    p = sub.add_parser("trace", help=t("查看会话中每次模型调用的请求与响应",
                                       "what each model call of a session was sent and got back"))
    p.add_argument("id", nargs="?", help="session ID (a unique prefix; default: the latest session here)")
    p.add_argument("--request", type=int, help="print request N exactly as it was sent (JSON)")
    p.add_argument("--verify", action="store_true", help="rebuild every request and check it against its hash")
    p.add_argument("-o", "--output", help="--request: write to this file instead of stdout")
    p.set_defaults(func=cmd_trace)
    sub.add_parser("skills", help=t("列出当前会话可见的技能",
                                    "list the skills a session here is told about")).set_defaults(func=cmd_skills)
    p = sub.add_parser("mcp", help=t("管理 MCP 服务器（list/add/remove/tools/call）",
                                     "MCP servers: list, add, remove; `tools` and `call` reach one from a command"))
    p.set_defaults(func=cmd_mcp)
    m = p.add_subparsers(dest="action")
    m.add_parser("list", help=t("列出 config.json 中的 MCP 服务", "the servers in config.json"))
    a = m.add_parser("add", help=t("添加服务：`add NAME -- COMMAND [ARGS...]` 或 `add NAME --url URL`",
                                   "add a server: `add NAME -- COMMAND [ARGS...]` or `add NAME --url URL`"))
    a.add_argument("server", metavar="NAME")
    a.add_argument("--url", help="a server reached over HTTP")
    a.add_argument("--header", action="append", default=[], metavar="NAME=VALUE",
                   help="a header for --url; ${VAR} is taken from the environment at each call")
    a.add_argument("--env", action="append", default=[], metavar="NAME=VALUE",
                   help="a variable for the server's process; ${VAR} is taken from the environment at each call")
    a.add_argument("--persistent", action="store_true",
                   help="keep a stdio server running in the background across calls (idle timeout 5 min)")
    a.add_argument("argv", nargs="*", metavar="COMMAND", help="after `--`: the command that starts the server")
    m.add_parser("remove", help=t("移除 MCP 服务", "remove a server")).add_argument("server", metavar="NAME")
    d_mcp = m.add_parser("_daemon", help=argparse.SUPPRESS)
    d_mcp.add_argument("server", metavar="NAME")
    t_mcp = m.add_parser("tools", help=t("查看服务工具列表或单个工具的 schema",
                                         "a server's tools; with a tool's name, its description and input schema"))
    t_mcp.add_argument("server", metavar="NAME")
    t_mcp.add_argument("tool", nargs="?")
    t_mcp.add_argument("--json", action="store_true", help="every tool with its schema, as JSON")
    c = m.add_parser("call",
                     help=t("调用工具：`call NAME TOOL '{\"key\": \"value\"}'`（`-` 从 stdin 读取 JSON）",
                            "call a tool: `call NAME TOOL '{\"key\": \"value\"}'` (`-` reads the JSON from stdin)"))
    c.add_argument("server", metavar="NAME")
    c.add_argument("tool")
    c.add_argument("arguments", nargs="?", default="{}")
    for x in (t_mcp, c):
        x.add_argument("--timeout", type=float, default=120.0, help="seconds to wait for the server (default 120)")
    sub.add_parser("acp", help=t("通过 stdio 启动 ACP v1 代理供编辑器接入",
                                 "ACP v1 agent over stdio for editors and other clients")).set_defaults(func=cmd_acp)
    p = sub.add_parser("web", help=t("启动仅限本机访问的浏览器 Web 工作台",
                                     "the interface in a browser window, served to this machine only"))
    p.add_argument("--port", type=int, default=None, help="port on 127.0.0.1 (default: any free one, or saved in "
                   "persistent mode)")
    p.add_argument("--no-open", action="store_true", help="print the address instead of opening a browser")
    p.add_argument("--background", action="store_true",
                   help="for the desktop app: use the server running in the background, or start one that outlives "
                        "the app, and print its address as one JSON line")
    p.add_argument("--persistent", action="store_true",
                   help="disable idle auto-shutdown and persist port/token with the messaging gateway enabled")
    p.add_argument("--gateway", action="store_true", help="start the multi-platform messaging gateway on the Hub")
    p.add_argument("--daemon", action="store_true", help=argparse.SUPPRESS)   # the background server itself
    p.add_argument("--json", action="store_true", help="print the address as one JSON line and open nothing "
                   "(what the desktop app uses)")
    p.set_defaults(func=cmd_web)
    p = _add_sub("daemon", "管理常驻 Hub + 消息网关守护进程",
                 "manage the persistent Hub + messaging gateway daemon")
    p.add_argument("action", nargs="?", choices=["run", "start", "stop", "status", "restart"], default="status")
    p.add_argument("--port", type=int, default=None,
                   help=t("固定回环端口（默认读取配置或 18790）", "fixed loopback port (default: persisted or 18790)"))
    p.add_argument("--no-gateway", action="store_true",
                   help=t("仅运行常驻 Hub，不启动通道适配器", "run the persistent Hub without starting adapters"))
    p.add_argument("--wait-idle", type=float, default=0.0,
                   help=t("脱离重启前等待守护进程空闲的最大秒数（systemd/launchd 托管重启生效）",
                          "max seconds to wait for daemon idle before detached systemd/launchd restart"))
    p.add_argument("--delay", type=float, default=1.0,
                   help=t("脱离重启触发前的缓冲秒数（默认 1.0）",
                          "grace delay in seconds before detached systemd/launchd restart triggers (default 1.0)"))
    p.add_argument(
        "--label",
        default="",
        help=t(
            "自定义 systemd/launchd 服务名/标签（仅 restart 生效）",
            "custom systemd/launchd service label/unit name (restart only)",
        ),
    )
    p.add_argument("--json", action="store_true", help=t("输出 JSON 格式", "print JSON output"))
    p.set_defaults(func=cmd_daemon)
    p = _add_sub("gateway", "管理消息网关通道、主人配对、密文录入卡与系统服务",
                 "manage messaging gateway channels, owner pairing, and service configs")
    p.set_defaults(func=cmd_gateway)
    g = p.add_subparsers(dest="action")
    for name, zh_h, en_h in (
        ("run", "在前台运行常驻守护进程与网关", "run the persistent daemon + gateway in the foreground"),
        ("start", "在后台启动常驻守护进程与网关", "start the persistent daemon + gateway in the background"),
        ("stop", "停止常驻守护进程与网关", "stop the persistent daemon + gateway"),
        ("restart", "重启常驻守护进程与网关", "restart the persistent daemon + gateway"),
        ("status", "查看网关与守护进程状态", "show gateway and daemon status"),
    ):
        gp = g.add_parser(name, help=t(zh_h, en_h))
        gp.add_argument("--port", type=int, default=None)
        if name == "restart":
            gp.add_argument("--wait-idle", type=float, default=0.0,
                            help=t("脱离重启前等待守护进程空闲的最大秒数",
                                   "max seconds to wait for daemon idle before detached systemd/launchd restart"))
            gp.add_argument("--delay", type=float, default=1.0,
                            help=t("脱离重启触发前的缓冲秒数（默认 1.0）",
                                   "grace delay in seconds before detached systemd/launchd restart triggers "
                                   "(default 1.0)"))
            gp.add_argument(
                "--label",
                default="",
                help=t(
                    "自定义 systemd/launchd 服务名/标签",
                    "custom systemd/launchd service label/unit name",
                ),
            )
        gp.add_argument("--json", action="store_true")
    gp = g.add_parser("pair", help=t("签发一次性配对码", "issue a one-time pairing code"))
    gp.add_argument("--platform", default="any")
    gp.add_argument("--user", dest="user_id", default="")
    gp = g.add_parser("approve", help=t("审批待处理的配对码", "approve a pending pairing code"))
    gp.add_argument("code")
    gp.add_argument("--platform", default="")
    gp.add_argument("--user", dest="user_id", default="")
    gp = g.add_parser("allow", help=t("将主人 user_id 加入指定平台白名单",
                                      "add an owner user_id to a platform allowlist"))
    gp.add_argument("platform")
    gp.add_argument("user_id")
    gp = g.add_parser("revoke", help=t("从平台白名单移除 user_id",
                                       "remove an owner user_id from a platform allowlist"))
    gp.add_argument("platform")
    gp.add_argument("user_id")
    gp = g.add_parser("bind", help=t("将群聊绑定到 canonical 主生命流或指定目录",
                                     "bind a group chat to 'canonical' or a directory path"))
    gp.add_argument("platform")
    gp.add_argument("chat_id")
    gp.add_argument("target")
    gp = g.add_parser("unbind", help=t("移除群聊绑定", "remove a group chat binding"))
    gp.add_argument("platform")
    gp.add_argument("chat_id")
    g.add_parser("channels", help=t("查看脱敏后的 channels.json 配置",
                                    "show redacted channels.json configuration"))
    gp = g.add_parser("add-channel", help=t("非交互配置网关通道（0600）",
                                            "configure a gateway channel non-interactively (0600)"))
    gp.add_argument("platform")
    gp.add_argument("--set", dest="set_kv", action="append", default=[], metavar="KEY=VAL")
    gp.add_argument("--env-ref", dest="env_ref", action="append", default=[], metavar="KEY=ENV")
    gp.add_argument("--secret-stdin", default="", metavar="KEY",
                    help=t("从标准输入读取密钥字段值", "read a secret field value from stdin"))
    gp.add_argument("--disable", action="store_true")
    gp.add_argument("--reload", action="store_true",
                    help=t("热重载运行中的 Hub 网关", "hot-reload running Hub gateway"))
    gp.add_argument("--json", action="store_true")
    gp = g.add_parser("remove-channel", help=t("移除已配置的网关通道", "remove a configured gateway channel"))
    gp.add_argument("platform")
    gp.add_argument("--reload", action="store_true",
                    help=t("热重载运行中的 Hub 网关", "hot-reload running Hub gateway"))
    gp.add_argument("--json", action="store_true")
    gp = g.add_parser("reload", help=t("无需重启热重载运行中的网关适配器",
                                       "hot-reload gateway adapters on the running Hub without restart"))
    gp.add_argument("--json", action="store_true")
    gp = g.add_parser("secret-card", help=t("发送飞书 Card 2.0 密文凭据录入表单",
                                            "send a Feishu password-masked secret-input Card 2.0 form"))
    gp.add_argument(
        "--kind",
        default="provider",
        choices=["provider", "provider-key", "provider_key", "channel", "env", "secret"],
        help=t("密文卡片作用域", "secret card scope"),
    )
    gp.add_argument("--target", default="",
                    help=t("模型配置名、通道平台名或环境变量名",
                           "provider profile name, channel platform, or env var name"))
    gp.add_argument("--chat", default="",
                    help=t("覆盖飞书 chat_id（默认使用已配对主人私聊）",
                           "override Feishu chat_id (defaults to paired owner DM)"))
    gp.add_argument("--note", default="",
                    help=t("卡片内展示的可选用途说明", "optional context note shown inside the card"))
    gp.add_argument("--no-wakeup", action="store_true",
                    help=t("保存后不唤醒主生命流会话", "do not wake the canonical session after save"))
    gp.add_argument("--json", action="store_true")
    gp = g.add_parser(
        "feishu-init",
        help=t(
            "扫码一键创建并授权飞书机器人（自动预配权限/事件/回调并自动配对 Owner）",
            "create & authorize a Feishu bot via QR code (pre-configures scopes/events/callback and pairs Owner)",
        ),
    )
    gp.add_argument(
        "--brand",
        default="feishu",
        choices=["feishu", "lark"],
        help=t("租户区域：feishu（国内）或 lark（国际）", "tenant region: feishu (CN) or lark (global)"),
    )
    gp.add_argument(
        "--name",
        default="Ray",
        help=t("新建机器人预填名称（默认 Ray）", "preset bot name for new app creation (default: Ray)"),
    )
    gp.add_argument(
        "--desc",
        default=None,
        help=t("新建机器人预填描述", "preset bot description for new app creation"),
    )
    gp.add_argument(
        "--app-id",
        default=None,
        help=t("可选：为已有应用通过扫码补齐权限并授权",
               "optional: authorize/upgrade an existing app via QR code"),
    )
    gp.add_argument(
        "--upgrade-scopes",
        action="store_true",
        help=t(
            "增量升级当前已配置飞书应用的权限（自动读取已有 App ID，补齐 CardKit 与卡片回调）",
            "incrementally upgrade scopes on the currently configured Feishu app (CardKit & card callback)",
        ),
    )
    gp.add_argument(
        "--no-qr",
        action="store_true",
        help=t("不在终端渲染二维码，仅打印授权链接", "print verification URL only without terminal QR"),
    )
    gp.add_argument(
        "--no-reload",
        action="store_true",
        help=t("保存后不尝试热重载运行中的网关", "skip hot-reloading the running gateway after save"),
    )
    gp.add_argument(
        "--json",
        action="store_true",
        help=t(
            "以脱敏 JSON 输出结果（二维码与提示写入 stderr）",
            "emit redacted JSON to stdout (QR & progress go to stderr)",
        ),
    )
    gp = g.add_parser("send", help=t("通过本地回环适配器发送测试消息",
                                     "send a message through the local loopback adapter"))
    gp.add_argument("text")
    gp.add_argument("--chat-id", default="local-dm")
    gp.add_argument("--sender-id", default="local-owner")
    gp.add_argument("--group", action="store_true")
    gp.add_argument("--timeout", type=float, default=120.0)
    gp = g.add_parser(
        "service-config",
        help=t(
            "生成或安装 launchd (macOS) / systemd (Linux) / 任务计划 (Windows) 自启服务",
            "render or install launchd (macOS), systemd (Linux), or Task Scheduler (Windows) config",
        ),
    )
    gp.add_argument(
        "--platform",
        default="auto",
        choices=["auto", "macos", "linux", "windows"],
        help=t(
            "目标平台：auto（自动识别）、macos、linux 或 windows",
            "target platform: auto (detect), macos, linux, or windows",
        ),
    )
    gp.add_argument(
        "--scope",
        default="auto",
        choices=["auto", "user", "system"],
        help=t("Linux systemd 作用域：auto（root 用 system，否则 user）、user 或 system",
               "Linux systemd scope: auto (root->system, else user), user, or system"),
    )
    gp.add_argument("--install", action="store_true")
    gp.add_argument("--uninstall", action="store_true")
    gp.add_argument(
        "--no-start",
        action="store_true",
        help=t("仅写入或删除服务文件，不调用 launchctl/systemctl/schtasks",
               "write/remove unit or launcher file without invoking launchctl/systemctl/schtasks"),
    )
    gp.add_argument("--port", type=int, default=None)
    gp.add_argument("--label", default="")
    gp.add_argument("--json", action="store_true")
    p = _add_sub("memory", "检索情景记忆、查看 Git 快照、/veto 回滚与纪元滚动",
                 "search episodic memory, inspect Git snapshots, veto, and roll epochs")
    p.add_argument(
        "--home",
        default=None,
        help=t("覆盖助手家目录路径（默认 $FREEHAND_ASSISTANT_HOME 或 ~/.ray-fh）",
               "override assistant home path (default: $FREEHAND_ASSISTANT_HOME or ~/.ray-fh)"),
    )
    p.set_defaults(func=cmd_memory)
    mem = p.add_subparsers(dest="action")
    mp = mem.add_parser("search", help=t("全文检索归档对话情景", "full-text search over archived conversation episodes"))
    mp.add_argument("query")
    mp.add_argument("--limit", type=int, default=10)
    mp.add_argument("--since", default=None,
                    help=t("仅检索 YYYY-MM-DD 或 ISO 时间戳之后的记录",
                           "filter to episodes since YYYY-MM-DD or ISO timestamp"))
    mp.add_argument("--session", default=None, help=t("按会话 ID 或前缀筛选", "filter by session ID or prefix"))
    mp.add_argument("--json", action="store_true")
    mp = mem.add_parser("recent", help=t("列出最近的归档情景", "list most recent archived episodes"))
    mp.add_argument("--limit", type=int, default=10)
    mp.add_argument("--session", default=None, help=t("按会话 ID 或前缀筛选", "filter by session ID or prefix"))
    mp.add_argument("--json", action="store_true")
    mp = mem.add_parser("show", help=t("查看单条情景的完整记录", "show full lossless record for one episode"))
    mp.add_argument("episode_id", type=int)
    mp.add_argument("--json", action="store_true")
    mp = mem.add_parser("stats", help=t("查看情景记忆、纪元与 Git 快照统计",
                                        "show episodic memory, epoch, and Git snapshot counts"))
    mp.add_argument("--json", action="store_true")
    mp = mem.add_parser("history", help=t("列出助手家目录 Git 快照提交", "list assistant-home Git snapshot commits"))
    mp.add_argument("--limit", type=int, default=20)
    mp.add_argument("--json", action="store_true")
    mp = mem.add_parser("veto", help=t("回滚最近一次助手家目录 Git 快照",
                                       "revert the most recent assistant-home Git snapshot"))
    mp.add_argument("--dry-run", action="store_true")
    mp.add_argument("--json", action="store_true")
    mp = mem.add_parser("rollover", help=t("归档当前纪元并安全滚动对话记录",
                                           "archive current epoch and roll transcript safely"))
    mp.add_argument("--force", action="store_true")
    mp.add_argument("--keep", type=int, default=None,
                    help=t("原样保留的最近完整轮数", "number of recent clean turns to keep verbatim"))
    mp.add_argument("--session", default=None,
                    help=t("目标会话 ID 或前缀（默认主生命流）", "target session ID or prefix (default: canonical)"))
    mp.add_argument("--json", action="store_true")
    p = _add_sub("worker", "创建、查看、引导或取消持久后台 Worker",
                 "spawn, list, inspect, steer, or cancel persistent background workers")
    p.set_defaults(func=cmd_worker)
    wk = p.add_subparsers(dest="action")
    wp = wk.add_parser("spawn", help=t("启动持久后台 Worker 任务", "spawn a persistent background worker task"))
    wp.add_argument("task")
    wp.add_argument("--title", default="")
    wp.add_argument("--cwd", default=None)
    wp.add_argument("--model", default=None)
    wp.add_argument("--provider", default=None, choices=list(providers.PROVIDERS))
    wp.add_argument("--max-turns", type=int, default=None)
    wp.add_argument("--max-cost", type=float, default=None)
    wp.add_argument("--origin-platform", default="")
    wp.add_argument("--origin-chat-id", default="")
    wp.add_argument("--origin-reply-to", default="")
    wp.add_argument("--handback", default=None, choices=["always", "on_error", "never"],
                    help=t("完成后回传前台策略（always|on_error|never，默认 always）",
                           "foreground handback policy on completion (always|on_error|never, default: always)"))
    wp.add_argument("--quiet", action="store_true",
                    help=t("静默完成模式（等价于 --handback on_error，仅失败时回传前台）",
                           "quiet completion mode (alias for --handback on_error; only surface failures)"))
    wp.add_argument("--json", action="store_true")
    wp = wk.add_parser("list", help=t("列出后台 Worker", "list background workers"))
    wp.add_argument("--status", default="all", choices=["all", "active", "done"])
    wp.add_argument("--limit", type=int, default=20)
    wp.add_argument("--json", action="store_true")
    wp = wk.add_parser("status", help=t("查看单个 Worker 状态", "show status for one background worker"))
    wp.add_argument("id")
    wp.add_argument("--json", action="store_true")
    wp = wk.add_parser("result", help=t("查看 Worker 结果与可选对话尾部",
                                        "show result (and optional transcript tail) for one worker"))
    wp.add_argument("id")
    wp.add_argument("--full", action="store_true")
    wp.add_argument("--json", action="store_true")
    wp = wk.add_parser("send", help=t("向运行中 Worker 引导指令或唤醒已完成 Worker",
                                      "steer a running worker or resume a finished worker"))
    wp.add_argument("id")
    wp.add_argument("message")
    wp.add_argument("--json", action="store_true")
    wp = wk.add_parser("cancel", help=t("取消排队或运行中的后台 Worker",
                                        "cancel a queued or running background worker"))
    wp.add_argument("id")
    wp.add_argument("--json", action="store_true")
    p = _add_sub("notify", "向已配对的主人私聊发送主动通知",
                 "send a proactive notification to the owner's paired DM(s)")
    p.add_argument("message")
    p.add_argument("--channel", default="",
                   help=t("auto（默认故障转移）、all（广播）或指定平台名",
                          "auto (default fallback), all (broadcast), or a platform name"))
    p.add_argument("--platform", default="")
    p.add_argument("--chat", default="")
    p.add_argument("--subject", default="", help=t("可选邮件主题", "optional email subject"))
    p.add_argument("--reply-to", default="",
                   help=t("可选回复的目标消息 ID（如飞书 om_...）",
                          "optional message ID to reply to (e.g. Feishu om_...)"))
    p.add_argument("--in-thread", action="store_true",
                   help=t("配合 --reply-to 在飞书话题内回复",
                          "reply inside the Feishu topic thread when used with --reply-to"))
    p.add_argument("--as-text", action="store_true",
                   help=t("强制按标准纯文本消息发送（跳过飞书富文本卡片自动升级，便于机器人互 @）",
                          "send as a standard plain text message (bypasses Feishu Card upgrade for bot @mentions)"))
    p.add_argument("--at", action="append", default=[],
                   help=t("飞书 @提及 目标（open_id 或 open_id:显示名，可重复或逗号分隔；自动走纯文本并启用防自 @ 护栏）",
                          "Feishu @mention target (open_id or open_id:Name; repeatable/comma-separated; implies text & self-mention guard)"))
    p.add_argument("--allow-self-at", action="store_true",
                   help=t("显式允许 @机器人自身 open_id（默认阻止以防死循环）",
                          "explicitly allow mentioning the bot's own open_id (blocked by default to prevent loops)"))
    p.add_argument("--mention", action="store_true",
                   help=t("作为单面“顺口提”记入 assistant.json，而非立即推送",
                          "queue as a single-surface '顺口提' note in assistant.json instead of pushing"))
    p.add_argument("--source", default="notify", help=t("使用 --mention 时的来源标签", "source label when using --mention"))
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_notify)
    p = _add_sub("home", "初始化、导出、导入或体检便携助手家目录",
                 "init, export, import, or health-check the portable assistant home")
    p.set_defaults(func=cmd_home)
    hm = p.add_subparsers(dest="action")
    hmp = hm.add_parser("init", help=t("初始化 ~/.ray-fh 文件、目录与本地 Git 仓库",
                                       "initialize ~/.ray-fh files, directories, and local Git repo"))
    hmp.add_argument("--home", default=None)
    hmp.add_argument("--json", action="store_true")
    hmp = hm.add_parser("export", help=t("导出知识、技能、bin 与热备 SQLite（不含密钥）",
                                         "export knowledge, skills, bin, and hot SQLite backups (no secrets)"))
    hmp.add_argument("dest")
    hmp.add_argument("--home", default=None)
    hmp.add_argument("--json", action="store_true")
    hmp = hm.add_parser("import", help=t("校验 SHA-256 清单并恢复导出的家目录备份包",
                                         "verify SHA-256 manifest and restore an exported home bundle"))
    hmp.add_argument("src")
    hmp.add_argument("--home", default=None)
    hmp.add_argument("--force", action="store_true")
    hmp.add_argument("--json", action="store_true")
    hmp = hm.add_parser("doctor", help=t("只读检查助手家目录完整性与文件权限",
                                         "read-only integrity and permission check on assistant home"))
    hmp.add_argument("--home", default=None)
    hmp.add_argument("--json", action="store_true")
    p = _add_sub("teach", "导出或导入带来源校验和的技能与主题包",
                 "export or import provenance-tracked skills and topics bundles")
    p.set_defaults(func=cmd_teach)
    tc = p.add_subparsers(dest="action")
    tcp = tc.add_parser("export", help=t("导出所选技能或主题（含来源校验和）",
                                         "export selected skills and/or topics with provenance checksums"))
    tcp.add_argument("dest")
    tcp.add_argument("--skills", default="")
    tcp.add_argument("--topics", default="")
    tcp.add_argument("--source", default="")
    tcp.add_argument("--home", default=None)
    tcp.add_argument("--json", action="store_true")
    tcp = tc.add_parser("import", help=t("校验并可选应用 teach 分享包",
                                         "validate and optionally import a teach bundle"))
    tcp.add_argument("src")
    tcp.add_argument("--apply", action="store_true")
    tcp.add_argument("--home", default=None)
    tcp.add_argument("--json", action="store_true")
    p = _add_sub("learning", "只读成长分报告（基于现有数据库与 Git 历史）",
                 "read-only growth scorecard over existing DBs and Git history")
    p.add_argument("--days", type=int, default=30)
    p.add_argument("--home", default=None)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_learning)
    p = _add_sub("proactive", "管理待提及事项（顺口提）与静默冷却",
                 "manage pending mentions ('顺口提') and quiet cooldown")
    p.set_defaults(func=cmd_proactive)
    pr = p.add_subparsers(dest="action")
    prp = pr.add_parser("mention", help=t("将一行便签加入队列，在下一轮有效对话中提及一次",
                                          "queue a 1-line note surfaced once on the next substantive turn"))
    prp.add_argument("note")
    prp.add_argument("--source", default="manual")
    prp.add_argument("--home", default=None)
    prp.add_argument("--json", action="store_true")
    prp = pr.add_parser("list", help=t("列出主动偏好与待提及事项",
                                       "list proactive preferences and pending mentions"))
    prp.add_argument("--home", default=None)
    prp.add_argument("--json", action="store_true")
    prp = pr.add_parser("quiet", help=t("开启 N 小时静默模式（0 表示关闭）",
                                        "enable quiet mode for N hours (0 clears quiet mode)"))
    prp.add_argument("hours", nargs="?", type=float, default=24.0)
    prp.add_argument("--home", default=None)
    prp.add_argument("--json", action="store_true")
    p = _add_sub("provider", "探测、配置、测试与热切换模型/订阅配置",
                 "discover, configure, test, and hot-switch model/subscription profiles")
    p.set_defaults(func=cmd_provider)
    pv = p.add_subparsers(dest="action")
    pvp = pv.add_parser("detect", help=t("只读探测本机认证、编程 CLI、环境变量与代理",
                                         "read-only discovery of local auth, coding-tool CLIs, env vars, and proxies"))
    pvp.add_argument("--no-probe", action="store_true")
    pvp.add_argument("--json", action="store_true")
    pvp = pv.add_parser("list", help=t("列出已配置的模型配置（脱敏）", "list configured provider profiles (redacted)"))
    pvp.add_argument("--json", action="store_true")
    pvp = pv.add_parser("add", help=t("添加或更新命名模型配置（0600）",
                                      "add or update a named provider profile (0600)"))
    pvp.add_argument("name")
    pvp.add_argument("--preset", default="")
    pvp.add_argument("--protocol", default="", choices=["", *providers.PROVIDERS])
    pvp.add_argument("--base-url", default="")
    pvp.add_argument("--model", default="")
    pvp.add_argument("--models", default="", help=t("逗号分隔的模型列表", "comma-separated model list"))
    pvp.add_argument("--api-key-env", default="")
    pvp.add_argument("--api-key-stdin", action="store_true",
                     help=t("从标准输入读取 API Key（禁止 argv）", "read API key from stdin (never argv)"))
    pvp.add_argument("--auth", default="")
    pvp.add_argument("--effort", default="")
    pvp.add_argument("--engine", default="", choices=["", "parked-mcp", "replay"])
    pvp.add_argument("--use", action="store_true",
                     help=t("保存后立即启用并热切换当前会话", "activate and hot-switch live session"))
    pvp.add_argument("--json", action="store_true")
    pvp = pv.add_parser("test", help=t("测试指定模型配置连通性", "test connectivity for a provider profile"))
    pvp.add_argument("name")
    pvp.add_argument("--model", default=None)
    pvp.add_argument("--timeout", type=float, default=15.0)
    pvp.add_argument("--json", action="store_true")
    pvp = pv.add_parser("use", help=t("启用模型配置并热切换当前主生命流会话",
                                      "activate a provider profile and hot-switch live canonical session"))
    pvp.add_argument("name")
    pvp.add_argument("--model", default=None)
    pvp.add_argument("--effort", default=None)
    pvp.add_argument("--engine", default=None, choices=["", "parked-mcp", "replay"])
    pvp.add_argument("--json", action="store_true")
    pvp = pv.add_parser("remove", help=t("移除指定模型配置", "remove a configured provider profile"))
    pvp.add_argument("name")
    pvp.add_argument("--json", action="store_true")
    pvp = pv.add_parser("fallback", help=t("查看或配置有序自动降级备用模型链",
                                           "inspect or configure ordered automatic fallback profiles"))
    pvp.add_argument("--json", action="store_true")
    fb_sub = pvp.add_subparsers(dest="fb_action")
    fb_ls = fb_sub.add_parser("list", help=t("列出备用降级链与当前降级状态",
                                             "list configured fallback chain and active degraded state"))
    fb_ls.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    fb_set = fb_sub.add_parser("set", help=t("设置有序备用降级模型链", "set ordered fallback profile chain"))
    fb_set.add_argument("profiles", nargs="+")
    fb_set.add_argument("--cooldown", type=float, default=None,
                        help=t("主模型降级冷却时间（秒）", "degraded primary cooldown in seconds"))
    fb_set.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    fb_clr = fb_sub.add_parser("clear", help=t("清空备用降级模型链", "clear fallback model chain"))
    fb_clr.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    p = _add_sub("auth", "管理订阅 CLI 与 API Key 交互式认证",
                 "manage interactive subscription CLI and API-key authentication")
    p.set_defaults(func=cmd_auth)
    au = p.add_subparsers(dest="action")
    aup = au.add_parser("status", help=t("查看各订阅 CLI 与 API 服务登录状态（脱敏）",
                                         "show redacted login status across subscription CLIs and API providers"))
    aup.add_argument("provider", nargs="?", default=None)
    aup.add_argument("--json", action="store_true")
    aup = au.add_parser("login", help=t("执行官方交互登录并绑定模型配置",
                                        "run official interactive login and bind the provider profile"))
    aup.add_argument("provider")
    aup.add_argument("--no-browser", action="store_true")
    aup.add_argument("--force", action="store_true")
    aup.add_argument("--model", default="")
    aup.add_argument("--effort", default="")
    aup.add_argument("--engine", default="", choices=["", "parked-mcp", "replay"])
    aup.add_argument("--profile", default="")
    aup.add_argument("--no-activate", action="store_true")
    aup.add_argument("--json", action="store_true")
    aup = au.add_parser("logout", help=t("登出订阅 CLI 或移除已保存的 API Key 配置",
                                         "sign out from a subscription CLI or remove a stored API-key profile"))
    aup.add_argument("provider")
    aup.add_argument("-y", "--yes", action="store_true")
    aup.add_argument("--json", action="store_true")
    p = _add_sub("model", "交互式模型与订阅引擎选择器（Hermes 风格）",
                 "interactive model and subscription engine picker (Hermes-style)")
    p.add_argument("--provider", default="")
    p.add_argument("--protocol", default="", choices=["", *providers.PROVIDERS],
                   help=t("自定义或覆盖接口协议（openai-chat / openai-responses / anthropic）",
                          "protocol for custom or overridden endpoints (openai-chat / openai-responses / anthropic)"))
    p.add_argument("--api-base", "--base-url", dest="api_base", default="",
                   help=t("自定义第三方 API Base URL（如 https://api.example.com/v1）",
                          "custom third-party API Base URL (e.g. https://api.example.com/v1)"))
    p.add_argument("--api-key-env", default="",
                   help=t("引用存放 API Key 的环境变量名（如 MY_API_KEY）",
                          "environment variable name holding the API key (e.g. MY_API_KEY)"))
    p.add_argument("--model", default="")
    p.add_argument("--effort", default="")
    p.add_argument("--engine", default="", choices=["", "parked-mcp", "replay"])
    p.add_argument("--profile", default="")
    p.add_argument("--refresh", action="store_true",
                   help=t("跳过模型目录缓存强制刷新", "bypass model catalog TTL cache"))
    p.add_argument("--list", action="store_true",
                   help=t("非交互列出可用服务商与登录状态", "list providers and auth status non-interactively"))
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_model)
    p = _add_sub("setup", "交互式初始化向导（家目录、模型、通道、主动心跳与常驻服务）",
                 "interactive setup wizard for home, model, channels, living loop, and daemon")
    p.add_argument("section", nargs="?", default=None, choices=["model", "channels", "daemon"])
    p.add_argument("--from-backup", default=None,
                   help=t("向导开始前先恢复导出的助手家目录 .tar.gz 备份包",
                          "restore an exported assistant-home .tar.gz before setup"))
    p.add_argument("--force", action="store_true",
                   help=t("允许 --from-backup 覆盖非空目录", "allow --from-backup to overwrite a non-empty home"))
    p.set_defaults(func=cmd_setup)
    p = _add_sub("cron", "管理定时任务、事件触发器、预过滤脚本与每日自主预算",
                 "manage persistent schedules, triggers, pre-filters, and autonomous budget")
    p.set_defaults(func=cmd_cron)
    cr = p.add_subparsers(dest="action")
    cp = cr.add_parser("add", help=t("创建 cron、heartbeat、一次性、webhook 或文件监听任务",
                                     "create a cron, heartbeat, one-shot, webhook, or file-watch schedule"))
    cp.add_argument("--name", required=True)
    trig = cp.add_mutually_exclusive_group(required=True)
    trig.add_argument("--cron", help=t("5 段 cron 表达式或 @hourly/@daily/@weekly/@monthly",
                                       "5-field cron expression or @hourly/@daily/@weekly/@monthly"))
    trig.add_argument("--every", type=float, help=t("心跳间隔秒数", "heartbeat interval in seconds"))
    trig.add_argument("--at", help=t("一次性 ISO-8601 时间戳或 Unix 秒数",
                                     "one-shot ISO-8601 timestamp or unix seconds"))
    trig.add_argument("--webhook", action="store_true",
                      help=t("带鉴权的 HTTP webhook 触发器", "authenticated HTTP webhook trigger"))
    trig.add_argument("--watch", help=t("监听变更的文件、目录或 glob 路径",
                                        "file, directory, or glob path to watch for changes"))
    cp.add_argument("--watch-interval", type=float, default=None,
                    help=t("文件监听轮询间隔秒数", "file-watch poll interval in seconds"))
    cp.add_argument("--prompt", default="")
    cp.add_argument("--check-cmd", default="",
                    help=t("调用 LLM 前先执行的零成本 Shell 预过滤命令",
                           "deterministic shell pre-filter run before invoking LLM"))
    cp.add_argument("--require-output", action="store_true",
                    help=t("check_cmd 标准输出为空时跳过", "skip if check_cmd stdout is empty"))
    cp.add_argument("--check-timeout", type=float, default=30.0)
    cp.add_argument("--target", default="worker", choices=["worker", "foreground", "notify"])
    cp.add_argument("--handback", default=None, choices=["always", "on_error", "never"],
                    help=t("worker 完成后回传前台策略（always|on_error|never，默认 always）",
                           "worker completion handback policy (always|on_error|never, default: always)"))
    cp.add_argument("--quiet", action="store_true",
                    help=t("静默完成模式（等价于 --handback on_error，仅失败时回传前台）",
                           "quiet completion mode (alias for --handback on_error; only surface failures)"))
    cp.add_argument("--cwd", default=None)
    cp.add_argument("--model", default=None)
    cp.add_argument("--provider", default=None, choices=list(providers.PROVIDERS))
    cp.add_argument("--max-turns", type=int, default=None)
    cp.add_argument("--max-cost", type=float, default=None)
    cp.add_argument("--notify-platform", default="")
    cp.add_argument("--notify-chat", default="")
    cp.add_argument("--paused", action="store_true")
    cp.add_argument("--json", action="store_true")
    cp = cr.add_parser("list", help=t("列出定时任务", "list schedules"))
    cp.add_argument("--json", action="store_true")
    cp = cr.add_parser("show", help=t("查看单个定时任务与最近运行记录",
                                      "show one schedule and recent run history"))
    cp.add_argument("id")
    cp.add_argument("--runs", type=int, default=10)
    cp.add_argument("--include-secret", action="store_true")
    cp.add_argument("--json", action="store_true")
    for act, zh_h, en_h in (
        ("enable", "启用定时任务", "enable a schedule"),
        ("disable", "暂停定时任务", "pause a schedule"),
        ("delete", "删除定时任务", "delete a schedule"),
    ):
        cp = cr.add_parser(act, help=t(zh_h, en_h))
        cp.add_argument("id")
        cp.add_argument("--json", action="store_true")
    cp = cr.add_parser("handback", help=t("设置 worker 定时任务的完成回传策略",
                                          "update completion handback policy for a worker schedule"))
    cp.add_argument("id")
    cp.add_argument("mode", choices=["always", "on_error", "never"])
    cp.add_argument("--json", action="store_true")
    cp = cr.add_parser("run", help=t("立即触发一个定时任务", "trigger a schedule immediately"))
    cp.add_argument("id")
    cp.add_argument("--force", action="store_true",
                    help=t("跳过 check_cmd 预过滤直接执行", "bypass check_cmd pre-filter"))
    cp.add_argument("--wait", action="store_true")
    cp.add_argument("--timeout", type=float, default=120.0)
    cp.add_argument("--json", action="store_true")
    cp = cr.add_parser("budget", help=t("查看或调整每日自主预算使用量与上限",
                                        "show or update daily autonomous budget usage and limits"))
    cp.add_argument("--unlimited", action="store_true",
                    help=t("关闭全部每日自主预算上限", "disable all daily autonomous budget caps"))
    cp.add_argument("--reset-defaults", action="store_true",
                    help=t("恢复默认每日自主预算上限", "restore default daily autonomous budget caps"))
    cp.add_argument("--set-turns", default=None, metavar="N|unlimited",
                    help=t("设置每日最大轮次或无限制", "set daily max turns or unlimited"))
    cp.add_argument("--set-runs", default=None, metavar="N|unlimited",
                    help=t("设置每日最大运行次数或无限制", "set daily max runs or unlimited"))
    cp.add_argument("--set-cost", default=None, metavar="X|unlimited",
                    help=t("设置每日最大费用（USD）或无限制", "set daily max USD cost or unlimited"))
    cp.add_argument("--json", action="store_true")
    cp = cr.add_parser("install-reflection", help=t("安装默认暂停的每日与每周反思任务",
                                                    "create paused-by-default daily and weekly reflection schedules"))
    cp.add_argument("--json", action="store_true")
    cp = cr.add_parser("install-living", help=t("安装闲时探索心跳与每日反思预设",
                                                "install idle-explore heartbeat and daily-reflection presets"))
    cp.add_argument("--enable", action="store_true",
                    help=t("立即启用两个预设（默认暂停）", "enable both presets immediately (default: paused)"))
    cp.add_argument("--json", action="store_true")
    cr.add_parser("_check-idle-explore", help=argparse.SUPPRESS)
    p = _add_sub("ideas", "管理轻量灵感池（~/.ray-fh/ideas.sqlite）",
                 "manage lightweight idea pool (~/.ray-fh/ideas.sqlite)")
    p.add_argument("--home", default=None, help=t("覆盖助手家目录路径", "override assistant home path"))
    p.set_defaults(func=cmd_ideas)
    id_sub = p.add_subparsers(dest="action")
    ip = id_sub.add_parser("add", help=t("添加一条新灵感", "add a new idea"))
    ip.add_argument("title")
    ip.add_argument("--body", default="")
    ip.add_argument("--tags", default="")
    ip.add_argument("--priority", type=int, default=3)
    ip.add_argument("--status", default="open", choices=["open", "exploring", "done", "dismissed"])
    ip.add_argument("--source", default="manual")
    ip.add_argument("--json", action="store_true")
    ip = id_sub.add_parser("list", help=t("列出灵感", "list ideas"))
    ip.add_argument("--status", default="all", choices=["all", "active", "open", "exploring", "done", "dismissed"])
    ip.add_argument("--tag", default="")
    ip.add_argument("--limit", type=int, default=50)
    ip.add_argument("--json", action="store_true")
    ip = id_sub.add_parser("show", help=t("查看单条灵感", "show one idea"))
    ip.add_argument("id")
    ip.add_argument("--json", action="store_true")
    ip = id_sub.add_parser("update", help=t("更新灵感内容或状态", "update an idea"))
    ip.add_argument("id")
    ip.add_argument("--title", default=None)
    ip.add_argument("--body", default=None)
    ip.add_argument("--tags", default=None)
    ip.add_argument("--priority", type=int, default=None)
    ip.add_argument("--status", default=None, choices=["open", "exploring", "done", "dismissed"])
    ip.add_argument("--json", action="store_true")
    for act, zh_h, en_h in (
        ("done", "标记灵感为已完成", "mark an idea done"),
        ("dismiss", "忽略一条灵感", "dismiss an idea"),
    ):
        ip = id_sub.add_parser(act, help=t(zh_h, en_h))
        ip.add_argument("id")
        ip.add_argument("--json", action="store_true")
    p = _add_sub("reflect", "执行或预览 light/daily/weekly 反思",
                 "run or preview light, daily, or weekly reflection")
    p.add_argument("--tier", required=True, choices=["light", "daily", "weekly"])
    p.add_argument("--model", default=None)
    p.add_argument("--provider", default=None, choices=list(providers.PROVIDERS))
    p.add_argument("--max-turns", type=int, default=None)
    p.add_argument("--max-cost", type=float, default=None)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--force", action="store_true")
    p.add_argument("--home", default=None, help=t("覆盖助手家目录路径", "override assistant home path"))
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_reflect)
    p = _add_sub("rsi", "Level 3 代码级自进化实验、看门狗与 /veto-code",
                 "Level 3 code-level self-improvement experiments, Watchdog, and /veto-code")
    p.set_defaults(func=cmd_rsi)
    rp = p.add_subparsers(dest="action")
    ra = rp.add_parser("run", help=t("在隔离 git worktree 中启动 RSI 实验",
                                     "run an isolated RSI experiment in a git worktree"))
    ra.add_argument("hypothesis")
    ra.add_argument("--repo", default=None)
    ra.add_argument("--mode", default=None, choices=["auto", "confirm"])
    ra.add_argument("--source", default="manual")
    ra.add_argument("--eval-cmd", default="")
    ra.add_argument("--model", default=None)
    ra.add_argument("--provider", default=None, choices=list(providers.PROVIDERS))
    ra.add_argument("--max-turns", type=int, default=None)
    ra.add_argument("--max-cost", type=float, default=None)
    ra.add_argument("--allow-protected", action="store_true")
    ra.add_argument("--no-restart", action="store_true")
    ra.add_argument("--wait", action="store_true")
    ra.add_argument("--timeout", type=float, default=300.0)
    ra.add_argument("--json", action="store_true")
    ra = rp.add_parser("list", help=t("列出 RSI 实验", "list RSI experiments"))
    ra.add_argument("--status", default="all")
    ra.add_argument("--limit", type=int, default=30)
    ra.add_argument("--json", action="store_true")
    ra = rp.add_parser("show", help=t("查看单个 RSI 实验详情", "show details for one RSI experiment"))
    ra.add_argument("id")
    ra.add_argument("--json", action="store_true")
    ra = rp.add_parser("verify", help=t("在 worktree 中重跑不变量与客观验证",
                                        "re-run invariant and objective verification checks on a worktree"))
    ra.add_argument("id")
    ra.add_argument("--eval-cmd", default="")
    ra.add_argument("--allow-protected", action="store_true")
    ra.add_argument("--json", action="store_true")
    ra = rp.add_parser("promote", help=t("通过外部 Watchdog 发布已验证的 RSI 实验",
                                         "promote a verified RSI experiment via external Watchdog"))
    ra.add_argument("id")
    ra.add_argument("--no-restart", action="store_true")
    ra.add_argument("--health-cmd", default="")
    ra.add_argument("--timeout", type=float, default=30.0)
    ra.add_argument("--json", action="store_true")
    ra = rp.add_parser("reject", help=t("拒绝 RSI 实验并清理 worktree",
                                        "reject an RSI experiment and remove its worktree"))
    ra.add_argument("id")
    ra.add_argument("--reason", default="")
    ra.add_argument("--json", action="store_true")
    ra = rp.add_parser("veto", help=t("回滚最近一次已发布的 RSI 代码提交（/veto-code）",
                                      "revert the latest promoted RSI code commit (/veto-code)"))
    ra.add_argument("--repo", default=None)
    ra.add_argument("--dry-run", action="store_true")
    ra.add_argument("--no-restart", action="store_true")
    ra.add_argument("--timeout", type=float, default=30.0)
    ra.add_argument("--json", action="store_true")
    ra = rp.add_parser("status", help=t("查看 RSI 模式、实验计数与看门狗状态",
                                        "show RSI mode, counts, and watchdog state"))
    ra.add_argument("--json", action="store_true")
    p = sub.add_parser("stats", help=t("统计 Token 用量（含本地 Codex / Claude Code 日志）",
                                       "token use: Freehand, and Codex and Claude Code from their local logs"))
    p.add_argument("--days", type=float, default=7, help="period in days (default 7)")
    p.add_argument("--by-model", action="store_true", help="one row per tool and model")
    p.set_defaults(func=cmd_stats)
    p = _add_sub("doctor", "综合体检：运行环境、家目录、认证、守护进程与网关",
                 "combined health check: environment, home, auth, daemon, and gateway")
    p.add_argument("--home", default=None)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_doctor)
    p = sub.add_parser("gc", help=t("清理 ~/.freehand 下过期回收站、孤儿 trace 与快照",
                                    "reclaim disk space under ~/.freehand (old trash, orphan traces, snapshots)"))
    p.add_argument("--days", type=float, default=30,
                   help="clean trash and outputs older than this many days (default 30)")
    p.add_argument("--dry-run", action="store_true", help="show what would be removed without deleting anything")
    p.set_defaults(func=cmd_gc)
    p = sub.add_parser(
        "update",
        help=t(
            "使用原安装工具（uv/pipx/pip）升级；Linux systemd 托管服务自动走独立单元原子升级",
            "upgrade Freehand with the tool that installed it (systemd-safe transient unit on Linux)",
        ),
    )
    p.add_argument(
        "--delay",
        type=float,
        default=None,
        help=t(
            "停服前延迟秒数（默认：同 cgroup 内为 3.0，cgroup 外为 0.0）",
            "seconds to wait before stopping services (default: 3.0 inside service cgroup, 0.0 outside)",
        ),
    )
    p.add_argument(
        "--no-wait",
        action="store_true",
        help=t(
            "调度独立升级单元后立即返回（同 cgroup 内始终非阻塞）",
            "return immediately after scheduling the transient update unit (always non-blocking in-cgroup)",
        ),
    )
    p.set_defaults(func=cmd_update)
    p = sub.add_parser("check", help=t("通过一次极简运行验证服务商或登录态连通性",
                                       "live check of a provider or sign-in with a tiny agent run"))
    p.add_argument("service", nargs="?", choices=[*KEY_SERVICES], help="service preset (e.g. gemini, deepseek)")
    p.add_argument("--provider", default=argparse.SUPPRESS, choices=list(providers.PROVIDERS))
    p.add_argument("--api-base", default=argparse.SUPPRESS, help="API base URL")
    p.add_argument("--api-key-env", default=argparse.SUPPRESS, help="environment variable holding the API key")
    p.add_argument("--model", help=f"model slug (default: preset model, or {CHECK_MODEL} on ChatGPT)")
    p.add_argument("--effort", default="low", choices=["low", "medium", "high"], help="reasoning effort (default low)")
    p.set_defaults(func=cmd_check)
    commands = set(sub.choices)
    rest, first = first_message(sys.argv[1:] if argv is None else list(argv), commands)
    args = parse(parser, rest)
    args.first = first
    if first is not None and args.task is not None:
        parser.error(f"give the task once: after -p, or as {first!r} without -p")
    from freehand import session
    try:
        if args.command != "web":  # The browser's recovery panel must open even with a broken config.
            session.read_settings()
    except session.SettingsError as exc:             # going on would mean the defaults, and writing over the file
        print(exc, file=sys.stderr)
        return 2
    if sys.platform == "win32":
        utf8_when_redirected()
        problem = windows_problem(args.command)
        if problem:
            print(problem, file=sys.stderr)
            return 2
    if args.command:
        return int(args.func(args))
    if args.attach is not None:
        from freehand import attach
        return attach.run(args.attach, task=args.task if args.task is not None else args.first, as_json=args.json)
    cwd = Path.cwd()
    overrides = {k: v for k, v in (("model", args.session_model), ("reasoning_effort", args.session_effort),
                                    ("provider", args.provider), ("api_base", args.api_base),
                                    ("api_key_env", args.api_key_env)) if v}
    env_cfg = session.env_overrides()
    saved_cfg = session.load_settings()
    if args.provider == "openai-chat" and not (
        (args.api_base or env_cfg.get("api_base") or saved_cfg.get("api_base"))
        and (args.session_model or env_cfg.get("model") or saved_cfg.get("model"))
    ):
        print("--provider openai-chat needs --api-base and --model (for example --api-base https://openrouter.ai/api/v1 "
              "--model <model id> --api-key-env OPENROUTER_API_KEY).", file=sys.stderr)
        return 2
    if args.session_effort and not (args.cont or args.resume is not None):
        probe = session.new_config(cwd, interactive=False,
                                   overrides={k: v for k, v in overrides.items() if k != "reasoning_effort"})
        offered = session.model_efforts(probe)
        if args.session_effort not in offered:
            print(f"{probe.get('model')} takes the reasoning effort {', '.join(offered)}." if offered else
                  f"The reasoning effort of {probe.get('model')} cannot be set.", file=sys.stderr)
            return 2
    if args.task is not None:
        return run_print(args.task, cwd, overrides, args.json, cont=args.cont, resume=args.resume)
    return run_interactive(cwd, args, overrides)

if __name__ == "__main__":
    sys.exit(main())
