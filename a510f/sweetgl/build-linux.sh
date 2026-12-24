#!/bin/bash
# A510F sweetgl on Linux: the same library as build.sh (macOS CI), with clang,
# ld64.lld and an iPhoneOS SDK, when GitHub has no Mac machine.
#
#   build-linux.sh setup TOOLS_DIR DL_DIR    once: SDK, Mesa, host shader tools
#   build-linux.sh build TOOLS_DIR OUT_DIR   sweetgl.dylib from this tree
#
# DL_DIR holds iPhoneOS16.5.sdk.tar.xz (github.com/theos/sdks), mesa-26.2.4.tar.xz
# (checksum in a510f-sweetgl.yml) and, unpacked by setup without installing them,
# the distribution's spirv-llvm-translator and libclc packages. Needs clang, lld,
# llvm, ninja and MESON (a meson with mako, packaging and yaml in its Python).
# SAILFISH: joranv1/ios-sailfish at the workflow's SAILFISH_SHA.
set -euo pipefail
H=$(cd "$(dirname "$0")" && pwd)
CMD=$1; mkdir -p "$2" "$3"; I=$(cd "$2" && pwd); A3=$(cd "$3" && pwd)
MESON=${MESON:-meson}; JOBS=${JOBS:-10}
SAILFISH=${SAILFISH:-/mnt/dane2/Claude/ref/sailfish-repo/tools/sweetgl}
SDK=$I/sdk/iPhoneOS16.5.sdk
export LC_ALL=C PATH="$(dirname "$(command -v "$MESON")"):/usr/bin:/bin"

if [ "$CMD" = setup ]; then
	mkdir -p "$I/sdk" "$I/root" "$I/bin"
	[ -d "$SDK" ] || tar xJf "$A3/iPhoneOS16.5.sdk.tar.xz" -C "$I/sdk"
	for p in "$A3"/*.pkg.tar.zst; do bsdtar -xf "$p" -C "$I/root"; done
	sed -i "s#^prefix=/usr\$#prefix=$I/root/usr#; s#=/usr/share\$#=$I/root/usr/share#" \
		"$I"/root/usr/lib/pkgconfig/*.pc "$I"/root/usr/share/pkgconfig/*.pc
	if [ ! -d "$I/mesa" ]; then
		tar xJf "$A3/mesa-26.2.4.tar.xz" -C "$I" && mv "$I/mesa-26.2.4" "$I/mesa"
		python3 -I "$H/mesa-fixup.py" "$I/mesa"
	fi
	export PKG_CONFIG_PATH=$I/root/usr/lib/pkgconfig:$I/root/usr/share/pkgconfig LD_LIBRARY_PATH=$I/root/usr/lib
	[ -f "$I/host/build.ninja" ] || "$MESON" setup "$I/host" "$I/mesa" --buildtype=release -Db_ndebug=true \
		-Dplatforms= -Degl=disabled -Dglx=disabled -Dgbm=disabled -Dgallium-drivers= -Dvulkan-drivers= \
		-Dopengl=false -Dgles1=disabled -Dgles2=disabled -Dllvm=enabled -Dshared-llvm=enabled \
		-Dmesa-clc=enabled -Dinstall-mesa-clc=true -Dprecomp-compiler=enabled -Dinstall-precomp-compiler=true \
		-Dtools=panfrost -Dbuild-tests=false -Dzstd=disabled -Dvalgrind=disabled -Dlibunwind=disabled \
		-Dlmsensors=disabled -Dshader-cache=disabled -Dperfetto=false -Dgallium-va=disabled \
		-Dgallium-rusticl=false -Dhtml-docs=disabled -Ddisplay-info=disabled -Dteflon=false > "$I/host-setup.log"
	T="src/compiler/clc/mesa_clc src/compiler/spirv/vtn_bindgen2 src/panfrost/clc/panfrost_compile"
	ninja -C "$I/host" -j "$JOBS" $T > "$I/host-build.log"
	for t in $T; do
		printf '#!/bin/sh\nLD_LIBRARY_PATH=%s exec %s "$@"\n' "$I/root/usr/lib" "$I/host/$t" > "$I/bin/$(basename "$t")"
		chmod +x "$I/bin/$(basename "$t")"
	done
	echo "tools ready in $I/bin"; exit 0
fi

O=$A3; B=$I/mesa-ios; M=$I/mesa
# A53=1: code made for the phone's Cortex-A53 cores (in order, 32 KB of instruction cache; r0p3: multiply erratum
# 835769) instead of the iPhone's, Mesa at -O2 instead of -O3; its own build folder, use another OUT_DIR too
CPU=(); MOPT=()
if [ "${A53:-0}" = 1 ]; then CPU=(-mcpu=cortex-a53 -mfix-cortex-a53-835769); MOPT=(-Doptimization=2); B=$I/mesa-ios-a53; fi
export PATH="$I/bin:$PATH"
# Mesa sources: only files that mesa-fixup.py or a header changed are touched (short rebuilds)
N=$I/mesa.new; rm -rf "$N"; mkdir -p "$N"
tar xJf "$(ls "${DL:-/mnt/dane2/Claude/iosbuild/dl}"/mesa-26.2.4.tar.xz)" -C "$N" --strip-components=1
python3 -I "$H/mesa-fixup.py" "$N" > /dev/null
rsync -rlc --delete "$N/" "$M/"; rm -rf "$N"
python3 -I "$H/adapt.py" "$SAILFISH" "$O/src"
XT=(-target arm64-apple-ios16.0 -isysroot "$SDK")
q() { [ $# = 0 ] || printf "'%s', " "$@"; }
cat > "$O/ios-cross.txt" <<EOF
[binaries]
c = ['clang', $(q "${XT[@]}")]
cpp = ['clang++', $(q "${XT[@]}")]
objc = ['clang', $(q "${XT[@]}")]
c_ld = 'lld'
cpp_ld = 'lld'
objc_ld = 'lld'
ar = 'llvm-ar'
strip = 'llvm-strip'
pkg-config = 'false'

[built-in options]
c_args = [$(q "${CPU[@]}")'-I$H/include']
cpp_args = [$(q "${CPU[@]}")'-I$H/include', '-fno-sized-deallocation']

[host_machine]
system = 'darwin'
subsystem = 'ios'
cpu_family = 'aarch64'
cpu = 'arm64'
endian = 'little'
EOF
# the option list of build.sh, so both builds stay the same
OPT=$(sed -n '/meson setup "$B" "$M"/,/^fi/p' "$H/build.sh" | tr -d '\\' | tr '\n\t' '  ' | sed 's/.*ios-cross.txt"//; s/ fi *$//')
[ -f "$B/build.ninja" ] || "$MESON" setup "$B" "$M" --cross-file "$O/ios-cross.txt" $OPT "${MOPT[@]}" > "$O/setup.log"
ninja -C "$B" -j "$JOBS" $(ninja -C "$B" -t targets all | grep -o '^src/[^:]*[.]a' | sort -u) > "$O/mesa.log"
# ld64.lld takes the first library that has a symbol: libmesa before the compilers' stand-ins for it
LIBS=$( { find "$B/src/mesa" -name '*.a' | sort; find "$B/src" -name '*.a' ! -name '*_standalone.a' ! -path "$B/src/mesa/*" | sort; } )
echo "$LIBS" > "$O/libs.txt"
llvm-nm -g "$(find "$B/src" -name 'libglapi_bridge.a' | head -1)" > "$O/bridge.nm"
python3 -I - "$B/compile_commands.json" > "$O/mesa-defines.rsp" <<'EOF'
import json, shlex, sys
e = [x for x in json.load(open(sys.argv[1])) if x["file"].endswith("state_tracker/st_manager.c")][0]
print("\n".join(shlex.quote(a) for a in shlex.split(e["command"]) if a.startswith("-D")))
EOF
python3 -I "$O/src/gen-dispatch.py" "$O/src/ios-dispatch.txt" "$M/include" "$O/bridge.nm" "$O/src/dispatch.c"
python3 -I "$H/gen-worker.py" "$O/src/ios-dispatch.txt" "$M/include" "$O/src/eagl.h" "$O/src/dispatch.c" "$O/src/worker.c"
INC="-I$H/include -I$H -I$O/src -I$M/include -I$M/src -I$M/src/mesa -I$M/src/mapi
	-I$M/src/gallium/include -I$M/src/gallium/auxiliary -I$M/src/gallium/drivers
	-I$M/src/gallium/winsys -I$B/src -I$B/src/mesa -I$B/src/mapi"
PIDS=()
for f in "$O/src/sweetgl" "$O/src/eagl" "$O/src/layerdump" "$O/src/dispatch" "$O/src/worker" "$H/sweet_drm_pan"; do
	clang "${XT[@]}" "${CPU[@]}" -O2 -Wall -fvisibility=hidden ${SGL_DEFS:-} @"$O/mesa-defines.rsp" $INC -c "$f.c" -o "$O/$(basename "$f").o" 2> "$O/$(basename "$f").err" &
	PIDS+=($!)
done
for p in "${PIDS[@]}"; do wait "$p" || { cat "$O"/*.err | grep -A3 error | head -40; exit 1; }; done
printf '_sweetgl_init\n_sweetgl_create\n_sweetgl_make_current\n_sweetgl_destroy\n_sweetgl_selftest\n' > "$O/exports.txt"
clang++ "${XT[@]}" -fuse-ld=lld -dynamiclib -Wl,-dead_strip -Wl,-adhoc_codesign \
	-install_name /usr/lib/sweetgl.dylib -Wl,-exported_symbols_list,"$O/exports.txt" \
	-o "$O/sweetgl.dylib" "$O"/{sweetgl,sweet_drm_pan,eagl,layerdump,dispatch,worker}.o $LIBS \
	-framework IOKit -framework CoreFoundation -framework IOSurface -framework OpenGLES \
	-framework CoreGraphics -lobjc -lc++
python3 -I "$H/adhoc-sign.py" "$O/sweetgl.dylib"
SIZE=$(stat -c %s "$O/sweetgl.dylib")
[ "$SIZE" -le 67108864 ] || { echo "sweetgl.dylib is $SIZE bytes, over 64 MiB"; exit 1; }
cp "$O/sweetgl.dylib" "$O/sweetgl-unpadded.dylib"
truncate -s 64M "$O/sweetgl.dylib"
echo "built $O/sweetgl.dylib ($SIZE bytes, padded to 64 MiB)"
