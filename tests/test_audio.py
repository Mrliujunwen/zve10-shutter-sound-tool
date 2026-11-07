"""Offline tests only: no device imports or USB discovery."""
import hashlib
import io
import json
import math
from pathlib import Path
import shutil
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch
import wave

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import audio_codec as audio


def pcm_wav(values, bits=16, channels=1, rate=24000):
    payload = bytearray()
    for frame in values:
        frame = (frame,) if channels == 1 else frame
        for value in frame:
            payload.extend(bytes([value]) if bits == 8 else int(value).to_bytes(bits // 8, 'little', signed=True))
    target = io.BytesIO()
    with wave.open(target, 'wb') as output:
        output.setnchannels(channels)
        output.setsampwidth(bits // 8)
        output.setframerate(rate)
        output.writeframes(bytes(payload))
    return target.getvalue()


class AudioPreparationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.folder = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def prepare(self, raw, name='相机音效.WAV'):
        path = self.folder / name
        path.write_bytes(raw)
        return audio.prepare_audio(path)

    def test_pcm_bit_depths_and_stereo_mean_preserve_amplitude(self):
        # All formats represent +/-4096 in PCM16; stereo mean represents 1024.
        for bits in (8, 16, 24, 32):
            factor = 2 ** (bits - 16)
            unsigned = 128 if bits == 8 else 0
            positive = round(4096 * factor) + unsigned
            negative = round(-4096 * factor) + unsigned
            with self.subTest(bits=bits):
                mono = self.prepare(pcm_wav([positive, negative] * 124, bits=bits))
                decoded = audio.decode_native(mono.data)
                self.assertEqual(decoded[:2], [4096, -4096])
                left, right = round(4096 * factor) + unsigned, round(-2048 * factor) + unsigned
                stereo = self.prepare(pcm_wav([(left, right)] * 124, bits=bits, channels=2))
                self.assertEqual(audio.decode_native(stereo.data)[:124], [1024] * 124)
                self.assertTrue(all(control < 16 for control in stereo.data[::32]))

    def test_resampling_rates_duration_and_preview_format(self):
        for rate in (8000, 16000, 24000, 44100, 48000, 96000):
            with self.subTest(rate=rate):
                result = self.prepare(pcm_wav([3000] * (rate // 20), rate=rate))
                self.assertAlmostEqual(result.duration_seconds, 0.05)
                with wave.open(io.BytesIO(result.preview_wav), 'rb') as preview:
                    self.assertEqual((preview.getnchannels(), preview.getsampwidth(), preview.getframerate()), (1, 2, 24000))
                    self.assertEqual(preview.getnframes(), 1200)
                    values = struct.unpack('<1200h', preview.readframes(1200))
                self.assertLess(max(abs(value - 3000) for value in values), 20)

    def test_lowpass_rejects_alias_above_destination_nyquist(self):
        source = [12000 * math.sin(2 * math.pi * 18000 * n / 48000) for n in range(4800)]
        converted = audio.resample_to_24k(source, 48000)[100:-100]
        rms = math.sqrt(sum(value * value for value in converted) / len(converted))
        self.assertLess(rms, 30)  # Over 49 dB rejection relative to the source tone.

    def test_one_second_and_zero_padding_roundtrip(self):
        result = self.prepare(pcm_wav([1000] * 24000))
        self.assertEqual(len(result.data), 24832)
        self.assertEqual(result.duration_seconds, 1)
        binary = self.prepare(result.data, '再次导入.BIN')
        self.assertEqual(binary.data, result.data)
        self.assertEqual(binary.duration_seconds, 1)
        self.assertEqual(binary.preview_wav, result.preview_wav)
        bad = bytearray(result.data)
        bad[-1] = 1
        with self.assertRaisesRegex(ValueError, '超过 1 秒'):
            self.prepare(bytes(bad), '过长.bin')

    def test_reject_long_wav_without_truncation(self):
        for rate in (8000, 96000):
            with self.subTest(rate=rate), self.assertRaisesRegex(ValueError, '最长为 1 秒'):
                self.prepare(pcm_wav([1] * (rate + 1), rate=rate))

    def test_reject_invalid_bin_lengths_headers_and_size(self):
        for raw in (bytes(32), bytes(65), bytes(24896), bytes([0x20]) + bytes(63), bytes([0x09]) + bytes(63)):
            with self.subTest(length=len(raw), header=raw[0]), self.assertRaises(ValueError):
                self.prepare(raw, 'invalid.bin')

    def test_bin_preserved_and_preview_saturates_without_wrapping(self):
        raw = bytes([0x18] + [127] * 31) * 2
        result = self.prepare(raw, '预测器.bin')
        self.assertEqual(result.data, raw)
        with wave.open(io.BytesIO(result.preview_wav), 'rb') as wav:
            values = struct.unpack('<62h', wav.readframes(62))
        self.assertEqual(values[0], 32512)
        self.assertEqual(values[1:], (32767,) * 61)

    def test_reject_invalid_wav_and_unsupported_formats(self):
        valid = pcm_wav([100] * 62)
        cases = [valid[:-1], b'not wav', valid + b'junk']
        for format_tag in (3, 6, 7):
            changed = bytearray(valid)
            struct.pack_into('<H', changed, 20, format_tag)
            cases.append(bytes(changed))
        bad_alignment = bytearray(valid)
        struct.pack_into('<H', bad_alignment, 32, 4)
        cases.append(bytes(bad_alignment))
        for raw in cases:
            with self.subTest(first=raw[:24]), self.assertRaises(ValueError):
                self.prepare(raw)
        with self.assertRaises(ValueError):
            self.prepare(valid, 'sound.mp3')

    def test_pcm_extensible_and_reject_float_subformat(self):
        payload = struct.pack('<62i', *([4096 << 16] * 62))
        fmt = struct.pack('<HHIIHHHHI', 0xfffe, 1, 24000, 96000, 4, 32, 22, 32, 4)
        guid = bytes.fromhex('0100000000001000800000aa00389b71')
        chunks = b'fmt ' + struct.pack('<I', 40) + fmt + guid + b'data' + struct.pack('<I', len(payload)) + payload
        raw = b'RIFF' + struct.pack('<I', len(chunks) + 4) + b'WAVE' + chunks
        result = self.prepare(raw)
        self.assertEqual(audio.decode_native(result.data)[:62], [4096] * 62)
        with self.assertRaises(ValueError):
            self.prepare(raw.replace(guid, bytes([3]) + guid[1:]))

    def test_empty_oversized_and_unicode_path(self):
        with self.assertRaises(ValueError):
            self.prepare(b'')
        with self.assertRaises(ValueError):
            self.prepare(bytes(audio.MAX_SOURCE_BYTES + 1), 'oversized.bin')
        result = self.prepare(pcm_wav([128], bits=8), '中文 空格 快门.wav')
        self.assertIn('中文 空格 快门.wav', result.source_path)
        self.assertEqual(result.title, '中文 空格 快门')
        self.assertEqual(hashlib.sha256(result.data).hexdigest(), result.sha256)
        self.assertIsInstance(result.preview_wav, bytes)

    @unittest.skipUnless(audio.asset_available('native-shutter.bin'), 'Optional private Sony resource is not distributed')
    def test_optional_native_asset_hash(self):
        native = audio.prepare_native_builtin()
        self.assertEqual((len(native.data), native.sha256), (1216, audio.NATIVE_SHA256))

    @unittest.skipUnless(audio.asset_available('c2-recorded-shutter.bin'), 'Optional private recording is not distributed')
    def test_optional_recorded_asset_hash(self):
        recorded = audio.prepare_recorded_builtin()
        self.assertEqual((len(recorded.data), recorded.sha256), (7232, audio.RECORDED_SHA256))

    def test_public_demo_and_asset_provenance(self):
        demo = audio.prepare_demo_builtin()
        self.assertIn('非 C2', demo.title)
        self.assertEqual(demo.duration_seconds, 0.18)
        self.assertNotIn(demo.sha256, (audio.NATIVE_SHA256, audio.RECORDED_SHA256))
        manifest = json.loads(audio.asset_path('source_manifest.json').read_text(encoding='utf-8'))
        assets = {item['file']: item for item in manifest['assets']}
        self.assertTrue(assets['native-shutter.bin']['identical_to_zve10_original_kind2_and_kind3'])
        self.assertTrue(assets['c2-recorded-shutter.bin']['owner_accepted_clip'])
        self.assertEqual(assets['native-shutter.bin']['sha256'], audio.NATIVE_SHA256)
        self.assertEqual(assets['c2-recorded-shutter.bin']['sha256'], audio.RECORDED_SHA256)
        self.assertFalse(assets['native-shutter.bin']['included_in_public_source'])
        self.assertFalse(assets['c2-recorded-shutter.bin']['included_in_public_source'])
        original = audio.asset_path('synthetic-demo.wav').read_bytes()
        self.assertEqual(hashlib.sha256(original).hexdigest(), assets['synthetic-demo.wav']['sha256'])
        self.assertEqual(assets['synthetic-demo.wav']['license'], 'MIT')

    def test_public_asset_directory_works_without_third_party_bins(self):
        assets = self.folder / 'assets'
        assets.mkdir()
        for name in ('synthetic-demo.wav', 'source_manifest.json'):
            shutil.copyfile(audio.asset_path(name), assets / name)
        with patch.object(sys, '_MEIPASS', str(self.folder), create=True):
            self.assertFalse(audio.asset_available('native-shutter.bin'))
            self.assertFalse(audio.asset_available('c2-recorded-shutter.bin'))
            self.assertFalse(audio.asset_available('../outside.bin'))
            self.assertTrue(audio.asset_available('synthetic-demo.wav'))
            self.assertEqual(audio.prepare_demo_builtin().duration_seconds, 0.18)
            with self.assertRaisesRegex(ValueError, '未附带该音效'):
                audio.prepare_native_builtin()
            with self.assertRaisesRegex(ValueError, '未附带该音效'):
                audio.prepare_recorded_builtin()

    def test_pyinstaller_asset_root(self):
        with patch.object(sys, '_MEIPASS', str(self.folder), create=True):
            self.assertEqual(audio.asset_path('native-shutter.bin'), self.folder / 'assets/native-shutter.bin')


if __name__ == '__main__':
    unittest.main()
