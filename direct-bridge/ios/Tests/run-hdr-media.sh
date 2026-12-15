#!/bin/zsh
set -euo pipefail
cd "${0:A:h}/.."
scratch=$(mktemp -d "${TMPDIR:-/tmp}/hdr-media.XXXXXX")
trap 'rm -rf "$scratch"' EXIT
xcrun --sdk macosx swiftc -swift-version 5 -target arm64-apple-macos14.4 \
    GenshinStream/Core/{StreamProtocol,Connection}.swift GenshinStream/Network/ClientDiagnostics.swift \
    GenshinStream/Media/{NativeMedia,PhoneExposure,PlaybackTimeline,StreamRecorder}.swift Tests/HDRMediaTests.swift \
    -o "$scratch/hdr-tests"
cd "$scratch"
fixture() {
    ffmpeg -v error -f lavfi -i 'testsrc2=size=640x360:rate=60:duration=0.5' \
        -c:v hevc_videotoolbox -allow_sw 0 -profile:v "$2" -pix_fmt "$3" -g 60 -bf 0 \
        -color_primaries "$4" -color_trc "$5" -colorspace "$6" -b:v 8M \
        -bsf:v hevc_metadata=aud=insert -f hevc "$1.hevc"
}
fixture sdr main nv12 bt709 bt709 bt709
fixture hdr main10 p010le bt2020 smpte2084 bt2020nc
fixture sdr10 main10 p010le bt709 bt709 bt709
fixture pq8 main nv12 bt2020 smpte2084 bt2020nc
fixture hlg10 main10 p010le bt2020 arib-std-b67 bt2020nc
./hdr-tests
for i in 0 1 2; do
    name=sdr
    [[ $i == 1 ]] && name=hdr
    ffprobe -v error -select_streams v:0 -count_frames \
        -show_entries stream=profile,pix_fmt,color_space,color_transfer,color_primaries,nb_read_frames \
        -of csv=p=0 "segment-$i.mov" > "tags-$i"
    cat "tags-$i"
    if [[ $name == hdr ]]; then
        grep -qx 'Main 10,yuv420p10le,bt2020nc,smpte2084,bt2020,30' "tags-$i"
    else
        grep -qx 'Main,yuv420p,bt709,bt709,bt709,30' "tags-$i"
    fi
    ffmpeg -xerror -v error -i "segment-$i.mov" -map 0:v:0 -c:v copy \
        -bsf:v hevc_mp4toannexb -f hevc "recorded-$i.hevc"
done
python3 - <<'PY'
import pathlib, re
def slices(path):
    return [n for n in re.split(rb'\x00\x00+\x01', pathlib.Path(path).read_bytes())
            if n and ((n[0] >> 1) & 63) <= 31]
for index, name in enumerate(['sdr', 'hdr', 'sdr']):
    expected = slices(name + '.hevc')
    assert expected and expected == slices(f'recorded-{index}.hevc')
print('Passed VideoToolbox HEVC SDR → Main 10 PQ → SDR renderer and passthrough MOV verification.')
PY
