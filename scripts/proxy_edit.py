"""Adds the /markets/ proxy to an existing web server config, inside the HTTPS site for a domain.

usage: proxy_edit.py nginx|caddy|apache FILE DOMAIN   (exit 0 = changed or already there)
"""
from __future__ import annotations

import re
import sys

MARK = "nexusmarkets"


def block_end(text: str, open_brace: int) -> int:
    depth = 0
    for i in range(open_brace, len(text)):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                return i
    return -1


def nginx(text: str, domain: str, any_listen: bool = False) -> str | None:
    for m in re.finditer(r"\bserver\s*\{", text):
        start = m.end() - 1
        end = block_end(text, start)
        block = text[start:end]
        if not any_listen and not re.search(r"listen\s+[^;]*443", block):
            continue
        sn = re.search(r"server_name[^;]*\b" + re.escape(domain) + r"\b[^;]*;", block)
        if not sn:
            continue
        at = start + sn.end()
        return text[:at] + "\n    include snippets/nexusmarkets.conf; # " + MARK + text[at:]
    return None


def caddy(text: str, domain: str) -> str | None:
    m = re.search(r"^[^\n#{]*\b" + re.escape(domain) + r"\b[^\n{]*\{", text, re.M)
    if not m:
        return None
    at = m.end()
    return text[:at] + "\n\thandle_path /markets/* { # " + MARK + "\n\t\treverse_proxy 127.0.0.1:8787\n\t}" + text[at:]


def apache(text: str, domain: str) -> str | None:
    for m in re.finditer(r"<VirtualHost[^>]*:443[^>]*>(.*?)</VirtualHost>", text, re.S):
        if not re.search(r"ServerName\s+" + re.escape(domain) + r"\b", m.group(1)):
            continue
        at = m.start(1)
        add = ("\n    # " + MARK + "\n    ProxyPreserveHost On\n    ProxyPass /markets/ http://127.0.0.1:8787/\n"
               "    ProxyPassReverse /markets/ http://127.0.0.1:8787/")
        return text[:at] + add + text[at:]
    return None


def main() -> int:
    kind, path, domain = sys.argv[1:4]
    text = open(path).read()
    if MARK in text:
        return 0
    if kind == "nginx-any":  # no HTTPS block (e.g. HTTPS handled by Cloudflare in front): use the plain one
        new = nginx(text, domain, any_listen=True)
    else:
        new = {"nginx": nginx, "caddy": caddy, "apache": apache}[kind](text, domain)
    if new is None:
        print(f"No HTTPS site for {domain} found in {path}", file=sys.stderr)
        return 1
    open(path, "w").write(new)
    return 0


if __name__ == "__main__":
    sys.exit(main())
