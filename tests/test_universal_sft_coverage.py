import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from backend import main
from backend.sft_coverage import recovery_plan, training_pair, pass_ordinal, recovery_chunk_id


def result(cid, outcome, pairs=None):
    return {'_book2sft': {'chunk_id':cid}, 'chunk_outcome':outcome,
            'final_decision':'accept' if pairs else 'reject', 'final_pairs':pairs or [],
            'generated_pairs_count':len(pairs or []),'quality_pass_count':len(pairs or []),'keep_count':len(pairs or [])}


def pair(cid='a', pid='p1', passage=True):
    return {'id':pid,'quality_decision':'accept','final_decision':'accept',
            'persian':{'question':'طنز این جمله چیست؟','response':'تناقض در عبارت.'},
            'source_pair':{'source_chunk_id':cid,'task_type':'grounded_qa', 'source_text':'خوش‌قولی او یعنی همیشه دیر رسیدن.',
                           'metadata':{'task_input_mode':'source_passage' if passage else 'standalone',
                                       'semantic_target':{'question_blueprint':'طنز این جمله چیست؟','evidence':['خوش‌قولی او یعنی همیشه دیر رسیدن.']}}}}


class RecoveryUnitTests(unittest.TestCase):
    def test_recovery_undercovered_is_bounded_and_excludes_prior_questions(self):
        p=pair('a'); inputs={0:result('a','accepted',[p]),1:result('b','planner_no_targets'),2:result('c','heuristic_reject'),3:{'error':True}}
        self.assertEqual(recovery_plan(inputs,[p],1,10,12),[])
        self.assertEqual(recovery_plan(inputs,[p],10,1,12),[(1,[])])
        plan=recovery_plan(inputs,[p],10,10,12)
        self.assertEqual([x[0] for x in plan],[1,0])
        self.assertEqual(plan[1][1][0]['question'],'طنز این جمله چیست؟')
        self.assertEqual(recovery_plan(inputs,[p],10,10,1),[(1,[])])

    def test_recovery_identity_separate_and_stable(self):
        self.assertEqual(pass_ordinal(10,2,None),2)
        self.assertEqual(pass_ordinal(10,2,[]),12)
        self.assertNotEqual(recovery_chunk_id('a'),'a')
        self.assertEqual(recovery_chunk_id('a'),recovery_chunk_id('a'))
        self.assertLessEqual(len(recovery_chunk_id('a')),128)

    def test_export_requires_actual_passage(self):
        p=pair(); q,a=training_pair(p,'پرسش','پاسخ')
        self.assertIn(p['source_pair']['source_text'],q)
        self.assertEqual(a,'پاسخ')
        self.assertEqual(training_pair(pair(passage=False),'پرسش','پاسخ'),('پرسش','پاسخ'))
        p['source_pair']['source_text']=''
        self.assertEqual(training_pair(p,'پرسش','پاسخ'),('',''))


class FakeClient:
    def __init__(self,*args,**kwargs): pass
    async def __aenter__(self): return self
    async def __aexit__(self,*args): pass
    async def post(self,url,**kwargs):
        rows=kwargs['json']['pairs']
        class Response:
            def raise_for_status(self): pass
            def json(self): return {'selected_pairs':rows,'selected_count':len(rows)}
        return Response()


class Runner(main.JobManager):
    def __init__(self,path): self.path=path; self.calls=[]
    def job_dir(self,jid): return self.path
    async def set_stage(self,*args,**kwargs): pass
    async def finish_stage(self,*args,**kwargs): pass
    async def persist(self,*args,**kwargs): pass
    async def update_sft_stage(self,*args,**kwargs): pass
    async def run_one_sft_chunk(self,client,semaphore,job,chunks,index,recovery_targets=None):
        cid=chunks[index]['id']; self.calls.append((index,recovery_targets))
        if recovery_targets is not None:
            return index,result(cid,'accepted',[pair(cid,'recovery-'+cid)]),0.2
        if index==0:
            return index,result(cid,'accepted',[pair(cid)]),0.1
        return index,result(cid,'planner_no_targets'),0.1


class RecoveryIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_book_recovery_reranks_and_exports_passage(self):
        with tempfile.TemporaryDirectory() as parent, patch.object(main.httpx,'AsyncClient',FakeClient), \
             patch.object(main,'SFT_BOOK_RECOVERY_ENABLED',True), patch.object(main,'SFT_BOOK_RECOVERY_MAX_CHUNKS',1), \
             patch.object(main,'SFT_TARGET_PAIRS_PER_PAGE',1.0), patch.object(main,'SFT_BOOK_MAX_PAIRS',0):
            root=Path(parent); (root/'artifacts').mkdir()
            main.write_jsonl(root/'artifacts/chunks.jsonl',[{'id':'a','ps':1,'pe':1},{'id':'b','ps':2,'pe':2}])
            runner=Runner(root); await runner.run_sft(main.JobState('test','book.pdf',0))
            metrics=json.loads((root/'sft/sft_metrics.json').read_text())
            self.assertEqual(metrics['completed_chunks'],2)
            self.assertEqual(metrics['coverage_recovery']['selected_before'],1)
            self.assertEqual(metrics['coverage_recovery']['selected_after'],2)
            self.assertEqual(metrics['coverage_shortfall'],0)
            self.assertEqual(metrics['exported_axolotl_pairs'],2)
            axolotl=main.jsonl_rows(root/'sft/sft_axolotl.jsonl')
            self.assertTrue(all('متن مرجع:' in p['messages'][0]['content'] for p in axolotl))
            self.assertEqual(len(main.jsonl_rows(root/'sft/sft_raw_results.jsonl')),3)
