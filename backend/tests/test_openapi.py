from fastapi.testclient import TestClient

from app.main import app


def test_swagger_receives_complete_schema_with_and_without_compression():
    client = TestClient(app)
    assert "/openapi.json" in client.get("/docs").text
    for encoding in ("identity", "gzip"):
        response = client.get("/openapi.json", headers={"Accept-Encoding": encoding})
        assert response.status_code == 200
        assert response.headers["x-accel-buffering"] == "no"
        assert response.headers.get("content-encoding", "identity") == encoding
        assert response.json() == app.openapi()
        if encoding == "gzip":
            assert int(response.headers["content-length"]) < 64 * 1024

    docs = client.get("/docs", headers={"Accept-Encoding": "gzip"})
    assert "x-accel-buffering" not in docs.headers
    assert "content-encoding" not in docs.headers
