# Upstream skills

Copies skill packs from other GitHub repos into a Ducky plugin's `skills/` folder. Any plugin with a `plugin.json` and a `skills/` folder can use it (UEFN, Blender, …). The text is **copied** into the plugin repo at a recorded commit (`skills/<pack>/UPSTREAM.json`). The plugin always ships its own version, even if the upstream changes or disappears.

## Add it to a plugin

1. `upstream-skills.json` at the plugin root, one entry per source:

   ```json
   {
     "sources": [
       {
         "pack": "verse-reference",
         "repo": "owner/name",
         "ref": "main",
         "path": "",
         "index": "SKILL.md",
         "pages_dir": "reference",
         "credit": "Author Name (@handle)",
         "label": "Shown name",
         "description": "One line: what the pack is and when to read it.",
         "allowed_hosts": []
       }
     ]
   }
   ```

   Only `pack` and `repo` are required. `path` is the folder in the upstream repo that holds the skill. Pages under `pages_dir` become `references/<folder>_<name>.md` subskills.

2. `.github/workflows/sync-upstream-skills.yml`:

   ```yaml
   name: sync upstream skills
   on:
     schedule:
       - cron: "17 6 * * *"
     workflow_dispatch:
   permissions:
     contents: write
     pull-requests: write
   jobs:
     sync:
       uses: UEFN-Ducky/plugin-build/.github/workflows/sync-upstream-skills.yml@main
   ```

3. If the plugin has skill tests that forbid things the upstream text contains (release numbers, …), skip packs that carry an `UPSTREAM.json`.

The repo (or org) setting **Allow GitHub Actions to create and approve pull requests** must be on.

## What happens

Once a day, each source's latest commit is compared with the one in `UPSTREAM.json`. When it moved, only its `.md` and `LICENSE` files are downloaded and rebuilt into the pack. The result then goes through the security gate:

| Result | What | Then |
|---|---|---|
| **Blocked** | hidden, bidi, tag, variation-selector or odd-space characters; mixed-script (homoglyph) words; HTML comments, active HTML tags and markdown images outside code; script, data and file URIs; encoded blobs; prompt-injection phrasing; private keys and tokens; files that are too big or not UTF-8; bad page names; a pack that lost half its size or pages; an unreachable upstream | the pack is **not changed**, and the run fails (GitHub emails the repo's admins) |
| **Flagged** | shell commands, agent tool names, links to hosts not on the list, secret-like words, email addresses: only the ones new since the last pull | listed as checkboxes in the pull request |
| **Clean** | | the pull request says so |

A pack that passes, together with the plugin's skill tests, becomes one `upstream-skills` pull request. Review it, merge it, then release the plugin to the Store. It is never merged automatically. Upstream text is never executed.

Run it by hand: `python upstream_skills/sync_upstream_skills.py --root <plugin> [--pack <id>] [--force]`. Tests: `python -m pytest -q upstream_skills`.
