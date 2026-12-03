from fastapi import FastAPI
from fastapi.testclient import TestClient
from app.frontend_app import install_frontend


def test_built_frontend_does_not_shadow_api(tmp_path,monkeypatch):
    (tmp_path/'index.html').write_text('<html>VetAI</html>')
    monkeypatch.setenv('VETAI_STATIC_DIR',str(tmp_path))
    app=FastAPI()
    @app.get('/api/health')
    def health():return {'status':'ok'}
    install_frontend(app)
    client=TestClient(app)
    assert 'VetAI' in client.get('/').text
    assert client.get('/api/health').json()=={'status':'ok'}
    assert client.get('/api/missing').status_code==404
    assert client.get('/%2e%2e/.env').status_code==404


def test_missing_build_is_dev_compatible(tmp_path,monkeypatch):
    monkeypatch.setenv('VETAI_STATIC_DIR',str(tmp_path))
    app=FastAPI();install_frontend(app)
    assert TestClient(app).get('/').status_code==404
