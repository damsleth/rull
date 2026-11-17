# rull

rull deploys a git checkout when its branch gets a push. The checkout is the deploy: no copies, no release dirs.

```sh
git clone git@github.com:owner/app.git ~/code/app
rull app app.example.com            # branch main; or: rull app dev dev.example.com
git push                            # from anywhere: the host pulls, builds, restarts
```

`rull <dir> [branch] <domain>` does it all once:

1. Writes `rull-<site>.service`. The site runs as its own systemd dynamic user, read-only from the checkout, with `PORT` and `HOST=127.0.0.1`.
2. Runs the first deploy.
3. Adds the nginx vhost and the DNS record with `expose-service`, unless a vhost for the domain exists. If one exists, the site takes its port.
4. Adds the GitHub webhook with `gh`. If you are not an admin of the repo, it prints the settings for one.

Options: `--port N`, `--build CMD` (default: `npm ci` when there is a lockfile), `--start CMD` (default: `npm start`). Run it again to change one.

The build runs as you, in your checkout. `npm ci` runs the repo's install scripts, so a push to the repo can run code as you, and you are a sudoer. For a repo owned by someone else, rull therefore asks for a pinned `--build` that runs none of the repo's code, for example `--build true` or `--build 'gunzip -c data/app.db.gz > data/app.db.new && mv data/app.db.new data/app.db'`. The start command runs sandboxed, as the site's own user.

```
GitHub ─push─▶ nginx (hub) ─▶ rull recv ──nudge over the tailnet──▶ rull agent on each host
                                                                    fetch → rebase → build → restart → port check
```

A deploy is `git fetch` and a rebase of the checkout onto the branch, so local commits stay on top. On any failure (a rebase conflict, the build, the restart or the port check), the checkout goes back to the commit it was on, the old code keeps running, and ntfy gets one notice. rull never touches uncommitted changes: a dirty checkout fails the deploy.

The webhook only says "look now". The agent fetches from GitHub itself, so a forged webhook can at most deploy what is already on the branch.

## Files

| File | What |
|---|---|
| `~/.config/rull/config.json` | `root` (where checkouts are, default `~/code`), `hub`, `hosts`, `url` (the public webhook URL), `ntfy`, `ntfy_token`, and `sites`, which `rull <dir> …` writes |
| `~/.config/rull/secret` | the hub's webhook secret. Each repo's secret is derived from it. Copy it to other hosts for `rull hook`. |
| `/etc/rull/<site>.env` | secrets for a site (`KEY=value`, root only) |
| `/var/lib/rull/state/<site>.json` | the last deploy, for `rull status` and drift |
| `/var/lib/rull-<site>` | the site's own data (`$RULL_DATA`). The checkout is read-only to the site. |

## Set up a host

Write `~/.config/rull/config.json`:

```json
{"root": "~/code", "hub": "vps1", "hosts": ["vps1", "vps2"], "url": "https://rull.example.com/github", "sites": {}}
```

Then run `python3 rull.py setup`. It does this:

1. Installs `/usr/local/bin/rull` and the user unit `rull-agent`.
2. On the hub, also adds `rull-recv` (its own account, public through nginx), the secret and the vhost.

The agent runs as you, because it pulls and builds in your checkouts. The receiver is the internet-facing part, and it runs as `rull-recv`.

## Use

```sh
rull status
rull deploy <site> [--force]    # now; --force rebuilds the same commit
rull hook <site>                # the webhook again, or its settings for a repo admin
```

## Not yet

- Start and stop buttons on the drift page.
- Polling for lost webhooks. The next push, or "Redeliver" in GitHub, deploys.
