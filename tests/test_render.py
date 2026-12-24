import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
import wave
from array import array
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'workers/media'))
spec = importlib.util.spec_from_file_location('render', ROOT / 'workers/media/render.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class MediaTest(unittest.TestCase):
    def test_srt_format_escapes_markup_and_validates_intervals(self):
        text = module.srt_document([
            {'startMs': 0, 'endMs': 1234, 'text': '第一句 <b>加粗</b> & "引号"'},
            {'startMs': 1234, 'endMs': 3600123, 'text': '含{\\an8}与\\N字面文本'},
        ])
        self.assertIn('1\n00:00:00,000 --> 00:00:01,234\n第一句 &lt;b&gt;加粗&lt;/b&gt; &amp; "引号"\n\n', text)
        self.assertIn('2\n00:00:01,234 --> 01:00:00,123\n含{\\an8}与\\N字面文本\n', text)
        self.assertNotIn('<b>', text)
        for bad in ({'startMs': 0, 'endMs': 0, 'text': 'x'},
                    {'startMs': -1, 'endMs': 100, 'text': 'x'},
                    {'startMs': 0, 'endMs': 100, 'text': '换\n行'}):
            with self.assertRaises(ValueError):
                module.srt_document([bad])
        for bad_ts in (-1, '100', None):
            with self.assertRaises(ValueError):
                module.srt_timestamp(bad_ts)

    def test_clip_before_audio_still_contains_silent_audio_track(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            source, output, decoded = folder / 'delayed.mp4', folder / 'cut.mp4', folder / 'silent.wav'
            subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', 'color=s=320x180:r=30:d=4',
                            '-itsoffset', '2', '-f', 'lavfi', '-i', 'sine=frequency=1000:duration=1',
                            '-c:v', 'libx264', '-c:a', 'aac', str(source)], check=True)
            module.render(source, output, {'inMs': 0, 'outMs': 1000}, 'preview')
            info = json.loads(subprocess.run(['ffprobe', '-v', 'error', '-show_streams', '-of', 'json', str(output)],
                                             check=True, capture_output=True, text=True).stdout)
            audio = [stream for stream in info['streams'] if stream['codec_type'] == 'audio']
            self.assertEqual(len(audio), 1)
            self.assertAlmostEqual(float(audio[0]['duration']), 1, delta=0.1)
            subprocess.run(['ffmpeg', '-v', 'error', '-y', '-i', str(output), '-vn', '-ac', '1',
                            '-ar', '16000', '-c:a', 'pcm_s16le', str(decoded)], check=True)
            with wave.open(str(decoded), 'rb') as audio_file:
                samples = array('h', audio_file.readframes(audio_file.getnframes()))
            self.assertGreater(len(samples), 15000)
            self.assertLess(max(abs(x) for x in samples), 100)

    def test_delayed_audio_keeps_its_position_after_cut(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            source, output, decoded = folder / 'delayed.mp4', folder / 'cut.mp4', folder / 'decoded.wav'
            subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', 'color=s=320x180:r=30:d=3',
                            '-itsoffset', '1', '-f', 'lavfi', '-i', 'sine=frequency=1000:duration=1',
                            '-c:v', 'libx264', '-c:a', 'aac', str(source)], check=True)
            module.render(source, output, {'inMs': 500, 'outMs': 2500}, 'preview')
            subprocess.run(['ffmpeg', '-v', 'error', '-y', '-i', str(output), '-vn', '-ac', '1',
                            '-ar', '16000', '-c:a', 'pcm_s16le', str(decoded)], check=True)
            with wave.open(str(decoded), 'rb') as audio:
                samples = array('h', audio.readframes(audio.getnframes()))
            self.assertLess(max(abs(x) for x in samples[:4800]), 100)
            self.assertGreater(max(abs(x) for x in samples[9600:12800]), 1000)

    def test_nonzero_origin_and_delayed_audio_match_both_output_timelines(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            source = folder / 'offset.mp4'
            video = "color=c=black:s=320x180:r=30:d=4,drawbox=x=0:y=0:w=iw:h=ih:color=white:t=fill:enable='between(t,2,2.1)'"
            audio = r'aevalsrc=if(between(t\,2\,2.1)\,0.6*sin(2*PI*1000*t)\,0):s=48000:d=3.65'
            subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', video,
                            '-itsoffset', '0.35', '-f', 'lavfi', '-i', audio, '-c:v', 'libx264',
                            '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-output_ts_offset', '5', str(source)], check=True)
            probe = subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'format=start_time',
                                    '-of', 'json', str(source)], check=True, capture_output=True, text=True)
            self.assertAlmostEqual(float(json.loads(probe.stdout)['format']['start_time']), 5, delta=0.05)
            events = {}
            for quality in ('preview', 'export'):
                output, decoded = folder / f'{quality}.mp4', folder / f'{quality}.wav'
                module.render(source, output, {'inMs': 1000, 'outMs': 3000,
                              'cues': [{'startMs': 2500, 'endMs': 2700, 'text': 'SYNC'}]}, quality)
                subprocess.run(['ffmpeg', '-v', 'error', '-y', '-i', str(output), '-vn', '-ac', '1',
                                '-ar', '48000', '-c:a', 'pcm_s16le', str(decoded)], check=True)
                with wave.open(str(decoded), 'rb') as wav:
                    samples = array('h', wav.readframes(wav.getnframes()))
                first_audio = next(i / 48000 for i, sample in enumerate(samples) if abs(sample) > 3000)
                def frames(filter_graph, frame_size, predicate):
                    raw = subprocess.run(['ffmpeg', '-v', 'error', '-i', str(output), '-vf', filter_graph,
                                          '-f', 'rawvideo', '-'], check=True, capture_output=True).stdout
                    return [i / 30 for i in range(len(raw) // frame_size)
                            if predicate(raw[i * frame_size:(i + 1) * frame_size])]
                flash = frames('crop=16:16:(iw-16)/2:(ih-16)/2,format=gray', 256,
                               lambda frame: sum(frame) / len(frame) > 180)
                caption = frames('crop=iw:ih/4:0:ih*3/4,scale=270:120,format=gray', 270 * 120,
                                 lambda frame: sum(pixel > 100 for pixel in frame) > 20)
                self.assertTrue(flash)
                self.assertTrue(caption)
                events[quality] = (flash[0], first_audio, caption[0], caption[-1] + 1 / 30)
                for actual, expected in zip(events[quality], (1.0, 1.35, 1.5, 1.7)):
                    self.assertAlmostEqual(actual, expected, delta=0.1)
            for preview, export in zip(events['preview'], events['export']):
                self.assertAlmostEqual(preview, export, delta=1 / 30)

    def test_rotated_variable_frame_rate_is_upright_at_both_sizes(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            original, source = folder / 'vfr.mp4', folder / 'rotated-vfr.mp4'
            video_filter = "drawbox=x=160:y=0:w=160:h=180:color=green:t=fill,select='not(mod(n,2))+not(mod(n,3))'"
            subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', 'color=c=red:s=320x180:r=30:d=4',
                            '-f', 'lavfi', '-i', 'sine=frequency=440:duration=4', '-vf', video_filter,
                            '-fps_mode', 'vfr', '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-c:a', 'aac', str(original)], check=True)
            help_text = subprocess.run(['ffmpeg', '-hide_banner', '-h', 'full'], check=True, capture_output=True, text=True).stdout
            if '-display_rotation' in help_text:
                command = ['ffmpeg', '-v', 'error', '-y', '-display_rotation', '90', '-i', str(original), '-map', '0', '-c', 'copy', str(source)]
            else:
                command = ['ffmpeg', '-v', 'error', '-y', '-i', str(original), '-map', '0', '-c', 'copy',
                           '-metadata:s:v:0', 'rotate=90', str(source)]
            subprocess.run(command, check=True)
            result = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_streams',
                                     '-show_entries', 'frame=best_effort_timestamp_time', '-show_frames', '-of', 'json', str(source)],
                                    check=True, capture_output=True, text=True)
            info = json.loads(result.stdout)
            rotation = next((side.get('rotation') for side in info['streams'][0].get('side_data_list', []) if 'rotation' in side), None)
            if rotation is None:
                self.skipTest('This FFmpeg build cannot write rotation metadata for the fixture')
            self.assertEqual(abs(rotation), 90)
            times = [float(frame['best_effort_timestamp_time']) for frame in info['frames']]
            gaps = {round(b - a, 3) for a, b in zip(times, times[1:])}
            self.assertGreater(len(gaps), 1, 'The fixture must actually have variable frame intervals')
            colors = {}
            for quality in ('preview', 'export'):
                output = folder / f'{quality}.mp4'
                module.render(source, output, {'inMs': 500, 'outMs': 2500}, quality)
                stream = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_streams',
                                         '-show_format', '-of', 'json', str(output)], check=True, capture_output=True, text=True)
                rendered = json.loads(stream.stdout)
                self.assertEqual(rendered['streams'][0]['avg_frame_rate'], '30/1')
                self.assertAlmostEqual(float(rendered['format']['duration']), 2, delta=0.1)
                samples = []
                for y in ('ih*0.1', 'ih*0.9'):
                    crop = f'crop=2:2:(iw-2)/2:{y},scale=1:1,format=rgb24'
                    sample = subprocess.run(['ffmpeg', '-v', 'error', '-ss', '1', '-i', str(output), '-frames:v', '1',
                                             '-vf', crop, '-f', 'rawvideo', '-'], check=True, capture_output=True).stdout
                    samples.append(tuple(sample))
                self.assertGreater(max(samples[0]), 80)
                self.assertGreater(max(samples[1]), 80)
                self.assertNotEqual(samples[0].index(max(samples[0])), samples[1].index(max(samples[1])))
                colors[quality] = [sample.index(max(sample)) for sample in samples]
            self.assertEqual(colors['preview'], colors['export'])

    def test_invalid_interval_is_rejected_before_running_ffmpeg(self):
        with self.assertRaises(ValueError):
            module.render(Path('missing.mp4'), Path('out.mp4'), {'inMs': 5, 'outMs': 5}, 'preview')

    def test_rotation_and_non_square_pixels_in_both_layouts(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            original, source = folder / 'original.mp4', folder / 'rotated.mp4'
            subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', 'color=red:s=320x180:r=30:d=2',
                            '-itsoffset', '0.35', '-f', 'lavfi', '-i', 'sine=duration=1.65', '-vf',
                            'drawbox=x=160:y=0:w=160:h=180:color=green:t=fill,setsar=2/1',
                            '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-c:a', 'aac', str(original)], check=True)
            help_text = subprocess.run(['ffmpeg', '-hide_banner', '-h', 'full'], check=True, capture_output=True, text=True).stdout
            if '-display_rotation' in help_text:
                command = ['ffmpeg', '-v', 'error', '-y', '-display_rotation', '90', '-i', str(original), '-map', '0', '-c', 'copy', str(source)]
            else:
                command = ['ffmpeg', '-v', 'error', '-y', '-i', str(original), '-map', '0', '-c', 'copy',
                           '-metadata:s:v:0', 'rotate=90', str(source)]
            subprocess.run(command, check=True)
            probe = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_streams',
                                    '-of', 'json', str(source)], check=True, capture_output=True, text=True)
            stream = json.loads(probe.stdout)['streams'][0]
            rotation = next((x.get('rotation') for x in stream.get('side_data_list', []) if 'rotation' in x), None)
            if rotation is None:
                self.skipTest('This FFmpeg build cannot write rotation metadata for the fixture')
            self.assertEqual(abs(rotation), 90)
            self.assertEqual(stream['sample_aspect_ratio'], '2:1')
            for layout in ('contain', 'cover'):
                colors = []
                for quality in ('preview', 'export'):
                    output = folder / f'{layout}-{quality}.mp4'
                    module.render(source, output, {'inMs': 0, 'outMs': 2000, 'layout': layout, 'cues': []}, quality)
                    from workers.media.quality import check_output
                    check_output(output, 2000, quality)
                    decoded = folder / f'{layout}-{quality}.wav'
                    subprocess.run(['ffmpeg', '-v', 'error', '-y', '-i', str(output), '-vn', '-ac', '1',
                                    '-ar', '16000', '-c:a', 'pcm_s16le', str(decoded)], check=True)
                    with wave.open(str(decoded), 'rb') as audio:
                        samples_audio = array('h', audio.readframes(audio.getnframes()))
                    first_audio = next(i / 16000 for i, value in enumerate(samples_audio) if abs(value) > 1000)
                    self.assertAlmostEqual(first_audio, 0.35, delta=0.08)
                    samples = []
                    for y in ('ih*0.1', 'ih*0.9'):
                        sample = subprocess.run(['ffmpeg', '-v', 'error', '-ss', '1', '-i', str(output), '-frames:v', '1',
                                                 '-vf', f'crop=2:2:(iw-2)/2:{y},scale=1:1,format=rgb24', '-f', 'rawvideo', '-'],
                                                check=True, capture_output=True).stdout
                        self.assertGreater(max(sample), 80)
                        samples.append(sample.index(max(sample)))
                    self.assertNotEqual(samples[0], samples[1])
                    colors.append(samples)
                self.assertEqual(colors[0], colors[1])

    def test_refuses_source_overwrite_and_invalid_quality(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / 'source.mp4'
            source.write_bytes(b'original')
            with self.assertRaisesRegex(ValueError, 'differ'):
                module.render(source, source, {'inMs': 0, 'outMs': 1000}, 'preview')
            self.assertEqual(source.read_bytes(), b'original')
            with self.assertRaisesRegex(ValueError, 'quality'):
                module.render(source, Path(tmp) / 'output.mp4', {'inMs': 0, 'outMs': 1000}, 'other')

    def test_cue_intersection(self):
        cues = [{'startMs': 900, 'endMs': 1100, 'text': 'A'},
                {'startMs': 2000, 'endMs': 2100, 'text': 'B'}]
        self.assertEqual(module.project_cues(cues, 1000, 2000),
                         [{'startMs': 0, 'endMs': 100, 'text': 'A'}])

    def test_subtitle_is_visible_only_within_projected_interval(self):
        with tempfile.TemporaryDirectory() as tmp:
            source, output = Path(tmp) / 'black.mp4', Path(tmp) / 'clip.mp4'
            subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', 'color=c=black:s=320x180:r=30:d=4',
                            '-f', 'lavfi', '-i', 'sine=duration=4', '-c:v', 'libx264', '-c:a', 'aac', str(source)], check=True)
            module.render(source, output, {'inMs': 1000, 'outMs': 3000,
                          'cues': [{'startMs': 1500, 'endMs': 2500, 'text': 'Subtitle check'}]}, 'preview')
            def bright_pixels(second):
                frame = subprocess.run(['ffmpeg', '-v', 'error', '-ss', str(second), '-i', str(output),
                                        '-frames:v', '1', '-f', 'rawvideo', '-pix_fmt', 'gray', '-'],
                                       check=True, capture_output=True).stdout
                return sum(pixel > 100 for pixel in frame)
            self.assertLess(bright_pixels(0.2), 50)
            self.assertGreater(bright_pixels(1), 100)
            self.assertLess(bright_pixels(1.8), 50)

    def test_special_subtitle_text_does_not_change_alignment_or_hide_markup(self):
        with tempfile.TemporaryDirectory() as tmp:
            source, output = Path(tmp) / 'black.mp4', Path(tmp) / 'special.mp4'
            subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', 'color=c=black:s=320x180:r=30:d=3',
                            '-f', 'lavfi', '-i', 'sine=duration=3', '-c:v', 'libx264', '-c:a', 'aac', str(source)], check=True)
            cues = [{'startMs': 0, 'endMs': 1000, 'text': 'X'},
                    {'startMs': 1000, 'endMs': 2000, 'text': '<i>X</i>'},
                    {'startMs': 2000, 'endMs': 3000, 'text': r'{\an8}A\NB'}]
            module.render(source, output, {'inMs': 0, 'outMs': 3000, 'cues': cues}, 'preview')
            def bounds(second):
                frame = subprocess.run(['ffmpeg', '-v', 'error', '-ss', str(second), '-i', str(output),
                                        '-frames:v', '1', '-f', 'rawvideo', '-pix_fmt', 'gray', '-'],
                                       check=True, capture_output=True).stdout
                points = [(i % 540, i // 540) for i, pixel in enumerate(frame) if pixel > 100]
                self.assertTrue(points)
                return min(x for x, _ in points), max(x for x, _ in points), min(y for _, y in points), max(y for _, y in points)
            plain, html, special = bounds(0.5), bounds(1.5), bounds(2.5)
            self.assertGreater(html[1] - html[0], (plain[1] - plain[0]) * 2)
            self.assertGreater(special[2], 400, 'ASS alignment text must not move the subtitle to the top')
            self.assertLess(special[3] - special[2], 100, 'A literal backslash-N must not create a new line')

    def test_ass_text_escapes_controls_and_preserves_punctuation(self):
        self.assertEqual(module.ass_text(r'{\an8}<i>A</i>\N'), '\\{\\\u2060an8\\}<i>A</i>\\\u2060N')
        self.assertEqual(module.ass_timestamp(12345), '0:02:03.45')
        document = module.ass_document([{'startMs': 1, 'endMs': 11, 'text': 'A'},
                                        {'startMs': 11, 'endMs': 21, 'text': 'B'}])
        self.assertIn('0:00:00.00,0:00:00.01', document)
        self.assertIn('0:00:00.01,0:00:00.02', document)

    def test_wrapping_keeps_common_combining_and_joined_sequences_together(self):
        text = '甲' * 5 + 'e\u0301' + '👩\u200d💻' + '🇨🇳' + '甲' * 8
        wrapped = module.ass_wrapped_text(text)
        self.assertEqual(wrapped.replace(r'\N', ''), module.ass_text(text))
        self.assertNotIn('e' + r'\N' + '\u0301', wrapped)
        self.assertNotIn('👩\u200d' + r'\N' + '💻', wrapped)
        self.assertNotIn('🇨' + r'\N' + '🇳', wrapped)
        self.assertIn(r'\N', wrapped)
        self.assertIn('\\\u2060N', module.ass_wrapped_text(r'\N'))

    def test_wrapping_prefers_word_and_punctuation_boundaries(self):
        self.assertEqual(module.ass_wrapped_text('hello world again'), 'hello ' + r'\N' + 'world again')
        self.assertEqual(module.ass_wrapped_text('甲甲甲甲甲甲，后文'), '甲甲甲甲甲' + r'\N' + '甲，后文')
        self.assertEqual(module.ass_wrapped_text('abcdefghijklmno'), 'abcdefghijkl' + r'\N' + 'mno')
        lines = module.ass_wrapped_text('窗边布光（阴天）继续测试').split(r'\N')
        self.assertTrue(all(not line.startswith('）') and not line.endswith('（') for line in lines))

    def test_wrapping_does_not_turn_literal_ass_sequences_into_commands(self):
        text = '测试' * 12 + r'{\an8}\N' + '字幕' * 12
        wrapped = module.ass_wrapped_text(text)
        self.assertTrue(wrapped.startswith(r'{\fs10}'))
        self.assertEqual(wrapped.removeprefix(r'{\fs10}').replace(r'\N', ''), module.ass_text(text))

    def test_long_subtitles_stay_inside_frame_in_both_outputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            source = folder / 'black.mp4'
            subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', 'color=c=black:s=320x180:r=30:d=2',
                            '-f', 'lavfi', '-i', 'sine=duration=2', '-c:v', 'libx264', '-c:a', 'aac', str(source)], check=True)
            cues = [{'startMs': 0, 'endMs': 1000, 'text': '窗边布光测试' * 16},
                    {'startMs': 1000, 'endMs': 2000, 'text': 'W' * 100}]
            for quality, width, height in [('preview', 540, 960), ('export', 1080, 1920)]:
                output = folder / f'{quality}.mp4'
                module.render(source, output, {'inMs': 0, 'outMs': 2000, 'cues': cues}, quality)
                for second in (0.5, 1.5):
                    frame = subprocess.run(['ffmpeg', '-v', 'error', '-ss', str(second), '-i', str(output),
                                            '-frames:v', '1', '-f', 'rawvideo', '-pix_fmt', 'gray', '-'],
                                           check=True, capture_output=True).stdout
                    points = [(i % width, i // width) for i, pixel in enumerate(frame) if pixel > 100]
                    self.assertTrue(points)
                    self.assertGreater(min(x for x, _ in points), width * .025)
                    self.assertLess(max(x for x, _ in points), width * .975)
                    self.assertGreater(min(y for _, y in points), height * .05)
                    self.assertLess(max(y for _, y in points), height * .95)

    def test_render_both_sizes(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            source = folder / 'source.mp4'
            subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', 'testsrc2=s=320x180:r=30:d=3',
                            '-f', 'lavfi', '-i', 'sine=frequency=1000:duration=3', '-c:v', 'libx264',
                            '-pix_fmt', 'yuv420p', '-c:a', 'aac', str(source)], check=True)
            edit = {'inMs': 500, 'outMs': 2500, 'layout': 'contain',
                    'cues': [{'startMs': 750, 'endMs': 1500, 'text': 'Test subtitle'}]}
            for quality, dimensions in [('preview', (540, 960)), ('export', (1080, 1920))]:
                output = folder / f'{quality}.mp4'
                module.render(source, output, edit, quality)
                probe = subprocess.run(['ffprobe', '-v', 'error', '-show_streams', '-show_format',
                                        '-of', 'json', str(output)], check=True, capture_output=True, text=True)
                info = json.loads(probe.stdout)
                video = next(s for s in info['streams'] if s['codec_type'] == 'video')
                self.assertEqual((video['width'], video['height']), dimensions)
                self.assertEqual(video['sample_aspect_ratio'], '1:1')
                self.assertTrue(any(s['codec_type'] == 'audio' for s in info['streams']))
                self.assertAlmostEqual(float(info['format']['duration']), 2, delta=0.1)

    def test_non_square_pixels_preserve_display_geometry(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            source, output = folder / 'source.mp4', folder / 'preview.mp4'
            subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', 'color=white:s=320x180:r=30:d=2',
                            '-f', 'lavfi', '-i', 'sine=duration=2', '-vf', 'setsar=2/1', '-c:v', 'libx264',
                            '-pix_fmt', 'yuv420p', '-c:a', 'aac', str(source)], check=True)
            module.render(source, output, {'inMs': 0, 'outMs': 2000, 'layout': 'contain', 'cues': []}, 'preview')
            probe = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_entries',
                                    'stream=width,height,sample_aspect_ratio', '-of', 'json', str(output)],
                                   check=True, capture_output=True, text=True)
            video = json.loads(probe.stdout)['streams'][0]
            self.assertEqual((video['width'], video['height'], video['sample_aspect_ratio']), (540, 960, '1:1'))
            def brightness(y):
                return subprocess.run(['ffmpeg', '-v', 'error', '-ss', '1', '-i', str(output), '-frames:v', '1',
                                       '-vf', f'crop=2:2:268:{y},format=gray', '-f', 'rawvideo', '-'],
                                      check=True, capture_output=True).stdout[0]
            self.assertGreater(brightness(480), 200)
            self.assertLess(brightness(380), 30)
            from workers.media.quality import check_output
            check_output(output, 2000, 'preview')
            invalid = folder / 'non-square-output.mp4'
            subprocess.run(['ffmpeg', '-v', 'error', '-y', '-i', str(output), '-vf', 'setsar=2/1',
                            '-c:v', 'libx264', '-preset', 'ultrafast', '-c:a', 'copy', str(invalid)], check=True)
            with self.assertRaisesRegex(ValueError, 'failed validation'):
                check_output(invalid, 2000, 'preview')
            covered = folder / 'cover.mp4'
            module.render(source, covered, {'inMs': 0, 'outMs': 2000, 'layout': 'cover', 'cues': []}, 'preview')
            check_output(covered, 2000, 'preview')
            pixels = subprocess.run(['ffmpeg', '-v', 'error', '-ss', '1', '-i', str(covered), '-frames:v', '1',
                                     '-vf', 'crop=2:2:268:20,format=gray', '-f', 'rawvideo', '-'],
                                    check=True, capture_output=True).stdout
            self.assertGreater(pixels[0], 200)


if __name__ == '__main__':
    unittest.main()
