import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import openai_translate as m


class OpenAITranslationTests(unittest.TestCase):
    def config(self):
        return dict(model='gpt-6.1-terra', thinking='max', provider='openai', api='responses',
                    expected_model_version=None, max_output_tokens=4096, batch_size=2,
                    max_attempts=1, timeout=10)

    def response(self, prompt, schema):
        body=m.request_body(prompt,m.SYSTEM,4096,'max',schema,model='gpt-6.1-terra')
        return dict(status='completed',refusal=False,model_version='gpt-6.1-terra',
                    reasoning_returned={'effort':'max'},request_sha256=m.digest(body),response_id='resp_fake',
                    visible_text=json.dumps({'translations':[{'id':'u1','text':'频率 ZXQ0XQZ。'}]}))

    def test_request_uses_exact_model_max_and_strict_schema(self):
        body=json.loads(m.request_body('paper','instructions',4096,'max',m.SCHEMA))
        self.assertEqual(body['model'],'gpt-6.1-terra')
        self.assertEqual(body['reasoning'],{'effort':'max'})
        self.assertFalse(body['store'])
        self.assertTrue(body['text']['format']['strict'])
        self.assertFalse(body['text']['format']['schema']['additionalProperties'])

    def test_model_and_effort_do_not_fall_back(self):
        r=self.response('p',m.SCHEMA)
        m.validate_response(r,self.config())
        for changes in [{'model_version':'gpt-6.1-sol'},{'reasoning_returned':{'effort':'high'}},
                        {'status':'incomplete'},{'refusal':True}]:
            with self.assertRaises(m.WorkflowError): m.validate_response(dict(r,**changes),self.config())
        self.assertTrue(m.model_matches('gpt-6.1-terra','gpt-6.1-terra-2026-11-01'))
        self.assertFalse(m.model_matches('gpt-6.1-terra','gpt-6.1-terra-lite'))

    def test_protected_tokens_are_reversible_and_complete(self):
        u=dict(id='u1',source='Frequency $f$.',protected='Frequency ZXQ0XQZ.',tokens=['$f$'])
        m.validate_units({'units':[u]})
        self.assertEqual(m.check_translation(u,'频率 ZXQ0XQZ。'),('频率 $f$。',True))
        for text in ['频率。','频率 ZXQ1XQZ。','频率 ZXQ0XQZ ZXQ0XQZ。']:
            with self.assertRaises(m.WorkflowError): m.check_translation(u,text)

    def test_resume_recovers_without_a_new_request_and_detects_tampering(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td);plan=root/'plan.json';glossary=root/'glossary.json';out=root/'out'
            m.write_json(plan,{'units':[dict(id='u1',source='Frequency $f$.',protected='Frequency ZXQ0XQZ.',tokens=['$f$'])]})
            m.write_json(glossary,[])
            owner=self
            class FakeClient:
                def generate(self,prompt,system,max_tokens,schema):return owner.response(prompt,schema)
            first=m.run_translation(plan,glossary,out,self.config(),FakeClient)
            def forbidden():raise AssertionError('Must not construct a client during valid resume')
            second=m.run_translation(plan,glossary,out,self.config(),forbidden)
            self.assertEqual(first['translations'],second['translations'])
            receipt=next((out/'units').glob('*.json'));r=m.read_json(receipt);r['translation']='tampered';m.write_json(receipt,r)
            with self.assertRaises(m.WorkflowError):m.run_translation(plan,glossary,out,self.config(),forbidden)

    def test_key_loading_is_lazy_and_errors_do_not_echo_key(self):
        with patch.dict('os.environ',{},clear=True):
            c=m.OpenAIClient()
            with self.assertRaises(m.WorkflowError):c._key()
        secret='test-secret-never-in-request-body'
        with patch.dict('os.environ',{'OPENAI_API_KEY':secret}):
            c=m.OpenAIClient()
            self.assertEqual(c._key(),secret)
            self.assertNotIn(secret,m.request_body('paper',m.SYSTEM,1000,'max').decode())

    def test_background_request_keeps_store_false_and_can_poll_by_id(self):
        body=json.loads(m.request_body('p','s',4096,'max',m.SCHEMA,background=True))
        self.assertTrue(body['background']);self.assertFalse(body['store'])
        client=m.OpenAIClient();events=[];client.progress_callback=events.append
        with patch.object(client,'_request_json',return_value={'id':'resp_test','status':'completed','output':[]}) as request,patch.object(m.time,'sleep'):
            result=client._wait({'id':'resp_test','status':'in_progress'})
        self.assertEqual(result['status'],'completed')
        request.assert_called_once_with(m.API_URL+'/resp_test')
        self.assertEqual(events[0]['response_id'],'resp_test')

    def test_background_interruption_resumes_by_get_without_post(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td);plan=root/'plan.json';glossary=root/'glossary.json';out=root/'out'
            m.write_json(plan,{'units':[dict(id='u1',source='Frequency $f$.',protected='Frequency ZXQ0XQZ.',tokens=['$f$'])]})
            m.write_json(glossary,[]);config=dict(self.config(),background=True)
            class Interrupted:
                progress_callback=None
                def generate(self,*args):
                    self.progress_callback({'response_id':'resp_existing','remote_status':'in_progress'})
                    raise m.RequestError(0,'poll',unknown=True)
            with self.assertRaises(m.RequestError):m.run_translation(plan,glossary,out,config,Interrupted)
            event=m.read_json(next((out/'responses').glob('*.json')))
            self.assertEqual(event['status'],'background_pending')
            owner=self
            class Resumed:
                def generate(self,*args):raise AssertionError('Must resume using GET')
                def retrieve(self,response_id,request_sha256):
                    owner.assertEqual(response_id,'resp_existing')
                    result=owner.response('unused',m.SCHEMA);result['request_sha256']=request_sha256
                    return result
            result=m.run_translation(plan,glossary,out,config,Resumed)
            self.assertEqual(result['accepted_units'],1)


if __name__=='__main__':unittest.main()
