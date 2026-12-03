import concurrent.futures
import hashlib
import sqlite3

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app import api_access, db, retrieval
from app.retrieval import search as real_search
from app.external_main import app
from app.schemas import ChatUsage, SearchHit


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setenv("VETAI_API_DB_PATH", str(tmp_path / "api.db"))
    monkeypatch.setenv("VETAI_READER_BASE_URL", "https://reader.example")
    monkeypatch.setenv("VETAI_PUBLIC_API_BASE_URL", "https://api.example")
    index = tmp_path / "index.db"
    with sqlite3.connect(index) as cx:
        cx.executescript("""
        CREATE TABLE sources(id,slug,title,num_pages,description);
        INSERT INTO sources VALUES(1,'book','Учебник',1,'Описание');
        CREATE TABLE pages(source_id,page_index,markdown);
        INSERT INTO pages VALUES(1,0,'# Страница с исходным текстом');
        CREATE TABLE toc(id,source_id,title,level,page_index,origin);
        INSERT INTO toc VALUES(1,1,'Глава',1,0,'markdown');
        """)
    monkeypatch.setattr(db,"DB_PATH",str(index))
    calls=[]
    def search(query):
        calls.append(query)
        return [SearchHit(type="page",source_id=1,page_index=0,source_title="Учебник",snippet="<mark>Текст</mark> &amp; факт",precise=True,retrieval_method="hybrid",rerank_score=.8)], ChatUsage(tokens_prompt=10), [], "corpus-v1"
    monkeypatch.setattr(retrieval,"search",search)
    project,key=api_access.create_project("test-project",daily_requests=3,daily_budget_rub=3,max_concurrency=1)
    client=TestClient(app)
    return client,{"Authorization":"Bearer "+key},project,key,calls


def test_external_search_is_authenticated_stateless_and_citable(setup,monkeypatch):
    client,headers,project,key,calls=setup
    from app import history
    monkeypatch.setattr(history,"create_conversation",lambda *a:pytest.fail("API must not create UI history"))
    assert client.post("/api/v1/retrieve",json={"query":"test"}).status_code==401
    response=client.post("/api/v1/retrieve",headers=headers,json={"query":"Профилактика", "limit":1})
    assert response.status_code==200
    body=response.json()
    assert body['status']=='ok' and body['corpus_version']=='corpus-v1'
    result=body['results'][0]
    assert result['text']=='Текст & факт' and result['page_number']==1 and result['page_index']==0
    assert result['url']=='https://reader.example/#/source/1?page=0'
    assert result['page_api']=='https://api.example/api/v1/sources/1/pages/0?corpus_version=corpus-v1'
    assert 'conversation_id' not in body and key not in response.text
    assert calls==['Профилактика']
    with api_access.connection() as cx:
        row=cx.execute('SELECT key_hash FROM api_projects').fetchone()
        assert row[0]==hashlib.sha256(key.encode()).hexdigest()
        assert cx.execute("SELECT status FROM api_requests").fetchone()[0]=='ok'


def test_page_source_and_toc_do_not_expose_internal_services(setup):
    client,headers,*_=setup
    for path in ['/api/v1/sources','/api/v1/sources/1','/api/v1/sources/1/pages/0','/api/v1/sources/1/toc']:
        assert client.get(path).status_code==401
        assert client.get(path,headers=headers).status_code==200
    page=client.get('/api/v1/sources/1/pages/0',headers=headers).json()
    assert page['markdown'].startswith('# Страница') and page['source_url'] is None
    for path in ['/api/conversations','/api/evaluations','/api/chat','/api/sources/1/pdf']:
        assert client.get(path,headers=headers).status_code==404
    assert client.get('/api/v1/sources/1/pages/9',headers=headers).status_code==404
    assert client.get('/api/v1/sources/1/pages/0?corpus_version=stale',headers=headers).status_code==409
    assert client.get('/api/v1/sources?limit=101',headers=headers).status_code==422


@pytest.mark.parametrize('payload',[{'query':' '},{'query':'x'*2001},{'query':'x','limit':11},{'query':'x','mode':'vector'}])
def test_input_limits_before_paid_calls(setup,payload):
    client,headers,_,_,calls=setup
    assert client.post('/api/v1/retrieve',headers=headers,json=payload).status_code==422
    assert not calls


def test_project_daily_quota_and_revocation(setup):
    client,headers,project,_,calls=setup
    for i in range(3):assert client.post('/api/v1/retrieve',headers=headers,json={'query':'x'}).status_code==200
    assert client.post('/api/v1/retrieve',headers=headers,json={'query':'x'}).status_code==429
    assert len(calls)==3
    assert api_access.revoke(project)
    assert client.get('/api/v1/sources',headers=headers).status_code==401


def test_independent_project_budgets(setup):
    client,headers,*_=setup
    _,key=api_access.create_project('other',daily_requests=1,daily_budget_rub=1)
    other={'Authorization':'Bearer '+key}
    assert client.post('/api/v1/retrieve',headers=other,json={'query':'x'}).status_code==200
    assert client.post('/api/v1/retrieve',headers=other,json={'query':'x'}).status_code==429
    assert client.post('/api/v1/retrieve',headers=headers,json={'query':'x'}).status_code==200


def test_atomic_concurrency_reserves_once(setup):
    client,headers,project,_,_=setup
    with api_access.connection() as cx: info=dict(cx.execute('SELECT * FROM api_projects WHERE id=?',(project,)).fetchone())
    def acquire(_):
        try:return api_access.acquire(info,'q')
        except HTTPException as e:return e.status_code
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:results=list(pool.map(acquire,range(8)))
    assert sum(isinstance(x,str) for x in results)==1
    assert results.count(429)==7
    with api_access.connection() as cx:assert cx.execute('SELECT attempts FROM api_daily').fetchone()[0]==1


def test_failure_releases_lease_preserves_reservation(setup,monkeypatch):
    from app import llm
    client,headers,*_=setup
    monkeypatch.setattr(retrieval,'search',lambda q:(_ for _ in ()).throw(llm.LLMError('secret')))
    response=client.post('/api/v1/retrieve',headers=headers,json={'query':'x'})
    assert response.status_code==502 and 'secret' not in response.text
    with api_access.connection() as cx:
        assert cx.execute('SELECT status FROM api_requests').fetchone()[0]=='error'
        assert cx.execute('SELECT reserved_units FROM api_daily').fetchone()[0]==1000000


@pytest.mark.parametrize('warnings,expected',[([], 'no_results'),(['embedding_budget_exceeded'],'degraded')])
def test_empty_and_degraded_contract(setup,monkeypatch,warnings,expected):
    client,headers,*_=setup
    monkeypatch.setattr(retrieval,'search',lambda q:([],ChatUsage(),warnings,'v'))
    body=client.post('/api/v1/retrieve',headers=headers,json={'query':'x'}).json()
    assert body['status']==expected and body['results']==[] and body['warnings']==warnings


def test_annotation_is_not_returned_as_confirmed_fragment(setup,monkeypatch):
    client,headers,*_=setup
    monkeypatch.setattr(retrieval,'search',lambda q:([SearchHit(type='page',source_id=1,page_index=0,precise=False,snippet='annotation')],ChatUsage(),[],'v'))
    body=client.post('/api/v1/retrieve',headers=headers,json={'query':'x'}).json()
    assert body['status']=='degraded' and not body['results']
    assert body['warnings']==['unverified_fragment_omitted']


def test_expired_running_lease_is_not_silently_removed(setup):
    client,headers,project,_,_=setup
    with api_access.connection() as cx:info=dict(cx.execute('SELECT * FROM api_projects').fetchone())
    request_id=api_access.acquire(info,'q')
    with api_access.connection() as cx:
        cx.execute('UPDATE api_requests SET expires_at=0 WHERE id=?',(request_id,));cx.commit()
    assert client.post('/api/v1/retrieve',headers=headers,json={'query':'x'}).status_code==429
    api_access.renew(request_id)
    assert not api_access.release_stale(request_id)
    with api_access.connection() as cx:
        cx.execute('UPDATE api_requests SET expires_at=0 WHERE id=?',(request_id,));cx.commit()
    assert api_access.release_stale(request_id)
    assert client.post('/api/v1/retrieve',headers=headers,json={'query':'x'}).status_code==200


@pytest.mark.parametrize('error,status',[('exceeded',429),('unavailable',503)])
def test_real_adapter_maps_global_budget_without_history(setup,monkeypatch,error,status):
    from app import llm_budget,config
    client,headers,*_=setup
    monkeypatch.setattr(retrieval,'search',real_search)
    monkeypatch.setattr(config,'LLM_CONFIGURED',True)
    monkeypatch.setattr(retrieval.vectors,'index_fingerprint',lambda db:'v1')
    def failed(*args,**kwargs):
        raise (llm_budget.LLMBudgetExceeded('limit') if error=='exceeded' else llm_budget.LLMBudgetError('unavailable'))
    monkeypatch.setattr(retrieval.chat,'_run_ontology',failed)
    response=client.post('/api/v1/retrieve',headers=headers,json={'query':'x'})
    assert response.status_code==status


def test_real_adapter_returns_page_evidence_not_ui_snippet(setup,monkeypatch):
    from app import config,history
    client,headers,*_=setup
    monkeypatch.setattr(retrieval,'search',real_search)
    monkeypatch.setattr(config,'LLM_CONFIGURED',True)
    monkeypatch.setattr(retrieval.vectors,'index_fingerprint',lambda db:'v1')
    def populated(db,question,history_msgs,usage,collected,warnings,hybrid):
        assert hybrid and history_msgs==[]
        collected['hit']=SearchHit(type='page',source_id=1,page_index=0,precise=True,snippet='wrong short snippet')
    monkeypatch.setattr(retrieval.chat,'_run_ontology',populated)
    monkeypatch.setattr(history,'create_conversation',lambda *a:pytest.fail('not stateless'))
    body=client.post('/api/v1/retrieve',headers=headers,json={'query':'x'}).json()
    assert 'Страница с исходным текстом' in body['results'][0]['text']
    assert 'wrong short snippet' not in body['results'][0]['text']


def test_missing_corpus_has_sanitized_503(setup,monkeypatch,tmp_path):
    client,headers,*_=setup
    monkeypatch.setattr(db,'DB_PATH',str(tmp_path/'not-built.db'))
    response=client.get('/api/v1/sources',headers=headers)
    assert response.status_code==503 and str(tmp_path) not in response.text
