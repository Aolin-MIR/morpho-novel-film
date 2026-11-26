from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase, mock

import film_project
import film_recovery_actions as recovery


class FilmRecoveryActions(TestCase):
    def setUp(self):
        home = TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.root = Path(home.name)
        self.agent = SimpleNamespace(ROOT=self.root, personal_file=Path)
        self.failed = dict(id='original', project='story', kind='film-narration', state='failed',
                           inputs=json.dumps(dict(request='scene.json', request_sha256='original-input')),
                           dependencies='["approved-shot"]')
        self.path = self.root / 'artifacts/story/original/narration-repair-evidence.json'
        self.path.parent.mkdir(parents=True)
        self.path.write_text(json.dumps(dict(input_sha256='original-input', case_sha256='case-a',
                                             shots={'s1':dict(available_seconds=3, recorded_seconds=5)})))

    def test_diagnosis_enqueues_native_child_and_verifies_native_output(self):
        action, = recovery.options(self.agent, self.failed)
        decision = {'action':action['id'],'action_sha256':action['sha256']}
        state = {'narration_job':'original'}
        with mock.patch.object(film_project, 'enqueue', return_value='recovery') as enqueue, mock.patch.object(
                film_project, 'defer', side_effect=RuntimeError('deferred')):
            with self.assertRaisesRegex(RuntimeError, 'deferred'):
                film_project.resume_diagnosed_stage(self.agent,None,'story',state,'narration_job',self.failed,
                                                    {'diagnosis':decision},self.root)
        self.assertEqual(enqueue.call_args.args[3], 'film-narration')
        self.assertEqual(enqueue.call_args.args[5], ['approved-shot'])
        params = enqueue.call_args.args[4]
        self.assertEqual(recovery.feedback(self.agent,params,'original-input')['shots']['s1']['recorded_seconds'], 5)
        self.assertEqual(state['narration_job'],'recovery')
        proof = self.root / 'verified.json'
        proof.write_text('{}')
        digest = sha256(proof.read_bytes()).hexdigest()
        film_project.verify_resumed_stage(self.agent,state,'narration_job',
            {'id':'recovery','result':json.dumps({'artifact':str(proof),'artifact_sha256':digest})})
        self.assertEqual(state['native_stage_repairs']['narration_job'][0]['status'],'verified')

    def test_changed_evidence_and_repeated_failures_do_not_queue(self):
        action, = recovery.options(self.agent,self.failed)
        decision = {'action':action['id'],'action_sha256':action['sha256']}
        _, params = recovery.selected_inputs(self.agent,self.failed,decision)
        self.assertEqual(recovery.options(self.agent,self.failed | {'inputs':json.dumps(params)}), [])
        self.path.write_text(self.path.read_text()+' ')
        with self.assertRaisesRegex(ValueError,'已变化'):
            recovery.selected_inputs(self.agent,self.failed,decision)

    def test_correct_dialogue_ids_do_not_disguise_the_wrong_action_step(self):
        from media_harness_shared.validate_output import OutputIssue
        from sceneweave_film import bind_dialogue

        def anchor():
            return {'object':'letter'}

        script = {'beats':{'9': {'dialogue':[{'line_id':'9~1','text':'你过来看。',
                                             'speaker':'来客','source':'原文'}],
                                   'method_ids':[], 'steps':[
                                       {'line_ids':[],'action':'主人听', 'anchor':anchor()},
                                       {'line_ids':['9~1'],'action':'来客说话','anchor':anchor()}]}}}
        shot = {'event':9,'line_id':'9~1','screenplay_step':1,'screen_action':'切为来客的特写'}
        with self.assertRaises(OutputIssue) as found:
            bind_dialogue(script,[shot],'event')
        self.assertEqual(found.exception.issue['path'],'/shots/0/screenplay_step')
        self.assertEqual(found.exception.issue['available'][0]['step'],2)
        shot['screenplay_step'] = 2
        bind_dialogue(script,[shot],'event')
        self.assertEqual(shot['line_id'],'9~1')
        self.assertEqual(shot['dialogue_speaker'],'来客')
