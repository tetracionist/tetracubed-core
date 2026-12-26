#!/usr/bin/env bash
# Build the mod for one Minecraft version, or list the versions it's built for.
#
#   ./build.sh 26.2          -> build/libs/tetracubed-core-<mod>+26.2.jar
#   ./build.sh 26.2 --test   also boot a real server with it (see smoke_test.py)
#   ./build.sh --list        every supported version, as JSON
set -euo pipefail
cd "$(dirname "$0")"

OLDEST=26.2       # every stable release from here up...
ALSO='1.21.10'    # ...plus these

fetch() { curl -fsSL --retry 3 "$1"; }

if [ "${1:-}" = --list ]; then
  newer=$(fetch https://meta.fabricmc.net/v2/versions/game | jq -r '.[] | select(.stable) | .version' \
    | { cat; echo "$OLDEST"; } | sort -Vu | sed -n "/^${OLDEST//./\\.}\$/,\$p")
  printf '%s\n' $ALSO $newer | jq -Rnc '[inputs]'
  exit
fi

version=${1:?usage: build.sh <minecraft version> [--test] | --list}
fabric_api=$(fetch https://maven.fabricmc.net/net/fabricmc/fabric-api/fabric-api/maven-metadata.xml \
  | sed -n "s:.*<version>\(.*+${version//./\\.}\)</version>.*:\1:p" | sort -V | tail -1)
[ -n "$fabric_api" ] || { echo "Fabric API isn't out for Minecraft $version yet" >&2; exit 1; }

./gradlew build "-Pminecraft_version=$version" "-Pfabric_api_version=$fabric_api"

if [ "${2:-}" = --test ]; then
  python3 smoke_test.py "$version" "$fabric_api"
fi
