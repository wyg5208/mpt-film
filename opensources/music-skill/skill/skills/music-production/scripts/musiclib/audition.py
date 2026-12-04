"""Audition one part on several sounds: the same notes, performance and mix, rendered in its passage with the other
parts (or alone), each brought to one loudness and played in turn, with the part's measured brightness for each.

Choosing a sound by ear on the music it will play, rather than by its name or on a test scale: an A/B on identical
notes.  The part plays first as written, then once per sound asked for:
- `surge:<preset>`, a curated Surge XT patch (references/surge-presets.json); what its mod wheel and macros move is
  reported from references/surge-controls.json;
- `synth:<preset>`, a built-in synth preset (references/synth-presets.json);
- `soundfont:<bank>:<bank number>:<program>`, a SoundFont preset of the configuration.

Each version is a passage project (excerpt.extract: held notes re-attack at the cut) rendered with the render cache, so
the other parts are synthesized once.  The part's stem (before its bus and the shared reverbs) is measured for level,
spectral centroid and the share of its power above 2 kHz and 5 kHz.  Each version's cut, as the MP3 plays it (the
passage and a second of ring-out, faded), is measured by FFmpeg and brought to the quietest cut's integrated loudness.
The figures describe the sounds; they do not rank them."""
import contextlib
import copy
import json
import math
import os
from pathlib import Path

import numpy as np

from . import audio, files, surge, synth
from .model import Clock, load_project, save_json, validate

MAX_BARS = 16
GAP_S = .8
TAIL_S = 1.0  # of each version's ring-out kept in the MP3
CONTROLS_FILE = Path(__file__).resolve().parents[2] / 'references' / 'surge-controls.json'


SURGE_SETTINGS = ('glide_ms', 'velocity_to_cutoff', 'swell')


def parse_sound(text):
    """('surge', preset) | ('surge', preset, settings) | ('synth', preset) | ('soundfont', bank, bank number, program),
    checked against the lists.  A Surge patch takes the part's Surge settings after it, each after a '+':
    `surge:a_liv/basses/bonsai_808+glide_ms=80`, `+velocity_to_cutoff=24`, `+swell`; review names patches with the
    settings that play the part, and they are heard with them (they were not: GPT's review of 0.5, SA02)."""
    kind, _, rest = text.strip().partition(':')
    if kind == 'surge':
        rest, *extra = rest.split('+')
        if surge.entry(rest) is None:
            raise ValueError(f'No Surge patch {rest!r}: name a curated one (references/surge-presets.json) or a catalog id '
                             '(studio.py sounds searches references/surge-catalog.json)')
        settings = {}
        for x in extra:
            key, eq, value = x.partition('=')
            try:
                if key == 'swell' and not eq:
                    settings['swell'] = True
                elif key in SURGE_SETTINGS[:2] and eq:
                    settings[key] = int(value) if value.lstrip('-').isdigit() else float(value)
                else:
                    raise ValueError
            except ValueError:
                raise ValueError(f'A Surge setting after a patch is +glide_ms=<ms>, +velocity_to_cutoff=<semitones> or '
                                 f'+swell, not {x!r}') from None
        return ('surge', rest, tuple(sorted(settings.items()))) if settings else ('surge', rest)
    if kind == 'synth':
        if rest not in synth.presets():
            raise ValueError(f'No built-in synth preset {rest!r}; they are listed in references/synth-presets.json')
        return ('synth', rest)
    if kind == 'soundfont':
        parts = rest.split(':')
        if len(parts) != 3 or not all(p.isdigit() for p in parts[1:]):
            raise ValueError(f'A SoundFont sound is soundfont:<bank>:<bank number>:<program>, not {text!r}')
        return ('soundfont', parts[0], int(parts[1]), int(parts[2]))
    raise ValueError(f'A sound is surge:<preset>, synth:<preset> or soundfont:<bank>:<bank number>:<program>, not {text!r}')


def label(sound):
    """A version's name, also its folder: a catalog id's slashes become dots, and a Surge patch's settings follow it."""
    if sound is None:
        return 'as_written'
    if sound[0] == 'surge' and len(sound) > 2:
        extra = '_'.join(k if v is True else f'{k}-{v:g}' for k, v in sound[2])
        return f'surge_{sound[1]}_{extra}'.replace('/', '.')
    return '_'.join(str(x) for x in sound).replace('/', '.')


SOUNDFONT_ONLY = ('legato', 'dynamics', 'dynamics_mode', 'round_robin', 'bow_change_s', 'bow_ms')


def with_sound(track, sound):
    """The track playing `sound`: its engine and the engine's fields, its notes, mix and performance kept, except the
    performance settings only a SoundFont part takes (legato, dynamics, round robin, bow changes), which another engine
    leaves out.  Returns the names of the settings left out."""
    for key in ('synth', 'surge', 'instrument', 'soundfont', 'patch', 'key_map'):
        track.pop(key, None)
    if sound[0] == 'surge':
        track['engine'] = 'surge'
        track['surge'] = {'preset': sound[1], 'fallback': surge.entry(sound[1])['fallback'], **(dict(sound[2]) if len(sound) > 2 else {})}
    elif sound[0] == 'synth':
        track['engine'] = 'synth'
        track['synth'] = {'preset': sound[1]}
    else:
        track['engine'] = 'soundfont'
        track['soundfont'] = sound[1]
        track['patch'] = {'bank': sound[2], 'program': sound[3]}
    left = [k for k in SOUNDFONT_ONLY if k in track['performance']] if track['engine'] != 'soundfont' else []
    for k in left:
        track['performance'].pop(k)
    if track['engine'] != 'soundfont' and track.pop('reverse', None) is not None:
        left.append('reverse')  # a SoundFont part's own: another engine refused it (GPT's review of 0.5, SA04)
    if track['engine'] != 'soundfont' and track.pop('strings', None) is not None:
        # played by string is a sampled part's: on another engine the notes play as written (the review of 0.9 step 3:
        # the strings stayed, and the whole audition was refused before its first version)
        track['notes'] = [{k: v for k, v in n.items() if k not in ('string', 'mute')} for n in track['notes']]
        left.append('strings')
    return left


def alone(q, track_id):
    """The passage with the auditioned part alone, in the copy it plays and, for a passage prepared from a version-2
    piece, in its written score and records beside it (Astra's review b012c 9: a solo's written MIDI held two bass
    notes)."""
    q['tracks'] = [t for t in q['tracks'] if t['id'] == track_id]
    prep = (q.get('performance') or {}).get('prepared')
    if isinstance(prep, dict):
        prep['authored']['tracks'] = [t for t in prep['authored']['tracks'] if t['id'] == track_id]
        for t in prep['authored']['tracks']:
            # its duck follows a part the solo leaves out, as the copy's does (the caller says so): the written score
            # would otherwise name a part it no longer holds (Astra's review b012d 3)
            (t.get('mix') or {}).pop('duck', None)
        for key in ('repeats', 'tempos'):
            if key in prep:
                prep[key] = {k: v for k, v in prep[key].items() if k == track_id}


def substitute_prepared(q, track_id, sound, cfg):
    """The part a sound auditioned on a passage prepared from a version-2 piece plays: the part as written (the passage's
    authored copy, without what the defaults gave the old sound: Astra's review b012c 8, an FM bell inherited a guitar's
    strum), on the new sound, its Surge tempo the whole piece's, then the defaults that sound takes (perform.part_defaults,
    on the passage's played clock, the conductor's line already in it), as the whole piece would give it; left as written
    where they leave it invalid.  Returns (the part, the settings left out)."""
    from excerpt import fonts_of, holds_pedal
    from . import perform
    prep = q['performance']['prepared']
    at = next(i for i, t in enumerate(q['tracks']) if t['id'] == track_id)
    written = next(i for i, t in enumerate(prep['authored']['tracks']) if t['id'] == track_id)
    part = copy.deepcopy(prep['authored']['tracks'][written])
    left = with_sound(part, sound)
    tempo = (prep.get('tempos') or {}).get(track_id)
    if part['engine'] == 'surge' and tempo and 'tempo_bpm' not in part['surge']:
        part['surge']['tempo_bpm'] = float(tempo)
    # the written score names the new sound too, so a comparison of two versions says so (Astra's review b012d 8)
    prep['authored']['tracks'][written] = copy.deepcopy(part)
    if not holds_pedal(part):
        # a note the cut kept only because the sustain pedal held it into the passage is not held by a sound that takes no
        # pedal (b012f 1; Surge XT takes it, so a Surge sound auditioned on a saved passage keeps it: b012h 1): it goes, from
        # the written score too
        drop = set((prep.get('pedal_held') or {}).get(track_id, ()))
        if drop:
            for t in (part, prep['authored']['tracks'][written]):
                t['notes'] = [n for n in t['notes'] if n['id'] not in drop]
                t['performance']['notes'] = {k: v for k, v in t['performance']['notes'].items() if k not in drop}
    q['tracks'][at] = part
    plain = copy.deepcopy(part)
    record = {'version': 2, 'depth': prep['depth'], 'off': sorted((q.get('performance') or {}).get('off', [])), 'applied': {}, 'skipped': {}}
    perform.part_defaults(q, part, fonts_of(q, cfg), record)
    try:
        validate(q)
    except ValueError as e:
        q['tracks'][at] = part = plain
        left.append('defaults')
        record['applied'].pop(track_id, None)
        record['skipped'][track_id] = {'defaults': f'left as written: with them the part did not validate ({e})'}
    if isinstance(prep.get('record'), dict):
        # the record its render writes is the piece's with this part as the new sound takes it (b012d 8: it said nothing
        # was applied while the new piano's pedal played)
        for key in ('applied', 'skipped'):
            prep['record'][key].pop(track_id, None)
            if track_id in record[key]:
                prep['record'][key][track_id] = record[key][track_id]
    if any(str(x).startswith('piano') for x in record['applied'].get(track_id, [])):
        # a saved passage holds only its bars: what the new sound's pedal would hold into them from before is not there
        # (b012d 7); auditioned from the piece, it is
        left.append('notes a pedal would hold into the passage from before it (audition the bars from the piece to hear them)')
    return part, left


def brightness(x, rate):
    """Spectral centroid (Hz) and the shares (%) of power above 2 kHz and 5 kHz, of the sounding frames, from 50 Hz."""
    mono = np.asarray(x, dtype=np.float64).mean(axis=1) if np.ndim(x) == 2 else np.asarray(x, dtype=np.float64)
    n = 8192
    if len(mono) < n:
        return None
    window = np.hanning(n)
    frames = [mono[i:i + n] for i in range(0, len(mono) - n, n // 2)]
    level = np.array([np.sqrt(np.mean(f ** 2)) for f in frames])
    keep = level > level.max() * 10 ** (-40 / 20) if level.max() > 0 else np.zeros(len(frames), bool)
    if not keep.any():
        return None
    power = sum(np.abs(np.fft.rfft(f * window)) ** 2 for f, k in zip(frames, keep) if k)
    f = np.fft.rfftfreq(n, 1 / rate)
    band = (f >= 50) & (f <= 16000)
    total = power[band].sum()
    return {'centroid_hz': round(float((f[band] * power[band]).sum() / total)),
            'above_2k_pct': round(float(100 * power[(f >= 2000) & band].sum() / total), 2),
            'above_5k_pct': round(float(100 * power[(f >= 5000) & band].sum() / total), 2)}


def audition(project_file, track_id, sounds, first_bar, last_bar, output, config_file, cache=None, solo=False, jobs=None):
    """Render each version and play them in turn (the module notes).  Every version and the banks it plays are checked
    before any is rendered; the audition's record, audition.json, is written from the start and says which version
    stopped it, and the files it wrote are recorded for clean (musiclib.files).  `jobs` is render's: the most parts of a
    version rendered at once (the result is the same for any number)."""
    from excerpt import extract, extract_played, fonts_of, recut  # the scripts folder, as studio.py runs it
    from . import perform
    output = Path(output)
    files.fresh(output)
    if not 1 <= first_bar <= last_bar or last_bar - first_bar + 1 > MAX_BARS:
        raise ValueError(f'--bars is FIRST-LAST, 1-based, at most {MAX_BARS} bars')
    p = load_project(project_file)
    track = next((t for t in p['tracks'] if t['id'] == track_id), None)
    if track is None:
        raise ValueError(f'No track {track_id!r}; the tracks are ' + ', '.join(t['id'] for t in p['tracks']))
    if track.get('drums') or track['engine'] in ('drum_synth', 'noise'):
        raise ValueError(f'{track_id} is a drum or noise part; audition plays pitched parts')
    if not sounds:
        raise ValueError('Name at least one sound to audition against the part as written')
    from . import ears
    # (an audition compares sounds in the ordinary mix: the passage's headphone version is not made)
    # (a saved passage of a version-2 piece is cut with its written score and its place in the piece: b012c 9)
    passage = ears.without((recut if perform.prepared(p) else extract)(p, first_bar, last_bar - first_bar + 1))
    cfg = audio.load_config(config_file)
    # a version-2 piece sounds in its bars what its copy plays there: notes its pedal holds into them count (Astra's
    # review b012d 9: four keys a default pedal held rang there, and the bars were refused as holding none)
    sounding = (ears.without(extract_played(copy.deepcopy(p), first_bar, last_bar - first_bar + 1, fonts_of(p, cfg), cfg))
                if perform.version(p) == 2 and not perform.prepared(p) else passage)
    if not any(n for t in sounding['tracks'] if t['id'] == track_id for n in t['notes']):
        raise ValueError(f'{track_id} plays no note in bars {first_bar}-{last_bar}')
    from .bankcheck import refuse_unsafe
    for sound in sounds:   # an alternative's bank, before the first version is rendered
        if sound[0] == 'soundfont':
            refuse_unsafe(audio.soundfont_for(cfg, {'id': track_id, 'soundfont': sound[1]})[1]['path'])
    cache = Path(cache) if cache else output / 'cache'
    controls = json.loads(CONTROLS_FILE.read_text(encoding='utf-8'))['presets'] if CONTROLS_FILE.is_file() else {}
    rows, cuts = [], []
    from . import layered
    from .render import render  # imported here: render pulls in every engine
    versions = []
    for i, sound in enumerate([None] + list(sounds)):
        if perform.version(p) == 2 and not perform.prepared(p):
            # 0.12 (C0.1): a version-2 piece is played whole with this version's sound, then cut, so the passage plays
            # as those bars of the piece do (the conductor's line, a strum the preset allows) and nothing is applied again
            whole = copy.deepcopy(p)
            left_out = with_sound(next(t for t in whole['tracks'] if t['id'] == track_id), sound) if sound is not None else []
            try:
                q = ears.without(extract_played(whole, first_bar, last_bar - first_bar + 1, fonts_of(whole, cfg), cfg))
            except ValueError as e:
                raise ValueError(f'{label(sound)}: {e}') from e
            if solo:
                alone(q, track_id)
            part = next(t for t in q['tracks'] if t['id'] == track_id)
        else:
            q = copy.deepcopy(passage)
            if solo:
                alone(q, track_id)
            part = next(t for t in q['tracks'] if t['id'] == track_id)
            if sound is None:
                left_out = []
            elif perform.prepared(q):
                part, left_out = substitute_prepared(q, track_id, sound, cfg)
            else:
                # the whole piece on the new sound, then cut, as the piece would play it: what the cut keeps of a note
                # held into the bars depends on the sound (a synth takes no sustain pedal: b012f 1), and every passage's
                # Surge parts keep the whole part's tempo (b012c 8)
                whole = copy.deepcopy(p)
                left_out = with_sound(next(t for t in whole['tracks'] if t['id'] == track_id), sound)
                q = ears.without(extract(whole, first_bar, last_bar - first_bar + 1))
                if solo:
                    alone(q, track_id)
                part = next(t for t in q['tracks'] if t['id'] == track_id)
        if solo and part['mix'].get('duck'):
            # A duck follows another part, which a solo audition leaves out: the part plays without it, and says so.
            part['mix'].pop('duck')
            left_out.append('duck')
        q['clock']['tail_seconds'] = max(q['clock'].get('tail_seconds', 0), 2)
        try:
            validate(q)  # every version is checked before any is rendered, and every bank it plays
            for t in q['tracks']:
                if t['engine'] == 'soundfont':
                    problem = layered.unsupported(t, audio.soundfont_for(cfg, t)[1]['path'])
                    if problem:
                        raise ValueError(problem)
        except ValueError as e:
            raise ValueError(f'{label(sound)}: {e}') from e
        versions.append((i, sound, q, part, left_out))
    output.mkdir(parents=True)
    with files.working(output):  # held for the whole audition: clean leaves one at work alone (files.working)
        try:
            project = os.path.relpath(Path(project_file).resolve(), output.resolve()).replace(os.sep, '/')
        except ValueError:  # another Windows drive: no relative path
            project = str(Path(project_file).resolve())
        record = {'kind': 'music-production audition', 'title': p['title'], 'project': project, 'track': track_id,
                  'bars': [first_bar, last_bar], 'solo': solo, 'status': 'RUNNING', 'failed': None, 'versions': rows}
        save_json(output / 'audition.json', record)
        files.register(output, [output / 'audition.json'])  # recorded from the start: a killed audition is clean's
        folders, current = [], None
        try:
            for i, sound, q, part, left_out in versions:
                current = label(sound)
                folder = output / f'{i:02d}_{label(sound)}'
                folder.mkdir()
                folders.append(folder)
                # A patch with its own long reverb or delay may still ring when the project's tail ends, which fails
                # the render's quiet-tail check; an audition only plays the passage and a short ring-out, so it renders
                # again with a longer tail, up to the 15 s validate allows.  The last try's render stays, with its
                # report.
                tails = [q['clock']['tail_seconds']] + [x for x in (10, 15) if x > q['clock']['tail_seconds']]
                # The other parts may barely sound in the passage (a held note's last moment): they play at their own
                # level.
                quiet = {t['id'] for t in q['tracks'] if t['id'] != track_id}
                for k, tail in enumerate(tails):
                    q['clock']['tail_seconds'] = tail
                    validate(q)
                    save_json(folder / 'song.json', q)
                    try:
                        # A draft: the audition plays the master and measures the stem, which a full render would
                        # only add to.
                        # (its tail has to be quiet, as a full render's: a tail that still sounds is the cue below to
                        # render again with a longer one)
                        render(folder / 'song.json', folder / 'render', config_file, cache, draft=True, quiet=quiet, jobs=jobs,
                               tail_fails=True)
                        break
                    except ValueError:
                        report = folder / 'render' / 'report.json'
                        checks = (json.loads(report.read_text(encoding='utf-8')).get('checks', {})
                                  if report.is_file() else {})
                        if [c for c, ok in checks.items() if not ok] != ['tail_quiet']:
                            raise
                        if k == len(tails) - 1:
                            # the render's advice names more seconds of tail, past the 15 s a project takes (a release
                            # walkthrough of 0.10 was sent there): say what is left to do instead
                            raise ValueError(f'{current}: its master still sounds at the end of a {tail:g} s tail, the longest a '
                                             'project takes, so no tail ends it here (its own reverb or delay rings on): hear '
                                             'the other sounds without it, or this one on a passage that ends in a rest; '
                                             f'{folder / "render" / "report.json"} has how loud it still is') from None
                        # This run's own render, made again with a longer tail: only what its record lists goes; a file
                        # put there meanwhile keeps it, and the audition stops rather than remove it (the whole folder
                        # went; found by GPT Pro's fifth review of 0.4.0).
                        if not files.remove_own(folder / 'render'):
                            raise ValueError(f'{folder / "render"} holds files the render did not write, or another run is '
                                             'working in it; move them away and run the audition again') from None
                stem, rate = audio.read_wav(folder / 'render' / 'stems' / f'{track_id}.wav')[0], audio.RATE
                master = audio.read_wav(folder / 'render' / 'master.wav')[0]
                lufs = audio.measure(cfg, folder / 'render' / 'master.wav', folder, 'measure')['integrated_lufs']
                played = sound or (('surge', part['surge']['preset']) if part['engine'] == 'surge' else None)
                receipts = json.loads((folder / 'render' / 'stem_receipts.json').read_text(encoding='utf-8'))
                heard = next((r.get('surge') for r in receipts if r.get('track') == track_id), None) or {}
                row = {'order': i + 1, 'sound': label(sound), 'engine': part['engine'], 'master_lufs': round(lufs, 2),
                       'part_rms_dbfs': round(20 * math.log10(max(1e-12, audio.rms(stem))), 1),
                       'part_brightness': brightness(stem, rate)}
                if left_out:
                    row['performance_left_out'] = left_out
                if heard:
                    # What actually played: a Surge part falls back to a built-in preset where Surge or its patch is
                    # missing; the settings the patch was played with, where any.
                    row['rendered_with'] = heard.get('rendered_with')
                    if heard.get('played_as'):
                        row['played_as'] = heard['played_as']
                    if heard.get('rendered_with') != 'Surge XT':
                        row['fallback'], row['reason'] = heard.get('fallback'), heard.get('reason')
                        played = None
                if played and played[0] == 'surge':
                    found = controls.get(played[1]) or surge.catalog().get(played[1])
                    if found:
                        row['surge_controls'] = {k: found[k] for k in ('wheel', 'macros') if k in found}
                    described = surge.presets()['presets'].get(played[1]) or surge.catalog().get(played[1]) or {}
                    if described.get('character'):
                        row['surge_character'] = described['character']
                rows.append(row)
                cuts.append((master, folder))
                files.register_tree(output, skip={f / 'render' for f in folders} | {output / 'cache'})  # each version
            current = 'the A/B'
            # The passage's length as played, plus a short ring-out; the quietest cut's loudness for all.  Each cut is
            # measured as it plays: the whole master's loudness counts a ring-out the cut leaves out, which played a
            # long release up to 2 LU above the version it was matched to (GPT Pro's eighth review of 0.4.0, Y01).
            # (each version as its render played it: a version-2 passage's clock carries the conductor's line, and the
            # authored clock cut a slowed close's last note off: Astra's review b012e 2)
            from .perform import played_clock
            n = max(int((played_clock(folder / 'render', v[2]).end + TAIL_S) * audio.RATE) for (_, folder), v in zip(cuts, versions))
            fade = int(.03 * audio.RATE)
            played = []
            for (master, folder), row in zip(cuts, rows):
                cut = np.zeros((n, master.shape[1]))
                part = np.asarray(master[:n], dtype=np.float64)
                cut[:len(part)] = part
                cut[n - fade:] *= np.linspace(1, 0, fade)[:, None]
                audio.write_wav(folder / 'cut.wav', cut.astype(np.float32))
                try:
                    lufs = audio.measure(cfg, folder / 'cut.wav', folder, 'measure_cut')['integrated_lufs']
                except ValueError as e:  # a silent cut has no loudness to match
                    raise ValueError(f'{row["sound"]}: nothing audible in the passage ({e}); check the part\'s notes '
                                     'and level') from e
                row['cut_lufs'] = round(lufs, 2)
                played.append((cut, lufs))
            target = min(l for _, l in played)
            pieces = []
            for cut, lufs in played:
                pieces += [cut * 10 ** ((target - lufs) / 20), np.zeros((int(GAP_S * audio.RATE), cut.shape[1]))]
            both = np.concatenate(pieces[:-1])
            peak = float(np.max(np.abs(both)))
            if peak > .89:
                both *= .89 / peak
                target += 20 * math.log10(.89 / peak)  # the level every version now plays at
            audio.write_wav(output / 'audition.wav', both.astype(np.float32))
            audio.ffmpeg(cfg, ['-i', output / 'audition.wav', '-c:a', 'libmp3lame', '-b:a', '256k',
                               output / 'audition.mp3'], output, 'audition_mp3')
            record.update(status='PASS', each_seconds=round(n / audio.RATE, 2), gap_seconds=GAP_S,
                          loudness_lufs=round(target, 2),
                          note='Played in this order at one loudness. The figures describe the part\'s sound (its stem, '
                               'before its bus and the shared reverbs); they do not rank the sounds: listen.')
            fell = [r['sound'] for r in rows if r.get('fallback')]
            if fell:
                record['fallbacks'] = fell
                record['note'] += (' ' + ', '.join(fell) + ' played the fallback preset named in each row, not the '
                                   'Surge patch asked for, so they are not an A/B of those patches.')
            return record
        except BaseException as e:
            record.update(status='FAIL', failed={'version': current, 'error': str(e) or type(e).__name__})
            raise
        finally:
            save_json(output / 'audition.json', record)
            # What the audition wrote, for clean; each render and the cache keep their own records.
            with contextlib.suppress(OSError):
                files.register_tree(output, skip={f / 'render' for f in folders} | {output / 'cache'})
