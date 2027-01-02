"""What every server command is given."""

from dataclasses import dataclass

from npd.paths import Paths
from npd.runner import Runner
from npd.server_settings import ServerSettings


@dataclass(frozen=True)
class Server:
    paths: Paths
    settings: ServerSettings
    runner: Runner
