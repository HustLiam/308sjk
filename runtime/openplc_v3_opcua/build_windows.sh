#!/usr/bin/env bash
# Run with the dedicated scratch tree's portable MSYS2 bash.exe.
set -euo pipefail
export PATH=/usr/local/bin:/usr/bin:/bin

if [ "$#" -ne 2 ]; then
    echo 'Usage: build_windows.sh SCRATCH_ROOT WINDOWS_GIT' >&2
    exit 2
fi

work=$(cygpath -u "$1")
git=$(cygpath -u "$2")
if ! [ "$work/msys64" -ef / ]; then
    echo 'Use the scratch tree’s own portable MSYS2 bash.exe' >&2
    exit 2
fi
if [ "$("$git" -C "$work/open62541" rev-parse HEAD)" != '978b806c06192c853e02c6114c7e2985ba548a1c' ]; then
    echo 'Expected the pinned open62541 v1.4.11 source' >&2
    exit 2
fi

# The MSYS POSIX socket headers provide SO_REUSEADDR without SO_REUSEPORT.
platform="$work/open62541/arch/eventloop_posix.c"
sed -i '/^UA_EventLoopPOSIX_setReusable(/,/^}/s/^#ifndef UA_ARCHITECTURE_WIN32$/#if !defined(UA_ARCHITECTURE_WIN32) \&\& defined(SO_REUSEPORT)/' "$platform"
# This OPC TCP-only test build needs neither UDP registration nor multicast
# support (the SDK's POSIX UDP backend expects Linux's struct ip_mreqn).
sed -i '/\/arch\/eventloop_posix_udp\.c/d' "$work/open62541/CMakeLists.txt"
sed -i '/\/\* Add the UDP connection manager \*\//,/udpCM);/d' "$work/open62541/plugins/ua_config_default.c"

cmake -G 'Unix Makefiles' -S "$work/open62541" -B "$work/ua-build" \
    -DCMAKE_INSTALL_PREFIX=/usr/local -DCMAKE_BUILD_TYPE=MinSizeRel \
    -DCMAKE_POLICY_VERSION_MINIMUM=3.5 -DPython3_EXECUTABLE=/usr/bin/python3 -DGIT_EXECUTABLE="$git" \
    -DUA_ARCHITECTURE=posix -DUA_BUILD_EXAMPLES=OFF -DUA_BUILD_UNIT_TESTS=OFF \
    -DUA_ENABLE_ENCRYPTION=OFF -DUA_ENABLE_PUBSUB=OFF -DUA_ENABLE_PUBSUB_INFORMATIONMODEL=OFF \
    -DUA_ENABLE_SUBSCRIPTIONS=ON -DBUILD_SHARED_LIBS=OFF
cmake --build "$work/ua-build" --parallel 6
cmake --install "$work/ua-build"

cd "$work/openplc/webserver"
bash scripts/compile_program.sh blank_program.st
test -f core/openplc.exe
