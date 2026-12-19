# Install on Linux or WSL2

English · [简体中文](../zh-CN/install/linux.md) · [Documentation](../README.md)

Ergora provides the CLI and local console. Install the control plane, then configure the tools and services your project needs. [Windows installation](windows.md) · [Current scope](../PLAN.md)

Follow the [getting started guide](../getting-started.md) to install a preset and freeze the selected workflow.

If you already have a local candidate, you can start with an [exact PR/MR review package](../review/materials.md): freeze complete Git objects, original requirements, explicit callers and ancestor rules without registering a project or logging into a model. You can also use `review collect` to bind an explicit GitHub/GitLab source through read-only access, then verify the package offline. Automatic domain review and posting feedback remotely are implemented separately.

## Install in a clean environment

The basic requirements are Linux, Git, Python 3.11+ and venv / pip. On Ubuntu 24.04, you can install the system prerequisites first:

This guide installs the `v0.2.0` tag. In an existing clone, select that tag before running the installer. Historical release tags retain their original packaged definitions. If you need a build from a specific acceptance record or the [Getting Started](../getting-started.md) guide, clone the repository and run `git checkout --detach FULL_COMMIT_SHA` before running `scripts/install.sh`.

```bash
sudo apt-get update
sudo apt-get install -y ca-certificates curl git python3 python3-venv
git clone --branch v0.2.0 https://github.com/inferiorMouse/Ergora.git
cd Ergora
bash scripts/install.sh
export PATH="$HOME/.local/bin:$PATH"
ergora ui web
```

Sign in to the local console. Web assets and graph components ship in the Python package; Node, a runtime CDN and a frontend build are not required. The installer places the application in `~/.local/share/ergora-app/venv` and the command in `~/.local/bin/ergora`. Runtime data defaults to the separate `~/.local/share/ergora/` directory; use `ERGORA_HOME` or the global `--home` option to select a persistent directory. Containers should persist these directories and the business repository. [Console sign-in](../operations/services.md#sign-in-to-the-local-console)

If Python is already available, you can also install into your own environment:

```bash
python3 -m venv .venv
.venv/bin/pip install '.[web]'
.venv/bin/ergora ui web
```

### Choose an installation profile

The default profile is `control`. From the source directory, run `bash scripts/install.sh --profile development` or `--profile research`; on Windows, use `-Profile`, as described in the [Windows guide](windows.md).

|Profile|Installed SDKs|Additional setup|
|---|---|---|
|`control`|Web console|The selected Agent CLI and authentication; local projects can start with SQLite and manual operations|
|`development`|Web console|Selected development tools and credentials|
|`research`|Web console|Trusted evaluators. Provision GPU tools for the selected workload.|

After installation, run `ergora tools profiles` to view recipes from the same source; the local API is `GET /api/installation-profiles`. These descriptions are installation recipes. Check `ergora doctor --project PROJECT` and task acceptance separately for actual status. Installation profiles do not start services, log into models or run training. An installed SDK does not establish service connectivity, tool authentication or validated results.

### Prepare offline dependencies

In a connected environment, prepare all build/runtime wheels for the target OS, Python version and architecture, then install in a matching environment. Run the following commands from the source directory; you may choose a different cache directory:

```bash
mkdir -p "$HOME/.local/share/ergora-tools/wheels"
python3 -m pip wheel --wheel-dir "$HOME/.local/share/ergora-tools/wheels" \
  '.[web]' setuptools wheel
PIP_NO_INDEX=1 PIP_FIND_LINKS="$HOME/.local/share/ergora-tools/wheels" \
  bash scripts/install.sh --profile research
```

The installer still uses pip to read the local source and cache. If a compatible wheel or build dependency is missing, pip fails visibly; complete the cache and retry. The offline cache does not include external Agents, reference-service binaries, system packages or models; prepare them separately according to their instructions. Windows also uses pip's `PIP_NO_INDEX`/`PIP_FIND_LINKS` environment variables and wheels built for Windows.
