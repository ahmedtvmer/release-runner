"""Allow invoking the CLI via ``python -m release_runner``."""

from release_runner.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
