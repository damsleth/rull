# rull: agent guide

rull deploys a git checkout in place on push: a public webhook receiver on the hub, an agent on each tailnet host. Users read [README.md](README.md).

## Layout

`rull.py` is the whole tool: one file, Python 3.10+ stdlib only. `rull setup` writes the units from templates in the file.

## Contract

- **One file, stdlib only.** Hosts get `rull.py` by `scp`. A second module or a dependency breaks that.
- **The checkout is someone's working copy.** Never `reset --hard`, `clean` or stash. A dirty checkout fails the deploy. Going back is `reset --keep` to the commit from before the deploy.
- **The old code keeps running on any failure:** fetch, rebase, build, restart or the port check.
- **The webhook body is never trusted for content.** recv passes only `{repo, ref}` to the agents, and they use it only to pick their own sites. The agent fetches from GitHub itself. Never pass a sha or a command from the payload.
- **The agent obeys the hub only,** named by `tailscale whois` of the caller, never by the body.
- **Accounts.** The agent runs as the checkout's owner (a user unit). recv is internet-facing, so it runs as `rull-recv` and gets only the config and the secret through `LoadCredential`. Sites run as dynamic users, read-only from the checkout.
- **The build runs as a sudoer.** A repo owned by someone else must have a pinned `--build` that runs none of its code (`build_ok`). Do not loosen that.
- **drift reads, rull writes.** drift only reads `/var/lib/rull/state/*.json`. Keep those files free of secrets and the keys stable.
- **No owner details in the repo.** Hosts, domains and repos live in each host's `config.json`. Use `vps1`, `example.com`, `owner/repo` in code, docs and tests.

## Gate

Run before each commit:

```sh
./rull.py --check
```

It must print `rull --check: N passed`. It runs offline in about 3 seconds against a local origin and clone in a temp dir. A change to logic needs a check that fails when that logic breaks. Break the logic on a copy and confirm that the check fails.

## Deploy

On each host: copy `rull.py` there and run `python3 rull.py setup`.

## Git

- No `Co-Authored-By` or other attribution trailers.
- Push only when asked.
- Agent instructions go in this file. Do not add a `CLAUDE.md`.
