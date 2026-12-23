# Instructions for coding agents

This repository builds Arch Linux packages from pinned recipes and publishes them as a pacman
repository. `README.md` describes usage, settings and the update rules; read it first.

- `packages/<pkgbase>/`: `recipe/` (submodule or custom files), optional `package.yaml`, `patches/`
  and `trusted-keys/`
- `archrepo/`: the Python tool. All logic lives here, the workflows only call it, and everything
  except publishing to GitHub has to work locally.
- `trusted-keys/`, `aur-maintainers.yaml`: decide which updates reach `master` without a review

Checks: `python -m pytest` (needs `gpg` and `ssh-keygen`) and `actionlint` for workflows.
Local builds: `python -m archrepo build <name>`, with `--arch aarch64` for ARM (emulated, slow).

Never edit files in the `recipe/` folder of a submodule. Use patches or `package.yaml`.

## Adding a package

1. Add the submodule as described in the README, with `-b master` (AUR) or `-b main` (Arch GitLab).
   The folder is named after the `pkgbase`, which can differ from the package name.
2. Check that all dependencies are in the official repositories or in this one.
3. Check whether the license allows redistribution. This repository is public. If it does not, or it
   is unclear, ask before adding the package.
4. Check that `makepkg --printsrcinfo` prints exactly the recipe's `.SRCINFO`. Otherwise automatic
   updates are rejected until the maintainer fixes it; mention that.
5. **Evaluate the commit signatures** (below) and suggest suitable keys to the user.
6. Add the AUR maintainer and co-maintainers to `aur-maintainers.yaml`, the maintainer first.
7. **Ask whether the package should also be built for aarch64** (Raspberry Pis with Arch Linux ARM), and
   say what to expect (below). If so, add it to the `packages` of aarch64 in `config.yaml`. Without a
   clear yes it stays x86_64 only.
8. Build the package locally, for each architecture it is enabled for.

### Evaluating aarch64 support

- Does the recipe list `aarch64` or `any`? If not, makepkg is told to ignore that, which is often enough
  for programs built from source.
- Do not rely on that list. Look for hard-coded architectures in the `PKGBUILD` (`amd64`, `x86_64`,
  `x64`) in download URLs, build targets and paths. `oras` lists aarch64, but always builds for amd64.
  Such recipes need a patch.
- Do all dependencies exist in Arch Linux ARM? Once the package is enabled, check with
  `python -m archrepo plan --arch aarch64 <name>`.
- After building, check with `file` that the binaries in the package really are for aarch64.

### Evaluating commit signatures

Commits signed with a trusted key may change anything in a recipe without a review, so a key is only
suitable if all of this is true:

- The newest commits are signed, and signing is consistent, not a one-off.
- The signer is the current AUR maintainer or a co-maintainer.
- The key is neither expired nor revoked.
- The key is published somewhere that belongs to the signer, such as their GitHub account
  (`https://github.com/<user>.gpg`, `https://github.com/<user>.keys`), or on a key server that
  verifies addresses (keys.openpgp.org). The signature alone does not prove who made it.
- The signatures verify with the published key.

```sh
cd packages/<name>/recipe
# Who signed what? %GK is the key, "N" means unsigned, "E" that the key is missing.
git log -25 --format='%h %ad %G? %GK %an <%ae>' --date=short
curl -s 'https://aur.archlinux.org/rpc/v5/info?arg[]=<pkgname>'    # Maintainer, CoMaintainers

# GPG: verify in a separate keyring
export GNUPGHOME=$(mktemp -d)
curl -sL https://github.com/<user>.gpg | gpg --import
git verify-commit HEAD
gpg --armor --export-options export-minimal --export '<fingerprint of the signing key>!' > <user>.asc

# SSH
echo "trusted $(cat <user>.pub)" > /tmp/signers
git -c gpg.ssh.allowedSignersFile=/tmp/signers verify-commit HEAD
```

Report the result to the user: who signs, since when, fingerprint, and where the key is published.
If it is suitable, **suggest** adding it as `packages/<name>/trusted-keys/<user>.asc` or `.pub`, with
only that one key in the file.

- Never add a key without the user's approval.
- Never add somebody else's key to the global `trusted-keys/`, which applies to all packages.
- If there is no suitable key, say so. Updates then have to pass the version and hash rule.
