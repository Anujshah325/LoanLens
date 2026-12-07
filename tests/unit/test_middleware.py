import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.core.middleware import RequestIDMiddleware, get_request_id

app = FastAPI()
app.add_middleware(RequestIDMiddleware)

@app.get("/test")
async def dummy_endpoint():
    return {"req_id": get_request_id()}

@pytest.mark.asyncio
async def test_middleware_generates_request_id():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        response = await ac.get("/test")
    assert response.status_code == 200
    assert "X-Request-ID" in response.headers
    assert response.json()["req_id"] == response.headers["X-Request-ID"]

@pytest.mark.asyncio
async def test_middleware_preserves_request_id():
    transport = ASGITransport(app=app)
    client_req_id = "client-provided-1234"
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        response = await ac.get("/test", headers={"X-Request-ID": client_req_id})
    assert response.status_code == 200
    assert response.headers["X-Request-ID"] == client_req_id
    assert response.json()["req_id"] == client_req_id
