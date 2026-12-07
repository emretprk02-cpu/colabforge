#!/usr/bin/env bash
SOURCE="$0"
while [ -L "$SOURCE" ]; do
    DIR="$(cd -P "$(dirname "$SOURCE")" && pwd)"
    TARGET="$(readlink "$SOURCE")"
    case "$TARGET" in
        /*) SOURCE="$TARGET" ;;
        *) SOURCE="$DIR/$TARGET" ;;
    esac
done
ROOT_DIR="$(cd -P "$(dirname "$SOURCE")" && pwd)"
exec bash "$ROOT_DIR/launch-app.sh"
