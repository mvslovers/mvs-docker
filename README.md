# mvs-docker

Multi-arch Docker / OCI images for running and building **MVS 3.8j on Hercules**.

The foundational image is **`hercules`** — a ready-to-run build of the
[SDL-Hyperion](https://github.com/SDL-Hercules-390/hyperion) S/370 emulator.
The other images (development container, MVS/CE builder, test images) build on
top of it.

## Images

| Image | Purpose | Status |
|-------|---------|--------|
| [`hercules`](#hercules) | SDL-Hyperion S/370 emulator — base image | published, multi-arch |
| [`mvs-dev`](#mvs-dev) | Headless development container | published, amd64 |
| [`mvsce`](#mvsce) | MVS/CE + UFSD + HTTPD + mvsMF + FTPD, for CI and disposable test instances | published, multi-arch |
| [`tk5`](#tk5) | TK5 Update 6 (minimal configuration) + UFSD + HTTPD + mvsMF + FTPD, as TK5 ships them | published, multi-arch |

All images are published to `ghcr.io/mvslovers/<name>` and are public.

> **Note on architectures:** `hercules` and `mvsce` are multi-arch
> (`amd64` + `arm64`), both built by CI. `mvs-dev` is built by CI and
> reproducible, but `amd64`-only for now — its `c2asm370` cross-compiler has
> no native arm64 build yet. It does **not** use the `hercules` base image (it
> is a toolchain that talks to a *remote* MVS, not an MVS runtime).

---

## hercules

`ghcr.io/mvslovers/hercules` — the **SDL-Hyperion** Hercules emulator, built
from [SDL-Hercules-390/hyperion](https://github.com/SDL-Hercules-390/hyperion)
via [hercules-helper](https://github.com/wrljet/hercules-helper).

- **Multi-arch:** `linux/amd64` and `linux/arm64` (one tag, the right arch is
  pulled automatically — including Apple silicon).
- **No MVS inside** — this is just the emulator. You bring your own DASD volumes
  and Hercules configuration.

### Quick start

Print the Hercules version (works the same with Docker and Apple's `container`):

```bash
# Docker
docker run --rm ghcr.io/mvslovers/hercules:latest hercules --version

# Apple container
container run --rm ghcr.io/mvslovers/hercules:latest hercules --version
```

> Apple's `container` CLI mirrors Docker's flags (`-it`, `-d`, `--rm`,
> `--name`, `-v host:container`, `-p host:container`). Every example below works
> with either — just swap `docker` ↔ `container`.

### Tags

Versioning follows the common Docker convention: `latest` is the newest stable
**release**, dev builds live under their own tags, and every release is also
available pinned.

| Tag | Points to | Use it when |
|-----|-----------|-------------|
| `latest` | newest stable release | you just want a current, stable Hercules |
| `4` | newest `4.x` release | follow the major line |
| `4.9` | newest `4.9.x` patch | follow a minor line, auto-get patches |
| `4.9.1`, `4.9.0`, `4.8.0`, `4.7.0` | that exact release | full reproducibility |
| `edge` | current Hyperion `main` HEAD (DEV), rebuilt on Dockerfile changes | test the bleeding edge |
| `nightly` | Hyperion `main` HEAD, rebuilt daily | track upstream development |

**Pin what you depend on.** For anything reproducible — and *especially* for
base images — pin an exact (`4.9.1`) or minor (`4.9`) tag. Avoid building on
`latest`, `edge`, or `nightly`.

Currently published releases: **`4.7.0`, `4.8.0`, `4.9.0`, `4.9.1`**. New
SDL-Hyperion release tags are picked up and built automatically. Releases older
than `4.7` are not provided — their sources no longer compile with the current
GCC/C toolchain.

### Run with your own DASD and configuration

The image's working directory and volume is **`/hercules`**. Keep your Hercules
config and DASD volume files in a local directory and mount it there:

```text
my-mvs/
├── conf/
│   └── mvs.cnf        # your Hercules config
└── dasd/
    └── ...               # your DASD volume files (referenced by the .cnf)
```

```bash
# Docker
docker run --rm -it \
  -v "$PWD":/hercules \
  -p 3270:3270 \
  ghcr.io/mvslovers/hercules:4.9 \
  hercules -f conf/mvs.cnf

# Apple container
container run --rm -it \
  -v "$PWD":/hercules \
  -p 3270:3270 \
  ghcr.io/mvslovers/hercules:4.9 \
  hercules -f conf/mvs.cnf
```

- `-it` gives Hercules an interactive console (panel).
- Publish whatever ports your `.cnf` binds — commonly `3270` for TN3270, and
  `8038` for the built-in HTTP console. Add more `-p` flags as needed.
- Paths in your `.cnf` are resolved relative to `/hercules`, so `conf/...` and
  `dasd/...` just work.

### Use it like a locally installed `hercules`

Add an alias so the containerized emulator behaves as if it were installed on
your host — running against whatever directory you're currently in:

```bash
# ~/.zshrc or ~/.bashrc  (Docker)
alias hercules='docker run --rm -it -v "$PWD":/hercules ghcr.io/mvslovers/hercules:4.9 hercules'

# Apple container
alias hercules='container run --rm -it -v "$PWD":/hercules ghcr.io/mvslovers/hercules:4.9 hercules'
```

Then, from any MVS directory:

```bash
cd my-mvs
hercules --version
hercules -f conf/mvs.cnf
```

### Use as a base image

Bake your configuration and DASD into your own image by building `FROM`
hercules:

```dockerfile
FROM ghcr.io/mvslovers/hercules:4.9

# Your MVS system: config + DASD volumes
COPY conf/ /hercules/conf/
COPY dasd/ /hercules/dasd/

EXPOSE 3270 8038
CMD ["hercules", "-f", "conf/mvs.cnf"]
```

```bash
docker build -t my-mvs .
docker run --rm -it -p 3270:3270 my-mvs
```

**Pin a version** (here `4.9`) so an upstream Hercules change never silently
alters your base. This is exactly how the planned `mvsce` / `tk4-` / `tk5`
distribution images will build on `hercules`.

### How it's built

`hercules` is built and published by GitHub Actions (not `make`):

- a **daily poll** checks SDL-Hyperion for release tags and builds any that are
  missing (smallest version first), then updates the rolling aliases and
  `latest`;
- **`edge`** is rebuilt whenever the `hercules/` Dockerfile changes;
- **`nightly`** rebuilds `main` HEAD once a day;
- a single version can be built on demand via the **Build Hercules Version**
  workflow (input is the Hyperion tag, e.g. `4.9.1`).

---

## mvs-dev

Headless development container for MVS 3.8j projects. Contains all build tools,
editors, and CLI utilities needed to cross-compile C to S/370 assembler and
interact with a remote MVS system via the mvsMF REST API.

**Image:** `ghcr.io/mvslovers/mvs-dev` (public)

This image does **not** contain MVS itself. It connects to an external MVS
system (e.g. a separate mvsce container, a remote TK5) configured
via `.env` variables.

### Tags

mvs-dev is versioned by its core tool — the **c2asm370** cross-compiler:

| Tag | Points to |
|-----|-----------|
| `latest` | most recent build |
| `1.2` | newest build containing c2asm370 1.2 (rolling) |
| `1.2-YYYYMMDD` | an immutable snapshot for that day's toolchain |

The other tools (neovim, Zowe, …) are pinned in the Dockerfile and may refresh
within a c2asm370 line; the dated snapshot captures that exact state. **Pin a
`1.2-YYYYMMDD` tag** (e.g. in your `.devcontainer/devcontainer.json`) for a fully
reproducible dev environment.

### Included Tools

| Category | Tools |
|----------|-------|
| Compilers / Build | clang, clangd, gcc, make, c2asm370 v1.2 |
| Editors | vim, neovim (latest) + LazyVim |
| Shell | zsh + oh-my-zsh (git, docker, autosuggestions, syntax-highlighting) |
| Node.js | Node.js 22 LTS, npm |
| MVS Tools | Zowe CLI, c2asm370 |
| Neovim Deps | fzf, ripgrep, fd, tree-sitter-cli, lazygit |
| Utilities | python3, curl, jq, git, gh CLI, docker CLI |

### Standalone Usage

```bash
docker pull ghcr.io/mvslovers/mvs-dev

# Interactive shell with current directory mounted as workspace
docker run -it -v "$(pwd)":/home/dev/workspace ghcr.io/mvslovers/mvs-dev
```

### Docker-outside-Docker with mvsce

To start an mvsce container as the MVS backend from within mvs-dev,
bind-mount the host Docker socket and use a shared Docker network so both
containers can communicate by name:

```bash
# Create a shared network
docker network create mvs-net

# Start mvs-dev with Docker socket access on the shared network
docker run -it --network mvs-net \
  -v "$(pwd)":/home/dev/workspace \
  -v /var/run/docker.sock:/var/run/docker.sock \
  ghcr.io/mvslovers/mvs-dev

# Inside the container, start mvsce on the same network
docker run -d --rm --name mvs --network mvs-net \
  -p 3270:3270 -p 8888:8888 \
  ghcr.io/mvslovers/mvsce

# The mvsMF API is now reachable at http://mvs:8080 from within mvs-dev
curl -u IBMUSER:SYS1 'http://mvs:8080/zosmf/info'
```

Set `MVSMF_HOST=mvs` and `MVSMF_PORT=8080` in your project's `.env` file.

### Connecting to MVS

The container connects to an external MVS system via environment variables.
Create a `.env` file in your project (see each project's `.env.example`):

```bash
MVSMF_HOST=mvs              # container name on shared network, or IP/hostname
MVSMF_PORT=1080              # mvsMF API port
MVSMF_USER=IBMUSER           # MVS userid
MVSMF_PASSWORD=SYS1          # MVS password
```

Build scripts (`mvsasm`, `mvslink`, etc.) read these variables to communicate
with MVS via the mvsMF REST API.

---

## mvsce

A fully operational MVS/CE system with UFSD, HTTPD, mvsMF (z/OSMF-compatible
REST API) and FTPD installed and started at IPL, in the same state on every
start: the MVS side of CI pipelines and of disposable test instances
(`mvsce-target`, below). The build itself runs on the host (cc370); MVS
gets the deploy and the tests.

**Image:** `ghcr.io/mvslovers/mvsce` (public)

**Formerly `mvsce-builder`, frozen since 2026-10-19.**
`ghcr.io/mvslovers/mvsce-builder` stays pullable at its last level
(`:latest` and `:dev` = `sha256:a6096e33…`, the `mvsce:latest` of that day)
but gets no updates, so anything still naming it silently tests an aging
image. The link `mvsce-builder/mvsce-target` is gone. Use
`ghcr.io/mvslovers/mvsce` and `mvsce/mvsce-target`.

### What's inside

| Component | Version | Where |
|-----------|---------|-------|
| [MVS/CE](https://github.com/MVS-sysgen/sysgen) (`mainframed767/mvsce`) | 4.1.2 (index digest `sha256:33263ddf…`) | base image |
| [Hercules](https://github.com/SDL-Hercules-390/hyperion) (SDL-Hyperion, `develop`) | `7607b082de` (4.10.0.11799) | `/home/hercules/herctest/herc4x`, replacing MVS/CE's |
| [UFSD](https://github.com/mvslovers/ufsd) | 1.5.2 | `UFSD.LINKLIB` (SMP) |
| [HTTPD](https://github.com/mvslovers/httpd) | 4.5.1 | `HTTPD.LINKLIB` (SMP) |
| [mvsMF](https://github.com/mvslovers/mvsmf) | 1.4.1 | `MVSMF.LINKLIB` (SMP), in the STEPLIB of the HTTPD procedure ahead of `HTTPD.LINKLIB` |
| [FTPD](https://github.com/mvslovers/ftpd) | 1.3.4 | `FTPD.LINKLIB` (SMP) |
| [RAKF](https://github.com/MVS-sysgen/RAKF) | 2.1.0 (`V2R1M0`), carried by the base image | `SYS1.LPALIB` (`ICHSFR00`), `SYS1.LINKLIB` (`ICHSEC00`) |

The image installs none of these itself: UFSD, HTTPD, mvsMF and FTPD come
from the base's SMP libraries, RAKF is the base's own. The four server levels
are the expected values of the running banners, so a base with other levels
fails the build.

The versions are `ARG`s in `mvsce/Dockerfile`
(`MVSCE_VERSION`, `MVSCE_DIGEST`, `HERCULES_REF`, `UFSD_VERSION`,
`HTTPD_VERSION`, `MVSMF_VERSION`, `FTPD_VERSION`) and are recorded as image
labels (`io.mvslovers.<component>.version`, `io.mvslovers.hercules.ref`).

**Hercules is rebuilt, not taken from MVS/CE.** The Hercules of
`mainframed767/mvsce:4.1.2` predates the 3215-C console fix
([hyperion#889](https://github.com/SDL-Hercules-390/hyperion/pull/889)),
which can hang the IPL, and the X'75' TCP/IP fixes the servers rely on
(#864, #870, #875, #885, #895), and the PCI fix #907. On the amd64 host used
for the measurements it also stops with "Illegal instruction" (exit 132).
A build stage on Debian trixie, MVS/CE's own runtime, builds Hyperion at
`HERCULES_REF` with a portable `-O3` into the same prefix, so MVS/CE's
`/mvs.sh` runs it unchanged. The build fails unless `hercules --version`
names `HERCULES_REF` and every binary and module finds its libraries; the
build-time IPL checks the running banner again. The stage goes away once the
base's Hercules starts on a generic x86-64 host and reports a Hercules at or
after that commit.

**A Hercules from a fork or branch:** `HERCULES_REPO` (default
`https://github.com/SDL-Hercules-390/hyperion.git`) names the repository to
clone; `HERCULES_REF` must then be a full commit SHA on any of its branches,
since the banner check compares SHAs. It is recorded as
`io.mvslovers.hercules.repo`, and `tk5/Dockerfile` and `hercules/Dockerfile`
take the same argument. On a Docker host, from the repository root:

```sh
docker build -t mvsce:fix mvsce \
  --build-arg HERCULES_REPO=https://github.com/mvslovers/hyperion.git \
  --build-arg HERCULES_REF=<sha>
```

**RAKF is the base's, and this image does not replace it.** MVS/CE 4.1.2
carries RAKF 2.1.0 (`V2R1M0`): `ICHSFR00` in `SYS1.LPALIB`, the class
descriptor table `ICHSEC00` in `SYS1.LINKLIB`, and the started-task users
`FTPD` and `HTTPD` with the facilities `FTPAUTH`, `SVC244` and
`MVSMF.CONSOLE`. The build installs no RAKF and changes no `PROFILES` record.
It sets a random password on `FTPD` and `HTTPD` with `ALTUSER`; both servers
sign on without one. `ALTUSER` writes the password hash into the `USERS`
record; RAKF 2.1.0 has no `SYS1.SECURE.SHADOW`. Once MVS is down, the build
puts the JES2 state back to what it was before the first IPL and then checks
the finished image: neither generated password may be in any file of it (in
EBCDIC or ASCII), `SYS2.PARMLIB(HTTPPRM0)` must hold the cards the build
writes, and the `FTPD` and `HTTPD` RAKF records must carry their hashes. The
new passwords are active only after `S RAKFUSER`, which the build runs before
its checks, and it checks what the base has (below).
Earlier levels of this image installed RAKF 2.0.0 over the base's older RAKF;
4.1.2 does not.

MVS/CE 4.1.2 installs UFSD, HTTPD, mvsMF and FTPD through SMP, with their
procedures, parmlib members and UFS disks, but does not start them. The build
installs nothing into them. It changes only what starts them at IPL and what
is needed to check them:

- writes `SYS2.PARMLIB(HTTPPRM0)` with the z/OSMF routes as mvsMF documents
  them (`/zosmf/*` is `AUTH=TOKEN`),
- adds `S UFSD` / `S HTTPD` / `S FTPD` to `SYS1.PARMLIB(COMMND00)`, so the
  servers start with the IPL,
- raises the minimum MPL of domain 1 from 1 to 10 in
  `SYS1.PARMLIB(IEAIPS00)` (see [Usage](#usage)),
- adds `P FTPD` / `P HTTPD` / `P UFSD` to MVS/CE's `SCRIPTS/SHUTDOWN.RC`
  (see [Inside the image](#inside-the-image)).

The servers that switch from `STC` to an identity of their own at startup
need their users in group `STARTED`. RAKF takes the group of a started task
from its `USERS` entry, and `FACILITY SVC244` needs `READ` for that group. In
group `USER`, HTTPD stops with `HTTPD012E ... APF AUTHORIZATION` and FTPD runs
on with `APF SETUP FAILED RC=4`. `STCGROUP` has `SVC244` too, but also `ALTER`
on all data sets, which neither server should run with. The base's `USERS`
has `FTPD` and `HTTPD` in `STARTED`, as ftpd's `docs/FTPD_RAKF_SETUP.md` and
httpd's `docs/installation.md` (section 8) describe. `IBMUSER` and `MVSCE01`
carry the `SPECIAL` flag, which `ADDUSER`, `PERMIT` and the other RAKF
commands need; the build checks that, and fails if either lacks it.

It checks RAKF by content, not by return code, and **fails unless** the
installed `ICHSFR00` has the text `UNDEFINED CLASS` / `RAKF0012`, the class
descriptor table `ICHSEC00` has the entry `JESSPOOL` and names the level
`RAKF V2R1M0`, and the same content is found in the storage of the running
MVS. It then starts all three servers and **fails unless** the
`UFSD000I`, `HTTPD000I` and `FTPD000I` banners and `/zosmf/info`
(`zosmf_full_version`) report the pinned versions,
`/zosmf/restconsoles/v1/log` answers 401 without a login and 200 for
`IBMUSER`, no server logs `RAKF0004`, `HTTPD004W`, `FTPD004W`, `HTTPD012E` or
`APF SETUP FAILED` (the refused reserved test users are the expected
`RAKF0004` lines: `HTTPPRB` for HTTPD 4.5.1 and later, `?FTPDPRB` for FTPD),
HTTPD logs `HTTPD002I AUTHORIZED BY`, an FTP login as `IBMUSER`
succeeds, and one as `FTPD` is refused with `530 Not authorized for FTP access`
(FTPAUTH; a wrong password gives `530 Login incorrect.` instead, and that is
not accepted). A base with other levels,
or one without the set-up above, therefore fails the build instead of being
published as this image. The build jobs print to `printers/prt00e.txt`
(MSGCLASS A); a failed build shows its tail, a good one empties it.

**The base defines `JESSPOOL` profiles.** Its `PROFILES` has the class
`JESSPOOL` with `ADMIN` at `UPDATE`, which earlier levels of this image did
not have: they left the class empty. The image does not change them. The FTPD
suite's test 18 (JES spool authorization) stops on any `JESSPOOL` line in
`PROFILES` and is skipped on this image, because its gate expects RAKF 2.0.0.

**UFSD mounts its own disks only where RAKF allows it.** UFSD runs as `UFSD`
in group `UFSROOT`. The base's `PROFILES` gives `DATASET *` `READ` to every
group; `UPDATE` exists for `HTTPD.WEBROOT.UFS` and the three `*.UFSHOME` data
sets, and `ALTER` is held by `ADMIN` and `STCGROUP` only. So a UFS disk under
your own high-level qualifier, mounted read/write with
`/F UFSD,MOUNT DSN=IBMUSER.TEST.UFS,PATH=/TEST,MODE=RW`, is refused: the
console shows `RAKF000A UFSD,UFSD,DATASET,IBMUSER.TEST.UFS`, `IEC150I 913-38`
and `UFSD043E CANNOT OPEN`. Other images let the same mount through. The way
out, measured on this image with a disk of its own, is a `DATASET` profile
that covers the disk, read by everyone as before and updated by `UFSROOT`, and
the reload RAKF asks for:

```
ADDSD 'IBMUSER.TEST.UFS' UACC(READ)
PERMIT 'IBMUSER.TEST.UFS' CLASS(DATASET) ID(UFSROOT) ACCESS(UPDATE)
```

Then `/S RAKFPROF` on the console (`RAKFPROF7 RAKF PROFILES UPDATED`); the
mount then gives `UFSD060I MOUNTED`. Without the reload the profile is not
active. RAKF takes a generic name that ends in a single `*`: the profile
`IBMUSER.J3239.*` covered two disks, both mounted read/write, and a disk outside
that qualifier was refused. Only `**` is refused, by the TSO parser. The test
scripts of UFSD that mount under `IBMUSER.*` need such profiles; the image does
not define them.

**On a system with an older RAKF:** the same two traps apply to any system
whose RAKF takes the group of a started task from `USERS` (RAKF 2.0.0 and
later). Started-task users whose entry names a group without `READ` on
`FACILITY SVC244` lose it (and with it APF authorization of HTTPD and FTPD).
Give them a dedicated group with only that permission (RAKF's own sample uses
`STARTED`), not `STCGROUP` or `ADMIN`, which hold far more. Administrators
without the `SPECIAL` flag can no longer use `ADDUSER` and its siblings. Fix
the `USERS` lines, then `S RAKFUSER`.

### Usage

```bash
docker pull ghcr.io/mvslovers/mvsce

docker run -d --rm --name mvs-build \
  -p 3270:3270 -p 3505:3505 -p 3506:3506 -p 8080:8080 -p 8888:8888 \
  ghcr.io/mvslovers/mvsce

# Wait for MVS to IPL and HTTPD to come up, then check the mvsMF level
curl -u IBMUSER:SYS1 'http://localhost:8080/zosmf/info'
```

mvsMF answers before TSO is up: on an idle 4-CPU host the authenticated
`/zosmf/info` returned 200 about 2 s after `docker run`, and `IKT005I TCAS IS
INITIALIZED` followed about 1.5 s later. Wait for each separately.
`/zosmf/info` answers 401 without credentials, so a readiness probe has to
authenticate.

FTPD reports `FTPD001I READY` about 2 s after `docker run` and greets
right away. Stock MVS/CE has `DMN=1,CNSTR=(1,50,1)` in
`SYS1.PARMLIB(IEAIPS00)`, and with that minimum MPL of 1 the SRM keeps
swappable domain-1 started tasks (FTPD, `SETPFKEY`) swapped out for
about 30 s after the IPL: FTPD's first connection waited in the host's
listen backlog until then. The image raises the minimum to 10
(measured and pinned down by ftpd,
[ftpd#176](https://github.com/mvslovers/ftpd/issues/176)); CI checks
that FTPD greets within 10 s of mvsMF answering. Passive
mode answers with the container's own address (`PASVADR=ANY` in MVS/CE's
`FTPDPRM0`), so data connections work from the Docker host as well; the
passive ports 22000-22200 are not published.

### Disposable test instances: `mvsce-target`

`mvsce/mvsce-target` starts an instance of `mvsce` (MVS/CE, the default) or,
with `--dist tk5`, of `tk5`, waits until mvsMF answers and prints it as an
mbt 3 environment target; `down` removes it again, completely. What the
target says -- user, password, HLQ, the volume and classes for mbt, the
published ports -- comes from the image's `io.mvslovers.target.*` labels, so
each image carries its own; an `mvsce` image built before those labels gets
the MVS/CE values below. It runs the instance in one of two places, and
prints the same target either way:

| Where | How | Address and ports |
|-------|-----|-------------------|
| `--host SSH` (or `MVSCE_TARGET_HOST`) | Docker on that host; the script sends itself through `ssh HOST bash -s`, nothing is installed there | the address `ssh -G` resolves for the host, random host ports |
| locally, Docker present | Docker | `127.0.0.1`, random host ports (IPv4 only) |
| locally, no Docker (macOS) | Apple's `container`, the arm64 image natively; needs `python3` | the VM's own address (`192.168.64.x`), the native ports |

`MVSCE_TARGET_RUNTIME=docker|container` forces the local runtime.

```bash
eval "$(mvsce/mvsce-target up --host HOST)"   # or: up (locally); --dist tk5 for TK5
mbt target ping env --tso --wait 60     # TSO is up ~1.5 s after mvsMF
mbt test --mvs --target env
mvsce/mvsce-target down "$MVSCE_TARGET_NAME" --host HOST
```

| Command | Does |
|---------|------|
| `up [NAME] [--dist mvsce\|tk5] [--port N ...] [--wait SEC] [--pull always\|missing]` | start, wait for the authenticated `/zosmf/info` (default 120 s), print the target; on failure print the log tail and remove the instance |
| `status NAME` | print the target of a running instance |
| `down NAME` | stop it and check that it is gone |
| `list` | instances on that host, with distribution, address, ports, age, starter, task and owner |
| `reap [--older-than MIN]` | remove instances older than MIN minutes (default 240) |

`OWNER` is the Unix user that ran the script. To tell instances apart, `up`
records two more labels when the caller sets `MVSCE_TARGET_STARTER` (who
started the instance) and `MVSCE_TARGET_TASK` (the task it serves), both as
UUIDs: `io.mvslovers.target.starter` and `io.mvslovers.target.task`. `list`
shows them as `STARTER` and `TASK`, and shows `-` when they are not set. Only
`up` checks the two values; the other commands ignore them. With `--host`,
they are passed to the remote script explicitly.

A local file `~/.config/mvsce-target/env` (not in this repository), if it
exists, is sourced before the script reads its variables. It is the place to
map the variables of a calling tool onto these two, for example:

```sh
MVSCE_TARGET_STARTER=${MVSCE_TARGET_STARTER:-${CALLER_AGENT_ID:-}}
MVSCE_TARGET_TASK=${MVSCE_TARGET_TASK:-${CALLER_TASK_ID:-}}
```

The output is `export` lines by default, `.env` lines with `--env`, JSON
with `--json`:

| Variable | `mvsce` | `tk5` |
|----------|---------|-------|
| `MBT_TARGET_MVSMF_URL` | `http://<address>:<port of 8080>` | the same |
| `MBT_TARGET_MVSMF_USER` / `_PASSWORD` | `IBMUSER` / `SYS1` | `HERC01` / `CUL8TR` |
| `MBT_TARGET_HLQ` | `IBMUSER` | `HERC01` |
| `MBT_TARGET_VOLUME` | `WORK00` | `WORK01` |
| `MBT_TARGET_JOBCLASS` / `_MSGCLASS` | `A` / `H` (held, readable through mvsMF) | `A` / `H` (TK5 prints and purges class A at once) |
| `MBT_TARGET_TN3270_HOST` / `_PORT` / `_USER` / `_PASSWORD` | the TN3270 console, `IBMUSER` / `SYS1` | `HERC01` / `CUL8TR` |
| `MBT_TARGET_HERCULES_URL` / `_USER` / `_PASSWORD` | the Hercules web console, `hercules` / `hercules` | no login |
| `MVSCE_TARGET_NAME`, `_DIST`, `_RUNTIME`, `_IMAGE`, `_HERCULES_REF` | the instance, `mvsce` or `tk5`, `docker` or `container`, the image by digest, the Hercules commit | |
| `MVSCE_TARGET_FTP_PORT`, `_RDR_PORTS` | FTPD, and the ASCII/EBCDIC card readers | FTPD, the ASCII reader (TK5 has no EBCDIC one) |
| `MVSCE_TARGET_PORT_<N>` | for each `--port N`: where guest port N is reachable |

`--port N` (repeatable) makes another guest port reachable, for a server
the image does not run itself (e.g. one under test listening on 3305).
Under Docker it is published to a random host port, under Apple's
`container` it is N itself. Other instances reach it at the printed
address and port too: measured container to container on both runtimes
(Docker through the host's address and mapped port, Apple VM to VM).

At most six instances run per host under Docker and three under Apple's
`container` (`MVSCE_TARGET_MAX` overrides both). Under `container` each
idle instance costs about half a CPU core (measured below), which is
what the three is for; under Docker an instance took about 60 MB and
stayed far below a core on a 4-vCPU host, and its lowest CPU shares
leave the host's own work first. Each carries
the label `io.mvslovers.target=<name>` and leaves nothing behind (Docker:
`--rm` with its anonymous volumes; Apple's `container`: `--rm`, it creates
no volumes). `MVSCE_TARGET_IMAGE` selects any other image, e.g. `:dev`, and
overrides `--dist` (`MVSCE_TARGET_DIST`).

Under Apple's `container` each instance is a VM of its own, `512M` and 2
CPUs by default (`MVSCE_TARGET_MEMORY`, `MVSCE_TARGET_CPUS`). Measured on
an Apple M2 Pro Mac with 16 GB and 10 cores: `up` returns after about 6 s
(mvsMF answers 3 s after the start, at 1024M, 512M and 384M alike); at
512M the guest still reports about 500 MB available; four
instances started in parallel took 7–8 s and moved the host's free memory
from 19 % to 17 %, but each idle instance used about half a core (218 % of
one core for four), against 8–10 % per container under Docker on a Linux host.

Under Docker each instance runs with `--cpu-shares 2`, the lowest weight
(`MVSCE_TARGET_CPU_SHARES`), to lean a contended CPU towards other work
on the host. That buys less than the weight suggests: with systemd's
cgroup v2 the containers sit in `system.slice`, while processes started
from a login or tmux session sit in `user.slice`, and the two slices split
a contended host half and half whatever the containers' weight. Measured
on a 4-core Linux host, three CPU-bound loops in a container against three
in a login session, 10 s each, two runs: at weight 1024 the container got
1.82 and 1.83 cores and the session 1.60 and 1.56; at weight 2 the
container got 1.39 and 1.62 and the session 1.94 and 1.80. So the low
weight moves 0.2 to 0.45 of a core towards the session; the bulk of the
protection is the slice split, which needs root to change.

### Inside the image

- BREXX from `SYS2.LINKLIB` needs a `REGION`: without one the fetch fails
  `IEA703I 106-0C` (`0C` is storage); `REGION=4M` works.
- `SYS2.LINKLIB` is APF-authorized (`IEAAPF00`: `SYS2.LINKLIB MVS000`),
  but a module still has to be link-edited `AC(1)` to run authorized.

`docker logs` carries the Hercules log and the console hardcopy
(`/logs/hercules.log`, `/logs/mvslog.txt`), preceded by the host CPU and
followed by `[*] Hercules ended: exit code …` once Hercules quits. A wait
loop should therefore also stop as soon as the container is no longer
running, rather than waiting out its timeout.

Unlike stock MVS/CE the image runs Hercules with **one CPU** (`NUMCPU 1`):
with two, the IPL occasionally stalled around the second CPU. Start the
container with `-e MVSCE_NUMCPU=2` to get two back, or run
`MVSCE_NUMCPU=2 mvsce-target up`: that one checks, once mvsMF answers, that
Hercules has both CPUs online, and starts the instance again (up to three
times) if the IPL stalled. Only `up` asks Hercules for its CPUs, and only
with `MVSCE_NUMCPU` of 2 or more, so a plain `up` does not depend on the
Hercules console. `MVSCE_NUMCPU` is read by the mvsce image only: the tk5
image keeps one CPU, and `up --dist tk5` with `MVSCE_NUMCPU` of 2 or more is
refused before a container starts.

**Shutdown.** `SYS2.JCLLIB(SHUTFAST)` (or `SHUTDOWN`, with 5 minutes of
warnings) shuts MVS down and ends the container: measured with the
servers running, 61 s from submitting SHUTFAST through mvsMF to the
container's exit. Stock MVS/CE's `SCRIPTS/SHUTDOWN.RC` did neither here:
it stops TSO and VTAM but not UFSD, HTTPD and FTPD, so JES2 never reached
`$HASP099` and the shutdown stopped after `HALT NET`; and its `poweroff` is
armed on a `SIGP Stop` only a second CPU produces. The image adds
`P FTPD` / `P HTTPD` / `P UFSD` (one console line per pause: of two lines
typed within a second, MVS acts on the second only) and a `poweroff` on the
wait state CCC. The build shuts down that way with the servers up, so it
fails if the shutdown does not stop them.

The `mvsce IPL sample` workflow (manual dispatch) starts the image
on a dozen runners and reports per start whether mvsMF came up, how
Hercules ended and on which CPU — the diagnostic for
[brexx370#277](https://github.com/mvslovers/brexx370/issues/277).

## tk5

**Image:** `ghcr.io/mvslovers/tk5` (public; `mvsce-target up --dist tk5` starts one)

[TK5](https://www.prince-webdesign.nl/tk5) — Rob Prins' MVS 3.8j turnkey
system — in its **minimal configuration**, with the UFSD, HTTPD, mvsMF and
FTPD that TK5 Update 6 carries: for what `mvsce` cannot answer and
TK5-specific behaviour. TK5 installs its products itself; the image checks
them, makes the servers autostart in the minimal configuration and runs
TK5's own shutdown with them up.

| Component | Version | Where |
|-----------|---------|-------|
| [TK5](https://www.prince-webdesign.nl/tk5) | Update 6 (2026-11-30), minimal configuration | `/tk5`, as unpacked, without TK5's own Hercules builds and its PDF manuals |
| [Hercules](https://github.com/SDL-Hercules-390/hyperion) (SDL-Hyperion, `develop`) | `7607b082de` (4.10.0.11799) | `/opt/hercules` |
| [UFSD](https://github.com/mvslovers/ufsd) | 1.5.2 | `UFSD.LINKLIB` (volume TK5002) |
| [HTTPD](https://github.com/mvslovers/httpd) | 4.5.1 | `HTTPD.LINKLIB` (TK5002) |
| [mvsMF](https://github.com/mvslovers/mvsmf) | 1.4.1 | `MVSMF.LINKLIB` (TK5002) |
| [FTPD](https://github.com/mvslovers/ftpd) | 1.3.4 | `FTPD.LINKLIB` (TK5002) |

The levels are `ARG`s in `tk5/Dockerfile` and are checked against the
banners and `/zosmf/info` when the image is built: the TK5 page lists FTPD
1.3.2 for Update 6, the image runs 1.3.4 and says so. The product levels
follow TK5 Update 6; newer releases (UFSD 1.5.3 is the current one) are not
installed. Update 6's SMP inventory does not hold the four products: `TUFS152`,
`THTP451`, `TZMF141` and `TFTP134` are in neither CDS nor ACDS (`LIST CDS`,
`LIST ACDS`), while `TRKF211` (RAKF 2.1.1) is. A newer release would therefore
be a first SMP installation next to libraries SMP does not own, not an upgrade
of an installed FMID: a rehearsal of `DELETE` for the old FMID stops at the
`CHECK` step of the allocation job (RC 8). A new TK5 update is `TK5_UPDATE`, `TK5_URL` and
`TK5_SHA256` (the download page publishes no checksum, so it is pinned to the
one this image was built from). TK5's own `conf/`, `scripts/` and `dasd/`
stay as shipped: the image sets only the variables TK5 itself reads
(`CNSLPORT`, `HTTPPORT`, `RDRPORT`, `REP101A`, …) and IPLs the way TK5's
`mvs_ipl` does in daemon mode.

```bash
docker run -d --rm --name tk5 -p 2121:2121 -p 3270:3270 -p 8080:8080 \
  ghcr.io/mvslovers/tk5:dev
curl -u HERC01:CUL8TR 'http://localhost:8080/zosmf/info'
```

`/zosmf/info` answers `zosmf_full_version` once mvsMF is up; a release has
no `/zosmf/test`, which only development builds serve.

**Minimal configuration.** `REP101A=specific`, `CMD101A=02` (TK5 manual,
"Start MVS with a minimal configuration"): IEA101A is answered with
`R 00,CMD=02`, so TCAM, MF1, JRP and SNASOL do not start and the NCPs are
not loaded. `-e REP101A=default` gives the full TK5 back, the servers
included: the entrypoint empties CMD101A for it (TK5's full files have no
`02` suffix), and it runs TK5's `STARTSTD`. Measured on the Update 6 image:
mvsMF, TSO and FTP answer, and the servers come up with the full start. No
`CMD101A=` has to be passed by hand. To shut it down, wait for
`TK5 system initialization complete` (see Shutdown below).

**What `tk5/setup_tk5.py` does at build time** (no install, nothing is
copied from a release package):

- checks that the four load libraries hold their modules (`UFSD`, `UFSDCLNP`,
  `UFSDSSIR`, `UFSFMT`; `HTTPD`, `HTTPDM`, `HTTPDMTT`, `HTTPDSRV`; `MVSMF`;
  `FTPD`), with IEHLIST;
- adds `S UFSD`, `S HTTPD`, `S FTPD` to `SYS1.PARMLIB(STARTMIN)`, the start
  script of the minimal configuration, and the matching `P` commands to the
  minimal shutdown scripts `SDMIN*`. TK5's `STARTSTD` and `SDSTD*` already
  have them;
- raises domain 1's minimum MPL from 1 to 10 in `SYS1.PARMLIB(IEAIPS00)`;
- starts the servers and checks the banners and identities
  (`HTTPD004I STC IDENTITY SET TO HTTPD/USER`, `FTPD004I STC RUNS AS
  FTPD/STARTED`; `HTTPD004I` names the identity HTTPD asks for, not the
  group RAKF grants), the mvsMF level at `/zosmf/info`, the console route
  (`/zosmf/restconsoles/v1/log`: 401 without a login, 200 for `HERC01`, 403
  for `HERC03`; mvs-docker#44), an FTP login as `HERC01`, and that the one
  refusal each server makes at its start is the healthy one:
  `RAKF0004` for its reserved test user (`HTTPPRB` for HTTPD 4.5.1 and later,
  `?FTPDPRB` for FTPD). `HTTPD042W`, or a `RAKF0002` line for the test user,
  means the security system accepts any user ID, and fails the build;
- shuts TK5 down with its own scripts, the servers still up.

The configuration is TK5's own: the procedures `UFSD`, `HTTPD` and `FTPD` in
`SYS2.PROCLIB` with `D='SYS2.SYSINLIB'`, the members `HTTPPRM0` (port 8080,
the MVSMF routes with their `AUTH=`) and `FTPDPRM0` (port 2121) there, `UFSD.ROOT`
on `/` and `HTTPD.WEBROOT.UFS` on `/www`, as TK5 mounts them.

Users are TK5's own: `HERC01`/`CUL8TR` (ADMIN, RAKFADM), `HERC02`/`CUL8TR`
(ADMIN), `HERC03`/`PASS4U` and `HERC04`/`PASS4U` (USER), `IBMUSER`/`IBMPASS`
(ADMIN). The image's tests use `HERC01`/`CUL8TR`.

**Start.** TK5 runs its start script `SYS1.PARMLIB(STARTMIN)` (NET, JES2's
devices, the servers) from a JES2 automatic command, `$TA,I=30` in
`SYS1.JES2PARM(STARTMIN)`, 30 s after JES2's start; JES2 takes no interval
below 30 (`I=1` and `I=10`: `$HASP000 … INVALID SPECIFICATION`). The image's
`HERCULES_RC`, `local_conf/ipl.rc`, sets one Hercules automatic operator rule
and then calls TK5's `scripts/ipl.rc` unchanged: on `BSPSETPF ENDED`
(BSPPILOT is up) it enters `F BSPPILOT,SCRIPT=STARTMIN`; the script's first
command, `$CA,ALL`, cancels the waiting automatic command, so it runs once.
The servers that STARTMIN starts are the ones `setup_tk5.py` added to it,
so they come up at every IPL of the image; the build starts them itself
once, as it has to see them come up. With the servers that early TK5 showed
MVS/CE's SRM hold (TK5's `IEAIPS00` is MVS/CE's), so the image raises
domain 1's minimum MPL to 10 here as well, and `IPL_PAUSE=1` shortens the
pauses in `scripts/ipl.rc`.

Measured on the build host (4 cores, the CI steps run by hand against the
built image): mvsMF answers `/zosmf/info` 14 s after `docker run`, the FTP
greeting comes at the same time.

**Shutdown.** `SHUTDOWN` (TSO; the job `//SHUTDOWN EXEC SHUTDOWN`) runs TK5's
Hercules `scripts/shutdown`: 30 s, then BSPPILOT's `SHUTNOW` script, `$PJES2`,
`Z EOD`, `QUIESCE` and `poweroff`, and the container ends. TK5's minimal
shutdown scripts (`SYS1.PARMLIB(SDMIN*)`) stop TSO and VTAM but not our
servers, which kept JES2 from `$HASP099`; the image adds `IF FTPD` /
`COM P FTPD` / `ENDIF` (and HTTPD, then UFSD) to them. The full ones
(`SDSTD*`) stop the servers already. Measured with the servers running: 100 s
from submitting `SHUTDOWN` through mvsMF to the container's exit. The build
shuts down that way too.

**Shutdown of the full configuration (`REP101A=default`).** Wait for
`TK5 system initialization complete` in `docker logs` before you submit
`SHUTDOWN`. Submitted 41 s after that line, the job runs to
`IEE334I HALT EOD SUCCESSFUL` and the container exits with code 0 133 s after
the submission. Submitted earlier, while BSPPILOT still runs `STARTSTD`
(mvsMF answers about 20 s after `docker run`), BSPPILOT rejects the later
requests (`Script processor already active`, `This request ignored`) and the
container keeps running. The early case was measured by a review on the
Update 6 image; the 41 s case was measured on the image built from this
branch.

**Traps** (found running OFTPD tests in this image):

- mvsMF puts the submitting user on the job card: a job with `USER=HERC02`
  submitted as `HERC01` runs as `HERC01`. To run as another user, submit as
  that user.
- No `/tmp` (`UFSD.SCRATCH`) and no `/u/herc01` (`HERC01.UFSHOME`) in this
  image, the paths of the older one: both answer 404.
- The class `JESSPOOL` has a profile `*` with universal READ, so a test that
  needs an empty class does not fit this image.
- A started task's `SYSOUT=*` output is printed and purged at once (class
  A); only a held class such as `H` keeps it readable.
- A REXX `/*` comment in column 1 ends an in-stream `DD *`; use
  `DD DATA,DLM=@@`.
- RAKF's `USERS` member is read at the start of RAKF: a line it refuses
  (`RAKFUIDS2`) makes the table invalid for the next start too, so change
  users with RAKF's TSO commands, not by editing the member.

## vm370

`vm370/vm370-target` starts a disposable VM/370 Community Edition on this
host, from `rosspatterson/vm370:1.6.12` (Docker Hub; source
`RossPatterson/vm370_docker_builder`, Unlicense). The image is taken as is:
its Hercules, its disks and its configuration (`hercules.conf` inside the
image). It is for CMS work, not MVS; no MVS system runs in it.

```sh
vm370/vm370-target up [NAME] [--wait SEC]    # IPL, console freed; prints export lines
vm370/vm370-target status NAME
vm370/vm370-target cmd NAME <herccontrol arguments...>
vm370/vm370-target down NAME                 # clean CP shutdown, then the container goes
vm370/vm370-target list
vm370/vm370-target reap [--older-than MIN]   # default 240 minutes
```

`up` prints `VM370_TARGET_NAME` and the host ports of 3270, 8038 and 3505 on
127.0.0.1. `cmd` runs `herccontrol` inside the container with the arguments
given, so a console command comes with its expected pattern (`-w`) and its
timeout (`-t`); its exit status is `herccontrol`'s (1 on timeout).
`--wait SEC` (default 120) is the idle time per stage: herccontrol's `-t`
restarts on every new console line, so it does not bound the whole `up`.

| Guest | Port | Use |
|-------|------|-----|
| 3270 | `CNSLPORT 3270` | TN3270 console |
| 8038 | Hercules HTTP | `herccontrol`, the web console |
| 3505 | `000C` | card reader, SOCKDEV ASCII |

| Address | Device | Where it goes |
|---------|--------|---------------|
| `0009` | 3215-C console | the operator console, driven by `herccontrol` |
| `000A` | 1052 typewriter | NOPROMPT, not published |
| `000C` | 3505 reader, `localhost:3505` | card reader, SOCKDEV ASCII, `TRUNC EOF`; host port 3505 |
| `000D` | 3525 punch | `/opt/hercules/vm370/io/punch.txt` (ASCII) |
| `000E` | 1403 printer | `/opt/hercules/vm370/io/print1.listing` |
| `000F` | 1403 printer | `/opt/hercules/vm370/io/print2.listing` |
| `06A1`-`06A8` | 3350 | `vm50-1` to `vm50-8`, the system volumes |
| `06B0`, `06B1` | 3350 | `vm50u0` (CMSUSER minidisks), `vm50u1` (empty) |
| `09F0` | 3350 | `gccbrx.cckd`, GCCLIB and BREXX |
| `0480`, `0481`, `0580`, `0581` | 3420 tape | defined, not used by the example |

The punch and printer files are inside the container, in the `io` directory
of `/opt/hercules/vm370`; read them with
`docker exec vm370-NAME cat /opt/hercules/vm370/io/print1.listing`.

Users: `MAINTC`/`MAINTC` is the CMS user with the 191 A-disk read/write and
is the one to log on with. `OPERATOR`/`OPERATOR` is the operator; `down`
detaches a user still logged on (`#cp disc`), then logs `OPERATOR` on to shut
CP down. `MAINT`/`CPCMS` (system programmer, class E) is listed in the builder's
`sysprog.memo`, not used here. `CMSUSER` is in `hercules.conf`; its password
is not checked.

Example cycle. On the test host `up` took 6.6 to 7.4 s, and the logon reached
`Ready;` about 2 s after it was sent.

```sh
eval "$(vm370/vm370-target up)"
vm370/vm370-target cmd "$VM370_TARGET_NAME" "/logon maintc maintc" -w "^VM Community Edition" -t 60
vm370/vm370-target cmd "$VM370_TARGET_NAME" "/" -w "^Ready;" -t 60
vm370/vm370-target cmd "$VM370_TARGET_NAME" "/q cmslevel" -w "^Ready;" -t 60
#  -> VM/370 CMS Community Edition Version 1 Release 1.2
vm370/vm370-target cmd "$VM370_TARGET_NAME" "/logoff" -w "^VM/370 Online" -t 60
vm370/vm370-target down "$VM370_TARGET_NAME"
```

Notes from the measurements behind this script:

- IPL only after the CPU thread is up (`up` waits for `HHCAO001I`). An IPL
  sent as soon as the HTTP port answers crashed Hercules in all three tries
  (exit 139); with the wait it ran in all three.
- `down` shuts CP down (`HHCCP011I`) before the container is stopped; an
  unclean stop leaves `down` with exit status 1 after the removal.
- The label is `io.mvslovers.vm370`, not the one `mvsce-target` uses, so
  `mvsce-target` neither lists these instances nor reaps them. `list` and
  `reap` see every instance with this label on the host, whoever started
  it; run `reap` only with the owners in mind.
- Only this host so far: `up` runs locally under Docker, with no `--host`.

## Build

`hercules`, `mvs-dev`, `mvsce` and `tk5` are built and published by GitHub
Actions (on changes under their respective directories); `mvsce` and `tk5`
go to `:dev` and are promoted to `:latest` by hand (`promote.yml`), `mvsce`
after the IPL sample. The previous `:latest` stays reachable under the date
of the promotion and, if `keep_as` is given, under that name as well:
`mvsce:rakf-1` is the last image with the old RAKF, the red side of a
red/green test against RAKF 2.0.0
(`MVSCE_TARGET_IMAGE=ghcr.io/mvslovers/mvsce:rakf-1 mvsce-target up`).
A pull request that changes `mvsce/` builds and checks the image as well and
keeps its amd64 test image as a workflow artifact for three days; nothing is
pushed. `make` builds and tests locally:

```bash
# Build all images
make all

# Build individual images
make mvsce
make mvs-dev

# Push all images to ghcr.io
make publish

# Push individual images
make publish-mvsce
make publish-mvs-dev

# Smoke tests
make test-mvsce
make test-mvs-dev

# Cleanup
make clean
```

## Ports (mvsce)

| Port | Service |
|------|---------|
| 2121 | FTPD (control connection; passive data ports are not published) |
| 3270 | TN3270 (terminal access) |
| 3505 | JES2 ASCII socket reader |
| 3506 | JES2 EBCDIC card reader |
| 8080 | HTTPD + mvsMF REST API |
| 8888 | Hercules web console |

## Repository Structure

```text
mvs-docker/
├── hercules/          hercules image (SDL-Hyperion emulator, base image)
├── mvs-dev/           mvs-dev image (headless development container)
├── mvsce/             mvsce image (MVS/CE + UFSD + HTTPD + mvsMF + FTPD), mvsce-target
├── tk5/               tk5 image (TK5 Update 6, minimal; UFSD, HTTPD, mvsMF, FTPD as TK5 ships them)
├── vm370/             vm370-target (VM/370 CE from rosspatterson/vm370, for CMS work)
├── common/            shared scripts and configs
├── .github/workflows/ CI: hercules, mvs-dev, mvsce (build, IPL sample, promote)
├── Makefile           build/push/test automation (non-hercules images)
└── README.md
```

## Related Projects

| Project | Purpose |
|---------|---------|
| [SDL-Hyperion](https://github.com/SDL-Hercules-390/hyperion) | The Hercules S/370 emulator built into the `hercules` image |
| [hercules-helper](https://github.com/wrljet/hercules-helper) | Build automation used to compile Hercules |
| [crent370](https://github.com/mvslovers/crent370) | C runtime library for MVS 3.8j |
| [c2asm370](https://github.com/mvslovers/c2asm370) | Cross-compiler C to S/370 |
| [mvsmf](https://github.com/mvslovers/mvsmf) | z/OSMF REST API for MVS 3.8j |
| [mvsce](https://github.com/MVS-sysgen/docker-mvsce) | Base MVS/CE Docker image |
