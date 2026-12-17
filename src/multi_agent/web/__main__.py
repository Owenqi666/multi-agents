"""Launch the local workspace HTTP service."""

import argparse
from pathlib import Path

import multi_agent
from multi_agent.adapters.codex_isolation import default_codex

from .server import WorkspaceServer
from .workspace import Workspace


def main() -> int:
    parser = argparse.ArgumentParser(description="Serve the local workspace API.")
    parser.add_argument("--repository", required=True, type=Path)
    parser.add_argument("--data-dir", required=True, type=Path)
    parser.add_argument(
        "--read-only-database",
        type=Path,
        metavar="FILE",
        help="view a sealed database archive",
    )
    parser.add_argument("--frontend-dist", type=Path, metavar="DIR")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--codex-bin", default=default_codex())
    parser.add_argument("--claude-bin", default="claude")
    parser.add_argument("--tool-directory", action="append", type=Path, default=[])
    parser.add_argument("--runtime-read-path", action="append", type=Path, default=[])
    args = parser.parse_args()
    if not 0 <= args.port <= 65535:
        parser.error("--port must be between 0 and 65535")
    try:
        workspace = Workspace.open(
            args.repository, args.data_dir, read_only_database=args.read_only_database
        )
        executables = {"codex": args.codex_bin, "claude": args.claude_bin}
        for provider, executable in executables.items():
            if "/" in executable:
                executables[provider] = str(Path(executable).expanduser().absolute())
        with WorkspaceServer(
            args.port,
            workspace,
            executables,
            tool_directories=tuple(
                str(path.expanduser().resolve()) for path in args.tool_directory
            ),
            runtime_read_paths=tuple(
                str(path.expanduser().resolve()) for path in args.runtime_read_path
            ),
            frontend_dist=args.frontend_dist
            or Path(multi_agent.__file__).resolve().parents[2] / "frontend" / "dist",
        ) as service:
            print(service.origin, flush=True)
            try:
                service.serve_forever()
            except KeyboardInterrupt:
                pass
    except (OSError, ValueError) as error:
        parser.error(str(error))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
