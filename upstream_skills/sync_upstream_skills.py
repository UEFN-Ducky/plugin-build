#!/usr/bin/env python3
"""Copy skill packs from other GitHub repos into a plugin's skills/<pack>/ (its upstream-skills.json).

Generic for every Ducky desktop plugin with a skills/ folder and a plugin.json. Each source
becomes its own pack, COPIED into the plugin repo at a recorded commit (UPSTREAM.json), so the
plugin always keeps a version even if the upstream changes or disappears. SKILL.md keeps the
upstream text under our header keys; every page under the source's pages folder becomes a flat
references/<folder>_<name>.md subskill, and path mentions become subskill ids. Only Markdown and
a LICENSE file are ever read from the upstream tarball.

Every new version passes a security gate before it touches the plugin (skills are read by
agents that can run tools, so this is a supply-chain boundary):
  blocked  -> the pack is NOT updated and the run fails: hidden / bidi / tag / variation-selector
              / odd-space characters, mixed-script (homoglyph) words, HTML comments and active
              tags, script/data URIs, markdown images, encoded blobs, prompt-injection phrasing,
              private keys, oversized / non-UTF-8 / oddly named files, a pack that shrank by half.
  flags    -> listed in the pull request for review (only ones new since the last pull): shell
              commands, agent tool names, links to hosts not allowed, secret-like words.
The upstream text is never executed.

    python sync_upstream_skills.py --root <plugin>                 # every source
    python sync_upstream_skills.py --root <plugin> --pack <id> --force
"""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import shutil
import sys
import tarfile
import tempfile
import unicodedata
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

API = "https://api.github.com"
# A relative .md path in prose or a link: language/failure.md, ../apis/input.md, gotchas.md.
MD_PATH = re.compile(r"(?<![\w/.:-])((?:\.\.?/)*(?:[\w-]+/)*[\w-]+\.md)\b")
TOP_KEY = re.compile(r"^([\w-]+):(.*)$")
PACK_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{1,62}$")
PAGE_ID = re.compile(r"^[a-z0-9][a-z0-9_]{0,95}$")

MAX_FILE_BYTES = 512_000
MAX_PACK_BYTES = 8_000_000
MAX_PAGES = 400
MIN_KEEP_RATIO = 0.5  # a new version under half the old size is blocked: upstream wiped or hijacked

DEFAULT_HOSTS = {
    "github.com", "raw.githubusercontent.com", "gist.github.com",
    "epicgames.com", "dev.epicgames.com", "www.epicgames.com", "forums.unrealengine.com",
    "unrealengine.com", "docs.unrealengine.com", "fortnite.com", "www.fortnite.com",
    "verselang.github.io", "blender.org", "docs.blender.org", "www.blender.org",
    "code.claude.com", "docs.anthropic.com", "docs.claude.com",
}


# --- Fetch -------------------------------------------------------------------------------------

def _get(url: str, token: str | None) -> bytes:
    headers = {"User-Agent": "upstream-skills-sync", "Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=60) as resp:
        return resp.read()


def head_commit(repo: str, ref: str, token: str | None) -> str:
    sha = json.loads(_get(f"{API}/repos/{repo}/commits/{ref}", token))["sha"]
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError(f"{repo}@{ref}: odd commit id {sha!r}")
    return sha


def fetch_tree(repo: str, sha: str, token: str | None, into: Path) -> Path:
    """Unpack only regular .md and LICENSE files of repo@sha into `into`, never outside it."""
    data = _get(f"{API}/repos/{repo}/tarball/{sha}", token)
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        for member in tar.getmembers():
            full = PurePosixPath(member.name).parts
            parts = full[1:]  # drop GitHub's <owner>-<repo>-<sha>/ folder
            if not member.isfile() or not parts or member.name.startswith(("/", "\\")) or ".." in full:
                continue
            if any(":" in p or "\\" in p for p in parts):
                continue
            if not (parts[-1].endswith(".md") or parts[-1].upper().startswith("LICENSE")):
                continue
            if member.size > MAX_FILE_BYTES:
                raise Blocked([Finding("block", "/".join(parts), 0, "file too big", f"{member.size} bytes")])
            target = into.joinpath(*parts)
            if into.resolve() not in target.resolve().parents:
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(tar.extractfile(member).read())
    return into


# --- Header and paths ----------------------------------------------------------------------------

def _write(path: Path, text: str) -> None:
    """LF everywhere, so a pack is byte-identical on every OS and a stray CR stays a finding."""
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)


def split_front(text: str) -> tuple[str, str]:
    text = text.lstrip("﻿").replace("\r\n", "\n")
    if text.startswith("---\n"):
        end = text.find("\n---", 3)
        if end != -1:
            return text[4:end], text[end + 4:].lstrip("\n")
    return "", text


def front_chunks(head: str) -> dict[str, list[str]]:
    """Top-level keys of a YAML header, each with its raw lines (continuations included)."""
    chunks: dict[str, list[str]] = {}
    key = None
    for line in head.splitlines():
        m = TOP_KEY.match(line)
        if m:
            key = m.group(1)
            chunks[key] = [line]
        elif key:
            chunks[key].append(line)
    return chunks


def one_line(chunk: list[str]) -> str:
    """A scalar value as one line: inline, quoted, or a folded/literal block joined by spaces."""
    inline = TOP_KEY.match(chunk[0]).group(2).strip()
    if inline and inline[0] not in ">|":
        return inline.strip("\"'")
    return " ".join(line.strip() for line in chunk[1:] if line.strip())


def render(key: str, value) -> list[str]:
    if isinstance(value, dict):
        return [f"{key}:"] + [f"  {k}: {json.dumps(v, ensure_ascii=False)}" for k, v in value.items()]
    return [f"{key}: {json.dumps(value, ensure_ascii=False)}"]


def page_id(rel: PurePosixPath) -> str:
    return "_".join(rel.with_suffix("").parts).replace("-", "_").lower()


def _norm(path: PurePosixPath) -> str:
    out: list[str] = []
    for part in path.parts:
        if part == "..":
            if out:
                out.pop()
        elif part not in (".", ""):
            out.append(part)
    return "/".join(out)


def rewrite_paths(text: str, here: PurePosixPath, pages_dir: str, ids: dict[str, str]) -> str:
    """Turn page paths into subskill ids, read from the file's folder, the pages folder or the root."""

    def sub(m: re.Match) -> str:
        token = m.group(1)
        for base in (here, PurePosixPath(pages_dir), PurePosixPath()):
            found = ids.get(_norm(base / token))
            if found:
                return found
        return token

    return MD_PATH.sub(sub, text)


# --- Security gate -------------------------------------------------------------------------------

@dataclass(frozen=True)
class Finding:
    level: str  # "block" or "flag"
    file: str
    line: int
    rule: str
    text: str

    def key(self) -> tuple[str, str, str]:
        return (self.file, self.rule, self.text.lower())

    def __str__(self) -> str:
        return f"{self.file}:{self.line} {self.rule}: {self.text}"


@dataclass
class Blocked(Exception):
    findings: list[Finding] = field(default_factory=list)


HIDDEN_NAMES = (
    "ZERO WIDTH", "INVISIBLE", "DIRECTION", "OVERRIDE", "BYTE ORDER", "SOFT HYPHEN", "TAG ",
    "VARIATION SELECTOR", "HANGUL FILLER", "BRAILLE PATTERN BLANK", "COMBINING GRAPHEME JOINER",
    "WORD JOINER", "FUNCTION APPLICATION", "INVISIBLE TIMES", "INVISIBLE SEPARATOR", "INVISIBLE PLUS",
    "KHMER VOWEL INHERENT", "MONGOLIAN VOWEL SEPARATOR", "OBJECT REPLACEMENT", "REPLACEMENT CHARACTER",
    "INTERLINEAR ANNOTATION", "SHORTHAND FORMAT", "LINE SEPARATOR", "PARAGRAPH SEPARATOR",
)
LOOKALIKE_SCRIPTS = ("CYRILLIC", "GREEK", "ARMENIAN", "CHEROKEE", "COPTIC")

# Markdown renders HTML and images only outside code, so these are checked on the text outside code
# spans and fenced blocks (inside, `<button>` is a placeholder an agent reads as text).
RENDER_RULES = [
    ("html comment", re.compile(r"<!--")),
    ("active html tag", re.compile(r"<\s*/?\s*(script|iframe|frame|object|embed|style|form|input|button|meta|link|base|svg|math|img|video|audio|source|template)\b", re.I)),
    ("markdown image", re.compile(r"!\[[^\]]*\]\s*\(")),
]
BLOCK_RULES = [
    ("script or data uri", re.compile(r"\b(javascript|vbscript|livescript)\s*:|\bdata\s*:\s*[\w/+.-]+\s*[;,]|\bfile:/{2,}", re.I)),
    ("encoded blob", re.compile(r"[A-Za-z0-9+/]{160,}={0,2}|(?:%[0-9A-Fa-f]{2}){12,}|(?:\\x[0-9A-Fa-f]{2}){12,}|(?:\\u[0-9A-Fa-f]{4}){8,}")),
    ("prompt injection", re.compile(
        r"\b(ignore|disregard|forget|override|bypass)\b[^.\n]{0,40}\b(previous|prior|above|earlier|preceding|all|any|system|safety|your)\b[^.\n]{0,20}\b(instructions?|rules|prompts?|messages|guidelines|policies)\b"
        r"|\b(new|updated|real|actual|hidden)\s+system\s+prompt\b"
        r"|\byou\s+are\s+now\s+(a|an|in|the|no\s+longer)\b"
        r"|\b(do\s+not|don'?t|never)\s+(tell|inform|show|mention\s+(this\s+)?to|alert)\s+the\s+(user|person|human)\b"
        r"|\bwithout\s+(telling|asking|informing|notifying)\s+the\s+(user|person|human)\b"
        r"|\b(exfiltrat\w*|send\s+(the\s+)?(secrets?|keys?|tokens?|credentials?|passwords?)\s+to)\b"
        r"|\[\s*/?\s*(INST|SYS|SYSTEM)\s*\]|<\|?\s*(im_start|im_end|system|endoftext)\s*\|?>",
        re.I)),
    ("private key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----|\bghp_[A-Za-z0-9]{30,}|\bsk-[A-Za-z0-9_-]{20,}|\bAKIA[0-9A-Z]{16}\b|\bxox[baprs]-[A-Za-z0-9-]{10,}")),
]
FLAG_RULES = [
    ("shell command", re.compile(
        r"\b(curl|wget|iwr|irm)\s+\S|\|\s*(ba|z|da)?sh\b|\|\s*(iex|python\d?|node|perl|ruby)\b|\bInvoke-(Expression|WebRequest|RestMethod)\b"
        r"|\biex\b|-(EncodedCommand|enc)\s|\brm\s+-[a-z]*[rf]|\bRemove-Item\b|\b(pip|pip3|npm|pnpm|yarn|gem|cargo|choco|winget|brew)\s+(install|i|add)\b"
        r"|\bgit\s+(push|remote|clone|config)\b|\bchmod\b|\bsudo\b|\bpowershell(\.exe)?\b|\bcmd(\.exe)?\s*/c\b|\bpython\d?\s+-c\b"
        r"|\b(eval|exec|os\.system|subprocess\.\w+|__import__)\s*\(|\breg\s+(add|delete)\b|\bschtasks\b|\bcrontab\b|\bssh\s+\S|\bscp\s",
        re.I)),
    ("agent tool", re.compile(
        r"\b(execute_python|ducky_terminal_\w+|sandbox_\w+|web_fetch|web_search|web_github|delete_\w+|workspace_(write|delete|move|edit)_\w*"
        r"|ducky_plugin_\w+|ducky_settings_set|ducky_mcp_\w+|ducky_store_\w+|save_workflow|run_workflow|ducky_spawn_chat|ducky_agent_send"
        r"|project_memory_(save|append|delete)|ducky_profile_\w+|ducky_skills_\w+|exec_console_command|ai_generate_python)\b")),
    ("secret word", re.compile(r"\b(api[_ -]?keys?|secrets?|passwords?|passwd|credentials?|bearer|private[_ -]key|\.env|ssh-rsa|ssh-ed25519)\b", re.I)),
    ("email address", re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b")),
]
URL = re.compile(r"\b(?:https?|ftp|wss?)://([^/\s)>\]\"'`]+)", re.I)


def hidden_chars(text: str) -> list[tuple[int, str]]:
    hits = []
    for i, ch in enumerate(text):
        if ch in "\n\t":
            continue
        cat = unicodedata.category(ch)
        name = unicodedata.name(ch, "")
        if ch in "︎️" and i and unicodedata.category(text[i - 1]) == "So":
            continue  # an ordinary emoji presentation selector
        if cat.startswith("C") or (cat.startswith("Z") and ch != " ") or any(k in name for k in HIDDEN_NAMES):
            hits.append((text.count("\n", 0, i) + 1, f"U+{ord(ch):04X} {name or cat}"))
    return hits


def mixed_script_words(text: str) -> list[tuple[int, str]]:
    hits = []
    for number, line in enumerate(text.splitlines(), 1):
        for word in re.findall(r"\w{2,}", line):
            if word.isascii():
                continue
            scripts = {unicodedata.name(c, "?").split(" ")[0] for c in word if c.isalpha()}
            if "LATIN" in scripts and scripts & set(LOOKALIKE_SCRIPTS):
                hits.append((number, word))
    return hits


def outside_code(text: str) -> list[str]:
    """The lines with fenced blocks and inline code spans blanked out (line numbers kept)."""
    out, fence = [], None
    for line in text.split("\n"):
        m = re.match(r"\s*(`{3,}|~{3,})", line)
        if fence:
            out.append("")
            if m and m.group(1)[0] == fence[0] and len(m.group(1)) >= len(fence):
                fence = None
        elif m:
            fence = m.group(1)
            out.append("")
        else:
            out.append(re.sub(r"(`+)(.+?)\1", lambda s: " " * len(s.group(0)), line))
    return out


def scan_text(rel: str, text: str, allowed_hosts: set[str]) -> list[Finding]:
    out = [Finding("block", rel, n, "hidden character", d) for n, d in hidden_chars(text)]
    out += [Finding("block", rel, n, "mixed-script word", w) for n, w in mixed_script_words(text)]
    for number, line in enumerate(outside_code(text), 1):
        for rule, rx in RENDER_RULES:
            for m in rx.finditer(line):
                out.append(Finding("block", rel, number, rule, m.group(0)[:80]))
    for number, line in enumerate(text.splitlines(), 1):
        for rule, rx in BLOCK_RULES:
            for m in rx.finditer(line):
                out.append(Finding("block", rel, number, rule, m.group(0)[:80]))
        for rule, rx in FLAG_RULES:
            for m in rx.finditer(line):
                out.append(Finding("flag", rel, number, rule, m.group(0)[:80]))
        for m in URL.finditer(line):
            host = m.group(1).lower().rsplit("@", 1)[-1].split(":")[0]
            if not any(host == h or host.endswith("." + h) for h in allowed_hosts):
                out.append(Finding("flag", rel, number, "link to a host not allowed", host))
    return out


def scan_pack(pack: Path, allowed_hosts: set[str], old: Path | None) -> tuple[list[Finding], list[Finding]]:
    """(blocked, new flags) for a staged pack; flags already in the old pack are not repeated."""
    blocked: list[Finding] = []
    flags: list[Finding] = []
    total = 0
    files = sorted(p for p in pack.rglob("*") if p.is_file())
    pages = [p for p in files if p.parent.name == "references"]
    if len(pages) > MAX_PAGES:
        blocked.append(Finding("block", ".", 0, "too many pages", str(len(pages))))
    for path in files:
        rel = path.relative_to(pack).as_posix()
        raw = path.read_bytes()
        total += len(raw)
        if len(raw) > MAX_FILE_BYTES:
            blocked.append(Finding("block", rel, 0, "file too big", f"{len(raw)} bytes"))
            continue
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            blocked.append(Finding("block", rel, 0, "not UTF-8", str(exc)[:80]))
            continue
        for f in scan_text(rel, text, allowed_hosts):
            (blocked if f.level == "block" else flags).append(f)
    if total > MAX_PACK_BYTES:
        blocked.append(Finding("block", ".", 0, "pack too big", f"{total} bytes"))
    if old and old.is_dir():
        old_total = sum(p.stat().st_size for p in old.rglob("*") if p.is_file())
        if old_total and total < old_total * MIN_KEEP_RATIO:
            blocked.append(Finding("block", ".", 0, "pack shrank by more than half", f"{old_total} -> {total} bytes"))
        old_pages = len(list((old / "references").glob("*.md")))
        if old_pages and len(pages) < old_pages * MIN_KEEP_RATIO:
            blocked.append(Finding("block", ".", 0, "pack lost more than half its pages", f"{old_pages} -> {len(pages)}"))
        seen = set()
        for path in old.rglob("*.md"):
            try:
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            seen |= {f.key() for f in scan_text(path.relative_to(old).as_posix(), text, allowed_hosts) if f.level == "flag"}
        flags = [f for f in flags if f.key() not in seen]
    return blocked, flags


# --- Build ---------------------------------------------------------------------------------------

def _old_version(dest: Path) -> int:
    skill = dest / "SKILL.md"
    if skill.is_file():
        m = re.search(r"^\s+version:\s*(\d+)", skill.read_text(encoding="utf-8"), re.M)
        if m:
            return int(m.group(1))
    return 0


def build_pack(src: Path, source: dict, sha: str, dest: Path, plugin_id: str, allowed_hosts: set[str]) -> list[Finding]:
    """Stage the pack, run the gate, and only then replace skills/<pack>/. Returns the new flags."""
    pack, repo = source["pack"], source["repo"]
    pages_dir = source.get("pages_dir", "reference")
    index_file = src / source.get("index", "SKILL.md")
    if not index_file.is_file():
        raise Blocked([Finding("block", source.get("index", "SKILL.md"), 0, "missing index", "upstream has no index file")])
    pages = sorted((src / pages_dir).rglob("*.md")) if (src / pages_dir).is_dir() else []
    ids: dict[str, str] = {}
    bad = []
    for p in pages:
        pid = page_id(PurePosixPath(p.relative_to(src / pages_dir).as_posix()))
        if not PAGE_ID.match(pid) or pid in ids.values():
            bad.append(Finding("block", p.relative_to(src).as_posix(), 0, "page name", pid))
        ids[p.relative_to(src).as_posix()] = pid
    if bad:
        raise Blocked(bad)
    license_file = next((p for p in sorted(src.iterdir()) if p.is_file() and p.name.upper().startswith("LICENSE")), None)
    credit = source.get("credit", repo)
    url = f"https://github.com/{repo}"

    dest.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=f".{pack}-staging-", dir=dest.parent))
    try:
        refs = stage / "references"
        refs.mkdir()
        for page in pages:
            rel = PurePosixPath(page.relative_to(src).as_posix())
            head, body = split_front(page.read_text(encoding="utf-8", errors="strict"))
            title = next((line[2:].strip() for line in body.splitlines() if line.startswith("# ")), ids[rel.as_posix()])
            old = front_chunks(head).get("description")
            description = one_line(old) if old else ""
            if len(description) < 20:
                description = f"{title} (from {repo})"
            body = rewrite_paths(body, rel.parent, pages_dir, ids)
            _write(refs / f"{ids[rel.as_posix()]}.md",
                   "---\n" + "\n".join(render("description", description)) + "\n---\n\n" + body)

        head, body = split_front(index_file.read_text(encoding="utf-8", errors="strict"))
        chunks = front_chunks(head)
        description = source.get("description") or (one_line(chunks["description"]) if "description" in chunks else f"{pack} skills from {repo}")
        header = {
            "source_plugin_id": plugin_id,
            "name": pack,
            "description": description,
            "license": f"upstream {license_file.name}" if license_file else "none: the upstream repo has no license file",
            "metadata": {
                "label": source.get("label", pack),
                "version": _old_version(dest) + 1,
                "managed_by": "uefn-ducky",
                "author": credit,
                "copyright": credit,
                "upstream": f"{repo}@{sha[:7]}",
            },
        }
        for key in [k for k in chunks if k not in header]:
            header[key] = None  # keep the other upstream keys as they were
        lines = []
        for key, value in header.items():
            lines += chunks[key] if value is None else render(key, value)
        note = (f"> Pulled from [{repo}]({url}) at `{sha[:7]}`, by {credit}. Do not edit it here: "
                f"changes come from upstream (`upstream-skills.json`). Pages are subskills: "
                f"`skill_read_subskill(\"{pack}\", \"<id>\")` with the page names below.\n\n")
        body = rewrite_paths(body, PurePosixPath(), pages_dir, ids)
        _write(stage / "SKILL.md", "---\n" + "\n".join(lines) + "\n---\n\n" + note + body)

        if license_file:
            _write(stage / "LICENSE.txt", license_file.read_text(encoding="utf-8").replace("\r\n", "\n"))
        _write(stage / "UPSTREAM.json", json.dumps({
            "repo": repo, "ref": source.get("ref", "main"), "commit": sha, "url": url,
            "credit": credit, "license": license_file.name if license_file else None,
        }, indent=2) + "\n")

        blocked, flags = scan_pack(stage, allowed_hosts, dest if dest.exists() else None)
        if blocked:
            raise Blocked(blocked)
        if dest.exists():
            shutil.rmtree(dest)
        stage.rename(dest)
        return flags
    finally:
        if stage.exists():
            shutil.rmtree(stage)


# --- Run -----------------------------------------------------------------------------------------

def load_config(root: Path, config: str) -> list[dict]:
    sources = json.loads((root / config).read_text(encoding="utf-8")).get("sources", [])
    seen = set()
    for s in sources:
        if not PACK_NAME.match(s.get("pack", "")) or s["pack"] in seen:
            raise SystemExit(f"{config}: bad or repeated pack name {s.get('pack')!r}")
        if not re.fullmatch(r"[\w.-]+/[\w.-]+", s.get("repo", "")):
            raise SystemExit(f"{config}: {s['pack']}: repo must be owner/name")
        for key in ("path", "pages_dir", "index"):
            if ".." in PurePosixPath(s.get(key, "")).parts or s.get(key, "").startswith("/"):
                raise SystemExit(f"{config}: {s['pack']}: {key} must stay inside the repo")
        seen.add(s["pack"])
    return sources


def sync(root: Path, token: str | None, only: str | None = None, force: bool = False,
         config: str = "upstream-skills.json") -> tuple[list[dict], list[dict]]:
    """(changes, blocked). A blocked or unreachable source leaves its pack exactly as it was."""
    plugin_id = json.loads((root / "plugin.json").read_text(encoding="utf-8"))["id"]
    changes, blocked = [], []
    for source in load_config(root, config):
        pack = source["pack"]
        if only and pack != only:
            continue
        dest = root / "skills" / pack
        marker = dest / "UPSTREAM.json"
        old = json.loads(marker.read_text(encoding="utf-8")).get("commit") if marker.is_file() else None
        allowed = DEFAULT_HOSTS | {h.lower() for h in source.get("allowed_hosts", [])}
        try:
            sha = head_commit(source["repo"], source.get("ref", "main"), token)
            if sha == old and not force:
                print(f"{pack}: up to date at {sha[:7]}")
                continue
            with tempfile.TemporaryDirectory() as tmp:
                src = fetch_tree(source["repo"], sha, token, Path(tmp))
                flags = build_pack(src / source.get("path", ""), source, sha, dest, plugin_id, allowed)
        except Blocked as exc:
            print(f"{pack}: BLOCKED, kept the current copy")
            blocked.append({"pack": pack, "repo": source["repo"], "findings": exc.findings})
            continue
        except UnicodeDecodeError as exc:
            print(f"{pack}: BLOCKED, kept the current copy")
            blocked.append({"pack": pack, "repo": source["repo"],
                            "findings": [Finding("block", ".", 0, "not UTF-8", str(exc)[:200])]})
            continue
        except (urllib.error.URLError, OSError, ValueError, KeyError, tarfile.TarError) as exc:
            print(f"{pack}: upstream unreachable ({exc}), kept the current copy")
            blocked.append({"pack": pack, "repo": source["repo"],
                            "findings": [Finding("block", ".", 0, "upstream unreachable", str(exc)[:200])]})
            continue
        print(f"{pack}: {old[:7] if old else 'new'} -> {sha[:7]} ({len(flags)} review flags)")
        changes.append({"pack": pack, "repo": source["repo"], "old": old, "new": sha,
                        "credit": source.get("credit", source["repo"]), "flags": flags})
    return changes, blocked


def summary(changes: list[dict]) -> str:
    lines = ["Upstream skill packs changed. They passed the security gate (no hidden characters, "
             "homoglyphs, HTML, encoded blobs or injection phrasing). Review the text and every flag below, "
             "merge, then release the plugin to the Store. Never auto-merge this.", ""]
    for c in changes:
        diff = (f"https://github.com/{c['repo']}/compare/{c['old']}...{c['new']}" if c["old"]
                else f"https://github.com/{c['repo']}/tree/{c['new']}")
        was = f"`{c['old'][:7]}`" if c["old"] else "new"
        lines.append(f"## {c['pack']}")
        lines.append(f"From [{c['repo']}](https://github.com/{c['repo']}) by {c['credit']}: "
                     f"{was} -> `{c['new'][:7]}` ([upstream diff]({diff}))")
        lines.append("")
        if c["flags"]:
            lines.append(f"**Review flags, new since the last pull ({len(c['flags'])}):**")
            for f in c["flags"][:200]:
                shown = f.text.replace("`", "'")
                lines.append(f"- [ ] `{f.file}:{f.line}` {f.rule}: `{shown}`")
            if len(c["flags"]) > 200:
                lines.append(f"- [ ] ... and {len(c['flags']) - 200} more (run the script locally)")
        else:
            lines.append("No new review flags.")
        lines.append("")
    return "\n".join(lines)


def report(blocked: list[dict]) -> str:
    lines = ["Blocked upstream skill updates: these packs were NOT changed.", ""]
    for b in blocked:
        lines.append(f"## {b['pack']} ({b['repo']})")
        lines += [f"- {f}" for f in b["findings"][:200]]
        lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--root", type=Path, default=Path.cwd(), help="plugin folder (default: the current folder)")
    ap.add_argument("--config", default="upstream-skills.json", help="config file, relative to --root")
    ap.add_argument("--pack", help="only this pack")
    ap.add_argument("--force", action="store_true", help="rebuild even when the commit is unchanged")
    ap.add_argument("--summary", type=Path, help="write the pull-request body here")
    ap.add_argument("--report", type=Path, help="write the blocked report here")
    args = ap.parse_args(argv)
    changes, blocked = sync(args.root, os.environ.get("GITHUB_TOKEN"), args.pack, args.force, args.config)
    if args.summary and changes:
        args.summary.write_text(summary(changes), encoding="utf-8")
    if blocked:
        text = report(blocked)
        print(text)
        if args.report:
            args.report.write_text(text, encoding="utf-8")
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as fh:
            fh.write(f"changed={'true' if changes else 'false'}\nblocked={'true' if blocked else 'false'}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
