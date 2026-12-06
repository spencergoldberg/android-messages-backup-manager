"""Allow running via `python -m android_messages_backup_manager`."""

from android_messages_backup_manager.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
