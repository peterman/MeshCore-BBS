"""Run the MeshCore BBS as an openHop repeater plugin.

openHop (https://github.com/openhop-dev/openhop_repeater) installs plugins as
Python wheels into an isolated virtualenv and supervises them as separate
processes (see openHop's docs/plugins.md). This package is the glue between
that plugin contract and the unchanged BBS core:

- openHop starts the console script `meshcore-bbs-openhop` with the working
  directory and `$OPENHOP_PLUGIN_DATA` pointing at the plugin's persistent
  data directory.
- The plugin configuration is `$OPENHOP_PLUGIN_DATA/config.json`, owned by
  openHop's settings dialog. It holds the SAME keys as the BBS config.yaml
  (JSON is valid YAML); missing keys get the normal BBS defaults.
- The BBS connects to one of openHop's Companion frame servers over TCP
  (default 127.0.0.1:5000), exactly like any other MeshCore client.

`build_config()` turns the openHop JSON into an effective BBS config dict:
relative paths are anchored at the data directory (instead of the app root,
which inside a wheel would be the venv) and logging goes to stdout, which
openHop captures in logs/plugin.log.
"""

from importlib.metadata import PackageNotFoundError, version

PLUGIN_ID = "meshcore-bbs"

try:
    __version__ = version("meshcore-bbs-openhop")
except PackageNotFoundError:  # running from a source checkout
    __version__ = "dev"
