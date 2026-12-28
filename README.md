# archrepo

Builds Arch Linux packages from pinned recipes (AUR, official or custom) and publishes them as a
pacman repository. Packages are hosted in a GitHub release, the database on GitHub Pages.

## Using the repository

Requires pacman 6.1 or later for `CacheServer`.

```sh
curl -O https://schich.tel/archrepo/pschichtel.gpg
gpg --show-keys pschichtel.gpg   # verify the fingerprint
sudo pacman-key --add pschichtel.gpg
sudo pacman-key --lsign-key <fingerprint>
```

`/etc/pacman.conf`:

```ini
[pschichtel]
SigLevel = Required
CacheServer = https://github.com/pschichtel/archrepo/releases/download/$arch
Server = https://schich.tel/archrepo/$arch
```

The same configuration works on x86_64 and, for a selection of packages, on Arch Linux ARM (aarch64, e.g.
a Raspberry Pi 5).

## Adding a package

The folder must be named like the recipe's `pkgbase`.

```sh
# AUR
git submodule add -b master --name foo https://aur.archlinux.org/foo.git packages/foo/recipe
# official package
git submodule add -b main --name foo https://gitlab.archlinux.org/archlinux/packaging/packages/foo.git packages/foo/recipe
# custom package
mkdir -p packages/foo/recipe && $EDITOR packages/foo/recipe/PKGBUILD
```

To remove a package, delete its folder (`git rm`).

- **Patches:** `packages/foo/patches/*.patch` are applied to the recipe in name order (`git apply`,
  paths relative to `recipe/`). To patch upstream sources, add the source patch and the `PKGBUILD`
  change with such a patch.
- **Dependencies** on other packages of this repository are detected through package names and
  `provides`. AUR dependencies have to be added as packages, too.
- **Settings** are optional and go to `packages/foo/package.yaml`:

| Field | Default | Meaning |
|---|---|---|
| `install` | `[]` | Packages installed before makepkg resolves dependencies, e.g. to pick a JDK |
| `setup` | `[]` | Commands run as root after that, e.g. `archlinux-java set java-21-openjdk` |
| `check` | `true` | Run `check()` |
| `rebuild` | `0` | `2` turns `pkgrel=1` into `1.2`. Removed by updates to a newer version |
| `cache` | `[]` | Kept between builds: `ccache`, `go`, `cargo`, `gradle`, `sbt`, `build-dir` (makepkg's build directory) |
| `free_disk` | `false` | Remove preinstalled software from the GitHub runner first |
| `runner` | `{}` | GitHub runner label by architecture, e.g. `{x86_64: my-runner}`. The default is in `config.yaml` |
| `timeout_minutes` | `120` | Limit for makepkg, at most 330 |

### Architectures

`config.yaml` lists the architectures. `packages` limits an architecture to the listed packages, without it
all are built. `exclude` leaves out packages and wins over `packages`. x86_64 builds everything that is not
excluded, aarch64 only what is listed. Excluding a published package removes it from the repository of
that architecture.

To add a package for the Raspberry Pis, add its name to the `packages` of aarch64. If its recipe does not
list the architecture, makepkg is told to ignore that; whether it really builds has to be tried.

Each architecture has its own plan, builds, database and release and is built natively, in parallel and
independently of the others. `any` packages are built once per architecture. Dependencies on other
packages of this repository have to be enabled for the architecture, too.

### When packages are built

A package is built when its **build key** changes: the content of the recipe, its patches, and
`install`, `setup`, `check` and `rebuild`. Everything else is left alone and causes no downloads.

- Replaced files stay in the release for 7 days, for clients which have not updated their database yet.
  A daily run deletes them afterwards.
- Published files never change. If a recipe changes without a new version, increase `rebuild`.
- Packages are not rebuilt when a dependency changes. Increase `rebuild` if they need to be.
- A failed build is not repeated until its key, its settings or the build tool change. To retry it anyway, start the workflow
  manually, or locally use `--retry-failed`. Timeouts and download problems are retried on every run.
- `-git` packages follow the pinned recipe, not upstream commits.

## Automatic updates

Every hour from 07:17 to 22:17 (Europe/Berlin), the workflow *Update recipes* moves pinned recipes to
their newest upstream commit, pushes that to `master` and starts the build. It does this only if the
package still has the same maintainer and co-maintainers in the AUR, and **every** new commit is
acceptable:

- **Signed** with a trusted key. Such a commit may change anything.
- **Or harmless:** same author as the pinned commit, and only the values of `pkgver`, `pkgrel` and the
  checksums change. `pkgver` must increase and keep its format, so `1.2.3` cannot become a commit id.
  A new `pkgrel` alone is not enough, for example if a published file was replaced.
  Git commit ids in sources (`#commit=`) do not count as checksums. The author is no proof of origin,
  anyone who may push can enter any name.

In both cases, `.SRCINFO` must be exactly what `makepkg --printsrcinfo` generates, and the patches must
still apply. Anything else is shown as a notice in the workflow run and left to Renovate's pull request.
The rule cannot tell whether a new upstream release itself is trustworthy.

```sh
python -m archrepo update --dry-run     # what would be updated, and why not
python -m archrepo update foo           # commit the update locally
```

The summary of each *Update recipes* run lists all updates and why they were not made. Pull requests have the
same list in the summary of their *Packages* run. It uses the rules, keys and maintainers of `master`.

The workflow has two jobs. The first one evaluates the `PKGBUILD`s and has no write access. The second one
may push. It never evaluates a `PKGBUILD` and checks all rules again. It only relies on the first job for the
comparison with `.SRCINFO`.

**Trusted keys** are `.asc` (GPG, `gpg --armor --export`) or `.pub` (SSH) files:

- `trusted-keys/` applies to all packages.
- `packages/foo/trusted-keys/` applies only to `foo`.

Expired keys stop working. If a key is revoked or its owner loses it, delete the file.

**Maintainers** and co-maintainers of new packages are recorded by the first update run. If anyone is
added, removed or swapped, all automatic updates of the package stop, even signed ones. Have a look at the
package, then merge Renovate's pull request, or run `python -m archrepo maintainers foo` and commit.

Renovate's pull requests also update that list, so a change of maintainers shows up in their diff. This only
works with a self-hosted Renovate which allows the commands in its global configuration:

```js
allowedCommands: [
  "^python3 -m pip install --quiet -r requirements\\.txt$",
  "^python3 -m archrepo maintainers packages/[a-z0-9@._+-]+/recipe$",
],
```

## Running locally

Needs `podman`, `git`, Python 3.14 with PyYAML, and `gpg` for signing. GitHub is not involved.

```sh
git submodule update --init
python -m archrepo plan                 # what would be built, and why
python -m archrepo build foo            # build foo and the dependencies it needs
python -m archrepo run --jobs 2         # build everything that changed, update the repository
python -m archrepo run foo --sign-key <key id>
```

The result is a complete repository in `.archrepo/repo`, logs are in `.archrepo/<architecture>/logs`:

```ini
[pschichtel]
SigLevel = Optional TrustAll
Server = file:///path/to/archrepo/.archrepo/repo/$arch
```

The architecture is that of the machine, `--arch aarch64` selects another one. This needs emulation and is
slow. Arch's `qemu-user-static-binfmt` lacks a flag that `sudo` needs in containers, so override it:

```sh
sed 's/:FP$/:FPC/' /usr/lib/binfmt.d/qemu-aarch64-static.conf | sudo tee /etc/binfmt.d/qemu-aarch64-static.conf
sudo systemctl restart systemd-binfmt
```

If podman does not work rootless, set `ARCHREPO_PODMAN="sudo podman"`. Tests: `python -m pytest`, needs
`gpg` and `ssh-keygen`.

## GitHub setup

1. Create the environment `repo`, restrict it to the `master` branch and add the secret
   `SIGNING_KEY`: an armored private key without passphrase (`gpg --armor --export-secret-keys`).
2. After the first successful run, serve Pages from the root of the `gh-pages` branch.
3. Keep immutable releases disabled, files are added to one release continuously.
4. Install the Renovate app. It opens one pull request per package that was not updated automatically.
5. If `master` is protected, allow GitHub Actions to push to it, for automatic updates.

Pull requests only build. Merging publishes the packages built in the pull request without
building them again. Builds from forks are never reused. Do not use self-hosted runners for
pull requests from forks: recipes are arbitrary code.
