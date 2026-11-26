import sys
import tempfile
import unittest
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter

root = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(root / 'infinite_canvas' / 'backend'), str(root / 'scripts')]
from film_continuity import validate_slate
from film_reference_checks import check_reference
from film_score import duck_at, voice_windows


def shot(name, before, after):
    return {'project': 'film', 'shot': name, 'duration': 6,
            'contract': {'continuity': {'scene': 'interior',
                                        'before': {'coat': before}, 'after': {'coat': after},
                                        'beat': {'question': 'What is the evidence?', 'gain': 'A handed letter.',
                                                 'window': [1, 4]}}}}


class ContinuityTests(unittest.TestCase):
    def test_rejects_unexplained_costume_change_inside_or_between_shots(self):
        with self.assertRaisesRegex(ValueError, '发生原因'):
            validate_slate([shot('A', 'ochre', 'blue')], required=True)
        with self.assertRaisesRegex(ValueError, '同场相邻镜'):
            validate_slate([shot('A', 'ochre', 'ochre'), shot('B', 'blue', 'blue')], required=True)

    def test_action_explains_same_object_state_change(self):
        first = shot('A', 'ochre', 'blue')
        first['contract']['continuity']['changes'] = {
            'coat': {'action': 'She removes her ochre overcoat, revealing the blue inner coat.', 'window': [1, 4]}}
        validate_slate([first, shot('B', 'blue', 'blue')], required=True)

    def test_tiny_face_and_heavy_blur_do_not_pass_as_character_reference(self):
        with tempfile.TemporaryDirectory() as work:
            plate = Path(work) / 'plate.jpg'
            image = Image.new('L', (150, 160), 150)
            draw = ImageDraw.Draw(image)
            draw.ellipse((55, 55, 72, 70), fill=30)
            draw.ellipse((86, 55, 101, 70), fill=30)
            for path, source in [(plate, image), (plate.with_name('soft.jpg'), image.filter(ImageFilter.GaussianBlur(8)))]:
                source.save(path)
            use = {'role': 'character', 'people': 'single', 'face_boxes': [[15, 15, 135, 145]]}
            check_reference(use, plate)
            with self.assertRaisesRegex(ValueError, '细节不足'):
                check_reference(use, plate.with_name('soft.jpg'))
            with self.assertRaisesRegex(ValueError, '不足 80'):
                check_reference({**use, 'face_boxes': [[65, 65, 84, 91]]}, plate)
            with self.assertRaisesRegex(ValueError, '无可识别人物'):
                check_reference({'role': 'location', 'people': 'distant'}, plate)

    def test_mix_requires_same_speaker_timing_and_rejects_narration_collision(self):
        windows = voice_windows([{'id': 'one', 'dialogue': '先走'}], [(1., 4.)], [None])
        self.assertEqual(windows, [(0., 3.)])
        self.assertIn('0.7400', duck_at(windows, .26))
        with self.assertRaisesRegex(ValueError, '占同一镜'):
            voice_windows([{'id': 'one', 'dialogue': '先走'}], [(1., 4.)], [(Path('unused'), 100, 1)])


    def test_sound_plan_can_layer_fresh_sources_but_not_double_peak_or_same_event(self):
        from novel_film import validate_sound_effects

        shots = [{'id': 'first', 'clip_seconds': 5, 'dialogue': ''}]
        fx = {'shot': 1, 'offset': 1, 'duration': 0.12, 'pan': .5,
              'space': 'room', 'distance': 'near', 'level': 'normal', 'source': '纸张落桌'}
        bed = {**fx, 'duration': 3, 'distance': 'far', 'source': '远风'}
        peak = {**fx, 'level': 'peak', 'source': '铜印触桌'}
        tail = {**peak, 'offset': 3, 'source': '卷轴拿起'}
        self.assertEqual(len(validate_sound_effects([fx, bed, peak, tail], shots, [])), 4)
        with self.assertRaisesRegex(ValueError, '重复'):
            validate_sound_effects([fx, fx], shots, [])
        with self.assertRaisesRegex(ValueError, '主重音'):
            validate_sound_effects([peak, {**tail, 'offset': 1.07}], shots, [])


if __name__ == '__main__':
    unittest.main()


def test_versioned_h3_scopes_crops_and_orders_changing_props():
    from h3_prompt import compile_reference_prompt, with_current_prompt_policy

    contract = {
        'opening': 'A folio rests in the first holder’s palms', 'action': 'The other person accepts its weight',
        'style': 'Matte lamplight', 'camera': 'Fixed desk shot', 'soundscape': 'Sleeve movement',
        'outcome': 'The receiver holds the folio', 'pictures': [{'role': 'composition', 'use': 'the white ape'},
                                                              {'role': 'composition', 'use': 'the writer’s sleeve'}],
        'continuity': {'scene': 'desk', 'before': {'paper': 'cream', 'book': 'first holder', 'hand': 'under book'},
                       'after': {'paper': 'cream', 'book': 'second holder', 'hand': 'rests on desk'},
                       'changes': {'hand': {'action': 'hand releases after transfer', 'window': [3, 4]},
                                   'book': {'action': 'second holder accepts the weight', 'window': [1, 2]}},
                       'beat': {'question': 'Who will keep the folio?', 'gain': 'Someone accepts the book', 'window': [.1, 5]}}
    }
    earlier = compile_reference_prompt(contract, 6, 2, 0, False)
    working = with_current_prompt_policy(contract)
    working['pictures'][0]['scope'], working['pictures'][1]['scope'] = 'body', 'wardrobe'
    later = compile_reference_prompt(working, 6, 2, 0, False)
    assert 'for opening composition' in earlier
    assert 'body proportions and silhouette only' in later
    assert 'garment construction, material and base color only' in later
    assert later.index('1–2s') < later.index('3–4s')
    assert 'Throughout the shot retain paper = cream' in later
    assert compile_reference_prompt(contract, 6, 2, 0, False) == earlier
    working['pictures'][0]['scope'] = 'entire-room'
    import pytest
    with pytest.raises(ValueError, match='体形或衣着职责'):
        compile_reference_prompt(working, 6, 2, 0, False)


def test_physical_focus_compiles_visible_proof_and_preserves_existing_art_direction():
    from h3_prompt import compile_reference_prompt, prepare_reference_capture, with_current_prompt_policy
    from film_art_routes import capture_contract

    row = shot('A', 'olive wool', 'olive wool')
    plan = row['contract']['continuity']
    plan['performance'] = {'subject': 'the right index finger', 'support': 'the cap has a firm base',
                           'action': 'Press the fixed amber cap once', 'result': 'The cap returns under spring load',
                           'window': [1.2, 3.8]}
    plan['take_focus'] = {'kind': 'physical', 'visible': 'tip and cap travel together', 'window': [1.4, 3.3]}
    row['contract'].update(style='Olive enamel', opening='The cap is ready', action='Then pan up to a second task',
                           camera='Side light on the switch', outcome='the second task ends', soundscape='A switch click',
                           pictures=[{'role': 'prop', 'use': 'the worn amber cap'}])
    validate_slate([row], required=True)
    contract = prepare_reference_capture(row['contract'], row['duration'])
    staged = with_current_prompt_policy(capture_contract(contract, [{'capture': 'Keep the existing side light.'}]))
    prompt = compile_reference_prompt(staged, 6, 1, 0, False)
    assert prompt.count('Press the fixed amber cap once') == 1
    assert 'tip and cap travel together' in prompt
    assert 'The cap returns under spring load' in prompt
    assert 'Keep the existing side light.' in prompt
    assert 'second task' not in prompt
    assert 'take_focus' not in staged['continuity']
    assert 'take_focus' in row['contract']['continuity']

    plan['take_focus']['window'] = [1.1, 3.8]
    import pytest
    with pytest.raises(ValueError, match='身体动作的时间窗'):
        validate_slate([row], required=True)


def test_dialogue_focus_rejects_truncated_timing_and_two_visible_speakers():
    row = shot('A', 'olive wool', 'olive wool')
    contract = row['contract']
    contract['continuity']['take_focus'] = {'kind': 'dialogue', 'visible': 'her mouth in profile', 'window': [1.1, 3.0]}
    contract['speech'] = [{'picture': 1, 'at': 1.2, 'window': [1.2, 3.2]}]
    import pytest
    with pytest.raises(ValueError, match='覆盖完整原生对白'):
        validate_slate([row], required=True)
    contract['continuity']['take_focus']['window'] = [1.1, 3.9]
    validate_slate([row], required=True)
    contract['speech'].append({'picture': 2, 'at': 3.5, 'window': [3.4, 3.9]})
    with pytest.raises(ValueError, match='一位场内发声者'):
        validate_slate([row], required=True)
