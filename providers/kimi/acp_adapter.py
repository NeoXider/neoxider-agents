"""Read one UTF-8 prompt from stdin and exchange it with Kimi ACP over stdio.

Kimi 0.34 print mode requires prompt argv. ACP preserves exact bytes and avoids
Windows' command-line limit without a prompt-bearing process command line.
The protocol client is shared with the other ACP engines (neoxider_agents.acp).
"""
import argparse
import sys
from neoxider_agents.acp import run
from neoxider_agents.providers import ROOT, executable


def kimi_server(model="", chat_only=False):
    args = executable("kimi")
    if model:
        args += ["-m", model]
    if chat_only:
        args += ["--agent-file", str(ROOT / "providers/kimi/chat-only-agent.md")]
    else:
        args += ["--auto"]
    return args + ["acp"]


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--cwd", required=True)
    parser.add_argument("--model", default="")
    parser.add_argument("--session", default="")
    parser.add_argument("--chat-only", action="store_true")
    options = parser.parse_args(argv)
    prompt = sys.stdin.buffer.read().decode("utf-8-sig")
    return run(kimi_server(options.model, options.chat_only), options.cwd, prompt,
               options.session, options.chat_only, "kimi")


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
