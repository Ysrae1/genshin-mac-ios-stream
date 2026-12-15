#!/bin/zsh
set -euo pipefail
cd "${0:A:h}/.."
scratch=$(mktemp -d "${TMPDIR:-/tmp}/stream-recorder.XXXXXX")
trap 'rm -rf "$scratch"' EXIT

if [[ "${1:-}" == "--full-rate" ]]; then
    size=2622x1206
    codec=(-preset ultrafast -threads 3 -b:v 160M -minrate 160M -maxrate 160M -bufsize 160M)
    params="nal-hrd=cbr:"
else
    size=320x180
    codec=(-preset veryfast)
    params=""
fi
export STREAM_TEST_SIZE="$size"
xcrun --sdk macosx swiftc -O -swift-version 5 \
    GenshinStream/Core/StreamProtocol.swift GenshinStream/Media/StreamRecorder.swift \
    Tests/StreamRecorderTests.swift -o "$scratch/recorder-tests"
cd "$scratch"
ffmpeg -v error -f lavfi -i "testsrc2=size=${size}:rate=60:duration=1" \
    -c:v libx264 -pix_fmt yuv420p "${codec[@]}" \
    -x264-params "${params}aud=1:repeat-headers=1:keyint=30:scenecut=0:bframes=0:slices=2" -f h264 source.h264
ffmpeg -v error -f lavfi -i "testsrc2=size=${size}:rate=60:duration=1" \
    -c:v libx265 -pix_fmt yuv420p -preset ultrafast \
    -x265-params "aud=1:repeat-headers=1:keyint=30:open-gop=0:scenecut=0:bframes=0:pools=2:log-level=error" -f hevc source.hevc
ffmpeg -v error -f lavfi -i 'aevalsrc=0.1*sin(2*PI*440*t)|0.1*sin(2*PI*880*t):s=48000:d=1' \
    -ac 2 -c:a pcm_f32le -f f32le source.f32
./recorder-tests "$scratch"
for i in 0 1 2; do
    expected=h264
    if [[ $i == 1 ]]; then expected=hevc; fi
    [[ $(ffprobe -v error -select_streams v:0 -count_packets -show_entries stream=codec_name,nb_read_packets -of csv=p=0 "part-$i.mov") == "$expected,60" ]]
    ffmpeg -xerror -v error -i "part-$i.mov" -map 0:v:0 -f null - \
        -map 0:a:0 -c:a pcm_f32le -f f32le "part-$i.f32"
    cmp source.f32 "part-$i.f32"
done
print 'Passed AVC → HEVC → AVC three MOV segments, 180 frames and identical PCM.'
ffmpeg -xerror -v error -i part-1.mov -map 0:v:0 -c:v copy -bsf:v hevc_mp4toannexb -f hevc recovered.hevc

ffprobe -v error -show_streams -show_format -of json recorded.mov > tracks.json
ffprobe -v error -select_streams v:0 -show_packets -show_entries packet=pts_time,flags -of json recorded.mov > video.json
ffmpeg -xerror -v error -i recorded.mov -map 0:v:0 -f null - \
    -map 0:v:0 -c:v copy -bsf:v h264_mp4toannexb -f h264 recovered.h264 \
    -map 0:a:0 -c:a pcm_f32le -f f32le recovered.f32
python3 - <<'PY'
import json, pathlib, re, os
width,height = map(int,os.environ["STREAM_TEST_SIZE"].split("x"))
print("Source",width,height,"Mbps",round(pathlib.Path("source.h264").stat().st_size*8/1000000,1))

def slices(path):
    units = re.split(rb'\x00\x00+\x01', pathlib.Path(path).read_bytes())
    if path.endswith('.hevc'):
        return [u for u in units if u and ((u[0] >> 1) & 63) <= 31]
    return [u for u in units if u and (u[0] & 31) in (1, 5)]

hevc = slices('source.hevc')
assert hevc and slices('recovered.hevc') == hevc, 'HEVC slice data was changed'
print(f'Passed {len(hevc)} identical HEVC slices.')
source = slices('source.h264')
assert source and slices('recovered.h264') == source, 'H.264 slice data was changed'
assert pathlib.Path('source.f32').read_bytes() == pathlib.Path('recovered.f32').read_bytes(), 'PCM differs'
tracks = json.loads(pathlib.Path('tracks.json').read_text())
v, = [s for s in tracks['streams'] if s['codec_type'] == 'video']
a, = [s for s in tracks['streams'] if s['codec_type'] == 'audio']
assert (v['codec_name'], v['width'], v['height']) == ('h264', width, height)
assert (a['sample_rate'], a['channels']) == ('48000', 2)
assert abs(float(a['start_time']) - float(v['start_time'])) < .001
assert abs(float(tracks['format']['duration']) - 1) < .025
packets = json.loads(pathlib.Path('video.json').read_text())['packets']
assert len(packets) == 60 and 'K' in packets[0]['flags'] and 'K' in packets[30]['flags']
for i, packet in enumerate(packets):
    expected = (i // 3 * 50 + [0, 20, 30][i % 3]) / 1000
    assert abs(float(packet['pts_time']) - expected) < .001, (i, packet, expected)
print(f"Passed MOV decode, {len(source)} identical H.264 slices, 60 source PTS, 48,000 stereo PCM frames.")
PY
