from chillwatch.delivery import application


def test_handoff_endpoint_matches_overview_snapshot():
    client = application.test_client()
    overview = client.get("/api/overview").get_json()
    response = client.get("/api/handoff")
    assert response.status_code == 200
    body = response.get_json()
    assert body['run_id'] == overview['run_id']
    assert body['records'] == overview['handoff']['records']
    assert body['publish_journal'] == overview['handoff']['publish_journal']


def test_handoff_endpoint_honours_capacity():
    client = application.test_client()
    result = client.post("/api/scenario", json={"capacity": 1}).get_json()
    stage = client.get("/api/handoff?capacity=1").get_json()
    assert stage['summary']['capacity'] == 1
    assert stage['records'] == result['handoff']['records']


def test_handoff_endpoint_rejects_bad_capacity():
    response = application.test_client().get("/api/handoff?capacity=0")
    assert response.status_code == 400
    assert response.get_json()["code"] == "INVALID_SCENARIO"


def test_page_exposes_handoff_panel():
    body = application.test_client().get("/").get_data(as_text=True)
    assert "交接班裁决" in body
    assert "handoff-orders" in body
    assert "发布与恢复记录" in body
