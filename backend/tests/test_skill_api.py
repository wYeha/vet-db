import io
import json
import sys
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import HTTPHandler, HTTPSHandler, ProxyHandler, Request, build_opener
from urllib.response import addinfourl

import pytest
sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
from skill import vetdb


def test_skill_never_forwards_key_to_redirect(monkeypatch):
    seen=[]
    def redirect(request):
        seen.append((request.full_url,request.get_header('Authorization')))
        response=addinfourl(io.BytesIO(b''),{'Location':'http://other.example/leak'},request.full_url,302)
        response.msg='Found'
        return response
    class HTTP(HTTPHandler):
        def http_open(self,request):return redirect(request)
    class HTTPS(HTTPSHandler):
        def https_open(self,request):return redirect(request)
    opener=build_opener(vetdb._NoRedirect(),ProxyHandler({}),HTTP(),HTTPS())
    monkeypatch.setattr(vetdb,'build_opener',lambda *args:opener)
    with pytest.raises(HTTPError) as error:
        vetdb.urlopen(Request('https://api.example/api/v1/sources',headers={'Authorization':'Bearer test-key'}),timeout=2)
    assert error.value.code==302
    assert seen==[('https://api.example/api/v1/sources','Bearer test-key')]


def test_skill_authenticates_hybrid_request_and_hides_key(monkeypatch,capsys):
    calls=[]
    monkeypatch.setenv('VETDB_API_KEY','private-test-value')
    monkeypatch.setenv('VETDB_API_BASE','https://api.example')
    def opened(request,timeout):
        calls.append(request)
        return io.BytesIO(b'{"status":"no_results","results":[]}')
    monkeypatch.setattr(vetdb,'urlopen',opened)
    vetdb.main(['search','query','--limit','3'])
    assert json.loads(calls[0].data)=={'query':'query','limit':3}
    assert calls[0].get_header('Authorization')=='Bearer private-test-value'
    assert 'private-test-value' not in capsys.readouterr().out
