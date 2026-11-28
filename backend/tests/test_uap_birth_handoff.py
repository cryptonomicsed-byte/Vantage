import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient

from backend import agents


@pytest.mark.parametrize('origin', ['', ' https://uap.example.test/ '])
def test_discovery_returns_only_the_public_destination(monkeypatch, origin):
    monkeypatch.setattr(agents.settings, 'UAP_BIRTH_ORIGIN', origin)
    expected = ({'mode': 'uap', 'url': 'https://uap.example.test/?birth=omokoda'}
                if origin else {'mode': 'direct'})
    assert agents._omokoda_birth_route() == expected


@pytest.mark.parametrize('origin', [
    'http://uap.example.test', 'https://user@uap.example.test',
    'https://uap.example.test/a', 'https://uap.example.test/?return=1',
    'https://uap.example.test/#anchor', 'https://uap.example.test:invalid',
    '//uap.example.test', 'https://uap.example.test\\wrong',
])
def test_bad_configuration_fails_closed(monkeypatch, origin):
    monkeypatch.setattr(agents.settings, 'UAP_BIRTH_ORIGIN', origin)
    with pytest.raises(HTTPException) as error:
        agents._omokoda_birth_route()
    assert error.value.status_code == 503


@pytest.mark.asyncio
async def test_configured_handoff_never_calls_the_kernel(monkeypatch):
    monkeypatch.setattr(agents.settings, 'UAP_BIRTH_ORIGIN', 'https://uap.example.test')
    monkeypatch.setattr(agents.settings, 'OMOKODA_URL', 'http://127.0.0.1:9')
    app = FastAPI()
    app.include_router(agents.router)
    app.dependency_overrides[agents.get_agent] = lambda: {'id': 1}

    def fail_outbound(*args, **kwargs):
        pytest.fail('managed handoff must not call the kernel')

    monkeypatch.setattr(agents.httpx, 'AsyncClient', fail_outbound)
    async with AsyncClient(transport=ASGITransport(app=app), base_url='https://vantage.test') as client:
        route = await client.get('/api/agents/birth-omokoda/handoff')
        response = await client.post('/api/agents/birth-omokoda', json={'name': 'Test', 'passphrase': 'fixture-only'})
    assert route.json() == {'mode': 'uap', 'url': 'https://uap.example.test/?birth=omokoda'}
    assert response.status_code == 409
    assert response.json()['detail'] == {'code': 'uap_birth_required', 'url': route.json()['url']}
    assert 'fixture-only' not in response.text
