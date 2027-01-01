# Connect IQ SDK: layout, pinning and licence handling

## The SDK is never in this repository or in an image

Garmin's Connect IQ SDK agreement does not permit redistribution. Therefore:

- no SDK file is committed to this repository;
- no image built from this repository contains SDK files;
- the operator downloads the SDK, or mounts an archive they already have.

One exception is the CI compiler, which is fetched at build time rather than
mounted: `.github/scripts/monkeyc-build` downloads the pinned Garmin archive into
the runner's `$HOME` and extracts only the compiler files. It is never copied
into the repository or an image; see [Building in CI](#building-in-ci).

The harness reads the SDK location from `CIQ_SDK_HOST_PATH` on the host and mounts
it read-only at `/opt/ciq-sdk` (`CIQ_SDK_MOUNT` inside the container). It cannot
use the mount directly: `monkeyc` rewrites `$SDK/bin/default.jungle`, and the
operator's SDK must not be mutated. At container start `entrypoint.sh` therefore
copies the mount to `CIQ_SDK_WORKDIR` (`/tmp/ciq-sdk`) and exports
`CIQ_SDK_ROOT` to the copy. `e2e.sdk` also honours `CIQ_SDK_PATH` as an alias,
because the acceptance criteria in issue #365 use that name.

If the SDK is missing, unreadable, or is the wrong version, the runner container
exits with code `78` and a message that names the variable to set and the expected
layout. It does not fall back to a "best effort" build: results from an unknown
SDK cannot be compared with anyone else's.

## Accepted layout

```text
<CIQ_SDK_HOST_PATH>/
  version.txt                  or bin/version.txt
  linux/bin/monkeyc            or bin/monkeyc
  linux/bin/monkeydo           or bin/monkeydo          (optional)
  windows/bin/simulator.exe    or bin/simulator.exe     (optional)
  devices/<device>/compiler.json
                           or  bin/devices, Devices, linux/bin/Devices, ...
```

Both spellings are accepted because the Linux SDK archive and the Windows SDK
archive use different directory layouts, and a contributor may have either.

- `monkeyc` is required: the runner compiles the PRG from the checkout. It is a
  shell wrapper around `monkeybrains.jar`, so the runner image installs a
  headless JRE; a host that runs `monkeyc` directly needs Java 11 or newer.
- `monkeydo` is required to launch the app in the simulator.
- `simulator.exe` is required for `ui`-tier scenarios only. Protocol-tier scenarios
  can build and assert without it (`e2e sdk-check` reports it as absent).
- the device definitions for the device under test are required to compile at
  all; see [Device definitions](#device-definitions) and
  [Device-scoped jungle](#device-scoped-jungle).

## The entrypoint is in the image, the harness is mounted

`entrypoint.sh` runs from the image, while `tests/runner` is bind-mounted at
`/work`. Changing the harness therefore does **not** change the entrypoint:
restarting an existing image runs the old startup logic against the new checks.
That produced a misleading failure in practice — an image built before
`link-fonts` existed left the font pack unstaged, and the new `sdk-check`
reported "no Connect IQ device fonts are usable … does not exist", pointing at
the fonts while the real cause was the stale image.

After changing `entrypoint.sh`, the `Dockerfile` or anything else baked into the
runner image:

```bash
docker compose build runner
docker compose up -d
```

To make the mismatch self-evident, `entrypoint.sh` writes the SHA-256 of its own
bytes to `/run/ciq-entrypoint.sha256` at start. `preflight` compares that with
the mounted copy and reports `docker.entrypoint` as a failure naming the rebuild
command, and `sdk-check` warns about it before the font check runs, so a stale
image is not mistaken for a missing pack.

## Writable copy at container start

The mount is read-only by design, but the compiler is not: `monkeyc` writes
`bin/default.jungle` into the SDK, and a read-only SDK fails every build with

```text
ERROR: fenix7: Error occurred while processing application jungle file:
/opt/ciq-sdk/linux/bin/default.jungle (Read-only file system)
```

`entrypoint.sh` copies `CIQ_SDK_MOUNT` to `CIQ_SDK_WORKDIR` (`/tmp/ciq-sdk`) and
exports `CIQ_SDK_ROOT` to the copy before anything compiles. The copy is
recreated on every container start, so a changed SDK is picked up by restarting
the container. The repository's CI does the same on the runner: `monkeyc-build`
downloads the pinned SDK to `$HOME/.Garmin/ConnectIQ/Sdks/<archive>` and compiles
from that writable copy (see [Building in CI](#building-in-ci)).

`CIQ_SDK_ROOT` is also declared in the **image environment**, pointing at the
copy. `docker exec` starts a new process from the image config and never sees
the entrypoint's `export`, so without the image default every command driven
through `exec` - exactly how a driver would use the runner - fails with
"Connect IQ SDK not configured" even though the copy and the linked device
definitions are there. `CIQ_SDK_ROOT` and `CIQ_SDK_WORKDIR` must stay equal; a
test asserts it.

Two consequences worth knowing:

- the copy occupies the size of the SDK in the container's writable layer for as
  long as the container exists (`preflight` requires 5 GiB free disk);
- do **not** solve a read-only error by mounting the SDK read-write. The mount is
  the operator's copy of a licence-restricted download; the compiler rewriting it
  would make runs non-repeatable.

## Device definitions

`monkeyc -d <device>` resolves the device from the user-level Connect IQ
directory, not from the SDK path. Passing `-d fenix7` against a perfectly valid
mount therefore fails until the definitions are visible at
`$HOME/.Garmin/ConnectIQ/Devices`:

```text
Cannot find device: fenix7
```

`depends_on`-style folklore is not needed: `entrypoint.sh` runs
`python -m e2e link-devices`, which finds the definitions and stages them in
**two** places, because two toolchains read them. It looks, in order, at:

1. `CIQ_DEVICES_ROOT`, when set (it must look like a definitions root);
1. `/opt/ciq-devices`, the mount fed by `CIQ_DEVICES_HOST_PATH`;
1. `<sdk>/Devices`, `<sdk>/devices`, `<sdk>/bin/...`, `<sdk>/linux/...`,
   `<sdk>/linux/bin/...`, `<sdk>/windows/bin/...`;
1. a bounded walk (three levels) for a `devices` directory that contains at
   least one device subdirectory with `compiler.json`.

If none is found the container exits with code `78` and a message that lists
every path it searched — a missing definition is a configuration error, not a
build failure to decode later. The repository's CI commits a reduced set at
`.github/ConnectIQ/Devices`; that set is usable here because the harness
compiles a jungle scoped to the device under test, see
[Device-scoped jungle](#device-scoped-jungle).

Both staged locations are required, and each one alone breaks a different
consumer:

| Path | Consumer | If it is missing |
| --- | --- | --- |
| `$HOME/.Garmin/ConnectIQ/Devices` | Linux `monkeyc` / `monkeydo` | every build fails with `Cannot find device: <device>` |
| `<WINEPREFIX>/drive_c/users/<user>/AppData/Roaming/Garmin/ConnectIQ/Devices` | `simulator.exe` under Wine | the simulator opens an `Error` window with no device, so the whole `ui` tier renders nothing |

The Linux path is a copy, because the compiler may write caches there. The Wine
path is a symlink to that copy, so there is exactly one set of files; where
symlinks are unavailable it falls back to a copy. `WINEPREFIX` defaults to
`$HOME/.wine`, and the per-user directory follows the UNIX user name the same
way Wine derives it.

`python -m e2e link-devices` is also useful outside the container; `--target`
overrides the Linux destination, and the Wine link follows it. On a restart the
container re-runs the whole staging step, so both paths are re-asserted.

## Device fonts

The simulator resolves every face it draws from
`$HOME/.Garmin/ConnectIQ/Fonts`, and the Wine prefix's `ConnectIQ/Fonts` for
`simulator.exe`. The SDK archive does **not** ship them: `find <sdk> \( -iname
'*.fnt' -o -iname '*.ttf' \)` finds only the assets of `samples/Analog`. With the
directory empty the app crashes on its first draw with
`Error: Invalid Font Specified` and the screen stays on the watch face — on the
native simulator and under Wine alike.

They come from a working Connect IQ installation: `%APPDATA%\Garmin\ConnectIQ\Fonts`
on Windows, which holds the `.cft` compiled faces (plus `.ttf` sources and `.md5`
sidecars) that `Devices/<device>/simulator.json` names by filename.

Staging mirrors the device definitions. The source is, in order:

1. `CIQ_FONTS_ROOT`, when set (it must contain `.cft` or `.ttf` files);
1. `/opt/ciq-fonts`, the mount fed by `CIQ_FONTS_HOST_PATH`;
1. `$HOME/.Garmin/ConnectIQ/Fonts` itself, when an operator already populated it.

`entrypoint.sh` runs `python -m e2e link-fonts`, which copies the pack to
`$HOME/.Garmin/ConnectIQ/Fonts` and links that directory into the Wine prefix.
Both locations are required, exactly as for the devices:

| Path | Consumer | If it is missing |
| --- | --- | --- |
| `$HOME/.Garmin/ConnectIQ/Fonts` | native `linux/bin/simulator` | `Invalid Font Specified` on the first draw |
| `<WINEPREFIX>/drive_c/users/<user>/AppData/Roaming/Garmin/ConnectIQ/Fonts` | `simulator.exe` under Wine | the same crash |

The home path must hold real files: `simulator.exe` did not resolve a symlink
_chain_ (prefix -> home -> read-only mount) and still raised
`Invalid Font Specified`, while it does read a single symlink to the copied
directory, the same way it reads the device definitions.

A missing, empty or face-less directory is a hard failure at container start
(`exit 78`), and `run --update-goldens` refuses without it, naming the directory:
a capture from a crashed render must never become a baseline.

`python -m e2e link-fonts` stages the pack from `--mount` (or the sources above)
into `--target` and the Wine prefix.

### Licensing

The fonts are licensed Garmin assets, exactly like the SDK: mount or copy them
from a working installation, never commit them, never bake them into an image,
and never fetch them from a third party.

## Device-scoped jungle

`monkey.jungle` declares configuration for every supported device, and
`monkeyc` validates every device qualifier it finds. Compiling the full file
therefore needs an SDK whose device database contains all of them. A reduced
SDK — including the set committed at `.github/ConnectIQ/Devices` — fails with

```text
ERROR: /work/monkey.jungle:449: 'edge550' is not a valid device / family qualifier.
ERROR: /work/monkey.jungle:450: 'edge550' is not a valid device / family qualifier.
```

`e2e build` and `e2e run` therefore generate a jungle for the device under test
before compiling, with the same logic as `.github/scripts/monkeyc-build`:

- keep the `base` section and the selected device's section;
- follow `$(device.` cross references transitively — for example
  `venu3.excludeAnnotations = $(approachs50.excludeAnnotations)` also keeps
  `approachs50`;
- drop every other device section, while comments, blank lines and non-path
  settings (`project.typecheck`) are copied verbatim;
- rewrite every path that refers to the checkout to an absolute path rooted at
  the checkout: `project.manifest`, path-valued `project.*` settings,
  `resourcePath` and `sourcePath` entries, and the variables they reference.
  `monkeyc` resolves a relative path in a jungle file against _that file's_
  directory, and the checkout may be read-only, so the generated file cannot
  live in the project root;
- write the result to `<artifacts>/build/<device>.jungle`, outside the possibly
  read-only checkout.

The generated jungle is portable: it does not depend on the directory it was
written to, and it never needs write access to the checkout.

The harness therefore no longer requires a complete SDK to compile: it needs the
device definitions for the device under test, not for the whole matrix. The
build output records which jungle was used and why.

A complete SDK can still compile the full jungle deliberately. `--jungle <path>`
is honoured by `e2e build` and `e2e run` and uses the file verbatim, so the SDK
must define every device the file names:

```bash
cd tests/runner
python -m e2e build --device fenix7 --jungle ../../monkey.jungle
```

If `monkeyc` rejects a qualifier anyway, the harness replaces the raw compiler
dump with a message that names the missing device, says that the SDK's device
set is narrower than the jungle, and points at `--device` and this document.

## Developer key

`monkeyc` refuses to compile without `-y <key>`:

```text
The private key was not specified. Use command line option: -y.
```

`e2e build` and `e2e run` therefore generate a throwaway RSA key per invocation:
`openssl genrsa 4096` followed by `openssl pkcs8 -topk8 -outform DER -nocrypt`,
written to `<artifacts>/keys/` with mode `0600` and deleted when the command
ends. It is ephemeral by design: it signs a build for the simulator, it is not
the Connect IQ store key, it is never committed and it is never reused.
`--developer-key <file>` remains the override when a stable key is needed.

## Version pinning

`tests/config/sdk.version` pins three things:

```text
version = 9.3.1
sdk_archive = connectiq-sdk-lin-9.3.1-2026-12-07-7ab200325
sdk_sha256 = 3547bb543c276a1bdf9a5c28638ebec83cb473cd92174994c2e08297882488f4
```

`version` is what the runner validates against the mounted SDK's `version.txt`;
a mismatch is a hard error that names both versions. `sdk_archive` is the Garmin
archive the same SDK is published as. It carries the release build stamp, so it
cannot be derived from the version: CI builds both the download URL and the
`$HOME/.Garmin/ConnectIQ/Sdks/<archive>` directory from it. `sdk_sha256` is the
archive's SHA-256, checked before extraction; bump all three together.

Bump both lines deliberately and in the same change as any app behaviour that depends
on the new SDK. Record why in the commit message: the harness exists to make
regressions visible, and a floating SDK would make "it passed last week"
meaningless.

### Building in CI

A GitHub-hosted runner has no operator SDK to mount. `.github/scripts/monkeyc-build`
therefore downloads

```text
https://developer.garmin.com/downloads/connect-iq/sdks/<sdk_archive>.zip
```

into a temporary file and verifies it against `sdk_sha256` **before** extracting
anything. It then extracts the eight compiler files from the archive's `bin/`
directory (`monkeyc`, `monkeybrains.jar`, `api.db`, `api.debug.xml`, `api.mir`,
`compilerInfo.xml`, `projectInfo.xml`, `version.txt`) and checks the extracted
`version.txt` against the pin. It only downloads when that directory is absent,
fails with the URL in the message when the download fails (and with the actual
digest when the archive is not the pinned one), and has no vendored fallback.
The archive is fetched from Garmin and never redistributed by us, which is why
this is preferable to committing the compiler. The SDK home must contain only
downloaded SDKs: `.github/ConnectIQ/Devices` is the only directory copied from
the checkout into `$HOME/.Garmin/ConnectIQ`, and `.github/ConnectIQ/` is
git-ignored apart from `Devices/` and `NOTICE` for that reason.

Every device job downloads and verifies its own copy. There is deliberately **no
`actions/cache`**: a pull-request-triggered workflow that writes a cache is what
CodeQL's high-severity cache-poisoning alert objects to, and restricting the key
would not remove the surface. The pinned SHA-256 is what makes an unverified
download from a URL safe to compile with.

Measured on a GitHub-hosted `ubuntu-24.04` runner at this change: the download,
the SHA-256 check and the extraction added **~1.6 s** to the `fenix847mm` job
(23:02:10.81 -> 23:02:12.39 UTC on 2026-12-14), so a cache was not worth its
attack surface.

## Checking your setup

```bash
cd tests/runner
export CIQ_SDK_ROOT=/opt/garmin/connectiq-sdk-9.3.1   # or CIQ_SDK_PATH
export CIQ_FONTS_HOST_PATH=/home/<user>/.Garmin/ConnectIQ/Fonts   # or link-fonts
python -m e2e sdk-check
python -m e2e link-devices
python -m e2e link-fonts
```

Expected output names the root, the version (and the pin), `monkeyc`, `monkeydo`,
the simulator, the device definitions and the font pack, or explains exactly
which of those is missing. Inside the stack the same commands run from
`entrypoint.sh` after the SDK has been copied to its writable path; a missing
font pack stops the container rather than producing a run that renders nothing.
If the entrypoint reports itself stale, rebuild the image before reading the font
diagnosis — see [The entrypoint is in the image](#the-entrypoint-is-in-the-image-the-harness-is-mounted).

## Why the module also knows about the simulator

The simulator can only be driven from Windows or Wine. The SDK layout is the only
place the harness learns where `simulator.exe` lives, so `e2e.sdk` validates both
tools. See [simulator-driver.md](simulator-driver.md) for the driver itself.

## What an operator must not do

- Do not commit SDK files, `.prg` files or SDK licences.
- Do not commit the device font pack either: it is licensed Garmin content.
  Mount it (`CIQ_FONTS_HOST_PATH`) or copy it into the environment.
- Do not add an SDK download step to a Dockerfile: the SDK must arrive at run time,
  from the operator's own licence holder. (CI downloads it into the runner's
  `$HOME` at build time, never into the repository or an image; see
  [Building in CI](#building-in-ci).)
- Do not mount the SDK read-write to work around the compiler writing into it;
  the entrypoint copy exists for that, and it keeps the mounted download intact.
- Do not pin a "latest" SDK tag: the version pin is part of the test definition.
